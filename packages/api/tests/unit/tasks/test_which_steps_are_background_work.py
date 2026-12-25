"""A step nobody asked for at that moment is booked as background work (R9-094).

Routines, event watches and tasks a persona started by itself used to share one ledger reason
with the work a person asked for, so nothing could say what background work costs.

Each case runs the production step handler on a real task and a real schedule on the
community engine, and reads what the ledger was told.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from persona.schedules import (
    RecurrenceFreq,
    RecurrenceKind,
    RecurrencePattern,
    RecurrenceRule,
    Schedule,
)
from persona.tasks import (
    AutoRetry,
    Contract,
    EventFire,
    ResumeTrigger,
    Revived,
    ScheduledFire,
    TaskKind,
    UserDispatch,
    UserReply,
)
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.db.models import schedules as schedules_t
from persona_api.schedules import ScheduleStore
from persona_api.services import task_control_service
from persona_api.services.schedule_create_service import create_user_schedule
from persona_api.tasks import CheckpointStore, TaskLegHandler, TaskLegPayload, TaskStore
from persona_api.tasks.scheduled_task_builders import build_backing_task
from persona_runtime.agentic.run import Run, RunStatus, StepUsage
from persona_runtime.agentic.step import Step, StepType
from sqlalchemy import insert, update

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_OWNER = "user_steps"
_PERSONA = "persona_steps"
_NOW = datetime.now(UTC)
_FIRE = ScheduledFire(schedule_id="s1", fire_time=_NOW)
_ASKED_FOR = "task_leg:actual_openrouter"
_BACKGROUND = "task_leg_background:actual_openrouter"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "steps.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="s@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    yield eng
    eng.dispose()


class _Ledger:
    """Metered, with credits left; keeps what it was told to book."""

    def __init__(self) -> None:
        self.booked: list[tuple[str, str]] = []

    def require_credits(self, **_: object) -> int:
        return 100

    def capture_up_to_idempotent(
        self, *, reason: str, billing_key: str, **_: object
    ) -> tuple[int, int]:
        self.booked.append((reason, billing_key))
        return 1, 99


class _Runner:
    def build(self, *_: object, **__: object) -> _Runner:
        return self

    async def run(self, task: str, *, on_step_usage: object = None, **_: object) -> Run:
        assert callable(on_step_usage)
        await on_step_usage(
            StepUsage(
                step=0,
                provider="openrouter",
                model="some/model",
                prompt_tokens=10,
                completion_tokens=10,
                cost_usd=0.01,
            )
        )
        return Run(
            persona_id=_PERSONA,
            task=task,
            status=RunStatus.COMPLETED,
            steps=[Step(type=StepType.FINAL, content="done", tokens=10)],
            output="done",
            started_at=_NOW,
            finished_at=_NOW,
        )


class _Queue:
    """Takes the first step of a retried task; the test runs it itself."""

    def count_spent_attempts(self, **_: object) -> int:
        return 0

    def enqueue(self, **_: object) -> None:
        return None


class _House:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.tasks = TaskStore(engine)
        self.schedules = ScheduleStore(engine)
        self.ledger = _Ledger()

    def book(self, *, every_day: bool) -> str:
        """The calendar's door: a daily routine, or one time."""
        return create_user_schedule(
            self.engine,
            self.schedules,
            self.tasks,
            owner_id=_OWNER,
            pattern=RecurrencePattern(kind=RecurrenceKind.DAILY, hour=6, minute=0)
            if every_day
            else None,
            one_time_at=None if every_day else _NOW + timedelta(days=1),
            timezone="Europe/Oslo",
            persona_id=_PERSONA,
            subject="read the news",
            idempotency_key="k1",
            now=_NOW,
        ).task_id

    def make(self, kind: TaskKind) -> str:
        """A task without a schedule, as the other doors make it."""
        task = build_backing_task(
            task_id="t1",
            owner_id=_OWNER,
            persona_id=_PERSONA,
            contract=Contract(goal="read the news"),
            conversation_id=None,
            schedule_id=None,
            now=_NOW,
            kind=kind,
        )
        self.tasks.create(task)
        self.tasks.start(_OWNER, task.id, now=_NOW)
        return task.id

    def booked_before(self, task_id: str) -> str:
        """A booking for one time as it was stored before kinds were told apart."""
        schedule = Schedule(
            id=f"sched_{task_id}",
            owner_id=_OWNER,
            timezone="Europe/Oslo",
            one_time_at=_NOW + timedelta(days=1),
            target_job_type="task_scheduled_fire",
            created_at=_NOW,
            updated_at=_NOW,
        )
        self.schedules.create(schedule, now=_NOW)
        task = build_backing_task(
            task_id=task_id,
            owner_id=_OWNER,
            persona_id=_PERSONA,
            contract=Contract(goal="read the news"),
            conversation_id=None,
            schedule_id=schedule.id,
            now=_NOW,
            kind=TaskKind.STANDING,
        )
        self.tasks.create(task)
        return task.id

    async def step(self, task_id: str, trigger: ResumeTrigger, *, seq: int = 0) -> list[str]:
        """Run step ``seq`` of the task; the reasons it was booked under."""
        self.ledger.booked.clear()
        handler = TaskLegHandler(
            task_store=self.tasks,
            checkpoint_store=CheckpointStore(self.engine),
            runner_builder=_Runner(),  # type: ignore[arg-type]
            credits_policy=self.ledger,  # type: ignore[arg-type]
            rls_engine=self.engine,
        )
        await handler.handle(
            TaskLegPayload(
                task_id=task_id, predecessor_seq=seq - 1 if seq else None, trigger=trigger
            ),
            SimpleNamespace(owner_id=_OWNER, meter=lambda **_: None),  # type: ignore[arg-type]
        )
        # The key that keeps one step from being charged twice is the same for both reasons.
        assert {key for _, key in self.ledger.booked} == {f"{task_id}:leg:{seq}"}
        return [reason for reason, _ in self.ledger.booked]


@pytest.fixture
def house(engine: Engine) -> _House:
    return _House(engine)


@pytest.mark.asyncio
async def test_a_routines_step_is_background_work(house: _House) -> None:
    assert await house.step(house.book(every_day=True), _FIRE) == [_BACKGROUND]


@pytest.mark.asyncio
async def test_a_booking_for_one_time_is_work_the_person_asked_for(house: _House) -> None:
    task_id = house.book(every_day=False)

    assert await house.step(task_id, _FIRE) == [_ASKED_FOR]
    assert house.tasks.get(_OWNER, task_id).kind is TaskKind.AD_HOC  # the One-off label


@pytest.mark.asyncio
async def test_a_booking_edited_into_a_routine_is_background_work(house: _House) -> None:
    task_id = house.book(every_day=False)
    schedule_id = house.tasks.get(_OWNER, task_id).schedule_id
    assert schedule_id is not None
    daily = RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(6,), byminute=(0,))
    house.schedules.edit(
        house.schedules.get(_OWNER, schedule_id).model_copy(
            update={"recurrence": daily, "one_time_at": None}
        ),
        now=_NOW,
    )

    assert await house.step(task_id, _FIRE) == [_BACKGROUND]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "trigger", "booked"),
    [
        (TaskKind.STANDING, _FIRE, _BACKGROUND),  # a persona started it by itself
        (
            TaskKind.STANDING,
            EventFire(
                trigger_id="w1",
                event_kind="connector_message_received",
                event_id="e1",
                fired_at=_NOW,
                human="an email arrives",
            ),
            _BACKGROUND,
        ),
        (TaskKind.STANDING, AutoRetry(cause="timeout", retried_at=_NOW), _BACKGROUND),
        (TaskKind.STANDING, UserReply(reply="yes, go on"), _ASKED_FOR),
        (TaskKind.STANDING, Revived(reason="resumed", revived_at=_NOW), _ASKED_FOR),
        (TaskKind.STANDING, UserDispatch(dispatched_at=_NOW), _ASKED_FOR),
        (TaskKind.AD_HOC, UserDispatch(dispatched_at=_NOW), _ASKED_FOR),
        (TaskKind.AD_HOC, _FIRE, _ASKED_FOR),  # its next step, or a confirmed suggestion
    ],
    ids=lambda value: getattr(value, "kind", None) or str(value),
)
async def test_what_set_the_step_going_decides(
    house: _House, kind: TaskKind, trigger: ResumeTrigger, booked: str
) -> None:
    assert await house.step(house.make(kind), trigger) == [booked]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_id", "booked"),
    [("task_mine", _ASKED_FOR), ("itask_n1", _BACKGROUND)],
    ids=["a booking of the person", "a task the persona started"],
)
async def test_a_one_time_task_from_before_kinds_were_told_apart(
    house: _House, task_id: str, booked: str
) -> None:
    """Both are stored as standing with a one-time schedule; only one was asked for."""
    assert await house.step(house.booked_before(task_id), _FIRE) == [booked]


@pytest.mark.asyncio
async def test_every_step_of_a_retried_routine_is_work_the_person_asked_for(
    house: _House,
) -> None:
    """The second step is set going by the task itself, like one of a persona's own."""
    failed = house.make(TaskKind.STANDING)
    outcome = task_control_service.retry_task(
        house.engine,
        _OWNER,
        house.tasks.fail(_OWNER, failed, now=_NOW),
        now=_NOW,
        queue=_Queue(),  # type: ignore[arg-type]
    )
    assert outcome.successor is not None
    retried = outcome.successor.id
    itself = ScheduledFire(schedule_id=f"self:{retried}", fire_time=_NOW)

    assert await house.step(retried, UserDispatch(dispatched_at=_NOW)) == [_ASKED_FOR]
    assert await house.step(retried, itself, seq=1) == [_ASKED_FOR]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("every_day", "booked"), [(False, _ASKED_FOR), (True, _BACKGROUND)], ids=["booking", "routine"]
)
async def test_a_schedule_that_cannot_be_read_does_not_cost_the_charge(
    house: _House, every_day: bool, booked: str
) -> None:
    task_id = house.book(every_day=every_day)
    with house.engine.begin() as conn:
        conn.execute(update(schedules_t).values(timezone="Nowhere/Land"))

    assert await house.step(task_id, _FIRE) == [booked]
