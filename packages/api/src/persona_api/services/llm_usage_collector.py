"""Per-op LLM usage collection for background owner-billing (Spec M3, T5).

The background surfaces (episodic consolidation, persona-voice auto-pick, the
initiative scan) each make a real ``backend.chat`` call, but the core component in
between (``Summarizer.summarize`` → ``str``, ``choose_voice`` → ``voice_id``,
``scan`` → candidates) DISCARDS the response usage before it reaches the handler
that holds the credits policy. Rather than change every core return type, we
intercept usage at the ONE common boundary — the :class:`ChatBackend` — with a
delegating wrapper that records each call's usage into a **contextvar-scoped**
sink. The handler opens a fresh sink per op (``with collect_llm_usage()``), runs
the op through the wrapped backend, then bills the summed real cost.

Contextvar scoping makes accumulation per-op even though the wrapped backend is
composed once and shared; the list is a shared mutable object, so usage recorded
inside ``asyncio.to_thread`` (the copied context sees the same list) is visible too.

R9-317: the same wrapper meters the side calls a chat turn or an agentic run makes (the
task-origination and dial-verb interpreters, the ``text_summarize`` tool). Inside the
side-call scope a loop opens around such a call, the wrapper records it there, for the
turn or the run to price with its own rounds, and NOT in an op sink as well. An op sink
opened inside a scope masks it. Each call is recorded in exactly one place: the
innermost of the two.
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from persona.backends.types import TokenUsage
from persona_runtime.routing import served_identity
from persona_runtime.side_calls import outside_side_call_scope, record_side_call

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from persona.backends.protocol import ChatBackend
    from persona.backends.types import (
        BackendAttempt,
        ChatResponse,
        ServedCall,
        StreamChunk,
        ToolSpec,
    )
    from persona.schema.conversation import ConversationMessage

__all__ = [
    "LLMUsageSink",
    "UsageCollectingBackend",
    "UsageTotals",
    "collect_llm_usage",
]


@dataclass(frozen=True)
class UsageTotals:
    """The summed usage of one op's model calls (the input to the billing helper)."""

    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float | None
    #: The op's failed tries that reported tokens, each with its own model and usage,
    #: so the op is charged for them at that model (D-ORCH-11-18-s). Kept apart from
    #: the served sums above, which still name one representative pair (R9-297).
    failed_tries: tuple[BackendAttempt, ...] = ()


@dataclass
class LLMUsageSink:
    """Accumulates each ``backend.chat`` call's usage for one op."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    provider: str = ""
    model: str = ""
    _costs: list[float | None] = field(default_factory=list)
    _failed_tries: list[BackendAttempt] = field(default_factory=list)

    def record(
        self,
        *,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float | None,
        failed_tries: tuple[BackendAttempt, ...] = (),
    ) -> None:
        self._failed_tries.extend(failed_tries)
        self.prompt_tokens += max(0, prompt_tokens)
        self.completion_tokens += max(0, completion_tokens)
        self.provider = provider  # representative (last call); same-provider legs share it
        self.model = model
        self._costs.append(cost_usd)

    def totals(self) -> UsageTotals:
        """Summed usage; ``cost_usd`` is the summed actual iff EVERY call reported one."""
        cost_usd = (
            sum(c for c in self._costs if c is not None)
            if self._costs and all(c is not None for c in self._costs)
            else None
        )
        return UsageTotals(
            provider=self.provider,
            model=self.model,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            cost_usd=cost_usd,
            failed_tries=tuple(self._failed_tries),
        )


_active_sink: ContextVar[LLMUsageSink | None] = ContextVar("llm_usage_sink", default=None)


@contextlib.contextmanager
def collect_llm_usage() -> Iterator[LLMUsageSink]:
    """Scope a fresh usage sink for one op; ``backend.chat`` calls record into it.

    It masks any side-call scope around it (R9-317): the op bills its own calls, so a
    loop's turn or run must not price them too.
    """
    sink = LLMUsageSink()
    token = _active_sink.set(sink)
    try:
        with outside_side_call_scope():
            yield sink
    finally:
        _active_sink.reset(token)


def _failed_tries(served: ServedCall | None) -> tuple[BackendAttempt, ...]:
    """A call's failed tries that reported tokens: the op is charged for them."""
    if served is None:
        return ()
    return served.charged_failed_tries()


class UsageCollectingBackend:
    """A :class:`ChatBackend` decorator that records each call's usage (Spec M3, T5).

    Transparently delegates the whole ``ChatBackend`` surface; after each
    ``chat`` / ``chat_stream`` it records the response's usage in exactly one place:
    the side-call scope a chat turn or an agentic run has open around the call (R9-317),
    else the active per-op sink. With neither open it records nothing, so wrapping a
    shared backend is safe.
    """

    def __init__(self, inner: ChatBackend) -> None:
        self._inner = inner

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

    def resolve_chain(self) -> ChatBackend:
        """The concrete backend (usually a tier's chain) the next call goes through.

        Delegates to the inner backend's own ``resolve_chain`` when it has one (the plan
        wrapper), else returns the inner backend. The initiative judge reads the chain's
        head from it once per call (sixth review LOW-4); the served model rides each
        call's own result (R9-223).
        """
        resolver = getattr(self._inner, "resolve_chain", None)
        return resolver() if callable(resolver) else self._inner

    def _record(self, usage: object, served: ServedCall | None) -> None:
        # R9-317: inside a turn's or a run's side-call scope the call is priced there, and
        # only there. ``record_side_call`` reads the token counts the sink reads below.
        if isinstance(usage, TokenUsage) and record_side_call(self._inner, usage, served):
            return
        sink = _active_sink.get()
        if sink is None or usage is None:
            return
        # R9-296: the model that SERVED the call, from the call's own trace. The inner
        # backend is usually a tier chain, whose own names are its PRIMARY.
        provider, model = served_identity(self._inner, served)
        sink.record(
            provider=provider,
            model=model,
            prompt_tokens=getattr(usage, "prompt_tokens", 0),
            completion_tokens=getattr(usage, "completion_tokens", 0),
            cost_usd=getattr(usage, "cost_usd", None),
            failed_tries=_failed_tries(served),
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
        response = await self._inner.chat(
            messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            stop=stop,
            top_p=top_p,
            top_k=top_k,
        )
        self._record(getattr(response, "usage", None), getattr(response, "served", None))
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
        async for chunk in self._inner.chat_stream(
            messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            stop=stop,
            top_p=top_p,
            top_k=top_k,
        ):
            if chunk.usage is not None:
                self._record(chunk.usage, chunk.served)
            yield chunk
