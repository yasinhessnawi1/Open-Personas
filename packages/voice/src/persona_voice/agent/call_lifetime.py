"""When a voice call ends on its own (R9-204, D-ORCH-1).

The agent used to stay in its room after the caller left, so LiveKit never saw
the room empty and nothing ever ended it: production carried a room for sixteen
days, holding a participant slot, an agent session, its database engines and
its model connections. R9-202 stopped that lifetime reaching the bill; this
stops the room.

Three rules, one per timer:

* **The caller left.** When the last human participant leaves, the call ends
  after :data:`DEFAULT_CALLER_LEFT_GRACE_S` unless a human comes back inside
  the window, which cancels the end. A page reload or an app restart rejoins
  the same call that way. A caller who was already in the room when the agent
  connected and left before the guard started is known only by that departure,
  and it counts: the window still opens.
* **The caller never came.** A call whose caller never joins (a closed tab, a
  denied microphone) ends after :data:`DEFAULT_CALLER_NEVER_JOINED_S`, with no
  closing line because nobody is there. A caller joining inside the window
  cancels it and the call goes on as normal. LiveKit cannot do this itself: the
  agent is an ordinary participant, so to the server the room is never empty.
* **The call is too long.** A backstop on the whole session, aligned with the
  R9-202 per call billing ceiling (two hours). At the limit the persona says
  :data:`MAX_DURATION_CLOSING_LINE` if anyone is still there, through the same
  fixed line mechanism as the turn-failed line (straight to V3, never through
  the model or the turn meter), waits (bounded) for that line to play out, and
  then the call ends.

Ending is the normal shutdown path, the same one the credit cutoff uses: the
room is deleted, so every participant is disconnected and the room is gone at
once, and then the session is told it has ended, so teardown finalises the call
record and the bill exactly once and releases every engine and connection. The
session is told even when the deletion fails or hangs, so a call always ends;
LiveKit's own ``departure_timeout`` then removes the room the agent left.

Who counts as a caller: every remote participant whose identity does not start
with :data:`AGENT_IDENTITY_PREFIX`. Participants are keyed by their connection
(LiveKit's participant sid), so a reload whose new connection is seen before
the old one is dropped never empties the call.

Nothing here raises into the call, every wait is bounded, and :meth:`aclose`
cancels every timer so no task outlives the session. Logs carry the call id
only, never an identity or anything the caller said.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

__all__ = [
    "AGENT_IDENTITY_PREFIX",
    "DEFAULT_CALLER_LEFT_GRACE_S",
    "DEFAULT_CALLER_NEVER_JOINED_S",
    "DEFAULT_MAX_CALL_S",
    "DEFAULT_PLAYOUT_WAIT_S",
    "MAX_DURATION_CLOSING_LINE",
    "CallLifetimeGuard",
]

_logger = get_logger("voice.call_lifetime")

#: The identity prefix of the agent's own participant (``agent:{session_id}``).
AGENT_IDENTITY_PREFIX: str = "agent:"
#: How long a call waits for a caller to come back before it ends.
DEFAULT_CALLER_LEFT_GRACE_S: float = 60.0
#: How long a call waits for its first caller before it ends.
DEFAULT_CALLER_NEVER_JOINED_S: float = 300.0
#: The longest one call may run: the R9-202 billing ceiling's two hours.
DEFAULT_MAX_CALL_S: float = 2 * 60 * 60
#: Said once at the time limit when a caller is still on the call.
MAX_DURATION_CLOSING_LINE: str = (
    "We've reached the time limit for one call, so I have to say goodbye here. "
    "Please call me again."
)
#: Longest the closing line waits for a reply in flight to finish.
_FLOOR_WAIT_S: float = 10.0
#: How often the floor is checked while waiting.
_FLOOR_POLL_S: float = 0.25
#: Longest the closing line is given to play out before the room is deleted.
DEFAULT_PLAYOUT_WAIT_S: float = 2.0
#: Bound on the room deletion before the session is ended without it.
_DELETE_ROOM_TIMEOUT_S: float = 5.0
#: Task name prefix, so a leaked timer is easy to find.
_TASK_PREFIX = "voice-call-lifetime"


def _is_caller(identity: str) -> bool:
    """Whether a remote participant is a human caller rather than an agent."""
    return not identity.startswith(AGENT_IDENTITY_PREFIX)


class CallLifetimeGuard:
    """Ends one call after its caller left for good, or when it runs too long.

    Args:
        call_id: This call's record id, the only identifier the logs carry.
        delete_room: Deletes the call's LiveKit room (every participant drops).
        on_ended: Tells the session it has ended (``ended.set``); always called
            once the end runs, whether or not the deletion worked.
        speak_line: Speaks one fixed line outside any turn.
        floor_is_free: Whether a fixed line can play without cutting off a reply.
        on_max_duration: Stamps why the call is ending, before anything can fail.
        wait_for_playout: Waits for spoken audio to finish playing, so the room
            deletion does not cut the closing line off.
        caller_left_grace_s: The grace window after the last caller left.
        caller_never_joined_s: How long a call with no caller yet waits for one.
        max_call_s: The longest the call may run.
        sleep: The timer and poll sleep (injected in tests).
        clock: Monotonic seconds for the floor wait (injected in tests).
        delete_room_timeout_s: Bound on the room deletion.
        playout_timeout_s: Bound on the wait for the closing line to play out.
    """

    def __init__(
        self,
        *,
        call_id: str,
        delete_room: Callable[[], Awaitable[None]],
        on_ended: Callable[[], None],
        speak_line: Callable[[str], Awaitable[object]],
        floor_is_free: Callable[[], bool],
        on_max_duration: Callable[[], None] | None = None,
        wait_for_playout: Callable[[], Awaitable[None]] | None = None,
        caller_left_grace_s: float = DEFAULT_CALLER_LEFT_GRACE_S,
        caller_never_joined_s: float = DEFAULT_CALLER_NEVER_JOINED_S,
        max_call_s: float = DEFAULT_MAX_CALL_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        delete_room_timeout_s: float = _DELETE_ROOM_TIMEOUT_S,
        playout_timeout_s: float = DEFAULT_PLAYOUT_WAIT_S,
    ) -> None:
        self._call_id = call_id
        self._delete_room = delete_room
        self._on_ended = on_ended
        self._speak_line = speak_line
        self._floor_is_free = floor_is_free
        self._on_max_duration = on_max_duration
        self._wait_for_playout = wait_for_playout
        self._grace_s = caller_left_grace_s
        self._never_joined_s = caller_never_joined_s
        self._max_call_s = max_call_s
        self._sleep = sleep
        self._clock = clock
        self._delete_room_timeout_s = delete_room_timeout_s
        self._playout_timeout_s = playout_timeout_s
        self._callers: set[str] = set()
        self._saw_caller = False
        self._started = False
        self._ending = False
        self._grace_task: asyncio.Task[None] | None = None
        self._never_joined_task: asyncio.Task[None] | None = None
        self._max_task: asyncio.Task[None] | None = None

    # ----- room events ---------------------------------------------------

    def participant_joined(self, key: str, identity: str) -> None:
        """A remote participant joined; a caller back inside the window keeps the call."""
        if self._ending or not _is_caller(identity):
            return
        self._callers.add(key)
        self._saw_caller = True
        if self._never_joined_task is not None:
            self._never_joined_task.cancel()
            self._never_joined_task = None
        if self._grace_task is not None:
            self._grace_task.cancel()
            self._grace_task = None
            _logger.info(
                "voice caller rejoined inside the grace window; the call goes on (call_id={cid})",
                cid=self._call_id,
            )

    def participant_left(self, key: str, identity: str) -> None:
        """A remote participant left; the last caller leaving opens the grace window.

        A departure proves a caller was there even with no join seen for them (one
        already in the room before the agent connected, gone before :meth:`start`),
        so it marks one seen: the grace window opens, not the never joined one.
        """
        if not _is_caller(identity):
            return
        self._saw_caller = True
        self._callers.discard(key)
        self._maybe_start_grace()

    # ----- lifecycle -----------------------------------------------------

    def start(self, present: Iterable[tuple[str, str]]) -> None:
        """Arm the time limit once the call is live, seeded with who is already there.

        ``present`` is ``(key, identity)`` for each remote participant in the room
        after the agent joined, since participants who were there first produce no
        join event. With no caller present and none seen, the never joined window
        opens. Idempotent.
        """
        if self._started or self._ending:
            return
        self._started = True
        for key, identity in present:
            if _is_caller(identity):
                self._callers.add(key)
                self._saw_caller = True
        self._max_task = asyncio.create_task(self._time_limit(), name=f"{_TASK_PREFIX}-max")
        self._maybe_start_never_joined()
        self._maybe_start_grace()

    async def aclose(self) -> None:
        """Cancel every timer and wait for them, so no task outlives the call."""
        self._ending = True
        current = asyncio.current_task()
        tasks = [
            task
            for task in (self._grace_task, self._never_joined_task, self._max_task)
            if task is not None and task is not current
        ]
        self._grace_task = None
        self._never_joined_task = None
        self._max_task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ----- timers --------------------------------------------------------

    def _maybe_start_grace(self) -> None:
        """Open the grace window if the call is live, had a caller, and has none now."""
        if (
            not self._started
            or self._ending
            or self._callers
            or not self._saw_caller
            or self._grace_task is not None
        ):
            return
        _logger.info(
            "voice caller left; ending the call after a {grace:.0f}s grace window "
            "unless they rejoin (call_id={cid})",
            grace=self._grace_s,
            cid=self._call_id,
        )
        self._grace_task = asyncio.create_task(self._grace_window(), name=f"{_TASK_PREFIX}-grace")

    def _maybe_start_never_joined(self) -> None:
        """Open the never joined window if the call is live and no caller ever came."""
        if self._ending or self._callers or self._saw_caller or self._never_joined_task is not None:
            return
        _logger.info(
            "voice call has no caller yet; ending it after {window:.0f}s unless one "
            "joins (call_id={cid})",
            window=self._never_joined_s,
            cid=self._call_id,
        )
        self._never_joined_task = asyncio.create_task(
            self._never_joined_window(), name=f"{_TASK_PREFIX}-never-joined"
        )

    async def _never_joined_window(self) -> None:
        await self._sleep(self._never_joined_s)
        _logger.info(
            "voice call had no caller within {window:.0f}s; ending the call (call_id={cid})",
            window=self._never_joined_s,
            cid=self._call_id,
        )
        await self._end(closing_line=False)

    async def _grace_window(self) -> None:
        await self._sleep(self._grace_s)
        await self._end(closing_line=False)

    async def _time_limit(self) -> None:
        await self._sleep(self._max_call_s)
        _logger.warning(
            "voice call reached its maximum duration of {minutes:.0f} min and is being "
            "ended (call_id={cid} caller_present={present})",
            minutes=self._max_call_s / 60,
            cid=self._call_id,
            present=bool(self._callers),
        )
        if self._on_max_duration is not None:
            try:
                self._on_max_duration()
            except Exception as exc:  # noqa: BLE001 - the end must still happen
                _logger.warning(
                    "voice call end reason not recorded (call_id={cid} error={error})",
                    cid=self._call_id,
                    error=type(exc).__name__,
                )
        await self._end(closing_line=True)

    # ----- the end -------------------------------------------------------

    async def _end(self, *, closing_line: bool) -> None:
        """End the call through the normal shutdown path. Fire once, never raises."""
        if self._ending:
            return
        self._ending = True
        current = asyncio.current_task()
        for timer in (self._grace_task, self._never_joined_task):
            if timer is not None and timer is not current:
                timer.cancel()
        if closing_line and self._callers:
            await self._say(MAX_DURATION_CLOSING_LINE)
            await self._play_out()
        try:
            async with asyncio.timeout(self._delete_room_timeout_s):
                await self._delete_room()
        except Exception as exc:  # noqa: BLE001 - the session still ends without it
            _logger.warning(
                "voice call room not deleted (call_id={cid} error={error}); the agent "
                "leaves and LiveKit closes the empty room",
                cid=self._call_id,
                error=type(exc).__name__,
            )
        self._on_ended()

    async def _say(self, line: str) -> None:
        """Wait (bounded) for the floor, then speak ``line``. Never raises."""
        deadline = self._clock() + _FLOOR_WAIT_S
        while not self._floor_is_free() and self._clock() < deadline:
            await self._sleep(_FLOOR_POLL_S)
        try:
            await self._speak_line(line)
        except Exception as exc:  # noqa: BLE001 - a line that fails is silence, not a crash
            _logger.warning(
                "voice closing line not spoken (call_id={cid} error={error})",
                cid=self._call_id,
                error=type(exc).__name__,
            )

    async def _play_out(self) -> None:
        """Wait (bounded) for the spoken line to finish playing. Never raises.

        The line returns once its last frame is queued, not heard; deleting the
        room at once would cut up to a second of it off.
        """
        if self._wait_for_playout is None:
            return
        try:
            async with asyncio.timeout(self._playout_timeout_s):
                await self._wait_for_playout()
        except Exception as exc:  # noqa: BLE001 - the room is deleted either way
            _logger.warning(
                "voice closing line may be cut short (call_id={cid} error={error})",
                cid=self._call_id,
                error=type(exc).__name__,
            )
