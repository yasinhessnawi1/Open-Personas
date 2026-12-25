"""What a call does when its speech-to-text stream is lost (R9-117, D-ORCH-1).

:class:`persona_voice.stt.resilient.ResilientStreamingSTT` contains the failure
and reconnects in the background; this is its listener, the part that touches
the call:

* **Lost.** The persona says :data:`STT_LOST_SPOKEN_LINE` once, through the same
  mechanism as the turn-failed line (straight to V3, bounded, never through the
  model and never through the turn meter, so it costs the caller exactly what the
  turn-failed line costs). It waits, bounded, for any reply already in flight to
  finish, because two lines on one TTS seam cut each other off.
* **Back.** Nothing is said; the conversation simply continues.
* **Gave up.** The persona says :data:`STT_GOODBYE_SPOKEN_LINE` and the call ends
  through the normal shutdown path: the room is deleted, so the room-disconnect
  handler ends the session and teardown finalises the call record and bills the
  call exactly as for a hang-up. If the room cannot be deleted (or the deletion
  hangs past its bound) the agent leaves on its own, the credit cutoff's fallback.
  The end reason is stamped first, so the record is honest even if the rest fails.

Every wait here is bounded and nothing raises: this runs on the reconnect task.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from persona.logging import get_logger

from persona_voice.turn_taking.states import ConversationalState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = [
    "STT_GOODBYE_SPOKEN_LINE",
    "STT_LOST_SPOKEN_LINE",
    "STTOutageResponder",
    "floor_allows_notice",
]

_logger = get_logger("voice.stt_outage")

#: Said once when speech-to-text is lost. Short, honest, in the persona's voice.
STT_LOST_SPOKEN_LINE: str = "Sorry, I can't hear you right now. Give me a moment."
#: Said before the call is ended because speech-to-text did not come back.
STT_GOODBYE_SPOKEN_LINE: str = (
    "I'm sorry, I still can't hear you, so I have to end the call. Please call me again."
)
#: Longest the lost line waits for a reply in flight to finish before it speaks anyway.
_FLOOR_WAIT_S: float = 10.0
#: How often the floor is checked while waiting.
_FLOOR_POLL_S: float = 0.25
#: Bound on the room deletion before falling back to the agent leaving.
_DELETE_ROOM_TIMEOUT_S: float = 5.0

#: States in which no reply is being produced or played, so a fixed line cannot
#: collide with one. The caller speaking is fine: they are exactly who must hear it.
_NOTICE_STATES: frozenset[ConversationalState] = frozenset(
    {ConversationalState.LISTENING, ConversationalState.USER_SPEAKING}
)


def floor_allows_notice(state: ConversationalState) -> bool:
    """Whether a fixed line can play now without cutting off a persona reply."""
    return state in _NOTICE_STATES


class STTOutageResponder:
    """The :class:`persona_voice.stt.resilient.STTOutageListener` for a live call.

    Args:
        speak_line: Speaks one fixed line outside any turn
            (:meth:`persona_voice.loop.streaming.StreamingLoop.speak_fixed_line`).
        floor_is_free: Whether a line can play now (see :func:`floor_allows_notice`).
        delete_room: Ends the call for both parties (LiveKit ``delete_room``).
        on_fallback: The agent-leave path if the deletion fails (``ended.set``).
        on_triggered: Stamps why the call is ending, before anything can fail.
        clock: Monotonic seconds for the floor wait (injected in tests).
        sleep: The floor poll sleep (injected in tests).
        floor_wait_s: Bound on waiting for the floor.
        delete_room_timeout_s: Bound on the room deletion.
    """

    def __init__(
        self,
        *,
        speak_line: Callable[[str], Awaitable[bool]],
        floor_is_free: Callable[[], bool],
        delete_room: Callable[[], Awaitable[None]],
        on_fallback: Callable[[], None],
        on_triggered: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        floor_wait_s: float = _FLOOR_WAIT_S,
        delete_room_timeout_s: float = _DELETE_ROOM_TIMEOUT_S,
    ) -> None:
        self._speak_line = speak_line
        self._floor_is_free = floor_is_free
        self._delete_room = delete_room
        self._on_fallback = on_fallback
        self._on_triggered = on_triggered
        self._clock = clock
        self._sleep = sleep
        self._floor_wait_s = floor_wait_s
        self._delete_room_timeout_s = delete_room_timeout_s
        self._ended = False

    async def on_stt_lost(self) -> None:
        """Tell the caller, once per outage, that the persona cannot hear them."""
        await self._say(STT_LOST_SPOKEN_LINE)

    async def on_stt_gave_up(self) -> None:
        """Say goodbye and end the call through the normal shutdown path. Fire-once."""
        if self._ended:
            return
        self._ended = True
        if self._on_triggered is not None:
            try:
                self._on_triggered()
            except Exception as exc:  # noqa: BLE001 - the end must still happen
                _logger.warning("stt outage end reason not recorded: {err}", err=repr(exc)[:200])
        await self._say(STT_GOODBYE_SPOKEN_LINE)
        try:
            async with asyncio.timeout(self._delete_room_timeout_s):
                await self._delete_room()
        except Exception as exc:  # noqa: BLE001 - fall back to the agent leaving
            _logger.warning(
                "room deletion failed after the stt outage (error={error}); "
                "the agent leaves instead",
                error=type(exc).__name__,
            )
            self._on_fallback()

    async def _say(self, line: str) -> None:
        """Wait (bounded) for the floor, then speak ``line``. Never raises."""
        deadline = self._clock() + self._floor_wait_s
        while not self._floor_is_free() and self._clock() < deadline:
            await self._sleep(_FLOOR_POLL_S)
        try:
            await self._speak_line(line)
        except Exception as exc:  # noqa: BLE001 - a line that fails is silence, not a crash
            _logger.warning("stt outage line not spoken (error={error})", error=type(exc).__name__)
