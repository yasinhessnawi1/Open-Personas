"""Model calls a voice turn makes beside its reply, reported to the turn meter (R9-317).

A voice turn can make paid model calls that are not its reply: the background
compaction's summary (R9-299) and the origination gate's recognizer and amendment
interpreter. Their components return a verdict or a text, not usage, so the usage is
caught where the call is made and handed to the session's turn meter through
``note_llm_usage``. The meter prices it with the turn it lands in, at the model that
served it, and folds it into that turn's charge with no minimum of its own
(D-OWNER-12-08-b).

The chat side-call scope (``persona_runtime.side_calls``, PR #72) is not used here: it
is priced by the runtime loop that opens it, and voice has no such loop. Its backend
wrapper also lives in the api, which voice may not import. Reporting straight to the
meter is the path the voice compaction already takes.

What is not billed: the reply producer awaits the gate under its budget
(``GATE_BUDGET_S``, 4 s), and on expiry the call is cancelled before it returns any
usage, so a slow or cancelled gate call is never reported and stays a house cost. A
call that raises reports nothing either. The gate is not consulted on a synthetic turn
(a narration or the greeting), so those turns make no gate call at all. The compaction
summary runs off the turn, so it is billed with the next committed turn.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona_runtime.routing import served_identity

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona.backends.protocol import ChatBackend
    from persona.backends.types import (
        ChatResponse,
        ServedCall,
        StreamChunk,
        TokenUsage,
        ToolSpec,
    )
    from persona.schema.conversation import ConversationMessage

    from persona_voice.model.history import LlmUsageListener

__all__ = ["UsageReportingBackend", "report_llm_usage"]


def report_llm_usage(
    listener: LlmUsageListener | None,
    backend: ChatBackend,
    usage: TokenUsage | None,
    served: ServedCall | None,
) -> None:
    """Hand one call's usage to ``listener``, under the model that served it.

    ``served`` is the call's own trace (R9-223); ``None`` means a bare backend, its own
    identity. The call's failed tries that reported tokens ride along and are charged
    at the model that made each (D-ORCH-11-18-s). Nothing is recorded without a
    listener (no billing wired) or for a call that reported no usage.
    """
    if listener is None or usage is None:
        return
    provider, model = served_identity(backend, served)
    listener.note_llm_usage(
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        cost_usd=usage.cost_usd,
        provider=provider,
        model=model,
        failed_tries=served.charged_failed_tries() if served is not None else (),
    )


class UsageReportingBackend:
    """A ``ChatBackend`` decorator that reports each call's usage to the turn meter.

    Wraps the backend one component uses (the origination gate's small tier), never the
    tier's shared backend itself: the compaction summary and the reply reach that
    backend directly and report their own usage, so no call is reported twice. The
    listener is bound late (:meth:`set_usage_listener`) because the meter is built after
    the components that hold this backend. Until then calls are made and nothing is
    recorded.
    """

    def __init__(self, inner: ChatBackend) -> None:
        self._inner = inner
        self._listener: LlmUsageListener | None = None

    def set_usage_listener(self, listener: LlmUsageListener) -> None:
        """Late-bind the meter the calls' usage goes to."""
        self._listener = listener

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
        # Read defensively: a backend double may return a response with no usage.
        report_llm_usage(
            self._listener,
            self._inner,
            getattr(response, "usage", None),
            getattr(response, "served", None),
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
                report_llm_usage(self._listener, self._inner, chunk.usage, chunk.served)
            yield chunk
