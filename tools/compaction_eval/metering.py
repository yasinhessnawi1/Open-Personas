"""Metering at the leaf: every provider call is priced, whatever the chain does with it.

The loop's usage callback only hears about a call once a tier's ``chat`` RETURNS. A
fallback chain can spend without ever returning: a degenerate completion that is billed and
then rejected, and a whole walk that ends in ``AllModelsFailedError`` (the chain drops those
tries' usage). The provider SDKs also retry on their own, inside one leaf call.

So the eval wraps every LEAF backend (each member of a ``MultiModelChatBackend``, or a bare
tier backend) in a :class:`MeteredBackend`:

* before every attempt, it refuses (raises :class:`~spend.SpendCapExceededError`, no
  request) once the guard has tripped, so neither a retry nor a chain walking its
  fallbacks can spend after that;
* an attempt that returns is priced from its own usage (:func:`spend.guard_price`) and
  added to the guard at once (an empty completion is billed too, and marked);
* an attempt that raises is charged conservatively for its input tokens (once when the
  leaf's SDK retries were switched off, otherwise once per possible SDK attempt) and
  recorded with :func:`failures.describe_failure` (class, status, no configured value);
* a TRANSIENT failure (rate limit, timeout, connection, 408/409/425/429, 5xx) is retried
  at the leaf per :class:`failures.RetryPolicy`, Retry-After honoured; anything else
  raises at once.

Each tier backend is also wrapped in a :class:`TierRecorder`, so a failure the chain itself
raises (``AllModelsFailedError`` from a walk of empty completions, a surfaced 400) is
recorded with the kind of call that failed: ``step``, ``compaction`` or the step-cap
``summary``.

Production backends are never modified except that the eval's own copies of the SDK
clients get ``max_retries=0`` (``with_options``), on the leaf instances this process made.
"""

# ruff: noqa: ARG002 - chat_stream mirrors the ChatBackend protocol signature.

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from persona.backends import BackendConfig
from persona.backends.errors import AllModelsFailedError
from persona.backends.multi_model import MultiModelChatBackend
from persona.skills import count_tokens
from persona_runtime.tier import TierConfig, TierRegistry

from tools.compaction_eval.failures import (
    RetryPolicy,
    describe_failure,
    exhausted_attempts,
)
from tools.compaction_eval.spend import guard_price

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from persona.backends import ChatBackend, ChatResponse
    from persona.backends.types import StreamChunk, ToolSpec
    from persona.schema.conversation import ConversationMessage
    from persona_runtime.cost import CostSource

    from tools.compaction_eval.failures import FailureInfo
    from tools.compaction_eval.spend import SpendGuard

__all__ = [
    "SDK_DEFAULT_RETRIES",
    "FailureRecord",
    "LeafCall",
    "LeafMeter",
    "MeteredBackend",
    "TierRecorder",
    "call_kind",
    "disable_sdk_retries",
    "prompt_tokens",
    "wrap_registry",
]

#: The anthropic and openai SDKs' default ``max_retries``.
SDK_DEFAULT_RETRIES: Final = 2
#: Tokens a provider adds per call for roles and framing; a small honest constant.
CALL_OVERHEAD_TOKENS: Final = 12
_SDK_CLIENT_ATTRS: Final = ("_anthropic", "_openai")
_CHAIN_DEFAULT_RETRIES: Final = 1


def prompt_tokens(messages: Sequence[ConversationMessage], tools: list[ToolSpec] | None) -> int:
    """The input a provider is sent: rendered messages plus tool schemas plus framing."""
    rendered = "\n".join(f"{m.role}: {m.content}" for m in messages)
    schema = json.dumps([spec.model_dump(mode="json") for spec in tools]) if tools else ""
    return count_tokens(rendered) + count_tokens(schema) + CALL_OVERHEAD_TOKENS


def call_kind(tier: str, tools: list[ToolSpec] | None) -> str:
    """``step`` (tools offered), ``compaction`` (the small tier) or the step-cap ``summary``."""
    if tools:
        return "step"
    return "compaction" if tier == "small" else "summary"


def disable_sdk_retries(leaf: object) -> bool:
    """Give the leaf's SDK client ``max_retries=0``; ``True`` when one was found."""
    found = False
    for attr in _SDK_CLIENT_ATTRS:
        client = getattr(leaf, attr, None)
        with_options = getattr(client, "with_options", None)
        if callable(with_options):
            setattr(leaf, attr, with_options(max_retries=0))
            found = True
    return found


@dataclass(frozen=True)
class LeafCall:
    """One provider attempt as the leaf saw it (no model identity, by design).

    ``outcome`` is ``ok``, ``empty`` (billed, no text and no tool call: the chain rejects
    it) or ``error``.
    """

    tier: str
    position: int
    call: str
    attempt: int
    prompt_tokens: int
    completion_tokens: int
    reported_cost_usd: float | None
    cost_usd: float
    basis: str
    outcome: str

    @property
    def failed(self) -> bool:
        return self.outcome == "error"


@dataclass(frozen=True)
class FailureRecord:
    """One failure, printable: ``leaf`` (an attempt) or ``tier`` (what the tier raised)."""

    level: str
    tier: str
    position: int
    call: str
    attempt: int
    error_class: str
    status_code: int | None
    transient: bool
    retry_after_s: float | None
    message: str


class LeafMeter:
    """Prices every leaf attempt, feeds the guard, and keeps the run's calls and failures."""

    def __init__(self, *, guard: SpendGuard | None, source: CostSource | None) -> None:
        self._guard = guard
        self._source = source
        self._calls: tuple[LeafCall, ...] = ()
        self._failures: tuple[FailureRecord, ...] = ()

    @property
    def calls(self) -> tuple[LeafCall, ...]:
        return self._calls

    @property
    def failures(self) -> tuple[FailureRecord, ...]:
        return self._failures

    def begin_run(self) -> None:
        self._calls = ()
        self._failures = ()

    def check_open(self) -> None:
        """Raise ``SpendCapExceededError`` once the guard has tripped."""
        if self._guard is not None:
            self._guard.check_open()

    def note_failure(self, failure: FailureRecord) -> None:
        self._failures = (*self._failures, failure)

    def charge(self, leaf: ChatBackend, call: LeafCall) -> None:
        """Price ``call`` (its tokens) at ``leaf``'s model and add it."""
        priced = guard_price(
            provider=leaf.provider_name,
            model=leaf.model_name,
            prompt_tokens=call.prompt_tokens,
            completion_tokens=call.completion_tokens,
            reported_usd=call.reported_cost_usd,
            source=self._source,
            label=f"{'failed ' if call.failed else ''}{call.tier} leaf",
        )
        priced_call = LeafCall(
            tier=call.tier,
            position=call.position,
            call=call.call,
            attempt=call.attempt,
            prompt_tokens=call.prompt_tokens,
            completion_tokens=call.completion_tokens,
            reported_cost_usd=priced.reported_usd,
            cost_usd=priced.cost_usd,
            basis=priced.basis,
            outcome=call.outcome,
        )
        self._calls = (*self._calls, priced_call)
        if self._guard is not None:
            self._guard.add(priced_call.cost_usd)


def _forward_names(backend: object) -> list[str]:
    names: list[str] = []
    for member in getattr(backend, "backends", None) or [backend]:
        names.extend(
            [str(getattr(member, "model_name", "")), str(getattr(member, "provider_name", ""))]
        )
    return names


class MeteredBackend:
    """A leaf backend whose every attempt is metered and transient errors retried."""

    def __init__(
        self,
        inner: ChatBackend,
        *,
        meter: LeafMeter,
        tier: str,
        position: int = 0,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._inner = inner
        self._meter = meter
        self._tier = tier
        self._position = position
        self._retry = retry if retry is not None else RetryPolicy()
        self._sleep = sleep
        self._sdk_attempts = 1 if disable_sdk_retries(inner) else 1 + SDK_DEFAULT_RETRIES

    @property
    def inner(self) -> ChatBackend:
        return self._inner

    @property
    def attempts_per_call(self) -> int:
        """Provider attempts one leaf call may make (1 once SDK retries are off)."""
        return self._sdk_attempts

    @property
    def provider_name(self) -> str:
        return self._inner.provider_name

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def supports_native_tools(self) -> bool:
        return self._inner.supports_native_tools

    @property
    def supports_vision(self) -> bool:
        return self._inner.supports_vision

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - transparent forwarding
        return getattr(self._inner, name)

    def _leaf_call(
        self,
        kind: str,
        attempt: int,
        prompt: int,
        completion: int,
        cost: float | None,
        outcome: str,
    ) -> LeafCall:
        return LeafCall(
            tier=self._tier,
            position=self._position,
            call=kind,
            attempt=attempt,
            prompt_tokens=prompt,
            completion_tokens=completion,
            reported_cost_usd=cost,
            cost_usd=0.0,
            basis="",
            outcome=outcome,
        )

    def _record_failure(self, kind: str, attempt: int, info: FailureInfo) -> None:
        self._meter.note_failure(
            FailureRecord(
                level="leaf",
                tier=self._tier,
                position=self._position,
                call=kind,
                attempt=attempt,
                error_class=info.error_class,
                status_code=info.status_code,
                transient=info.transient,
                retry_after_s=info.retry_after_s,
                message=info.message,
            )
        )

    async def chat(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        stop: list[str] | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> ChatResponse:
        kind = call_kind(self._tier, tools)
        attempt = 0
        while True:
            attempt += 1
            self._meter.check_open()  # also before a retry: a tripped guard sends nothing
            try:
                response = await self._inner.chat(
                    messages,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stop=stop,
                    top_p=top_p,
                    top_k=top_k,
                )
            except Exception as exc:
                sent = prompt_tokens(messages, tools) * self._sdk_attempts
                self._meter.charge(self, self._leaf_call(kind, attempt, sent, 0, None, "error"))
                info = describe_failure(exc, names=_forward_names(self._inner))
                self._record_failure(kind, attempt, info)
                if not info.transient or attempt >= self._retry.max_attempts:
                    raise
                await self._sleep(self._retry.delay_before_retry(attempt, info.retry_after_s))
                continue
            usage = response.usage
            empty = not response.content.strip() and not response.tool_calls
            self._meter.charge(
                self,
                self._leaf_call(
                    kind,
                    attempt,
                    usage.prompt_tokens,
                    usage.completion_tokens,
                    usage.cost_usd,
                    "empty" if empty else "ok",
                ),
            )
            return response

    async def chat_stream(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        stop: list[str] | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """The agentic loop never streams; an unmetered stream is refused outright."""
        msg = "the compaction eval meters chat() only; streaming is not supported"
        raise NotImplementedError(msg)
        yield  # pragma: no cover - makes this an async generator


class TierRecorder:
    """Wraps a tier's backend and records what the tier itself raised, printably."""

    def __init__(self, inner: ChatBackend, *, meter: LeafMeter, tier: str) -> None:
        self._inner = inner
        self._meter = meter
        self._tier = tier

    @property
    def inner(self) -> ChatBackend:
        return self._inner

    @property
    def provider_name(self) -> str:
        return self._inner.provider_name

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def supports_native_tools(self) -> bool:
        return self._inner.supports_native_tools

    @property
    def supports_vision(self) -> bool:
        return self._inner.supports_vision

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - transparent forwarding
        return getattr(self._inner, name)

    def _record(self, kind: str, exc: Exception) -> None:
        info = describe_failure(exc, names=_forward_names(self._inner))
        message = info.message
        if isinstance(exc, AllModelsFailedError):
            tries = exhausted_attempts(exc)
            message = "tries: " + ", ".join(f"{cls}/{status}" for cls, status in tries)
        self._meter.note_failure(
            FailureRecord(
                level="tier",
                tier=self._tier,
                position=-1,
                call=kind,
                attempt=0,
                error_class=info.error_class,
                status_code=info.status_code,
                transient=info.transient,
                retry_after_s=info.retry_after_s,
                message=message,
            )
        )

    async def chat(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        stop: list[str] | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> ChatResponse:
        try:
            return await self._inner.chat(
                messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                stop=stop,
                top_p=top_p,
                top_k=top_k,
            )
        except Exception as exc:
            self._record(call_kind(self._tier, tools), exc)
            raise

    async def chat_stream(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        stop: list[str] | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Refused, as on :class:`MeteredBackend`."""
        msg = "the compaction eval meters chat() only; streaming is not supported"
        raise NotImplementedError(msg)
        yield  # pragma: no cover - makes this an async generator


def _wrap_backend(
    backend: ChatBackend,
    meter: LeafMeter,
    tier: str,
    retry: RetryPolicy,
    sleep: Callable[[float], Awaitable[None]],
) -> ChatBackend:
    if isinstance(backend, MultiModelChatBackend):
        leaves: list[ChatBackend] = [
            MeteredBackend(leaf, meter=meter, tier=tier, position=i, retry=retry, sleep=sleep)
            for i, leaf in enumerate(backend.backends)
        ]
        chain = MultiModelChatBackend(
            leaves,
            tier_name=backend.tier_name,
            max_retries_per_backend=getattr(backend, "_max_retries", _CHAIN_DEFAULT_RETRIES),
        )
        return TierRecorder(chain, meter=meter, tier=tier)
    leaf = MeteredBackend(backend, meter=meter, tier=tier, retry=retry, sleep=sleep)
    return TierRecorder(leaf, meter=meter, tier=tier)


def wrap_registry(
    registry: TierRegistry,
    meter: LeafMeter,
    *,
    retry: RetryPolicy | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> TierRegistry:
    """A registry serving the same tiers, every leaf metered and every tier recorded.

    A backend shared by several tiers stays shared (one wrapper), so the tier fallback
    the registry applies is unchanged.
    """
    policy = retry if retry is not None else RetryPolicy()
    wrapped: dict[int, ChatBackend] = {}
    tiers: dict[str, TierConfig] = {}
    for name in registry.configured_tier_names:
        original = registry.get(name)
        if id(original) not in wrapped:
            wrapped[id(original)] = _wrap_backend(original, meter, name, policy, sleep)
        backend = wrapped[id(original)]
        tiers[name] = TierConfig(
            name=name,
            backend_config=BackendConfig(
                provider=backend.provider_name,  # type: ignore[arg-type]
                model=backend.model_name,
                api_key=None,
            ),
            preconstructed_backend=backend,
        )
    return TierRegistry(tiers)
