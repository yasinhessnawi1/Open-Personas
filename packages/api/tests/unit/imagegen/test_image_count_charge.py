"""R9-198 and R9-310 through the whole request flow: a person pays for the images they got.

``generate`` pre-deducts one ceiling per REQUESTED image, then trues up to the real cost.
The real cost of a registry-priced image is per image, so it must scale with the number
the provider actually RETURNED, and of those only the ones that were SAVED are paid for.
These drive the real ``generate`` with a fake backend and a recording ledger: no database,
no provider, no network.
"""

# ruff: noqa: ANN401, ARG002 (the fakes mirror real keyword signatures)
from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any

import pytest
from persona.billing import BillingConfig
from persona.imagegen import (
    AllModelsFailedError,
    GeneratedImage,
    GenerationResult,
    ImageGenOptions,
    ImageProviderError,
)
from persona.imagegen.multi_model_image import MultiModelImageBackend
from persona_api.imagegen import service as imagegen_service
from persona_api.storage import LocalFileStorage

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_TINY_PNG: bytes = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae"
    "426082"
)
_CEILING = 50


class _Backend:
    """An OpenAI-shaped backend that reports no cost and returns ``returns`` different images."""

    def __init__(self, *, returns: int) -> None:
        self._returns = returns

    @property
    def provider_name(self) -> str:
        return "openai"

    @property
    def model_name(self) -> str:
        return "gpt-image-1"

    async def generate(self, prompt: str, *, options: ImageGenOptions) -> GenerationResult:
        return GenerationResult(
            images=[
                GeneratedImage(
                    image_bytes=_TINY_PNG + bytes([n]), media_type="image/png", width=1, height=1
                )
                for n in range(self._returns)
            ],
            provider="openai",
            model="gpt-image-1",
            latency_ms=1.0,
        )


class _OneBillBackend(_Backend):
    """OpenRouter-shaped: it reports one cost for the whole call, however many images it made."""

    def __init__(self, *, returns: int, cost_usd: float) -> None:
        super().__init__(returns=returns)
        self._cost_usd = cost_usd

    async def generate(self, prompt: str, *, options: ImageGenOptions) -> GenerationResult:
        result = await super().generate(prompt, options=options)
        return result.model_copy(update={"provider": "openrouter", "cost_usd": self._cost_usd})


class _FullDisk(LocalFileStorage):
    """Fails on the images whose turn is in ``lost``; every other write lands on disk."""

    def __init__(self, root: Path, *, lost: set[int]) -> None:
        super().__init__(root)
        self._lost = lost
        self._images = 0

    def put_atomic(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        if content_type == "image/png":  # not the sidecar written next to it
            turn, self._images = self._images, self._images + 1
            if turn in self._lost:
                msg = "no space left on device"
                raise OSError(msg)
        return super().put_atomic(key, data, content_type=content_type)


class _Ledger:
    """Records every credits call the flow makes, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def deduct_idempotent(self, **kw: Any) -> int:
        self.calls.append(("deduct_idempotent", kw))
        return 0

    def capture_up_to(self, **kw: Any) -> tuple[int, int]:
        self.calls.append(("capture_up_to", kw))
        return int(kw["amount"]), 0

    def refund(self, **kw: Any) -> int:
        assert kw["hold_key"] == self.calls[0][1]["billing_key"], "not the hold that was taken"
        self.calls.append(("refund", kw))
        return 0

    @property
    def moves(self) -> list[tuple[str, int]]:
        """Every move as its name and amount, for a test that wants all of them."""
        return [(name, int(kw["amount"])) for name, kw in self.calls]


class _Engine:
    """Just enough of an Engine for the cap transaction; nothing reaches a database."""

    def begin(self) -> Any:
        return nullcontext(object())


@contextmanager
def _always_acquired(**_: Any) -> Iterator[bool]:
    yield True


async def _generate(
    ledger: _Ledger, storage: LocalFileStorage, backend: Any, *, requested: int
) -> GenerationResult:
    return await imagegen_service.generate(
        rls_engine=_Engine(),  # type: ignore[arg-type]
        credits_policy=ledger,  # type: ignore[arg-type]
        file_storage=storage,
        backend=backend,
        user_id="u_count",
        persona_id="p_count",
        persona_visual_style=None,
        prompt="a lighthouse at dusk",
        options=ImageGenOptions(count=requested),
        billing_config=BillingConfig(),
        ceiling_per_image=_CEILING,
        floor=1,
    )


async def _run(tmp_path: Path, *, requested: int, returned: int) -> _Ledger:
    ledger = _Ledger()
    await _generate(
        ledger, LocalFileStorage(tmp_path / "ws"), _Backend(returns=returned), requested=requested
    )
    return ledger


@pytest.fixture(autouse=True)
def _no_advisory_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imagegen_service, "acquire_user_concurrency", _always_acquired)


@pytest.mark.asyncio
async def test_two_images_returned_cost_twice_one(tmp_path: Path) -> None:
    one = await _run(tmp_path, requested=1, returned=1)
    two = await _run(tmp_path, requested=2, returned=2)

    one_kw = one.calls[-1][1]
    two_kw = two.calls[-1][1]
    assert one_kw["cost_cents"] == pytest.approx(4.2)
    assert two_kw["cost_cents"] == pytest.approx(8.4), "a two-image call billed one image"
    # Two ceilings pre-deducted (100), 9 credits real: 91 back.
    assert two.calls[0][0] == "deduct_idempotent"
    assert two.calls[0][1]["amount"] == 2 * _CEILING
    assert two.calls[-1][0] == "refund"
    assert two_kw["amount"] == 91


@pytest.mark.asyncio
async def test_two_asked_one_returned_is_charged_for_one(tmp_path: Path) -> None:
    """The provider sent back fewer than were asked for. The person pays for what they got."""
    ledger = await _run(tmp_path, requested=2, returned=1)

    assert ledger.calls[0][1]["amount"] == 2 * _CEILING, "the ceiling covers what was ASKED"
    method, kw = ledger.calls[-1]
    assert method == "refund"
    assert kw["cost_cents"] == pytest.approx(4.2), "charged for an image that never came back"
    assert kw["amount"] == 95


class _DownBackend(_Backend):
    """A model that is down, or refuses the options, whatever it is asked."""

    async def generate(self, prompt: str, *, options: ImageGenOptions) -> GenerationResult:
        raise ImageProviderError("down", context={"reason": "unsupported_option"})


@pytest.mark.asyncio
async def test_a_chain_whose_models_all_fail_gives_every_credit_back(tmp_path: Path) -> None:
    """Two models raise AllModelsFailedError, which is not an ImageGenError: the refund
    skipped it and the whole ceiling was kept for no picture."""
    ledger = _Ledger()
    chain = MultiModelImageBackend(backends=[_DownBackend(returns=0), _DownBackend(returns=0)])

    with pytest.raises(AllModelsFailedError):
        await _generate(ledger, LocalFileStorage(tmp_path / "ws"), chain, requested=2)

    assert ledger.moves == [("deduct_idempotent", 2 * _CEILING), ("refund", 2 * _CEILING)]


class _SilentBackend(_Backend):
    """A provider that takes the request and never answers; ``asked`` says it has it."""

    def __init__(self) -> None:
        super().__init__(returns=0)
        self.asked = asyncio.Event()

    async def generate(self, prompt: str, *, options: ImageGenOptions) -> GenerationResult:
        self.asked.set()
        await asyncio.Event().wait()
        return await super().generate(prompt, options=options)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2])
async def test_a_cancelled_request_gives_every_credit_back(tmp_path: Path, count: int) -> None:
    """R9-388: a cancel is not an Exception, so the refund skipped it and kept the ceiling."""
    ledger = _Ledger()
    backend = _SilentBackend()
    request = asyncio.create_task(
        _generate(ledger, LocalFileStorage(tmp_path / "ws"), backend, requested=count)
    )
    await backend.asked.wait()
    request.cancel()

    with pytest.raises(asyncio.CancelledError):
        await request

    assert ledger.moves == [("deduct_idempotent", count * _CEILING), ("refund", count * _CEILING)]


# --- R9-310: only an image that was saved is paid for -------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2])
async def test_images_that_cannot_be_saved_cost_nothing(tmp_path: Path, count: int) -> None:
    """The person has nothing to open, so the whole hold goes back, in one move."""
    ledger = _Ledger()
    storage = _FullDisk(tmp_path / "ws", lost=set(range(count)))

    with pytest.raises(OSError, match="no space left"):
        await _generate(ledger, storage, _Backend(returns=count), requested=count)

    assert ledger.moves == [("deduct_idempotent", count * _CEILING), ("refund", count * _CEILING)]
    assert ledger.calls[-1][1]["cost_cents"] == pytest.approx(4.2 * count), "our cost is on record"


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [0, 1])
async def test_one_of_two_images_saved_is_paid_as_one(tmp_path: Path, lost: int) -> None:
    """The image that was saved is handed over and paid for; the other one is neither."""
    ledger = _Ledger()
    storage = _FullDisk(tmp_path / "ws", lost={lost})

    result = await _generate(ledger, storage, _Backend(returns=2), requested=2)

    (image,) = result.images
    assert storage.get(f"u_count/p_count/{image.workspace_path}") == _TINY_PNG + bytes([1 - lost])
    # One image at 4.2 cents is 5 credits, so 95 of the 100 held come back, in one move.
    assert ledger.moves == [("deduct_idempotent", 2 * _CEILING), ("refund", 95)]
    assert ledger.calls[-1][1]["cost_cents"] == pytest.approx(8.4), "the provider billed us two"


@pytest.mark.asyncio
@pytest.mark.parametrize(("lost", "given_back"), [(set(), 90), ({0}, 95), ({1}, 95)])
async def test_a_price_for_the_whole_call_is_shared_by_its_images(
    tmp_path: Path, lost: set[int], given_back: int
) -> None:
    """Two images for one bill of 10 cents: each is half of it, and only the saved are paid."""
    ledger = _Ledger()
    storage = _FullDisk(tmp_path / "ws", lost=lost)

    await _generate(ledger, storage, _OneBillBackend(returns=2, cost_usd=0.10), requested=2)

    assert ledger.moves == [("deduct_idempotent", 2 * _CEILING), ("refund", given_back)]
    assert ledger.calls[-1][1]["cost_cents"] == pytest.approx(10.0)
