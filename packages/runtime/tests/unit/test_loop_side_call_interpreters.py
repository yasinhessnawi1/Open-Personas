"""The steering, reschedule and amendment calls are priced with the turn (R9-317).

The companion of ``test_loop_side_call_pricing.py`` for the three interpreters that sit
behind a live task or a pending proposal: each is wrapped in the loop's side-call scope,
so its model call is priced with the turn whether the gate it feeds answers the turn
(the provisional figure, ``_price_unanswered_turn``) or the turn falls through to an
ordinary answer (the write-back figure). A model call that answered and was then
followed by an exception in the interpreter is still priced: the provider billed it.

Driven through a REAL :class:`ConversationLoop`; the interpreters are scripted, their
model is the metered stand-in from the companion file.
"""

# Test doubles keep the loose signatures of the protocols they stand in for.
# ruff: noqa: ARG002
from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.backends.multi_model import MultiModelChatBackend
from persona.schedules import RecurrenceFreq, RecurrenceRule
from persona.schema.conversation import Conversation, ConversationMessage
from persona.tasks import Contract, CostLedger, Task, TaskState
from persona_runtime.task_origination import (
    ContractDraft,
    ParsedSchedule,
    RescheduleResolution,
    RescheduleResolutionKind,
    SteeringIntent,
    SteeringVerb,
)
from test_loop_per_round_pricing import _Member  # type: ignore[import-not-found]
from test_loop_side_call_pricing import (  # type: ignore[import-not-found]
    _logs,
    _loop,
    _MeteredSideModel,
    _Recognizer,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona.tasks import TaskSummary
    from persona_runtime.loop import ConversationLoop

pytestmark = pytest.mark.asyncio

_TASK_ID = "task-fare"


def _live_task() -> Task:
    created = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
    return Task(
        id=_TASK_ID,
        owner_id="user-1",
        persona_id="astrid",
        contract=Contract(goal="the daily fare check"),
        state=TaskState.ACTIVE,
        head_checkpoint_seq=1,
        ledger=CostLedger(),
        created_at=created,
        updated_at=created,
    )


class _Reader:
    """One live task, so the steering and reschedule gates have something to resolve."""

    def list_active(self) -> list[Task]:
        return [_live_task()]


class _Steering:
    def __init__(self, model: _MeteredSideModel, intent: SteeringIntent | None) -> None:
        self._model = model
        self._intent = intent

    async def interpret(
        self, message: str, active_tasks: Sequence[TaskSummary]
    ) -> SteeringIntent | None:
        await self._model.chat([])
        return self._intent


class _Reschedule:
    def __init__(self, model: _MeteredSideModel, resolution: RescheduleResolution) -> None:
        self._model = model
        self._resolution = resolution

    async def interpret(
        self, message: str, active_tasks: Sequence[TaskSummary]
    ) -> RescheduleResolution:
        await self._model.chat([])
        return self._resolution


class _Amendment:
    """Makes its model call, then answers ``None`` (no amendment) or raises."""

    def __init__(self, model: _MeteredSideModel, *, fail: bool = False) -> None:
        self._model = model
        self._fail = fail

    async def interpret(self, reply: str, draft: ContractDraft) -> ContractDraft | None:
        await self._model.chat([])
        if self._fail:
            msg = "the reply could not be parsed"
            raise ValueError(msg)
        return None


def _answer() -> MultiModelChatBackend:
    """The ordinary answer: 20.0 cents at ``vendor/dear``."""
    return MultiModelChatBackend([_Member("dear", ["text"])])


def _pending_proposal(*, clarify_spent: bool = False) -> Conversation:
    """A conversation whose last assistant turn proposed a task (this turn replies to it)."""
    draft = ContractDraft(
        goal="track the fares every morning",
        schedule=ParsedSchedule(
            recurrence=RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(7,)),
            timezone="Europe/Oslo",
            human_terms="every day at 07:00 your time",
        ),
    )
    metadata = {"contract_proposal": draft.model_dump_json()}
    if clarify_spent:
        metadata["contract_clarify_asked"] = "true"
    now = datetime.now(UTC)
    return Conversation(
        conversation_id="c1",
        persona_id="astrid",
        messages=[
            ConversationMessage(role="user", content="watch the fares", created_at=now),
            ConversationMessage(
                role="assistant", content="Shall I?", created_at=now, metadata=metadata
            ),
        ],
    )


async def _turn(loop: ConversationLoop, message: str, conversation: Conversation) -> None:
    _ = [chunk async for chunk in loop.turn(conversation, message)]


def _empty() -> Conversation:
    return Conversation(conversation_id="c1", persona_id="astrid", messages=[])


# ----- steering -----------------------------------------------------------------------


async def test_a_steering_cancel_the_gate_answers_carries_its_call() -> None:
    """A cancel asks for confirmation and ends the turn, with no TurnLog: the call is
    paid for, so the provisional figure carries it."""
    side = _MeteredSideModel()
    loop = _loop(
        _answer(),
        steering_interpreter=_Steering(
            side, SteeringIntent(verb=SteeringVerb.CANCEL, task_id=_TASK_ID)
        ),
        task_reader_provider=_Reader,
    )

    await _turn(loop, "cancel the fare check", _empty())

    assert side.calls == 1
    assert _logs(loop) == []
    assert loop.last_turn_cost_cents == pytest.approx(2.0)
    assert loop.last_turn_cost_basis == "estimate_static"


async def test_a_steering_call_that_falls_through_is_priced_with_the_answer() -> None:
    side = _MeteredSideModel()
    loop = _loop(
        _answer(), steering_interpreter=_Steering(side, None), task_reader_provider=_Reader
    )

    await _turn(loop, "pause, what is the capital of Norway?", _empty())

    assert side.calls == 1
    [log] = _logs(loop)
    assert loop.last_turn_cost_cents == pytest.approx(22.0)
    assert log.cost_cents == pytest.approx(22.0)


# ----- reschedule ---------------------------------------------------------------------


async def test_an_ambiguous_reschedule_the_gate_answers_carries_its_call() -> None:
    side = _MeteredSideModel()
    ambiguous = RescheduleResolution(
        kind=RescheduleResolutionKind.AMBIGUOUS, candidate_goals=("the fares", "the news")
    )
    loop = _loop(
        _answer(), reschedule_interpreter=_Reschedule(side, ambiguous), task_reader_provider=_Reader
    )

    await _turn(loop, "move it to 9", _empty())

    assert side.calls == 1
    assert _logs(loop) == []
    assert loop.last_turn_cost_cents == pytest.approx(2.0)


async def test_a_reschedule_call_that_falls_through_is_priced_with_the_answer() -> None:
    side = _MeteredSideModel()
    missed = RescheduleResolution(kind=RescheduleResolutionKind.NOT_FOUND)
    loop = _loop(
        _answer(), reschedule_interpreter=_Reschedule(side, missed), task_reader_provider=_Reader
    )

    await _turn(loop, "move it to 9", _empty())

    assert side.calls == 1
    [log] = _logs(loop)
    assert loop.last_turn_cost_cents == pytest.approx(22.0)
    assert log.cost_cents == pytest.approx(22.0)


# ----- amendment ----------------------------------------------------------------------


async def test_an_amendment_call_before_the_clarify_is_carried_by_the_turn() -> None:
    """No interpretable amendment: the gate asks its one clarify and ends the turn."""
    side = _MeteredSideModel()
    loop = _loop(
        _answer(),
        standing_recognizer=_Recognizer(side),
        amendment_interpreter=_Amendment(side),
    )

    await _turn(loop, "hmm, not sure", _pending_proposal())

    assert side.calls == 1  # the amendment only: a pending proposal skips the recognizer
    assert _logs(loop) == []
    assert loop.last_turn_cost_cents == pytest.approx(2.0)


async def test_an_amendment_call_that_falls_through_is_priced_with_the_answer() -> None:
    """The clarify is spent, so the proposal lapses and the turn is answered."""
    side = _MeteredSideModel()
    loop = _loop(
        _answer(),
        standing_recognizer=_Recognizer(side),
        amendment_interpreter=_Amendment(side),
    )

    await _turn(loop, "hmm, not sure", _pending_proposal(clarify_spent=True))

    assert side.calls == 1
    [log] = _logs(loop)
    assert loop.last_turn_cost_cents == pytest.approx(22.0)
    assert log.cost_cents == pytest.approx(22.0)


async def test_an_amendment_that_raises_after_its_call_still_pays_for_the_call() -> None:
    """The interpreter's model answered (and was billed), then the interpreter raised. The
    loop degrades to the clarify; the call is still priced with the turn."""
    side = _MeteredSideModel()
    loop = _loop(
        _answer(),
        standing_recognizer=_Recognizer(side),
        amendment_interpreter=_Amendment(side, fail=True),
    )

    await _turn(loop, "hmm, not sure", _pending_proposal())

    assert side.calls == 1
    assert _logs(loop) == []
    assert loop.last_turn_cost_cents == pytest.approx(2.0)
