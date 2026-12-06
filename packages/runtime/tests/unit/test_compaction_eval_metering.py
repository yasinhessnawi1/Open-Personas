"""Leaf metering in the compaction eval (R9-335, review H2).

The loop only reports a call once a tier's ``chat`` returns, so spend inside a fallback
chain was invisible to the cap: a degenerate completion billed and then rejected, a walk
that ends in ``AllModelsFailedError``, SDK retries. These tests pin that every LEAF call
is metered whatever the chain does, that failures are charged conservatively, and that a
tripped guard stops every leaf from calling out. All backends here are local doubles.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from persona.backends import ChatResponse
from persona.backends.errors import AllModelsFailedError, BackendTimeoutError
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.types import TokenUsage
from persona.schema.conversation import ConversationMessage

from tools.compaction_eval.failures import RetryPolicy
from tools.compaction_eval.metering import (
    SDK_DEFAULT_RETRIES,
    LeafMeter,
    MeteredBackend,
    TierRecorder,
    disable_sdk_retries,
    prompt_tokens,
    wrap_registry,
)
from tools.compaction_eval.spend import SpendCapExceededError, SpendGuard, guard_price
from tools.compaction_eval.tasks import all_tasks

_NO_RETRY = RetryPolicy(delays_s=())


class _Leaf:
    """A local leaf: answers, returns an empty completion, or times out."""

    def __init__(self, behaviour: str, model: str = "claude-haiku-4-5") -> None:
        self.behaviour = behaviour
        self.model = model
        self.calls = 0

    provider_name = "anthropic"
    supports_native_tools = True
    supports_vision = False

    @property
    def model_name(self) -> str:
        return self.model

    async def chat(self, _messages: list[ConversationMessage], **_kw: Any) -> ChatResponse:  # noqa: ANN401
        self.calls += 1
        if self.behaviour == "timeout":
            msg = "the provider timed out"
            raise BackendTimeoutError(msg)
        content = "" if self.behaviour == "empty" else "an answer"
        return ChatResponse(
            content=content,
            usage=TokenUsage(prompt_tokens=1000, completion_tokens=100, total_tokens=1100),
            model=self.model,
            provider="anthropic",
            latency_ms=0.0,
        )

    def chat_stream(self, *_a: Any, **_kw: Any) -> Any:  # noqa: ANN401
        raise NotImplementedError


class _Options:
    def __init__(self, max_retries: int = 2) -> None:
        self.max_retries = max_retries

    def with_options(self, *, max_retries: int) -> _Options:
        return _Options(max_retries)


def _messages() -> list[ConversationMessage]:
    return [ConversationMessage(role="user", content="hello", created_at=datetime.now(UTC))]


def _haiku_cost(prompt: int, completion: int) -> float:
    return guard_price(
        provider="anthropic",
        model="claude-haiku-4-5",
        prompt_tokens=prompt,
        completion_tokens=completion,
        reported_usd=None,
        source=None,
        label="test",
    ).cost_usd


class TestMeteredBackend:
    @pytest.mark.asyncio
    async def test_a_returned_call_is_priced_and_added(self) -> None:
        guard = SpendGuard(10.0)
        meter = LeafMeter(guard=guard, source=None)
        backend = MeteredBackend(_Leaf("ok"), meter=meter, tier="frontier")  # type: ignore[arg-type]
        await backend.chat(_messages())
        (call,) = meter.calls
        assert not call.failed
        assert call.cost_usd == pytest.approx(_haiku_cost(1000, 100))
        assert guard.cumulative_usd == pytest.approx(call.cost_usd)

    @pytest.mark.asyncio
    async def test_a_failure_is_charged_once_per_possible_sdk_attempt(self) -> None:
        meter = LeafMeter(guard=None, source=None)
        backend = MeteredBackend(_Leaf("timeout"), meter=meter, tier="frontier", retry=_NO_RETRY)  # type: ignore[arg-type]
        assert backend.attempts_per_call == 1 + SDK_DEFAULT_RETRIES  # no SDK client found
        with pytest.raises(BackendTimeoutError):
            await backend.chat(_messages())
        (call,) = meter.calls
        assert call.failed
        sent = prompt_tokens(_messages(), None)
        assert call.prompt_tokens == sent * (1 + SDK_DEFAULT_RETRIES)
        assert call.cost_usd == pytest.approx(_haiku_cost(sent * 3, 0))

    @pytest.mark.asyncio
    async def test_disabled_sdk_retries_charge_a_failure_once(self) -> None:
        leaf = _Leaf("timeout")
        leaf._openai = _Options()  # type: ignore[attr-defined]
        meter = LeafMeter(guard=None, source=None)
        backend = MeteredBackend(leaf, meter=meter, tier="frontier", retry=_NO_RETRY)  # type: ignore[arg-type]
        assert leaf._openai.max_retries == 0  # type: ignore[attr-defined]
        assert backend.attempts_per_call == 1
        with pytest.raises(BackendTimeoutError):
            await backend.chat(_messages())
        assert meter.calls[0].prompt_tokens == prompt_tokens(_messages(), None)

    def test_disable_sdk_retries_reports_whether_a_client_was_found(self) -> None:
        assert not disable_sdk_retries(object())
        holder = _Leaf("ok")
        holder._anthropic = _Options()  # type: ignore[attr-defined]
        assert disable_sdk_retries(holder)

    @pytest.mark.asyncio
    async def test_a_tripped_guard_stops_the_call_before_the_provider(self) -> None:
        guard = SpendGuard(1.0)
        guard.add(5.0)
        leaf = _Leaf("ok")
        backend = MeteredBackend(leaf, meter=LeafMeter(guard=guard, source=None), tier="small")  # type: ignore[arg-type]
        with pytest.raises(SpendCapExceededError):
            await backend.chat(_messages())
        assert leaf.calls == 0


class TestChainSpend:
    @pytest.mark.asyncio
    async def test_every_leaf_of_a_failed_walk_is_charged(self) -> None:
        meter = LeafMeter(guard=None, source=None)
        leaves = [_Leaf("timeout"), _Leaf("timeout")]
        chain = MultiModelChatBackend(
            [
                MeteredBackend(leaf, meter=meter, tier="frontier", retry=_NO_RETRY)  # type: ignore[arg-type]
                for leaf in leaves
            ],
            max_retries_per_backend=0,
        )
        with pytest.raises(AllModelsFailedError):
            await chain.chat(_messages())
        assert [c.failed for c in meter.calls] == [True, True]  # the loop would see none

    @pytest.mark.asyncio
    async def test_a_billed_then_rejected_completion_is_charged(self) -> None:
        meter = LeafMeter(guard=None, source=None)
        chain = MultiModelChatBackend(
            [
                MeteredBackend(_Leaf("empty"), meter=meter, tier="frontier"),  # type: ignore[arg-type]
                MeteredBackend(_Leaf("ok"), meter=meter, tier="frontier"),  # type: ignore[arg-type]
            ],
            max_retries_per_backend=0,
        )
        response = await chain.chat(_messages())
        assert response.content == "an answer"
        assert len(meter.calls) == 2
        assert sum(c.cost_usd for c in meter.calls) == pytest.approx(2 * _haiku_cost(1000, 100))

    @pytest.mark.asyncio
    async def test_a_tripped_guard_ends_a_walk_without_any_request(self) -> None:
        guard = SpendGuard(1.0)
        guard.add(5.0)
        meter = LeafMeter(guard=guard, source=None)
        leaves = [_Leaf("ok"), _Leaf("ok")]
        chain = MultiModelChatBackend(
            [
                MeteredBackend(leaf, meter=meter, tier="frontier", retry=_NO_RETRY)  # type: ignore[arg-type]
                for leaf in leaves
            ],
            max_retries_per_backend=0,
        )
        with pytest.raises(Exception):  # noqa: B017, PT011 - surfaced or exhausted, either way
            await chain.chat(_messages())
        assert [leaf.calls for leaf in leaves] == [0, 0]


def test_wrap_registry_meters_every_chain_member_and_keeps_shared_tiers() -> None:
    from tools.compaction_eval.cli import fake_registry

    (task,) = all_tasks(("ledger_sum_07",))
    raw = fake_registry(task)
    wrapped = wrap_registry(raw, LeafMeter(guard=None, source=None))
    for tier in ("frontier", "small"):
        recorder = wrapped.get(tier)
        assert isinstance(recorder, TierRecorder)
        assert isinstance(recorder.inner, MeteredBackend)
    assert wrapped.get("frontier") is wrapped.get("mid")  # one fake served both in the raw
    assert wrapped.get("frontier").model_name == raw.get("frontier").model_name
