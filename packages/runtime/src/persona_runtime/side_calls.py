"""Model calls a chat turn or an agentic run makes beside its answer (R9-317, D-M3-1).

The task-origination interpreters (the standing-intent recognizer and its event judge,
amendment, steering, reschedule), the initiative dial-verb interpreter and the
``text_summarize`` tool each make a paid model call because a turn or a run ran. Their
components return a verdict or a text, not usage, so the usage is caught at the backend:
the api wraps their backends in its ``UsageCollectingBackend``, which hands each call to
:func:`record_side_call` first.

While a :func:`side_call_scope` is open, the call is recorded there as a
:class:`~persona_runtime.cost.PricedRound` under the model that served it, and the loop
that opened the scope prices it with its own rounds: the chat turn folds it into the
turn's charge the way it folds the history compaction's summary (R9-299), and the
agentic loop reports it to the run's meter as a ``tool`` usage. Neither gives it a floor
of its own (D-OWNER-12-08-b).

The loops open a scope only around the awaits that make such calls (an interpreter, a
tool dispatch), never around the answer rounds, so a backend that serves both is never
priced twice. The innermost scope wins, and an op that bills its own calls
(``collect_llm_usage``) masks the scope with :func:`outside_side_call_scope`, so a call
is recorded in exactly one place.

A scope is a contextvar, so a call made in ``asyncio.to_thread`` or a task the call
spawns sees the same scope object. Each scope is opened and closed around a single
``await`` inside one generator step, so the set and the reset happen in one context.
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from typing import TYPE_CHECKING

from persona_runtime.cost import PricedRound
from persona_runtime.routing import served_identity

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.backends.protocol import ChatBackend
    from persona.backends.types import ServedCall, TokenUsage

__all__ = [
    "SideCallScope",
    "outside_side_call_scope",
    "priced_round",
    "record_side_call",
    "side_call_scope",
]


class SideCallScope:
    """The side calls recorded while one scope was open, in call order.

    Closed when its block ends. A task spawned inside the block keeps a copy of the
    context, so it can still see the scope after the loop has priced it; a call it makes
    then is not recorded here (it would never be priced) but falls back to the op's own
    sink, as it would outside any scope.
    """

    def __init__(self) -> None:
        self._rounds: list[PricedRound] = []
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether the scope's block has ended (its rounds are already read)."""
        return self._closed

    def close(self) -> None:
        """Mark the block ended; later calls are no longer recorded here."""
        self._closed = True

    def record(self, priced: PricedRound) -> None:
        """Keep one call's priced round."""
        self._rounds.append(priced)

    @property
    def rounds(self) -> tuple[PricedRound, ...]:
        """The recorded rounds, as an immutable snapshot."""
        return tuple(self._rounds)


_active: ContextVar[SideCallScope | None] = ContextVar("side_call_scope", default=None)


@contextlib.contextmanager
def side_call_scope() -> Iterator[SideCallScope]:
    """Open a fresh scope: the side calls made inside the block are recorded in it."""
    scope = SideCallScope()
    token = _active.set(scope)
    try:
        yield scope
    finally:
        scope.close()
        _active.reset(token)


@contextlib.contextmanager
def outside_side_call_scope() -> Iterator[None]:
    """Mask any open scope: an op that bills its own calls records them itself."""
    token = _active.set(None)
    try:
        yield
    finally:
        _active.reset(token)


def priced_round(backend: ChatBackend, usage: TokenUsage, served: ServedCall | None) -> PricedRound:
    """One call's usage under the model that served it (R9-246, R9-296).

    ``served`` is the call's own trace; ``None`` means a bare backend, its own identity.
    The call's failed tries that reported usage ride along and are charged, each at the
    model that made it (D-ORCH-11-18-s).
    """
    provider, model = served_identity(backend, served)
    failed_tries = served.charged_failed_tries() if served is not None else ()
    return PricedRound(
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        cost_usd=usage.cost_usd,
        provider=provider,
        model=model,
        failed_tries=failed_tries,
    )


def record_side_call(
    backend: ChatBackend, usage: TokenUsage | None, served: ServedCall | None
) -> bool:
    """Record one call in the open scope; whether it was recorded.

    ``False`` when no scope is open (or the one visible has closed) or the call reported
    no usage: the caller then records it wherever it would have before (an op's own usage
    sink, or nowhere).
    """
    scope = _active.get()
    if scope is None or scope.closed or usage is None:
        return False
    scope.record(priced_round(backend, usage, served))
    return True
