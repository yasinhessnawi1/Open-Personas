"""A call whose caller left, or that ran too long, ends through the normal shutdown (R9-204).

The session runs with the REAL call recorder, the REAL billable window (R9-202)
and the REAL lifetime guard; only the room, the loop, the seams and the meter
are doubles, and every timer is fired by hand. The room double delivers the
departure the way LiveKit does, to both the bill and the guard, so these tests
show the end of a call and the charge for it on the production path.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from persona.calls import calls as _calls
from persona_voice.agent.call_lifetime import MAX_DURATION_CLOSING_LINE, CallLifetimeGuard
from persona_voice.agent.runner import AgentSession
from persona_voice.session.call_record import CallRecorder
from persona_voice.session.call_window import CallBillingWindow
from sqlalchemy import Engine, create_engine, select

pytestmark = [pytest.mark.asyncio]

_GRACE_S = 60.0
_NEVER_JOINED_S = 300.0
_MAX_S = 7200.0
_CALLER = ("PA_caller", "user_1")


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 18, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class _Timers:
    """The guard's ``sleep``: returns only when the test fires it (the clock is the test's)."""

    def __init__(self) -> None:
        self.pending: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, seconds: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.pending.append((seconds, fut))
        await fut

    async def fire(self, seconds: float) -> None:
        for s, fut in self.pending:
            if s == seconds and not fut.done():
                fut.set_result(None)
        await _settle()


async def _settle() -> None:
    for _ in range(40):
        await asyncio.sleep(0)


class _Room:
    """A room double that delivers joins and departures like ``VoiceRoom`` does."""

    def __init__(self, events: list[str], present: list[tuple[str, str]]) -> None:
        self._events = events
        self._present = present
        self.participant_left_handler: Any = None
        self.presence: Any = None

    def set_disconnect_handler(self, handler: object) -> None: ...

    def set_participant_left_handler(self, handler: Any) -> None:  # noqa: ANN401
        self.participant_left_handler = handler

    def set_presence_listener(self, listener: Any) -> None:  # noqa: ANN401
        self.presence = listener

    def remote_participants(self) -> list[tuple[str, str]]:
        return list(self._present)

    async def connect(self, url: str, token: str) -> None:  # noqa: ARG002
        self._events.append("room_connect")

    async def disconnect(self) -> None:
        self._events.append("room_disconnect")

    def leave(self, key: str, identity: str) -> None:
        self.participant_left_handler()
        self.presence.participant_left(key, identity)

    def join(self, key: str, identity: str) -> None:
        self.presence.participant_joined(key, identity)


class _Session:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    @property
    def session(self) -> object:
        return type("S", (), {"session_id": "s1"})()

    async def mark_active(self) -> None:
        self._events.append("mark_active")

    async def end(self) -> None:
        self._events.append("session_end")


class _Step:
    """A loop / seam / client double: every coroutine it is asked for is a no-op step."""

    def __init__(self, events: list[str], name: str) -> None:
        self._events = events
        self._name = name

    def __getattr__(self, attr: str) -> Any:  # noqa: ANN401
        async def _step(*_args: object) -> None:
            self._events.append(f"{self._name}.{attr}")

        return _step


class _Meter:
    def __init__(self) -> None:
        self.infra_billed: list[int] = []

    async def bill_call_infra(self, duration_s: int) -> None:
        self.infra_billed.append(duration_s)


class _Engine:
    def dispose(self) -> None: ...


def _calls_engine() -> Engine:
    engine = create_engine("sqlite://")
    _calls.metadata.create_all(engine)
    return engine


class _Harness:
    def __init__(self, *, present: list[tuple[str, str]]) -> None:
        self.events: list[str] = []
        self.clock = _Clock()
        self.timers = _Timers()
        self.ended = asyncio.Event()
        self.room = _Room(self.events, present)
        self.meter = _Meter()
        self.engine = _calls_engine()
        self.spoken: list[str] = []
        recorder = CallRecorder(
            engine=self.engine,
            call_id="call_r9204",
            conversation_id="c1",
            persona_id="p1",
            owner_id="u1",
            clock=self.clock,
        )
        self.window = CallBillingWindow(call_id="call_r9204", max_billable_s=7200, clock=self.clock)
        holder: list[AgentSession] = []
        self.guard = CallLifetimeGuard(
            call_id="call_r9204",
            delete_room=self._delete_room,
            on_ended=self.ended.set,
            speak_line=self._speak,
            floor_is_free=lambda: True,
            on_max_duration=lambda: holder[0].mark_end_reason("shutdown"),
            caller_left_grace_s=_GRACE_S,
            caller_never_joined_s=_NEVER_JOINED_S,
            max_call_s=_MAX_S,
            sleep=self.timers.sleep,
        )
        self.agent = AgentSession(
            voice_room=self.room,  # type: ignore[arg-type]
            loop=_Step(self.events, "loop"),  # type: ignore[arg-type]
            stt_seam=_Step(self.events, "stt"),  # type: ignore[arg-type]
            tts_seam=_Step(self.events, "tts"),
            session=_Session(self.events),  # type: ignore[arg-type]
            mcp_clients=[],
            livekit_url="ws://localhost:7880",
            agent_token="tok",
            ended=self.ended,
            call_recorder=recorder,
            call_record_engine=_Engine(),  # type: ignore[arg-type]
            turn_billing_meter=self.meter,  # type: ignore[arg-type]
            billing_window=self.window,
            lifetime_guard=self.guard,
        )
        holder.append(self.agent)

    async def _delete_room(self) -> None:
        self.events.append("delete_room")

    async def _speak(self, text: str) -> bool:
        self.spoken.append(text)
        return True

    async def start(self) -> asyncio.Task[None]:
        task = asyncio.create_task(self.agent.run())
        await _settle()
        assert "loop.start_pipeline" in self.events
        return task

    def row(self) -> Any:  # noqa: ANN401
        with self.engine.begin() as conn:
            return conn.execute(select(_calls)).one()


def _lifetime_tasks() -> list[asyncio.Task[object]]:
    return [
        t
        for t in asyncio.all_tasks()
        if t.get_name().startswith("voice-call-lifetime") and not t.done()
    ]


async def test_the_grace_window_after_the_caller_left_is_not_billed() -> None:
    """R9-204's billing promise: a two minute call costs two minutes.

    The caller talks for two minutes and leaves; the agent waits the 60 second
    grace window, nobody comes back, and the call ends. The bill and the stored
    duration are the 120 seconds of conversation, never the 180 seconds the
    session lived, exactly what the same call cost before the window existed.
    """
    h = _Harness(present=[_CALLER])
    task = await h.start()

    h.clock.advance(120)
    h.window.note_turn_committed()
    h.room.leave(*_CALLER)
    await _settle()
    assert not h.ended.is_set()  # the grace window is open

    h.clock.advance(_GRACE_S)
    await h.timers.fire(_GRACE_S)
    await asyncio.wait_for(task, timeout=5)

    assert h.meter.infra_billed == [120]
    row = h.row()
    assert row.duration_s == 120
    assert row.end_reason == "user_hangup"
    assert (row.ended_at - row.started_at).total_seconds() == 180
    # The normal shutdown path: the room deleted, the agent left, the session ended.
    assert h.events.index("delete_room") < h.events.index("room_disconnect")
    assert "session_end" in h.events
    assert h.spoken == []  # nobody to say goodbye to
    assert _lifetime_tasks() == []


async def test_a_rejoin_keeps_the_call_and_it_is_billed_as_before() -> None:
    """A reload: the caller drops, comes back inside the window and talks on. The
    call does not end, and the bill is the conversation, as it was before R9-204."""
    h = _Harness(present=[_CALLER])
    task = await h.start()

    h.clock.advance(100)
    h.room.leave(*_CALLER)
    h.clock.advance(20)
    h.room.join("PA_caller_reloaded", "user_1")
    await h.timers.fire(_GRACE_S)  # the cancelled window can no longer fire
    assert not h.ended.is_set()
    assert "delete_room" not in h.events

    h.clock.advance(200)
    h.window.note_turn_committed()
    h.room.leave("PA_caller_reloaded", "user_1")
    await _settle()
    h.clock.advance(_GRACE_S)
    await h.timers.fire(_GRACE_S)
    await asyncio.wait_for(task, timeout=5)

    # 100 + 20 + 200 seconds of call, the gap of the reload included as before;
    # the closing grace window is not in it.
    assert h.meter.infra_billed == [320]
    assert h.events.count("delete_room") == 1


async def test_the_time_limit_says_goodbye_and_ends_a_call_still_in_progress() -> None:
    h = _Harness(present=[_CALLER])
    task = await h.start()

    h.clock.advance(_MAX_S - 30)
    h.window.note_turn_committed()
    h.clock.advance(30)
    await h.timers.fire(_MAX_S)
    await asyncio.wait_for(task, timeout=5)

    assert h.spoken == [MAX_DURATION_CLOSING_LINE]
    assert h.events.count("delete_room") == 1
    row = h.row()
    # The house ended it, not the caller; and it is billed to the last turn, inside
    # the ceiling, exactly like any call that ends without a departure.
    assert row.end_reason == "shutdown"
    assert h.meter.infra_billed == [int(_MAX_S) - 30]
    assert _lifetime_tasks() == []


async def test_a_hangup_through_the_room_ends_the_call_and_cancels_both_timers() -> None:
    """The ordinary path is unchanged: the room ends, teardown runs, and no timer
    the guard started is left behind."""
    h = _Harness(present=[_CALLER])
    task = await h.start()
    h.room.leave(*_CALLER)
    await _settle()
    assert len(_lifetime_tasks()) == 2

    h.ended.set()
    await asyncio.wait_for(task, timeout=5)

    assert _lifetime_tasks() == []
    assert "delete_room" not in h.events


async def test_a_drained_worker_cancels_the_timers_too() -> None:
    h = _Harness(present=[_CALLER])
    task = await h.start()
    assert len(_lifetime_tasks()) == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _lifetime_tasks() == []
    assert h.row().end_reason == "shutdown"


async def test_the_guard_hears_the_room_before_the_agent_connects() -> None:
    """Room events can arrive during the handshake, so the listener is registered
    before connect, and the guard is seeded with who was already there after it."""
    h = _Harness(present=[_CALLER])
    task = await h.start()

    assert h.room.presence is h.guard
    # Seeded: the caller already in the room leaving opens the window.
    h.room.leave(*_CALLER)
    await _settle()
    assert len(_lifetime_tasks()) == 2

    h.ended.set()
    await asyncio.wait_for(task, timeout=5)


async def test_a_call_nobody_joined_ends_after_the_window_and_is_billed_as_before() -> None:
    """What a call nobody joined is billed (R9-204 follow up).

    The persona greets on connect whether or not anyone is there, and the greeting
    is a committed turn, so the billable window's end is the greeting (R9-202),
    not the moment the call ends. Before the never joined window the same call ran
    to the two hour limit; it was billed the greeting's seconds then, and it is
    billed the same seconds now that it ends after five minutes. That holds when
    the greeting committed a turn; the next test pins the case where it did not.
    """
    billed: list[list[int]] = []
    for end_after_s, fire in ((_NEVER_JOINED_S, _NEVER_JOINED_S), (_MAX_S, _MAX_S)):
        h = _Harness(present=[])
        task = await h.start()
        h.clock.advance(8)
        h.window.note_turn_committed()  # the greeting, spoken to an empty room
        h.clock.advance(end_after_s - 8)
        if fire == _MAX_S:
            # The pre-change shape: no never joined window, the time limit ends it.
            for s_, fut in h.timers.pending:
                if s_ == _NEVER_JOINED_S:
                    fut.cancel()
        await h.timers.fire(fire)
        await asyncio.wait_for(task, timeout=5)
        assert h.events.count("delete_room") == 1
        assert h.spoken == []
        assert _lifetime_tasks() == []
        billed.append(h.meter.infra_billed)
        row = h.row()
        assert row.duration_s == 8
        assert (row.ended_at - row.started_at).total_seconds() == end_after_s

    assert billed == [[8], [8]]


async def test_a_call_nobody_joined_whose_greeting_failed_is_billed_the_window() -> None:
    """The one charge R9-204 lowers: no caller, and no committed turn either.

    When the greeting fails (the model call errors, or no audio comes out) no turn
    is ever committed, so the billable window has no end of its own and the bill
    falls back to the wall clock. Before the never joined window that call ran to
    the two hour limit and was billed all of it; now it ends after five minutes
    and is billed those five minutes.
    """
    billed: list[list[int]] = []
    for end_after_s, fire in ((_NEVER_JOINED_S, _NEVER_JOINED_S), (_MAX_S, _MAX_S)):
        h = _Harness(present=[])
        task = await h.start()
        h.clock.advance(end_after_s)  # no note_turn_committed: the greeting failed
        if fire == _MAX_S:
            # The pre-change shape: no never joined window, the time limit ends it.
            for s_, fut in h.timers.pending:
                if s_ == _NEVER_JOINED_S:
                    fut.cancel()
        await h.timers.fire(fire)
        await asyncio.wait_for(task, timeout=5)
        assert h.events.count("delete_room") == 1
        assert h.spoken == []
        assert _lifetime_tasks() == []
        billed.append(h.meter.infra_billed)
        assert h.row().duration_s == end_after_s

    assert billed == [[int(_NEVER_JOINED_S)], [int(_MAX_S)]]
