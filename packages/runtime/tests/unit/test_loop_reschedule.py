"""A schedule change said in chat, through real turns: the question, then the yes.

Only the interpreter's reading of the sentence is scripted. The loop, the schedule parser, the
re-echo and the pending proposal between the two turns are the real ones.
"""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING

import pytest
from _fakes import ScriptedBackend, ScriptedRound  # type: ignore[import-not-found]
from persona.schedules import RecurrenceRule
from persona.schema.conversation import Conversation
from persona.tasks import Contract, Task, TaskState
from persona_runtime.task_origination import (
    RescheduleIntent,
    RescheduleResolution,
    RescheduleResolutionKind,
)
from test_loop_side_call_pricing import _loop  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona.tasks import TaskSummary
    from persona_runtime.agentic.events import RunEvent
    from persona_runtime.loop import ConversationLoop

pytestmark = pytest.mark.asyncio

_TASK_ID = "task-brief"
_CREATED = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)


class _Reader:
    """One live task, so the change has something to resolve to."""

    def list_active(self) -> list[Task]:
        return [
            Task(
                id=_TASK_ID,
                owner_id="user-1",
                persona_id="astrid",
                contract=Contract(goal="the morning brief"),
                state=TaskState.ACTIVE,
                created_at=_CREATED,
                updated_at=_CREATED,
            )
        ]


class _Interpreter:
    """Reads every message as this one change to the live task."""

    def __init__(self, change: str | datetime) -> None:
        self._intent = (
            RescheduleIntent(task_id=_TASK_ID, recurrence_rrule=change)
            if isinstance(change, str)
            else RescheduleIntent(task_id=_TASK_ID, one_time_at=change)
        )

    async def interpret(
        self,
        message: str,  # noqa: ARG002
        active_tasks: Sequence[TaskSummary],  # noqa: ARG002
    ) -> RescheduleResolution:
        return RescheduleResolution(kind=RescheduleResolutionKind.RESOLVED, intent=self._intent)


class _Zones:
    """The host's answer to "which zone is a change of this task read in"."""

    def __init__(self, zone: str) -> None:
        self._zone = zone
        self.asked: list[str] = []

    def __call__(self, task_id: str) -> str:
        self.asked.append(task_id)
        return self._zone


def _change_loop(change: str | datetime, zones: _Zones) -> ConversationLoop:
    return _loop(  # type: ignore[no-any-return]
        ScriptedBackend([ScriptedRound(text="an ordinary answer, never wanted here")]),
        task_reader_provider=_Reader,
        reschedule_interpreter=_Interpreter(change),
        schedule_timezone_provider=zones,
    )


def _conversation() -> Conversation:
    return Conversation(conversation_id="c1", persona_id="astrid", messages=[])


async def _turn(
    loop: ConversationLoop, conversation: Conversation, message: str
) -> tuple[str, list[RunEvent]]:
    events: list[RunEvent] = []

    async def on_event(event: RunEvent) -> None:
        events.append(event)

    text = "".join([c.delta or "" async for c in loop.turn(conversation, message, on_event)])
    return text, events


def _loop_time(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    class _Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return now.astimezone(tz)

    monkeypatch.setattr("persona_runtime.loop.datetime", _Clock)


_PASSED = "That time has already passed, so nothing has changed. Ask me again with a later time."


async def test_moving_it_to_one_moment_asks_with_the_persons_own_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _loop_time(monkeypatch, datetime(2026, 7, 6, 12, 0, tzinfo=UTC))
    at_nine = datetime(2026, 7, 7, 9, 0)  # noqa: DTZ001 - said without a zone, on purpose
    loop = _change_loop(at_nine, _Zones("Europe/Oslo"))
    conversation = _conversation()

    question, _ = await _turn(loop, conversation, "move it to tomorrow at 9")
    assert "once, on Tuesday 07 July at 09:00 your time · Europe/Oslo" in question

    answer, confirmed = await _turn(loop, conversation, "yes")
    [change] = [e for e in confirmed if e.type == "task_rescheduled"]
    assert datetime.fromisoformat(change.data["one_time_at"]) == datetime(2026, 7, 7, 7, tzinfo=UTC)
    assert "I've moved it" in answer


async def test_a_moment_that_has_passed_is_refused_and_nothing_waits_for_a_yes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _loop_time(monkeypatch, datetime(2026, 7, 6, 12, 0, tzinfo=UTC))
    loop = _change_loop(datetime(2026, 7, 5, 9, 0, tzinfo=UTC), _Zones("Europe/Oslo"))
    conversation = _conversation()

    answer, events = await _turn(loop, conversation, "move it to yesterday at 9")

    assert answer == _PASSED
    assert conversation.messages[-1].content == _PASSED
    assert "reschedule_proposal" not in conversation.messages[-1].metadata
    assert [e for e in events if e.type == "task_rescheduled"] == []


async def test_a_number_of_runs_is_refused_for_a_task_that_is_set_up() -> None:
    # The runs are counted from the day the task was made: they were used up, and none came.
    loop = _change_loop("FREQ=HOURLY;INTERVAL=2;COUNT=5", _Zones("Europe/Oslo"))
    conversation = _conversation()

    answer, events = await _turn(loop, conversation, "make it every 2 hours, 5 times")

    assert answer == (
        "I can't limit a task that is already set up to a number of runs, so nothing has "
        "changed. Ask me again with an end date instead."
    )
    assert "reschedule_proposal" not in conversation.messages[-1].metadata
    assert [e for e in events if e.type == "task_rescheduled"] == []


async def test_a_yes_that_comes_after_the_moment_changes_nothing_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _loop_time(monkeypatch, datetime(2026, 7, 6, 12, 0, tzinfo=UTC))
    loop = _change_loop(datetime(2026, 7, 6, 13, 0, tzinfo=UTC), _Zones("Europe/Oslo"))
    conversation = _conversation()
    question, _ = await _turn(loop, conversation, "move it to 3 pm")
    assert question.endswith("Apply that?")

    _loop_time(monkeypatch, datetime(2026, 7, 6, 13, 0, 1, tzinfo=UTC))
    answer, confirmed = await _turn(loop, conversation, "yes")

    assert answer == _PASSED
    assert [e for e in confirmed if e.type == "task_rescheduled"] == []


async def test_a_change_is_read_in_the_zone_of_that_task_and_the_question_names_it() -> None:
    """R9-422: the zone the user is told is the zone the confirmed change is booked in."""
    zones = _Zones("America/New_York")
    loop = _change_loop("FREQ=DAILY;BYHOUR=9;BYMINUTE=0", zones)
    conversation = _conversation()

    question, asked = await _turn(loop, conversation, "move it to 9")

    assert "every day at 09:00 your time · America/New_York" in question
    assert question.endswith("Apply that?")
    assert [e for e in asked if e.type == "task_rescheduled"] == []

    _, confirmed = await _turn(loop, conversation, "yes")

    [change] = [e for e in confirmed if e.type == "task_rescheduled"]
    assert change.data["task_id"] == _TASK_ID
    assert change.data["timezone"] == "America/New_York"
    assert zones.asked == [_TASK_ID]


async def test_make_it_every_2_hours_is_asked_back_and_a_yes_carries_it() -> None:
    """R9-424: this turn broke off with an error, because the rule was read again uncorrected."""
    loop = _change_loop("FREQ=HOURLY;INTERVAL=2", _Zones("Europe/Oslo"))
    conversation = _conversation()

    question, _ = await _turn(loop, conversation, "make it every 2 hours")

    assert 'For "the morning brief". When: every 2 hours, around the clock' in question
    assert question.endswith("Apply that?")

    _, confirmed = await _turn(loop, conversation, "yes")

    [change] = [e for e in confirmed if e.type == "task_rescheduled"]
    stored = RecurrenceRule.from_rrule_string(change.data["recurrence_rrule"])
    assert stored.byhour == tuple(range(0, 24, 2))
