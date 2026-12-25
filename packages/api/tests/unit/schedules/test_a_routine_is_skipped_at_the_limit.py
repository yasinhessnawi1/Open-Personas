"""At the limit for background work a routine is skipped, and the calendar says why (R9-094).

The production tick, stores, gate and calendar history on the community engine. Only the
leader lock is replaced: it is a Postgres advisory lock. ``tests/integration/
test_scheduler_tick.py`` has the same on Postgres, with two owners behind row level security.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from _community_ids import ids_by_default
from persona.schedules import (
    RecurrenceFreq,
    RecurrenceKind,
    RecurrencePattern,
    RecurrenceRule,
    Schedule,
)
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import jobs as jobs_t
from persona_api.db.models import personas as personas_t
from persona_api.db.models import schedules as schedules_t
from persona_api.initiative.handler import INITIATIVE_SCAN_JOB_TYPE
from persona_api.schedules import SchedulerTick, ScheduleStore
from persona_api.services.background_limit import BACKGROUND_LIMIT, BackgroundGate, always_open
from persona_api.services.occurrences_service import _fire_history
from persona_api.services.schedule_create_service import create_user_schedule
from persona_api.tasks.scheduled_fire import TASK_SCHEDULED_FIRE_JOB_TYPE
from persona_api.tasks.store import TaskStore
from sqlalchemy import insert, select, update

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona_api.services.background_limit import MayStart
    from sqlalchemy import Engine

_OWNER = "user_limit"
_OTHER = "user_other"


class _Leads:
    def try_become_leader(self) -> bool:
        return True


class _Clock:
    """Two people with routines, and the tick that makes them fire."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.schedules = ScheduleStore(engine)
        self.now = datetime.now(UTC)
        self.made_at = self.now - timedelta(days=1)
        self.due = self.now - timedelta(seconds=30)
        self._made = 0

    def spend(self, amount: int) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                insert(credit_transactions_t).values(
                    id="tx1",
                    user_id=_OWNER,
                    delta=-amount,
                    reason="synthesis:estimate_static",
                    created_at=self.now,
                )
            )

    def book(self, owner: str = _OWNER, *, once: bool = False, due: datetime | None = None) -> str:
        """The calendar's door, made due: a daily routine, or a booking for one time."""
        self._made += 1
        made = create_user_schedule(
            self.engine,
            self.schedules,
            TaskStore(self.engine),
            owner_id=owner,
            pattern=None
            if once
            else RecurrencePattern(kind=RecurrenceKind.DAILY, hour=6, minute=0),
            one_time_at=self.due if once else None,
            timezone="Europe/Oslo",
            persona_id=f"persona_{owner}",
            subject="drink water",
            idempotency_key=f"k{self._made}",
            now=self.made_at,
        )
        self._make_due(made.schedule_id, due or self.due)
        return made.schedule_id

    def daily_look(self) -> str:
        """The hidden schedule of a persona that speaks first."""
        self.schedules.create(
            Schedule(
                id="look",
                owner_id=_OWNER,
                timezone="Europe/Oslo",
                recurrence=RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(7,), byminute=(0,)),
                target_job_type=INITIATIVE_SCAN_JOB_TYPE,
                payload_template={"persona_id": f"persona_{_OWNER}"},
                created_at=self.made_at,
                updated_at=self.made_at,
            ),
            now=self.made_at,
        )
        self._make_due("look", self.due)
        return "look"

    def _make_due(self, schedule_id: str, due: datetime) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(schedules_t).where(schedules_t.c.id == schedule_id).values(next_fire_at=due)
            )

    def tick(self, may_start: MayStart | None = None) -> int:
        return SchedulerTick(
            dispatch_engine=self.engine,
            rls_engine=self.engine,
            leader=_Leads(),  # type: ignore[arg-type]
            background_may_start=may_start or BackgroundGate(self.engine).may_start,
        ).run_once(now=self.now)

    def jobs(self, owner: str = _OWNER) -> list[str]:
        with self.engine.begin() as conn:
            return sorted(
                conn.execute(select(jobs_t.c.type).where(jobs_t.c.owner_id == owner)).scalars()
            )

    def history(self) -> dict[str, str]:
        """What the calendar shows for each schedule of the owner."""
        events = _fire_history(
            self.engine,
            _OWNER,
            from_=self.now - timedelta(days=2),
            to=self.now + timedelta(days=1),
            cap=50,
        )
        return {event.schedule_id: event.status for event in events}


@pytest.fixture
def clock(tmp_path: Path) -> Iterator[_Clock]:
    engine = make_community_engine(tmp_path / "tick.db")
    create_community_schema(engine)
    ids_by_default(engine, "jobs", "notifications")
    for owner in (_OWNER, _OTHER):
        ensure_owner(engine, owner_id=owner, email=f"{owner}@example.com")
        with engine.begin() as conn:
            conn.execute(
                insert(personas_t).values(
                    id=f"persona_{owner}", owner_id=owner, yaml="identity:\n  name: Astrid\n"
                )
            )
    yield _Clock(engine)
    engine.dispose()


def test_a_due_routine_is_skipped_and_its_next_time_stays(clock: _Clock) -> None:
    clock.spend(150)
    routine = clock.book()

    assert clock.tick() == 0

    assert clock.jobs() == []
    assert clock.history() == {routine: "skipped"}
    after = clock.schedules.get(_OWNER, routine)
    assert after.next_fire_at is not None
    assert after.next_fire_at > clock.now
    assert (after.enabled, after.paused, after.fire_count) == (True, False, 0)
    assert clock.tick() == 0, "it is not due any more, so it does not fill the next batch"


def test_a_booking_the_daily_look_and_somebody_else_are_not_skipped(clock: _Clock) -> None:
    """The look asks the gate in its own handler: here it would mark every day as skipped."""
    clock.spend(150)
    booking = clock.book(once=True)
    look = clock.daily_look()
    clock.book(_OTHER)

    assert clock.tick() == 3

    assert clock.jobs() == [INITIATIVE_SCAN_JOB_TYPE, TASK_SCHEDULED_FIRE_JOB_TYPE]
    assert clock.jobs(_OTHER) == [TASK_SCHEDULED_FIRE_JOB_TYPE]
    assert clock.history() == {booking: "ran", look: "ran"}


def test_three_routines_due_just_below_the_limit_all_start(clock: _Clock) -> None:
    clock.spend(149)
    for _ in range(3):
        clock.book()
    assert clock.tick() == 3
    assert clock.jobs() == [TASK_SCHEDULED_FIRE_JOB_TYPE] * 3


def test_without_the_limit_the_routine_runs(clock: _Clock) -> None:
    clock.spend(900)
    routine = clock.book()
    assert clock.tick(always_open) == 1
    assert clock.history() == {routine: "ran"}


def test_a_gate_that_throws_does_not_stop_somebody_elses_routine(clock: _Clock) -> None:
    broken = clock.book()
    clock.book(_OTHER)

    def may_start(owner_id: str) -> bool:
        if owner_id == _OWNER:
            raise RuntimeError("the gate is broken")
        return True

    assert clock.tick(may_start) == 1

    assert clock.jobs(_OTHER) == [TASK_SCHEDULED_FIRE_JOB_TYPE]
    assert clock.jobs() == []
    assert clock.schedules.get(_OWNER, broken).next_fire_at == clock.due, "tried again next time"


def test_a_routine_nobody_was_there_for_is_missed_and_not_skipped(clock: _Clock) -> None:
    clock.spend(150)
    routine = clock.book(due=clock.now - timedelta(hours=9))
    clock.tick()
    assert clock.history() == {routine: "missed"}


def test_a_skip_that_meets_an_edit_keeps_its_reason(clock: _Clock) -> None:
    routine = clock.book()
    claimed = clock.schedules.get(_OWNER, routine)
    clock.schedules.skip_fire(
        _OWNER,
        routine,
        missed_fire_time=clock.due,
        next_fire_at=clock.now + timedelta(days=1),
        now=clock.now,
        expected_revision=claimed.revision - 1,  # somebody saved the schedule meanwhile
        reason=BACKGROUND_LIMIT,
    )
    assert clock.history() == {routine: "skipped"}
