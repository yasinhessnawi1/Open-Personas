"""A persona picture is paid for by its owner, once, on both paths that make one.

The request path and the job hand the same ``AvatarPayment`` to ``generate_avatar``: the
estimate is held before the provider is called, and once the persona points at the picture the
hold is trued up to the real price. Otherwise it goes back. The money cases below run through
both paths against a wallet that follows the ledger's own rules (a key seen before moves
nothing, all or nothing for a deduct, a daily limit). No database, no provider, no network.
"""

# ruff: noqa: ANN401, ARG001, ARG002, ARG005 — the fakes mirror real keyword signatures
from __future__ import annotations

import asyncio
import contextlib
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger as _loguru_logger
from persona.errors import CreditsExhaustedError, DailySpendCapExceededError
from persona.imagegen import (
    ContentRejectedError,
    GeneratedImage,
    GenerationResult,
    ImageProviderError,
)
from persona_api.db.models import credit_transactions
from persona_api.imagegen import service as imagegen_service
from persona_api.imagegen.service import ImagegenAvatarGenerator
from persona_api.jobs.handlers.avatar import AvatarGenerationHandler, AvatarGenerationPayload
from persona_api.middleware.rls_context import current_user_id
from persona_api.routes import personas as personas_routes
from persona_api.services.avatar_billing import AvatarHoldSweep, AvatarPayment
from persona_api.storage import LocalFileStorage
from sqlalchemy import create_engine, insert, text

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_OWNER = "u_bill"
_PERSONA = "persona_bill"
_YAML = (
    "schema_version: '1.0'\nidentity:\n  name: Astrid\n  role: assistant\n"
    "  background: Helps tenants.\n"
)


def _generation(*, cost_usd: float | None = 0.02) -> GenerationResult:
    return GenerationResult(
        images=[
            GeneratedImage(
                image_bytes=b"\x89PNG",
                workspace_path=None,
                media_type="image/png",
                width=1,
                height=1,
                revised_prompt=None,
            )
        ],
        provider="openrouter",
        model="openai/gpt-5.4-image-2",
        latency_ms=5.0,
        prompt_tokens=10,
        completion_tokens=100,
        cost_usd=cost_usd,
    )


#: What ``_Provider``'s model is estimated at before the call: 5.28 cents, rounded up.
_ESTIMATE = 6


class _Provider:
    """Draws one picture at ``cost_usd``, or raises what it was given, once per call."""

    provider_name = "openrouter"
    model_name = "openai/gpt-5.4-image-2"

    def __init__(self, *, cost_usd: float | None = None, raises: tuple[Any, ...] = ()) -> None:
        self._cost_usd = cost_usd
        self._raises = list(raises)
        self.calls = 0

    async def generate(self, prompt: str, *, options: Any = None) -> GenerationResult:
        self.calls += 1
        if self._raises:
            raise self._raises.pop(0)
        return _generation(cost_usd=self._cost_usd)


class _Wallet:
    """One owner's credits, moved by the ledger's rules."""

    def __init__(self, balance: int = 1_000, *, day_cap: int = 0, broken: str = "") -> None:
        self.balance = balance
        self.day_cap = day_cap
        self.day_spent = 0
        self.broken = broken
        self.rows: dict[str, dict[str, Any]] = {}

    @property
    def charged(self) -> int:
        return -sum(row["delta"] for row in self.rows.values())

    def _book(self, amount: int) -> None:
        if self.day_cap and self.day_spent + amount > self.day_cap:
            raise DailySpendCapExceededError(context={"cap": str(self.day_cap)})
        self.day_spent += amount

    def _move(self, method: str, delta: int, kw: dict[str, Any]) -> bool:
        if method == self.broken:
            raise ConnectionError(method)
        if kw["billing_key"] in self.rows:
            return False
        if delta < 0:
            self._book(-delta)
        self.balance += delta
        self.rows[kw["billing_key"]] = {**kw, "delta": delta}
        return True

    def deduct_idempotent(self, **kw: Any) -> int:
        if kw["billing_key"] not in self.rows and kw["amount"] > self.balance:
            raise CreditsExhaustedError(context={"balance": str(self.balance)})
        self._move("deduct_idempotent", -kw["amount"], kw)
        return self.balance

    def capture_up_to_idempotent(self, **kw: Any) -> tuple[int, int]:
        taken = min(kw["amount"], self.balance)
        moved = self._move("capture_up_to_idempotent", -taken, kw)
        return (taken if moved else 0), self.balance

    def refund(self, **kw: Any) -> int:
        held = -self.rows[kw["hold_key"]]["delta"]  # a hold that was never taken is a bug here
        assert kw["amount"] <= held
        self._move("refund", kw["amount"], kw)
        return self.balance

    def keyed_entries(self, *, key_prefix: str, **_: Any) -> dict[str, int]:
        return {k: r["delta"] for k, r in self.rows.items() if k.startswith(key_prefix)}


def _payment(wallet: Any, *, key: str = f"avatar:{_PERSONA}") -> AvatarPayment:
    return AvatarPayment(
        credits_policy=wallet,
        rls_engine=object(),  # type: ignore[arg-type]
        cost_source=None,
        image_credit_floor=1,
        owner_id=_OWNER,
        billing_key=key,
    )


class _Persona:
    """The persona row a picture is written to: there, gone, or not writable."""

    def __init__(self, state: str = "there") -> None:
        self.state = state
        self.avatar_url: str | None = None

    def write(self, avatar_url: str) -> bool:
        if self.state == "broken":
            raise ConnectionError
        if self.state == "there":
            self.avatar_url = avatar_url
        return self.state == "there"


#: The persona the request under way writes to (each concurrent request is a task of its own).
_writes_to: ContextVar[_Persona] = ContextVar("_writes_to")


@pytest.fixture(autouse=True)
def _persona_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        personas_routes.persona_service,
        "set_avatar_url",
        lambda **kw: _writes_to.get().write(kw["avatar_url"]),
    )
    monkeypatch.setattr(personas_routes.persona_service, "write_persona_ready", lambda *_: None)


class _BrokenAudit:
    def emit(self, event: object) -> None:
        raise OSError


def _generator(
    wallet: Any, provider: Any, workspace: Path, audit: Any = None
) -> ImagegenAvatarGenerator:
    return ImagegenAvatarGenerator(
        backend=provider,
        audit_logger=audit,
        file_storage=LocalFileStorage(workspace),
        timeout_s=5.0,
        credits_policy=wallet,
        rls_engine=object(),  # type: ignore[arg-type]
    )


class _JobContext:
    """What the avatar job asks its worker for, with one persona row that has no picture."""

    owner_id = _OWNER

    def __init__(self, persona: _Persona) -> None:
        self._persona = persona

    @contextmanager
    def connection(self) -> Iterator[Any]:
        yield self

    def execute(self, statement: Any) -> Any:
        if statement.is_update:
            url = statement.compile().params["avatar_url"]
            return SimpleNamespace(rowcount=int(self._persona.write(url)))
        row = SimpleNamespace(avatar_url=None, yaml=_YAML)
        return SimpleNamespace(one_or_none=lambda: row, first=lambda: row)

    def meter(self, **_: Any) -> None:
        return None


async def _in_its_job(
    wallet: _Wallet,
    provider: _Provider,
    workspace: Path,
    persona_id: str = _PERSONA,
    *,
    persona: _Persona | None = None,
    audit: Any = None,
) -> bool:
    persona = persona or _Persona()
    handler = AvatarGenerationHandler(generator=_generator(wallet, provider, workspace, audit))
    with contextlib.suppress(Exception):  # the executor's to judge, see test_avatar_handler.py
        await handler.handle(
            AvatarGenerationPayload(persona_id=persona_id),
            _JobContext(persona),  # type: ignore[arg-type]
        )
    return persona.avatar_url is not None


async def _in_the_request(
    wallet: _Wallet,
    provider: _Provider,
    workspace: Path,
    persona_id: str = _PERSONA,
    *,
    persona: _Persona | None = None,
    audit: Any = None,
) -> bool:
    persona = persona or _Persona()
    state = SimpleNamespace(
        rls_engine=object(),
        credits_policy=wallet,
        image_backend=provider,
        file_storage=LocalFileStorage(workspace),
        audit_root=workspace / "audit",
        tool_audit_logger=audit,
        avatar_gen_timeout_s=5.0,
    )
    _writes_to.set(persona)
    await personas_routes._maybe_generate_avatar(  # noqa: SLF001 (the path under test)
        SimpleNamespace(app=SimpleNamespace(state=state)),  # type: ignore[arg-type]
        owner_id=_OWNER,
        persona_id=persona_id,
        yaml_str=_YAML,
    )
    return persona.avatar_url is not None


both_paths = pytest.mark.parametrize("draw", [_in_its_job, _in_the_request])


# --- one picture, one price -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_picture_is_charged_to_its_owner_and_reported_to_the_meter(tmp_path: Path) -> None:
    wallet = _Wallet()
    result = await _generator(wallet, _Provider(cost_usd=0.02), tmp_path).generate(
        persona_id=_PERSONA, owner_id=_OWNER, yaml_str=_YAML, billing_key="avatar:p:regen:t1"
    )

    assert result is not None
    assert result.avatar_url.startswith("uploads/")
    assert result.provider == "openrouter"
    assert wallet.charged == _ESTIMATE, "settled before the persona has the picture"
    result.settle()
    hold, close = wallet.rows.values()
    assert {hold["user_id"], close["user_id"]} == {_OWNER}
    assert (hold["billing_key"], hold["reason"]) == ("avatar:p:regen:t1:hold:1", "avatar_gen_pre")
    # The OpenRouter actual ($0.02) is the authoritative cost: 2 cents, below the estimate.
    assert wallet.charged == 2
    assert close["reason"] == "avatar_gen_trueup:actual_openrouter"
    assert close["cost_cents"] == pytest.approx(2.0)
    # The meter sees the same cost in ledger micros (a hundredth of a cent).
    assert result.cost_micros == 200


@pytest.mark.asyncio
async def test_no_billing_seam_composed_means_no_charge_and_zero_cost(tmp_path: Path) -> None:
    """A worker without a credits policy still generates; it just cannot bill."""
    result = await _generator(None, _Provider(), tmp_path).generate(
        persona_id=_PERSONA, owner_id=_OWNER, yaml_str=_YAML, billing_key="avatar:x"
    )
    assert result is not None
    assert result.cost_micros == 0


@both_paths
@pytest.mark.asyncio
async def test_credits_for_one_picture_make_one_picture(draw: Any, tmp_path: Path) -> None:
    """Every press passes a look at the balance; only a hold stops the second picture."""
    wallet, provider = _Wallet(_ESTIMATE), _Provider()
    drawn = await asyncio.gather(
        *(draw(wallet, provider, tmp_path, f"persona_{n}") for n in range(5))
    )
    assert sum(drawn) == 1
    assert provider.calls == 1, "a picture nobody can pay for was asked for"
    assert (wallet.charged, wallet.balance) == (_ESTIMATE, 0)


@both_paths
@pytest.mark.asyncio
async def test_past_the_daily_limit_no_picture_is_made(draw: Any, tmp_path: Path) -> None:
    wallet, provider = _Wallet(day_cap=_ESTIMATE - 1), _Provider()
    assert not await draw(wallet, provider, tmp_path)
    assert (provider.calls, wallet.charged) == (0, 0)


@both_paths
@pytest.mark.parametrize(
    ("wallet", "charged"),
    [
        (_Wallet(1_000), 20),
        (_Wallet(9), 9),  # all they have, and never below zero
        (_Wallet(1_000, day_cap=_ESTIMATE), _ESTIMATE),  # the rest is past the daily limit
    ],
    ids=["paid", "short", "daily limit"],
)
@pytest.mark.asyncio
async def test_a_price_above_the_estimate_is_taken_as_far_as_it_goes(
    draw: Any, wallet: _Wallet, charged: int, tmp_path: Path
) -> None:
    wallet = _Wallet(wallet.balance, day_cap=wallet.day_cap)
    assert await draw(wallet, _Provider(cost_usd=0.20), tmp_path)
    assert wallet.charged == charged
    assert f"avatar:{_PERSONA}:hold:1:close" in wallet.rows, "the sweep would give this back"


# --- no picture, no price --------------------------------------------------------------------


@both_paths
@pytest.mark.parametrize(
    "error",
    [
        ImageProviderError("5xx", context={"reason": "transient"}),
        ContentRejectedError("no", context={"reason": "provider_moderation"}),
        TimeoutError(),
        RuntimeError("a bug"),
    ],
    ids=["provider", "refused", "timeout", "bug"],
)
@pytest.mark.asyncio
async def test_a_picture_that_was_not_made_costs_nothing(
    draw: Any, error: Exception, tmp_path: Path
) -> None:
    wallet = _Wallet()
    assert not await draw(wallet, _Provider(raises=(error,)), tmp_path)
    assert (wallet.charged, len(wallet.rows)) == (0, 2), "no hold was taken and given back"


@both_paths
@pytest.mark.asyncio
async def test_a_picture_that_could_not_be_saved_costs_nothing(
    draw: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _disk_full(**_: Any) -> str:
        raise OSError

    monkeypatch.setattr(imagegen_service, "_persist_bytes", _disk_full)
    wallet = _Wallet()
    assert not await draw(wallet, _Provider(), tmp_path)
    assert wallet.charged == 0


@both_paths
@pytest.mark.parametrize("state", ["broken", "gone"])
@pytest.mark.parametrize("cost_usd", [0.02, 0.20])
@pytest.mark.asyncio
async def test_a_picture_the_persona_did_not_get_costs_nothing(
    draw: Any, state: str, cost_usd: float, tmp_path: Path
) -> None:
    wallet, provider = _Wallet(), _Provider(cost_usd=cost_usd)
    assert not await draw(wallet, provider, tmp_path, persona=_Persona(state))
    assert provider.calls == 1
    assert (wallet.charged, len(wallet.rows)) == (0, 2)


@both_paths
@pytest.mark.asyncio
async def test_an_audit_that_cannot_be_written_does_not_cost_the_picture(
    draw: Any, tmp_path: Path
) -> None:
    wallet = _Wallet()
    assert await draw(wallet, _Provider(), tmp_path, audit=_BrokenAudit())
    assert wallet.charged == _ESTIMATE


@both_paths
@pytest.mark.parametrize("error", [RuntimeError("a bug"), TimeoutError()])
@pytest.mark.asyncio
async def test_a_failed_picture_without_an_audit_costs_nothing_and_does_not_raise(
    draw: Any, error: Exception, tmp_path: Path
) -> None:
    wallet = _Wallet()
    assert not await draw(wallet, _Provider(raises=(error,)), tmp_path, audit=_BrokenAudit())
    assert wallet.charged == 0


@pytest.mark.asyncio
async def test_the_time_limit_gives_the_hold_back(tmp_path: Path) -> None:
    class _Slow(_Provider):
        async def generate(self, prompt: str, *, options: Any = None) -> GenerationResult:
            await asyncio.sleep(30)
            raise AssertionError

    wallet = _Wallet()
    generator = _generator(wallet, _Slow(), tmp_path)
    generator._timeout_s = 0.01  # noqa: SLF001 (no test waits for the real limit)
    with pytest.raises(TimeoutError):
        await generator.generate(
            persona_id=_PERSONA, owner_id=_OWNER, yaml_str=_YAML, billing_key="avatar:x"
        )
    assert (wallet.charged, len(wallet.rows)) == (0, 2)


# --- several tries at one picture --------------------------------------------------------------


@both_paths
@pytest.mark.asyncio
async def test_a_try_after_a_failed_one_is_paid_once_and_not_free(
    draw: Any, tmp_path: Path
) -> None:
    wallet = _Wallet()
    failed = ImageProviderError("5xx", context={"reason": "transient"})
    provider = _Provider(raises=(failed, failed))
    assert [await draw(wallet, provider, tmp_path) for _ in range(3)] == [False, False, True]
    assert wallet.charged == _ESTIMATE


@both_paths
@pytest.mark.asyncio
async def test_a_crash_between_hold_and_settle_costs_one_picture_after_all(
    draw: Any, tmp_path: Path
) -> None:
    wallet, provider = _Wallet(_ESTIMATE), _Provider()
    _payment(wallet).hold(provider)  # type: ignore[arg-type]  # and then the process died
    assert wallet.balance == 0

    # The dead try's credits are enough for the next one, because they come back first.
    assert await draw(wallet, provider, tmp_path)
    assert wallet.charged == _ESTIMATE


@both_paths
@pytest.mark.asyncio
async def test_a_crash_after_the_settlement_is_not_charged_again(draw: Any, tmp_path: Path) -> None:
    wallet, provider = _Wallet(), _Provider()
    assert await draw(wallet, provider, tmp_path)
    assert await draw(wallet, provider, tmp_path)
    assert wallet.charged == _ESTIMATE


@both_paths
@pytest.mark.asyncio
async def test_a_picture_charged_before_holds_existed_is_not_charged_again(
    draw: Any, tmp_path: Path
) -> None:
    wallet = _Wallet()
    wallet.deduct_idempotent(billing_key=f"avatar:{_PERSONA}", amount=5)
    assert await draw(wallet, _Provider(), tmp_path)
    assert wallet.charged == 5


@both_paths
@pytest.mark.asyncio
async def test_a_new_picture_of_the_same_persona_does_not_ride_on_the_first(
    draw: Any, tmp_path: Path
) -> None:
    """``avatar:p`` is the start of ``avatar:p:regen:t`` too; the two are charged apart."""
    wallet, provider = _Wallet(), _Provider()
    regenerated = _payment(wallet, key=f"avatar:{_PERSONA}:regen:t")
    regenerated.hold(provider)  # type: ignore[arg-type]
    regenerated.settle(_generation(cost_usd=None))
    assert await draw(wallet, provider, tmp_path)
    assert wallet.charged == 2 * _ESTIMATE


def test_two_live_tries_of_one_job_charge_one_picture() -> None:
    """The first lost its lease, not its life: whichever settles last moves nothing more."""
    wallet, provider = _Wallet(), _Provider()
    first, second = _payment(wallet), _payment(wallet)
    first.hold(provider)  # type: ignore[arg-type]
    second.hold(provider)  # type: ignore[arg-type]
    first.settle(_generation(cost_usd=0.20))
    second.settle(_generation(cost_usd=None))
    assert wallet.charged == _ESTIMATE


@pytest.mark.parametrize("broken", ["refund", "capture_up_to_idempotent"])
@both_paths
@pytest.mark.asyncio
async def test_a_ledger_that_fails_at_the_end_does_not_cost_the_picture(
    draw: Any, broken: str, tmp_path: Path
) -> None:
    cost = 0.02 if broken == "refund" else 0.20
    wallet = _Wallet(broken=broken)
    assert await draw(wallet, _Provider(cost_usd=cost), tmp_path)
    assert wallet.charged == _ESTIMATE


@both_paths
@pytest.mark.asyncio
async def test_a_ledger_that_cannot_hold_makes_no_picture(draw: Any, tmp_path: Path) -> None:
    provider = _Provider()
    assert not await draw(_Wallet(broken="deduct_idempotent"), provider, tmp_path)
    assert provider.calls == 0


# --- a hold nobody comes back for -----------------------------------------------------------------


def test_the_sweep_gives_back_an_old_open_hold_and_nothing_else() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as conn:  # by hand: the model's id default is Postgres only
        conn.execute(
            text(
                "CREATE TABLE credit_transactions (id TEXT, user_id TEXT, billing_key TEXT, "
                "delta INTEGER, reason TEXT, created_at DATETIME)"
            )
        )
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    old, fresh = now - timedelta(hours=2), now - timedelta(minutes=5)
    rows = [
        ("u1", "avatar:a:hold:1", -6, "avatar_gen_pre", old),  # the one the process left
        ("u2", "avatar:b:hold:1", -6, "avatar_gen_pre", fresh),  # may still be drawing
        ("u3", "avatar:c:hold:1", -6, "avatar_gen_pre", old),  # settled
        ("u3", "avatar:c:hold:1:close", 0, "avatar_gen:estimate_catalog", old),
        ("u4", "image_chat:d:pre", -6, "image_chat_pre", old),  # another surface's
    ]
    with engine.begin() as conn:
        for n, (user, key, delta, reason, at) in enumerate(rows):
            conn.execute(
                insert(credit_transactions).values(
                    id=str(n),
                    user_id=user,
                    billing_key=key,
                    delta=delta,
                    reason=reason,
                    created_at=at,
                )
            )
    scopes: list[str | None] = []

    class _Scoped(_Wallet):
        def refund(self, **kw: Any) -> int:
            scopes.append(current_user_id.get())
            return super().refund(**kw)

    wallet, clock = _Scoped(0), [now]
    wallet.rows = {key: {"delta": delta} for _, key, delta, _, _ in rows}
    sweep = AvatarHoldSweep(
        platform_engine=engine,
        rls_engine=engine,
        credits_policy=wallet,  # type: ignore[arg-type]
        clock=lambda: clock[0],
    )
    assert sweep() == 1
    (key,) = wallet.rows.keys() - {key for _, key, _, _, _ in rows}
    assert key == "avatar:a:hold:1:close"
    assert (wallet.rows[key]["user_id"], wallet.rows[key]["delta"]) == ("u1", 6)
    assert scopes == ["u1"], "the credits went back outside the owner's own scope"

    clock[0] = now + timedelta(minutes=30)
    assert sweep() == 0, "it looks again before the hour is over"
    clock[0] = now + timedelta(hours=1, seconds=1)
    assert sweep() == 2  # u2's is old by now; u1's repeat moves nothing
    assert wallet.balance == 12
    engine.dispose()


# --- an avatar is an image: it is priced from the same registry row ------------------------


def _bill(result: GenerationResult) -> tuple[Any, _Wallet]:
    wallet = _Wallet()
    payment = _payment(wallet)
    payment.hold(  # type: ignore[arg-type]
        SimpleNamespace(provider_name=result.provider, model_name=result.model)
    )
    payment.settle(result)
    return payment.charge, wallet


def _close(wallet: _Wallet) -> dict[str, Any]:
    return wallet.rows[f"avatar:{_PERSONA}:hold:1:close"]


def test_an_avatar_with_no_provider_cost_is_priced_not_floored() -> None:
    """Same defect as the generated-image true-up: only the OpenRouter backend reports its own
    cost, and per-token pricing over a result carrying no tokens floored the charge, so a
    roughly 5 cent avatar was recovered as 1 cent."""
    charge, wallet = _bill(_generation(cost_usd=None))

    assert charge.cost_cents == pytest.approx(5.28), "the avatar was not priced from the registry"
    assert charge.cost_basis == "estimate_catalog"
    assert wallet.charged == 6, "an avatar we can price still billed the floor"


def test_an_openai_avatar_is_priced_from_its_vendor_row_too() -> None:
    """The avatar path reaches the vendor rows through the same lookup the request path uses."""
    charge, wallet = _bill(
        _generation(cost_usd=None).model_copy(update={"provider": "openai", "model": "gpt-image-1"})
    )

    assert charge.cost_cents == pytest.approx(4.2), "the avatar was not priced from the registry"
    assert charge.cost_basis == "estimate_static"
    assert wallet.charged == 5, "a 4.2 cent avatar still billed the floor"


# --- R9-198: the avatar charge also follows the images returned, not a fixed one ----------


def _openai_avatar(*, images: int) -> GenerationResult:
    base = _generation(cost_usd=None).model_copy(
        update={"provider": "openai", "model": "gpt-image-1", "prompt_tokens": 0}
    )
    return base.model_copy(update={"images": [base.images[0]] * images, "completion_tokens": 0})


def test_an_avatar_is_charged_one_image_today() -> None:
    """The avatar path asks for exactly one image, so the fix leaves its price unchanged."""
    assert imagegen_service._AVATAR_OPTIONS.count == 1  # noqa: SLF001 (the invariant itself)
    charge, wallet = _bill(_openai_avatar(images=1))
    assert charge is not None
    assert charge.cost_cents == pytest.approx(4.2)
    assert wallet.charged == 5


def test_an_avatar_call_that_returned_two_images_costs_twice_one() -> None:
    """Should a backend ever send two, the provider billed us for two: the charge follows
    what came back, the same rule as the request path, so the two seams cannot drift."""
    one, _ = _bill(_openai_avatar(images=1))
    two, wallet = _bill(_openai_avatar(images=2))
    assert one is not None
    assert two is not None
    assert two.cost_cents == pytest.approx(2 * one.cost_cents), "two avatar images billed as one"
    assert wallet.charged == 9


@pytest.fixture
def captured_warnings(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every WARNING logged while the test runs, with the warn-once guard emptied.

    ``compute_turn_cost`` warns once per (provider, model) per process, so a pair another
    test already warned about would stay silent here and hide the warning under test.
    """
    from persona_runtime import cost as cost_module

    monkeypatch.setattr(cost_module, "_warned_unpriced", set())
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


def _cloudflare_avatar() -> GenerationResult:
    """The production avatar of R9-351: Cloudflare flux, no tokens and no reported cost."""
    return _generation(cost_usd=None).model_copy(
        update={
            "provider": "cloudflare",
            "model": "@cf/black-forest-labs/flux-1-schnell",
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
    )


def test_a_priced_cloudflare_avatar_logs_no_unpriced_warning(
    captured_warnings: list[str],
) -> None:
    """R9-351: the avatar's ledger row was priced from the registry, and in the same second
    the per-token leg logged "no pricing metadata; turn recorded unpriced" for it. The
    charge was priced, so the warning was false, and it trains a reader to skip the line
    that matters for a chat model."""
    charge, wallet = _bill(_cloudflare_avatar())

    assert [line for line in captured_warnings if "no pricing metadata" in line] == []
    assert [line for line in captured_warnings if "billed at the floor" in line] == []
    # The ledger row is exactly what production wrote before the fix: no change in pay.
    assert charge is not None
    deduct = _close(wallet)
    assert deduct["reason"] == "avatar_gen:estimate_static"
    assert deduct["cost_basis"] == "estimate_static"
    assert deduct["cost_cents"] == pytest.approx(0.06336)
    assert wallet.charged == 1


def test_an_avatar_no_row_can_price_still_says_so(captured_warnings: list[str]) -> None:
    """NVIDIA publishes no per-image price, so its avatar floors and the gap stays loud,
    named by the avatar's own warning rather than the per-token leg's."""
    unpriced = _cloudflare_avatar().model_copy(
        update={"provider": "nvidia", "model": "nvidia/flux.2-klein-4b"}
    )
    charge, wallet = _bill(unpriced)

    assert charge is not None
    assert _close(wallet)["reason"] == "avatar_gen:unpriced"
    floor_lines = [line for line in captured_warnings if "avatar billed at the floor" in line]
    assert len(floor_lines) == 1
    assert "nvidia/flux.2-klein-4b" in floor_lines[0]


def test_an_avatar_actual_for_the_whole_call_is_not_multiplied() -> None:
    """OpenRouter's ``usage.cost`` is the whole request's bill; it is never scaled by count."""
    single = _generation(cost_usd=0.02)
    two = single.model_copy(update={"images": [single.images[0]] * 2})
    charge, _ = _bill(two)
    assert charge is not None
    assert charge.cost_basis == "actual_openrouter"
    assert charge.cost_cents == pytest.approx(2.0), "a whole-call actual was multiplied"
