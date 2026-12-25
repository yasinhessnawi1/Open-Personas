"""A schedule change said in chat, through real turns: the question, then the yes.

Only the interpreter's reading of the sentence is scripted. The loop, the schedule parser, the
re-echo and the pending proposal between the two turns are the real ones.
"""

from __future__ import annotations

from datetime import UTC, datetime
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

    def __init__(self, rrule: str) -> None:
        self._intent = RescheduleIntent(task_id=_TASK_ID, recurrence_rrule=rrule)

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


def _change_loop(rrule: str, zones: _Zones) -> ConversationLoop:
    return _loop(  # type: ignore[no-any-return]
        ScriptedBackend([ScriptedRound(text="an ordinary answer, never wanted here")]),
        task_reader_provider=_Reader,
        reschedule_interpreter=_Interpreter(rrule),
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
