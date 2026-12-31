"""A step nobody asked for waits for the next month once background work used its share (R9-094).

The same job goes back into the queue, so nothing of it is lost. It waits once: when it wakes it
runs, whatever the new month has used by then. What a person asked for never waits for this.

The same house as the wait for credits, with the real limit over real ledger rows.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from persona.jobs import JobState
from persona.tasks import EventFire, ResumeTrigger, Revived, TaskState, WaitKind
from persona_api.config import APIConfig
from persona_api.db.engine import aware_utc
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import jobs as jobs_t
from persona_api.db.models import subscription as subscription_t
from persona_api.events import build_event_dispatcher
from persona_api.jobs.queue import HELD_PRIORITY
from persona_api.services.background_limit import (
    CATCH_UP_WITHIN,
    STRANDED_REASON,
    BackgroundGate,
    choose_background_limit,
    month_window,
)
from persona_api.services.task_control_service import resume_task
from persona_api.tasks import TaskLegPayload
from persona_api.tasks.continuation import TaskContinuation
from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
from persona_api.tasks.live_legs import held_leg_until
from sqlalchemy import insert, update

from .test_a_step_waits_for_credits import (
    _LATER,
    _OWNER,
    _House,
    engine,  # noqa: F401 - the fixture
)

if TYPE_CHECKING:
    from sqlalchemy import Engine

_PAUSED = "notifications.backgroundLimit.paused"
_RAN = "notifications.schedule.fired"
_NEXT_MONTH = timedelta(days=33)
_NOW = datetime.now(UTC)
_EMAIL = EventFire(
    trigger_id="w1",
    event_kind="connector_message_received",
    event_id="e1",
    fired_at=_NOW,
    human="an email arrives",
)


def _use_up_the_month(house: _House) -> None:
    """Half of the free month's 300 credits, spent by memory."""
    with house.engine.begin() as conn:
        conn.execute(
            insert(credit_transactions_t).values(
                id="memory",
                user_id=_OWNER,
                delta=-150,
                reason="synthesis:estimate_static",
                created_at=datetime.now(UTC),
            )
        )


@pytest.fixture
def house(engine: Engine) -> _House:  # noqa: F811 - the fixture
    """An owner with credits left, whose background work used its share of this month."""
    house = _House(engine, held_until=BackgroundGate(engine).held_until)
    house.top_up()
    _use_up_the_month(house)
    return house


async def _held_routine(house: _House) -> str:
    task_id, schedule_id = house.remind()
    house.come_due(schedule_id)
    assert await house.work() == [JobState.SUCCEEDED, JobState.QUEUED]  # the fire, its step
    return task_id


def _queue_step(house: _House, task_id: str, trigger: ResumeTrigger) -> None:
    house.queue.enqueue(
        type=TASK_LEG_JOB_TYPE,
        owner_id=_OWNER,
        payload=TaskLegPayload(task_id=task_id, predecessor_seq=None, trigger=trigger).model_dump(
            mode="json"
        ),
        idempotency_key=f"task:{task_id}:after:init",
    )


@pytest.mark.asyncio
async def test_a_routine_waits_for_the_next_month_and_then_runs(house: _House) -> None:
    task_id = await _held_routine(house)

    assert house.runner.told == []
    assert house.bell() == [_PAUSED]
    assert house.state(task_id) == (TaskState.WAITING, WaitKind.UNTIL_TIME)
    (step,) = house.waiting_steps()
    assert (step["priority"], step["attempt"]) == (HELD_PRIORITY, 0)
    month_end = month_window(None, now=datetime.now(UTC)).end
    due = aware_utc(step["scheduled_at"])
    assert due is not None
    assert month_end + timedelta(hours=2) <= due <= month_end + CATCH_UP_WITHIN

    # Still over the limit: a step that waited is not asked a second time.
    assert await house.work(_NEXT_MONTH) == [JobState.SUCCEEDED]
    assert len(house.runner.told) == 1
    assert house.bell() == [_PAUSED, _RAN]


@pytest.mark.asyncio
async def test_a_step_that_waited_and_finds_no_credits_goes_on_after_the_top_up(
    house: _House,
) -> None:
    """The month's credits can come hours after the date. The wait for them forgets nothing."""
    await _held_routine(house)
    house.set_credits(balance=0)
    assert await house.work(_NEXT_MONTH) == [JobState.QUEUED]
    assert house.waiting_steps()[0]["priority"] == HELD_PRIORITY

    house.set_credits(balance=300)
    assert await house.work(_LATER) == [JobState.SUCCEEDED]
    assert len(house.runner.told) == 1


@pytest.mark.asyncio
async def test_a_worker_that_dies_while_it_puts_the_step_back_changes_nothing(
    house: _House,
) -> None:
    """The task waits already and the job is as it was: the next worker ends in the same place."""
    task_id = await _held_routine(house)
    due = house.waiting_steps()[0]["scheduled_at"]
    with house.engine.begin() as conn:
        conn.execute(
            update(jobs_t)
            .where(jobs_t.c.type == TASK_LEG_JOB_TYPE)
            .values(priority=0, scheduled_at=datetime.now(UTC))
        )

    assert await house.work() == [JobState.QUEUED]

    assert house.waiting_steps()[0]["scheduled_at"] == due
    assert house.state(task_id) == (TaskState.WAITING, WaitKind.UNTIL_TIME)
    assert house.bell() == [_PAUSED]


@pytest.mark.asyncio
async def test_a_routine_that_comes_due_again_meanwhile_adds_no_second_step(house: _House) -> None:
    task_id = await _held_routine(house)
    schedule_id = house.tasks.get(_OWNER, task_id).schedule_id
    assert schedule_id is not None
    house.come_due(schedule_id, datetime.now(UTC) + timedelta(days=1))
    await house.work()

    assert len(house.waiting_steps()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trigger",
    [
        _EMAIL,
        Revived(reason=STRANDED_REASON, revived_at=_NOW),
    ],
    ids=["an event", "the sweep put it back"],
)
async def test_what_set_the_step_going_is_kept_while_it_waits(
    house: _House, trigger: ResumeTrigger
) -> None:
    task_id, _ = house.remind()
    house.tasks.resume(_OWNER, task_id, now=_NOW)  # being worked on, as after a crash
    _queue_step(house, task_id, trigger)

    assert await house.work() == [JobState.QUEUED]

    assert house.state(task_id) == (TaskState.WAITING, WaitKind.UNTIL_TIME)
    assert house.waiting_steps()[0]["payload"]["trigger"] == trigger.model_dump(mode="json")


@pytest.mark.asyncio
async def test_what_the_person_asked_for_runs(house: _House) -> None:
    once, schedule_id = house.remind(key="k2", one_time_at=_NOW + timedelta(days=1))
    house.come_due(schedule_id, _NOW + timedelta(days=1))
    resumed, _ = house.remind()
    house.tasks.resume(_OWNER, resumed, now=_NOW)
    _queue_step(house, resumed, Revived(reason="you pressed Resume", revived_at=_NOW))

    await house.work()

    assert len(house.runner.told) == 2
    assert house.state(once) == (TaskState.COMPLETED, None)
    assert _PAUSED not in house.bell()


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["the person", "the sweep"])
async def test_resume_lets_the_step_in_the_queue_run_and_keeps_its_trigger(
    house: _House, who: str
) -> None:
    """The queued step has the key the Resume needs, so the Resume adds none of its own."""
    task_id, _ = house.remind()
    house.tasks.resume(_OWNER, task_id, now=_NOW)
    _queue_step(house, task_id, _EMAIL)
    if who == "the person":
        house.tasks.pause(_OWNER, task_id, now=_NOW)
        task = house.tasks.get(_OWNER, task_id)
        assert resume_task(house.engine, _OWNER, task, now=_NOW).changed
    else:
        TaskContinuation(task_store=house.tasks, queue=house.queue).resume(
            _OWNER, task_id, Revived(reason=STRANDED_REASON, revived_at=_NOW), now=_NOW
        )
    (step,) = house.waiting_steps()
    assert step["payload"]["trigger"]["kind"] == "event_fire"

    ran = who == "the person"
    assert await house.work() == [JobState.SUCCEEDED if ran else JobState.QUEUED]
    assert len(house.runner.told) == ran


@pytest.mark.asyncio
async def test_resume_starts_a_step_that_was_held_for_the_month(house: _House) -> None:
    task_id = await _held_routine(house)
    house.tasks.pause(_OWNER, task_id, now=_NOW)
    now = datetime.now(UTC)

    assert resume_task(house.engine, _OWNER, house.tasks.get(_OWNER, task_id), now=now).changed

    assert held_leg_until(house.engine, _OWNER, task_id, now=now - timedelta(minutes=1)) is None
    assert await house.work() == [JobState.SUCCEEDED]
    assert len(house.runner.told) == 1


@pytest.mark.asyncio
async def test_resume_leaves_a_later_step_its_time(house: _House) -> None:
    """A step that looks again in some hours was not held: the Resume does not bring it on."""
    task_id = await _held_routine(house)
    later = datetime.now(UTC) + timedelta(hours=4)
    with house.engine.begin() as conn:
        conn.execute(
            update(jobs_t)
            .where(jobs_t.c.type == TASK_LEG_JOB_TYPE)
            .values(priority=0, scheduled_at=later)
        )
    house.tasks.pause(_OWNER, task_id, now=_NOW)
    resume_task(house.engine, _OWNER, house.tasks.get(_OWNER, task_id), now=_NOW)

    assert aware_utc(house.waiting_steps()[0]["scheduled_at"]) == later


@pytest.mark.asyncio
async def test_the_wait_for_the_month_is_told_only_while_it_lasts(house: _House) -> None:
    """After the month a step can wait for credits, or for the end of a pause."""
    task_id = await _held_routine(house)

    def _told() -> bool:
        now = datetime.now(UTC)
        return held_leg_until(house.engine, _OWNER, task_id, now=now) is not None

    assert _told() is True
    watches = build_event_dispatcher(rls_engine=house.engine, config=APIConfig())
    assert watches._has_waiting_step(_OWNER, task_id) is True  # noqa: SLF001
    assert watches._has_waiting_step(_OWNER, "another") is False  # noqa: SLF001
    house.set_credits(balance=0)
    await house.work(_NEXT_MONTH)
    assert "out of credits" in house.waiting_steps()[0]["last_error"]
    assert _told() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["the switch", "an upgrade"])
async def test_a_limit_lifted_while_a_step_was_being_held_does_not_leave_it_waiting(
    engine: Engine,  # noqa: F811 - the fixture
    how: str,
) -> None:
    """The step asked, the limit was lifted and what waited was started, then the step was
    held. Nothing would start it, and the routine's next steps are dropped while it waits."""
    gate = BackgroundGate(engine).held_until
    asked: list[datetime | None] = []

    def _lifted_meanwhile(owner_id: str, work_id: str) -> datetime | None:
        until = gate(owner_id, work_id)
        # What is due within hours keeps its time, so on the last evening of a month the real
        # time would not show whether the step was started.
        asked.append(until and until + CATCH_UP_WITHIN)
        if len(asked) == 1 and how == "the switch":
            choose_background_limit(engine, user_id=_OWNER, now=datetime.now(UTC), enabled=False)
        elif len(asked) == 1:
            with engine.begin() as conn:
                conn.execute(
                    insert(subscription_t).values(user_id=_OWNER, plan_code="plus", status="active")
                )
        return asked[-1]

    house = _House(engine, held_until=_lifted_meanwhile)
    house.top_up()
    _use_up_the_month(house)
    await _held_routine(house)

    assert (asked[0] is None, asked[1:]) == (False, [None])
    assert await house.work() == [JobState.SUCCEEDED]
    assert len(house.runner.told) == 1


@pytest.mark.asyncio
async def test_released_work_no_longer_says_that_it_waits(house: _House) -> None:
    task_id = await _held_routine(house)
    now = datetime.now(UTC)
    house.queue.release_held(_OWNER, now=now)
    before = now - timedelta(seconds=1)
    assert held_leg_until(house.engine, _OWNER, task_id, now=before) is None


@pytest.mark.asyncio
async def test_without_a_limit_a_routine_runs(engine: Engine) -> None:  # noqa: F811 - the fixture
    """The flag off, and every self-hosted install: nothing is asked."""
    house = _House(engine)
    house.top_up()
    _use_up_the_month(house)
    house.come_due(house.remind()[1])

    assert await house.work() == [JobState.SUCCEEDED, JobState.SUCCEEDED]


@pytest.mark.asyncio
async def test_a_raised_limit_starts_what_waits_and_not_what_is_due_soon(house: _House) -> None:
    for key in ("k1", "k2"):
        house.come_due(house.remind(key=key)[1])
    await house.work()
    now = datetime.now(UTC)

    a_year = now + timedelta(days=365)
    assert house.queue.release_held(_OWNER, now=now, due_after=a_year) == 0
    assert house.queue.release_held("somebody_else", now=now) == 0
    assert house.queue.release_held(_OWNER, now=now) == 2

    due = sorted(aware_utc(step["scheduled_at"]) or now for step in house.waiting_steps())
    assert due == [now, now + timedelta(seconds=20)]
    assert await house.work() == [JobState.SUCCEEDED, JobState.SUCCEEDED]
    assert len(house.runner.told) == 2
