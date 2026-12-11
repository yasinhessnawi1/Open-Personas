"""A speech-to-text stream that degrades instead of ending the call (R9-117).

e78616b1 retried the provider handshake three times. A failure that outlived
those retries still escaped from :meth:`push_audio` into the inbound audio task
(the LiveKit drain task died with it, so even the local VAD stopped hearing the
caller), and a stream the provider closed on its own left the Deepgram backend
silently swallowing every later frame. Either way the caller was talking to
nobody, and the session fell apart around them.

:class:`ResilientStreamingSTT` wraps whichever backend the settings select
(Deepgram or Gladia) behind the same :class:`StreamingSTT` Protocol, so the
containment holds for either:

* A provider failure on push, or a provider stream that ends without our
  :meth:`close`, starts ONE outage. The audio path never sees the error.
* During the outage every inbound frame is dropped on the spot. Nothing is
  queued, so memory cannot grow and no stale speech is replayed later.
* A background task reconnects with bounded backoff under
  :data:`STT_RECONNECT_BUDGET_S`. Each attempt is a FRESH backend (a Deepgram
  backend whose stream the server closed can never reopen), opened through
  :class:`SupportsConnect` and bounded per attempt.
* The :class:`STTOutageListener` is told once when the stream is lost (the
  persona says so) and once if the budget runs out (the persona says goodbye
  and the call ends through the normal shutdown path). When the stream comes
  back nothing is said: the conversation simply continues.
* :meth:`close` (hang-up, shutdown, teardown) cancels the reconnect and the
  notice and releases every backend, so no task outlives the call.

Logs carry the error TYPE and attempt counts only. A provider message can quote
what the caller said, so it is never logged here.

The handshake retries inside each backend (e78616b1) are untouched: a single
blip is still absorbed there, before an outage is ever declared.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Protocol, TypeVar

from persona.logging import get_logger

from persona_voice.stt.errors import STTAudioFormatError
from persona_voice.stt.protocol import SupportsConnect

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from persona_voice.loop.streaming import Transcript
    from persona_voice.stt.protocol import StreamingSTT
    from persona_voice.stt.types import SpeechEndedEvent, SpeechStartedEvent

__all__ = ["STT_RECONNECT_BUDGET_S", "ResilientStreamingSTT", "STTOutageListener"]

_logger = get_logger("stt.resilient")

_Item = TypeVar("_Item")

#: Total time the call may spend without speech-to-text before it is ended,
#: measured from the moment the stream is lost. Long enough to ride out a
#: provider restart or a short network partition, short enough that a caller is
#: not left talking to a persona that cannot hear them.
STT_RECONNECT_BUDGET_S: float = 30.0
#: Waits between reconnect attempts. The first attempt is immediate; the last
#: value repeats until the budget runs out.
_RECONNECT_BACKOFF_S: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)
#: Upper bound on one reconnect attempt (the backend's own three handshake
#: retries included). A hung handshake costs at most this much of the budget.
_RECONNECT_ATTEMPT_TIMEOUT_S: float = 10.0
#: A belt under the budget: even a clock that never advances cannot spin here.
_MAX_RECONNECT_ATTEMPTS: int = 16
#: Bound on releasing one dead or failed backend.
_CLOSE_TIMEOUT_S: float = 2.0
#: Bound on each listener call (the spoken notice, the goodbye and the hang-up).
_LISTENER_TIMEOUT_S: float = 30.0
#: How long :meth:`close` lets an in-progress goodbye finish before cancelling it.
_ENDING_GRACE_S: float = 5.0


class STTOutageListener(Protocol):
    """Told when the speech-to-text stream is lost and when the call must end.

    Implementations speak and end the call; they MUST NOT raise and SHOULD bound
    their own waits (the wrapper bounds each call by :data:`_LISTENER_TIMEOUT_S`
    as a backstop).
    """

    async def on_stt_lost(self) -> None:
        """The stream is down and audio is being dropped. Tell the caller, once."""

    async def on_stt_gave_up(self) -> None:
        """The stream did not come back within the budget. End the call cleanly."""


class ResilientStreamingSTT:
    """A :class:`StreamingSTT` that survives its provider stream failing.

    Args:
        initial: The backend built at call setup. Built by the caller so a missing
            API key still fails fast at construction (Spec 02 D-02-10).
        factory: Builds a fresh backend of the same provider for each reconnect.
        listener: Told about the outage; settable later via :attr:`listener`
            (the composition root binds it once the loop exists).
        clock: Monotonic seconds for the budget (injected in tests).
        sleep: The backoff sleep (injected in tests).
        budget_s: Total reconnect budget, from the moment the stream is lost.
        attempt_timeout_s: Bound on one reconnect attempt.
    """

    def __init__(
        self,
        *,
        initial: StreamingSTT,
        factory: Callable[[], StreamingSTT],
        listener: STTOutageListener | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        budget_s: float = STT_RECONNECT_BUDGET_S,
        attempt_timeout_s: float = _RECONNECT_ATTEMPT_TIMEOUT_S,
    ) -> None:
        self._backend = initial
        self._factory = factory
        self._listener = listener
        self._clock = clock
        self._sleep = sleep
        self._budget_s = budget_s
        self._attempt_timeout_s = attempt_timeout_s
        self._closed = False
        self._outage = False
        self._ending = False
        # Set (and replaced) each time a backend is swapped in or the wrapper
        # closes, so the output streams know to move on from a dead backend.
        self._swapped = asyncio.Event()
        self._reconnect_task: asyncio.Task[None] | None = None
        self._notice_task: asyncio.Task[None] | None = None

    # ----- identity -------------------------------------------------------

    @property
    def provider_name(self) -> str:
        return self._backend.provider_name

    @property
    def model_name(self) -> str:
        return self._backend.model_name

    @property
    def listener(self) -> STTOutageListener | None:
        return self._listener

    @listener.setter
    def listener(self, value: STTOutageListener | None) -> None:
        self._listener = value

    def accepts_audio(self) -> bool:
        """``True`` unless the stream is down or closed (frames would be dropped)."""
        return not (self._outage or self._closed)

    # ----- StreamingSTT ---------------------------------------------------

    async def push_audio(self, pcm: bytes, sample_rate: int) -> None:
        """Forward one frame, or drop it while the stream is down. Never raises a
        provider failure: that starts an outage instead.

        Raises:
            STTAudioFormatError: the frame's format is wrong. That is a caller bug,
                not a provider failure, and reconnecting would not fix it.
        """
        if self._closed or self._outage:
            return
        backend = self._backend
        try:
            await backend.push_audio(pcm, sample_rate)
        except STTAudioFormatError:
            raise
        except Exception as exc:  # noqa: BLE001 - contained: this is the whole point
            self._lose(backend, exc)

    def transcripts(self) -> AsyncIterator[Transcript]:
        """Transcripts from whichever backend is live; survives a reconnect."""
        return self._span(_open_transcripts)

    def speech_activity_events(
        self,
    ) -> AsyncIterator[SpeechStartedEvent | SpeechEndedEvent]:
        """Provider activity events from whichever backend is live."""
        return self._span(_open_activity)

    async def close(self) -> None:
        """Cancel any reconnect and notice, release the backend. Idempotent."""
        if self._closed:
            return
        self._closed = True
        current = asyncio.current_task()
        reconnect = self._reconnect_task
        if reconnect is not None and reconnect is not current and self._ending:
            # The goodbye is being spoken and the call ended: let that finish
            # briefly rather than cutting the room deletion off half way.
            await asyncio.wait({reconnect}, timeout=_ENDING_GRACE_S)
        for task in (reconnect, self._notice_task):
            if task is None or task is current or task.done():
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._swapped.set()
        await self._release(self._backend)

    # ----- outage ---------------------------------------------------------

    def _lose(self, backend: StreamingSTT, exc: BaseException | None) -> None:
        """Start ONE outage for ``backend`` (a no-op for a stale or closed one)."""
        if self._closed or self._outage or backend is not self._backend:
            return
        self._outage = True
        error = type(exc).__name__ if exc is not None else "StreamEnded"
        _logger.warning(
            "stt stream lost (error={error}); dropping audio and reconnecting within {budget}s",
            error=error,
            budget=self._budget_s,
        )
        self._reconnect_task = asyncio.create_task(
            self._recover(backend, error), name="stt-reconnect"
        )

    async def _recover(self, dead: StreamingSTT, error: str) -> None:
        """Tell the caller, reconnect within the budget, or end the call."""
        if self._notice_task is None or self._notice_task.done():
            self._notice_task = asyncio.create_task(
                self._call_listener("on_stt_lost"), name="stt-outage-notice"
            )
        await self._release(dead)
        restored, attempts, last_error = await self._reconnect_within_budget()
        if restored is not None:
            self._install(restored)
            _logger.info("stt stream restored after {attempts} attempt(s)", attempts=attempts)
            return
        self._ending = True
        _logger.error(
            "stt stream not restored within {budget}s after {attempts} attempt(s) "
            "(error={error}, last_attempt_error={last}); ending the call",
            budget=self._budget_s,
            attempts=attempts,
            error=error,
            last=last_error,
        )
        notice = self._notice_task
        if notice is not None and not notice.done():
            # Let the "cannot hear you" line finish before the goodbye (bounded).
            await asyncio.wait({notice}, timeout=_LISTENER_TIMEOUT_S)
        await self._call_listener("on_stt_gave_up")

    async def _reconnect_within_budget(self) -> tuple[StreamingSTT | None, int, str]:
        """Try fresh backends until one connects or the budget is spent."""
        deadline = self._clock() + self._budget_s
        attempts = 0
        last_error = "none"
        while attempts < _MAX_RECONNECT_ATTEMPTS:
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            attempts += 1
            candidate = await self._attempt(min(self._attempt_timeout_s, remaining))
            if isinstance(candidate, str):
                last_error = candidate
            else:
                return candidate, attempts, last_error
            backoff = _RECONNECT_BACKOFF_S[min(attempts, len(_RECONNECT_BACKOFF_S)) - 1]
            wait = min(backoff, deadline - self._clock())
            if wait > 0:
                await self._sleep(wait)
        return None, attempts, last_error

    async def _attempt(self, timeout_s: float) -> StreamingSTT | str:
        """One bounded reconnect: the live backend, or the failure's type name."""
        candidate: StreamingSTT | None = None
        try:
            candidate = self._factory()
            if isinstance(candidate, SupportsConnect):
                async with asyncio.timeout(timeout_s):
                    await candidate.connect()
        except Exception as exc:  # noqa: BLE001 - a failed attempt, retried by the caller
            if candidate is not None:
                await self._release(candidate)
            return type(exc).__name__
        except BaseException:
            # Cancelled (hang-up / shutdown): never leave a half-open stream behind.
            if candidate is not None:
                await self._release(candidate)
            raise
        return candidate

    def _install(self, backend: StreamingSTT) -> None:
        """Swap in the restored backend and wake the output streams."""
        self._backend = backend
        self._outage = False
        swapped, self._swapped = self._swapped, asyncio.Event()
        swapped.set()

    async def _span(
        self, open_stream: Callable[[StreamingSTT], AsyncIterator[_Item]]
    ) -> AsyncIterator[_Item]:
        """Iterate the live backend's stream, moving to each replacement in turn."""
        while not self._closed:
            backend = self._backend
            swapped = self._swapped
            try:
                async for item in open_stream(backend):
                    yield item
            except Exception as exc:  # noqa: BLE001 - a stream error is an outage
                self._lose(backend, exc)
            else:
                # Ended without our close: the provider dropped it.
                self._lose(backend, None)
            if self._closed:
                return
            await swapped.wait()

    async def _call_listener(self, name: str) -> None:
        """Call one listener hook, bounded; a failing listener never breaks the call."""
        listener = self._listener
        if listener is None:
            return
        try:
            async with asyncio.timeout(_LISTENER_TIMEOUT_S):
                await getattr(listener, name)()
        except Exception as exc:  # noqa: BLE001 - the listener must not raise into here
            _logger.warning(
                "stt outage listener {hook} failed (error={error})",
                hook=name,
                error=type(exc).__name__,
            )

    async def _release(self, backend: StreamingSTT) -> None:
        """Close one backend, bounded and best-effort."""
        with contextlib.suppress(Exception):
            async with asyncio.timeout(_CLOSE_TIMEOUT_S):
                await backend.close()


def _open_transcripts(backend: StreamingSTT) -> AsyncIterator[Transcript]:
    return backend.transcripts()


def _open_activity(
    backend: StreamingSTT,
) -> AsyncIterator[SpeechStartedEvent | SpeechEndedEvent]:
    return backend.speech_activity_events()
