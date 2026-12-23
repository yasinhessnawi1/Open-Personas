"""The queue's avatar generator bills the owner through the same seam the request path uses.

The request path charges the persona owner after a successful generation
(``credits_policy.deduct_idempotent`` keyed ``avatar:{persona_id}``, Spec M3
D-M3-11). The durable path used to return ``cost_micros=0`` and never touched
the ledger, so moving generation to the worker would have made avatars free by
accident. Both paths now call one ``bill_avatar_owner`` and the generator
reports the charged cost to the job meter.
"""

# ruff: noqa: ANN401, ARG001, ARG002, ARG005 — the fakes mirror real keyword signatures
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger as _loguru_logger
from persona.imagegen import ContentRejectedError, GeneratedImage, GenerationResult
from persona_api.imagegen import service as imagegen_service
from persona_api.imagegen.service import ImagegenAvatarGenerator
from persona_api.services import avatar_billing, persona_service

if TYPE_CHECKING:
    from collections.abc import Iterator

_OWNER = "u_bill"
_PERSONA = "persona_bill"


def _generation(*, cost_usd: float | None = 0.02) -> GenerationResult:
    return GenerationResult(
        images=[
            GeneratedImage(
                image_bytes=b"\x89PNG",
                workspace_path="uploads/abc.png",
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


class _Ledger:
    """Records the idempotent deduct the way the credits policy would receive it."""

    def __init__(self) -> None:
        self.deducts: list[dict[str, Any]] = []

    def deduct_idempotent(self, **kwargs: Any) -> int:
        self.deducts.append(kwargs)
        return int(kwargs["amount"])


@pytest.fixture
def scripted_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the provider + persist internals; the seam under test is what happens after."""
    monkeypatch.setattr(
        persona_service,
        "load_persona_from_yaml",
        lambda yaml_str, **_: SimpleNamespace(identity=SimpleNamespace()),
    )
    monkeypatch.setattr(imagegen_service, "craft_avatar_prompt", lambda identity: "a portrait")

    async def _generate_avatar(**_: Any) -> GenerationResult:
        return _generation()

    monkeypatch.setattr(imagegen_service, "generate_avatar", _generate_avatar)


def _generator(ledger: _Ledger | None) -> ImagegenAvatarGenerator:
    return ImagegenAvatarGenerator(
        backend=object(),  # type: ignore[arg-type]
        file_storage=object(),  # type: ignore[arg-type]
        audit_logger=None,
        timeout_s=5.0,
        credits_policy=ledger,  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
        cost_source=None,
        image_credit_floor=1,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_generation")
async def test_success_bills_the_owner_under_the_given_key_and_reports_the_cost() -> None:
    ledger = _Ledger()

    result = await _generator(ledger).generate(
        persona_id=_PERSONA,
        owner_id=_OWNER,
        yaml_str="identity: {}",
        billing_key=f"avatar:{_PERSONA}",
    )

    assert result is not None
    assert result.avatar_url == "uploads/abc.png"
    assert result.provider == "openrouter"
    assert len(ledger.deducts) == 1
    deduct = ledger.deducts[0]
    assert deduct["user_id"] == _OWNER
    assert deduct["billing_key"] == f"avatar:{_PERSONA}"
    assert deduct["reason"].startswith("avatar_gen:")
    # The OpenRouter actual ($0.02) is the authoritative cost: 2 cents.
    assert deduct["cost_cents"] == pytest.approx(2.0)
    assert deduct["amount"] >= 1
    # The meter sees the same cost in ledger micros (a hundredth of a cent).
    assert result.cost_micros == 200


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_generation")
async def test_regen_key_reaches_the_ledger_unchanged() -> None:
    ledger = _Ledger()
    await _generator(ledger).generate(
        persona_id=_PERSONA,
        owner_id=_OWNER,
        yaml_str="identity: {}",
        billing_key=f"avatar:{_PERSONA}:regen:t1",
    )
    assert ledger.deducts[0]["billing_key"] == f"avatar:{_PERSONA}:regen:t1"


@pytest.mark.asyncio
@pytest.mark.usefixtures("scripted_generation")
async def test_no_billing_seam_composed_means_no_charge_and_zero_cost() -> None:
    """A worker without a credits policy still generates; it just cannot bill."""
    result = await _generator(None).generate(
        persona_id=_PERSONA, owner_id=_OWNER, yaml_str="identity: {}", billing_key="avatar:x"
    )
    assert result is not None
    assert result.cost_micros == 0


@pytest.mark.asyncio
async def test_content_rejection_is_a_decline_not_a_charge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        persona_service,
        "load_persona_from_yaml",
        lambda yaml_str, **_: SimpleNamespace(identity=SimpleNamespace()),
    )
    monkeypatch.setattr(imagegen_service, "craft_avatar_prompt", lambda identity: "a portrait")

    async def _rejected(**_: Any) -> GenerationResult:
        raise ContentRejectedError("no", context={"reason": "hard_line_categorical"})

    monkeypatch.setattr(imagegen_service, "generate_avatar", _rejected)
    ledger = _Ledger()

    result = await _generator(ledger).generate(
        persona_id=_PERSONA, owner_id=_OWNER, yaml_str="identity: {}", billing_key="avatar:x"
    )

    assert result is None
    assert ledger.deducts == []


def test_bill_avatar_owner_never_raises_when_the_ledger_fails() -> None:
    class _Broken:
        def deduct_idempotent(self, **_: Any) -> int:
            raise RuntimeError("ledger down")

    charge = avatar_billing.bill_avatar_owner(
        credits_policy=_Broken(),  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
        cost_source=None,
        image_credit_floor=1,
        owner_id=_OWNER,
        persona_id=_PERSONA,
        result=_generation(),
        billing_key="avatar:x",
    )
    assert charge is None


# --- an avatar is an image: it is priced from the same registry row ------------------------


def test_an_avatar_with_no_provider_cost_is_priced_not_floored() -> None:
    """Same defect as the generated-image true-up: only the OpenRouter backend reports its own
    cost, and per-token pricing over a result carrying no tokens floored the charge, so a
    roughly 5 cent avatar was recovered as 1 cent."""
    from persona_api.services.avatar_billing import bill_avatar_owner

    ledger = _Ledger()
    charge = bill_avatar_owner(
        credits_policy=ledger,  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
        cost_source=None,
        image_credit_floor=1,
        owner_id="u1",
        persona_id="p1",
        result=_generation(cost_usd=None),
        billing_key="avatar:p1:1",
    )

    assert charge is not None
    assert charge.cost_cents == pytest.approx(5.28), "the avatar was not priced from the registry"
    assert charge.cost_basis == "estimate_catalog"
    assert ledger.deducts[-1]["amount"] == 6, "an avatar we can price still billed the floor"


def test_an_openai_avatar_is_priced_from_its_vendor_row_too() -> None:
    """The avatar path reaches the new rows through the same lookup the request path uses.

    Worth its own test because the two charge sites are separate call sites: the request
    path's true-up and this one. A row added for one and unreachable from the other would
    silently keep flooring avatars.
    """
    from persona_api.services.avatar_billing import bill_avatar_owner

    ledger = _Ledger()
    charge = bill_avatar_owner(
        credits_policy=ledger,  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
        cost_source=None,
        image_credit_floor=1,
        owner_id="u1",
        persona_id="p1",
        result=_generation(cost_usd=None).model_copy(
            update={"provider": "openai", "model": "gpt-image-1"}
        ),
        billing_key="avatar:p1:openai",
    )

    assert charge is not None
    assert charge.cost_cents == pytest.approx(4.2), "the avatar was not priced from the registry"
    assert charge.cost_basis == "estimate_static"
    assert ledger.deducts[-1]["amount"] == 5, "a 4.2 cent avatar still billed the floor"


# --- R9-198: the avatar charge also follows the images returned, not a fixed one ----------


def _bill(result: GenerationResult) -> tuple[Any, _Ledger]:
    from persona_api.services.avatar_billing import bill_avatar_owner

    ledger = _Ledger()
    charge = bill_avatar_owner(
        credits_policy=ledger,  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
        cost_source=None,
        image_credit_floor=1,
        owner_id="u1",
        persona_id="p1",
        result=result,
        billing_key="avatar:p1:count",
    )
    return charge, ledger


def _openai_avatar(*, images: int) -> GenerationResult:
    base = _generation(cost_usd=None).model_copy(
        update={"provider": "openai", "model": "gpt-image-1", "prompt_tokens": 0}
    )
    return base.model_copy(update={"images": [base.images[0]] * images, "completion_tokens": 0})


def test_an_avatar_is_charged_one_image_today() -> None:
    """The avatar path asks for exactly one image, so the fix leaves its price unchanged."""
    assert imagegen_service._AVATAR_OPTIONS.count == 1  # noqa: SLF001 (the invariant itself)
    charge, ledger = _bill(_openai_avatar(images=1))
    assert charge is not None
    assert charge.cost_cents == pytest.approx(4.2)
    assert ledger.deducts[-1]["amount"] == 5


def test_an_avatar_call_that_returned_two_images_costs_twice_one() -> None:
    """Should a backend ever send two, the provider billed us for two: the charge follows
    what came back, the same rule as the request path, so the two seams cannot drift."""
    one, _ = _bill(_openai_avatar(images=1))
    two, ledger = _bill(_openai_avatar(images=2))
    assert one is not None
    assert two is not None
    assert two.cost_cents == pytest.approx(2 * one.cost_cents), "two avatar images billed as one"
    assert ledger.deducts[-1]["amount"] == 9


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
    charge, ledger = _bill(_cloudflare_avatar())

    assert [line for line in captured_warnings if "no pricing metadata" in line] == []
    assert [line for line in captured_warnings if "billed at the floor" in line] == []
    # The ledger row is exactly what production wrote before the fix: no change in pay.
    assert charge is not None
    deduct = ledger.deducts[-1]
    assert deduct["reason"] == "avatar_gen:estimate_static"
    assert deduct["cost_basis"] == "estimate_static"
    assert deduct["cost_cents"] == pytest.approx(0.06336)
    assert deduct["amount"] == 1


def test_an_avatar_no_row_can_price_still_says_so(captured_warnings: list[str]) -> None:
    """NVIDIA publishes no per-image price, so its avatar floors and the gap stays loud,
    named by the avatar's own warning rather than the per-token leg's."""
    unpriced = _cloudflare_avatar().model_copy(
        update={"provider": "nvidia", "model": "nvidia/flux.2-klein-4b"}
    )
    charge, ledger = _bill(unpriced)

    assert charge is not None
    assert ledger.deducts[-1]["reason"] == "avatar_gen:unpriced"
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
