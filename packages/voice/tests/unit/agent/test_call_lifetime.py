"""A voice call ends on its own when nobody is left on it, or when it runs too long (R9-204).

The guard is driven here with hand-fired timers: every wait goes through an
injected ``sleep`` that only returns when the test fires it, so nothing in these
tests sleeps for real and every grace window and time limit is exact.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from loguru import logger as _loguru_logger
from persona_voice.agent.call_lifetime import (
    AGENT_IDENTITY_PREFIX,
    DEFAULT_CALLER_LEFT_GRACE_S,
    MAX_DURATION_CLOSING_LINE,
    CallLifetimeGuard,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from loguru import Message

pytestmark = [pytest.mark.asyncio]

_GRACE_S = 60.0
_MAX_S = 7200.0


@pytest.fixture
def logs() -> Iterator[list[tuple[str, str]]]:
    """(level, message) for every record the guard logs."""
    captured: list[tuple[str, str]] = []

    def _sink(message: Message) -> None:
        record = message.record
        if record["extra"].get("component") == "voice.call_lifetime":
            captured.append((record["level"].name, record["message"]))

    sink_id = _loguru_logger.add(_sink, level="DEBUG")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


class _Timers:
    """An injected ``sleep``: each call waits until the test fires its duration."""

    def __init__(self) -> None:
        self.pending: list[tuple[float, asyncio.Future[None]]] = []
        self.requested: list[float] = []

    async def sleep(self, seconds: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.requested.append(seconds)
        self.pending.append((seconds, fut))
        await fut

    def waiting(self, seconds: float) -> int:
        return sum(1 for s, f in self.pending if s == seconds and not f.done())

    async def fire(self, seconds: float) -> None:
        for s, fut in self.pending:
            if s == seconds and not fut.done():
                fut.set_result(None)
        await _settle()


async def _settle() -> None:
    for _ in range(30):
        await asyncio.sleep(0)


class _Call:
    """The collaborators the guard drives, recorded in order."""

    def __init__(self, *, delete_fails: bool = False, floor: Iterator[bool] | None = None) -> None:
        self.events: list[str] = []
        self.delete_fails = delete_fails
        self._floor = floor

    async def delete_room(self) -> None:
        self.events.append("delete_room")
        if self.delete_fails:
            msg = "livekit unreachable"
            raise ConnectionError(msg)

    def on_ended(self) -> None:
        self.events.append("ended")

    async def speak_line(self, text: str) -> bool:
        self.events.append(f"say:{text}")
        return True

    def floor_is_free(self) -> bool:
        if self._floor is None:
            return True
        return next(self._floor, True)

    def on_max_duration(self) -> None:
        self.events.append("mark_max_duration")


def _guard(
    call: _Call, timers: _Timers, *, delete_room_timeout_s: float = 5.0
) -> CallLifetimeGuard:
    return CallLifetimeGuard(
        call_id="call_test",
        delete_room=call.delete_room,
        on_ended=call.on_ended,
        speak_line=call.speak_line,
        floor_is_free=call.floor_is_free,
        on_max_duration=call.on_max_duration,
        caller_left_grace_s=_GRACE_S,
        max_call_s=_MAX_S,
        sleep=timers.sleep,
        delete_room_timeout_s=delete_room_timeout_s,
    )


_CALLER = ("PA_caller", "user_1")
_AGENT = ("PA_agent", f"{AGENT_IDENTITY_PREFIX}s1")


# ---------- the grace window -----------------------------------------------


async def test_the_last_caller_leaving_ends_the_call_after_the_grace_window() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    await _settle()

    guard.participant_left(*_CALLER)
    await _settle()
    assert call.events == []  # nothing ends before the window closes
    assert timers.waiting(_GRACE_S) == 1

    await timers.fire(_GRACE_S)

    assert call.events == ["delete_room", "ended"]
    await guard.aclose()


async def test_a_rejoin_inside_the_window_cancels_the_end() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    guard.participant_left(*_CALLER)
    await _settle()

    # A page reload: the same person comes back under a new participant id.
    guard.participant_joined("PA_caller_again", "user_1")
    await _settle()
    await timers.fire(_GRACE_S)

    assert call.events == []
    assert timers.waiting(_GRACE_S) == 0
    await guard.aclose()


async def test_a_second_departure_after_a_rejoin_starts_a_fresh_window() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    guard.participant_left(*_CALLER)
    await _settle()
    guard.participant_joined("PA_2", "user_1")
    await _settle()
    guard.participant_left("PA_2", "user_1")
    await _settle()

    assert timers.waiting(_GRACE_S) == 1
    await timers.fire(_GRACE_S)
    assert call.events == ["delete_room", "ended"]
    await guard.aclose()


async def test_the_agent_leaving_or_joining_is_not_a_caller() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER, _AGENT])
    guard.participant_left(*_AGENT)
    await _settle()
    assert timers.waiting(_GRACE_S) == 0

    guard.participant_left(*_CALLER)
    await _settle()
    # Another agent identity arriving is not a rejoin.
    guard.participant_joined("PA_agent_2", f"{AGENT_IDENTITY_PREFIX}s2")
    await timers.fire(_GRACE_S)
    assert call.events == ["delete_room", "ended"]
    await guard.aclose()


async def test_one_of_two_callers_leaving_starts_nothing() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER, ("PA_other", "user_2")])
    guard.participant_left(*_CALLER)
    await _settle()
    assert timers.waiting(_GRACE_S) == 0
    await guard.aclose()


async def test_a_reload_whose_new_connection_arrives_first_starts_nothing() -> None:
    """The new connection can be seen before the old one is dropped; participants
    are keyed by connection, so the old one leaving does not empty the call."""
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    guard.participant_joined("PA_new", "user_1")
    guard.participant_left(*_CALLER)
    await _settle()
    assert timers.waiting(_GRACE_S) == 0
    await guard.aclose()


async def test_a_caller_who_left_during_the_handshake_starts_the_window_at_start() -> None:
    """Room events can arrive before the guard starts; the window still opens."""
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.participant_joined(*_CALLER)
    guard.participant_left(*_CALLER)
    await _settle()
    assert timers.waiting(_GRACE_S) == 0  # not started yet

    guard.start([])
    await _settle()
    assert timers.waiting(_GRACE_S) == 1
    await guard.aclose()


async def test_a_room_nobody_ever_joined_is_left_to_the_time_limit() -> None:
    """The ruling starts the window when the last human LEAVES; a caller who has not
    arrived yet (a slow microphone prompt) is not cut off by it."""
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([])
    await _settle()
    assert timers.waiting(_GRACE_S) == 0
    assert timers.waiting(_MAX_S) == 1
    await guard.aclose()


async def test_the_default_grace_window_is_sixty_seconds() -> None:
    assert DEFAULT_CALLER_LEFT_GRACE_S == 60.0


# ---------- the time limit -------------------------------------------------


async def test_the_time_limit_says_goodbye_then_ends_a_call_with_a_caller_present() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    await _settle()

    await timers.fire(_MAX_S)

    assert call.events == [
        "mark_max_duration",
        f"say:{MAX_DURATION_CLOSING_LINE}",
        "delete_room",
        "ended",
    ]
    await guard.aclose()


async def test_the_time_limit_ends_an_empty_call_without_a_line() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    guard.participant_left(*_CALLER)
    await _settle()

    await timers.fire(_MAX_S)

    assert call.events == ["mark_max_duration", "delete_room", "ended"]
    # The grace window that was running ends with it, and ends nothing twice.
    await timers.fire(_GRACE_S)
    assert call.events.count("ended") == 1
    await guard.aclose()


async def test_the_closing_line_waits_for_a_reply_in_flight_to_finish() -> None:
    call, timers = _Call(floor=iter([False, False, True])), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    await _settle()

    await timers.fire(_MAX_S)
    assert call.events == ["mark_max_duration"]  # waiting on the floor
    await timers.fire(0.25)
    assert call.events == ["mark_max_duration"]
    await timers.fire(0.25)

    assert call.events[1:] == [f"say:{MAX_DURATION_CLOSING_LINE}", "delete_room", "ended"]
    await guard.aclose()


async def test_the_time_limit_logs_one_warning_without_user_content(
    logs: list[tuple[str, str]],
) -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    await _settle()
    await timers.fire(_MAX_S)

    warnings = [m for level, m in logs if level == "WARNING"]
    assert len(warnings) == 1
    assert "call_test" in warnings[0]
    assert "maximum" in warnings[0]
    assert not any("user_1" in m for _, m in logs)
    await guard.aclose()


async def test_the_grace_window_logs_its_start_and_a_rejoin(
    logs: list[tuple[str, str]],
) -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    guard.participant_left(*_CALLER)
    await _settle()
    guard.participant_joined("PA_2", "user_1")
    await _settle()

    infos = [m for level, m in logs if level == "INFO"]
    assert len(infos) == 2
    assert "grace" in infos[0]
    assert "rejoin" in infos[1]
    assert all("call_test" in m for m in infos)
    assert not any("user_1" in m for _, m in logs)
    await guard.aclose()


# ---------- ending is fire once, and failure still ends the session ---------


async def test_a_failed_room_deletion_still_ends_the_session(
    logs: list[tuple[str, str]],
) -> None:
    call, timers = _Call(delete_fails=True), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    guard.participant_left(*_CALLER)
    await _settle()

    await timers.fire(_GRACE_S)

    assert call.events == ["delete_room", "ended"]
    assert any(level == "WARNING" and "ConnectionError" in m for level, m in logs)
    await guard.aclose()


async def test_a_room_deletion_that_hangs_is_bounded() -> None:
    call, timers = _Call(), _Timers()

    async def _hangs() -> None:
        call.events.append("delete_room")
        await asyncio.get_running_loop().create_future()

    guard = CallLifetimeGuard(
        call_id="call_test",
        delete_room=_hangs,
        on_ended=call.on_ended,
        speak_line=call.speak_line,
        floor_is_free=call.floor_is_free,
        caller_left_grace_s=_GRACE_S,
        max_call_s=_MAX_S,
        sleep=timers.sleep,
        delete_room_timeout_s=0,
    )
    guard.start([_CALLER])
    guard.participant_left(*_CALLER)
    await _settle()
    await timers.fire(_GRACE_S)

    assert call.events == ["delete_room", "ended"]
    await guard.aclose()


async def test_a_rejoin_after_the_end_began_does_not_stop_it() -> None:
    call, timers = _Call(), _Timers()
    gate: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def _slow_delete() -> None:
        call.events.append("delete_room")
        await gate

    guard = CallLifetimeGuard(
        call_id="call_test",
        delete_room=_slow_delete,
        on_ended=call.on_ended,
        speak_line=call.speak_line,
        floor_is_free=call.floor_is_free,
        caller_left_grace_s=_GRACE_S,
        max_call_s=_MAX_S,
        sleep=timers.sleep,
    )
    guard.start([_CALLER])
    guard.participant_left(*_CALLER)
    await _settle()
    await timers.fire(_GRACE_S)
    guard.participant_joined("PA_late", "user_1")
    gate.set_result(None)
    await _settle()

    assert call.events == ["delete_room", "ended"]
    await guard.aclose()


# ---------- shutdown leaves no task behind ----------------------------------


def _guard_tasks() -> list[asyncio.Task[object]]:
    return [
        t
        for t in asyncio.all_tasks()
        if t.get_name().startswith("voice-call-lifetime") and not t.done()
    ]


async def test_aclose_cancels_every_timer_and_leaves_no_task() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    guard.participant_left(*_CALLER)
    await _settle()
    assert len(_guard_tasks()) == 2  # the grace window and the time limit

    await guard.aclose()

    assert _guard_tasks() == []
    await timers.fire(_GRACE_S)
    await timers.fire(_MAX_S)
    assert call.events == []


async def test_nothing_starts_after_aclose() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    await guard.aclose()

    guard.participant_left(*_CALLER)
    await _settle()
    assert _guard_tasks() == []


async def test_start_twice_runs_one_time_limit() -> None:
    call, timers = _Call(), _Timers()
    guard = _guard(call, timers)
    guard.start([_CALLER])
    guard.start([_CALLER])
    await _settle()
    assert timers.waiting(_MAX_S) == 1
    await guard.aclose()
