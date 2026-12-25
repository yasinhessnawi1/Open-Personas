"""A step that comes due without credits waits, and runs once there are some (R9-420).

It used to be skipped. Its job was spent, so an hourly routine stayed silent for up to a day
after a top-up and a one-time task never ran at all, while the bell said that it ran.

Now the same job goes back into the queue and is tried again every few minutes. The bell says
once per stretch without credits that work is paused, and that a reminder ran only once it did.

Everything is the production code on the community engine, except the claim: that is raw
Postgres SQL, so ``_House`` marks the row by hand. ``tests/integration/test_a10_real_fire.py``
has the same story on the real chain.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from persona.errors import CreditsExhaustedError
from persona.jobs import JobRegistry, JobState
from persona.schedules import (
    RecurrenceFreq,
    RecurrenceKind,
    RecurrencePattern,
    RecurrenceRule,
    fire_idempotency_key,
    fire_payload,
)
from persona.tasks import (
    Contract,
    ContractBounds,
    Revived,
    ScheduledFire,
    TaskState,
    WaitKind,
)
from persona_api.approvals.kill_switch import KillSwitchStore
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.engine import aware_utc
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import credits as credits_t
from persona_api.db.models import jobs as jobs_t
from persona_api.db.models import notifications as notifications_t
from persona_api.db.models import personas as personas_t
from persona_api.db.models import tasks as tasks_t
from persona_api.editions.credits_policy import UnlimitedCreditsPolicy
from persona_api.jobs.executor import JobExecutor
from persona_api.jobs.queue import JobQueue, JobRecord
from persona_api.realtime.channel import UserEventChannel
from persona_api.schedules import ScheduleStore
from persona_api.services.schedule_create_service import create_user_schedule
from persona_api.services.task_control_service import pause_task, reply_to_task, resume_task
from persona_api.tasks import TaskLegPayload
from persona_api.tasks.continuation import TaskContinuation
from persona_api.tasks.handler import TASK_LEG_JOB_TYPE, register_task_leg_handler
from persona_api.tasks.scheduled_fire import (
    ReminderRanNotice,
    register_scheduled_task_fire_handler,
)
from persona_api.tasks.scheduled_task_builders import build_backing_schedule, build_backing_task
from persona_api.tasks.store import CheckpointStore, TaskStore
from persona_runtime.agentic.run import Run, RunStatus
from persona_runtime.agentic.step import Step, StepType
from sqlalchemy import insert, select, update

if TYPE_CHECKING:
    from collections.abc import Container, Iterator
    from pathlib import Path

    from persona_api.editions.credits_policy import CreditsPolicy
    from sqlalchemy import Engine

_OWNER = "user_dry"
_PERSONA = "persona_dry"
_PAUSED = "notifications.credits.paused"
_RAN = "notifications.schedule.fired"
_NOW = timedelta(minutes=1)  # what is due already
_LATER = timedelta(minutes=6)  # past the five minutes a step waits


def _ids_by_default(engine: Engine, *tables: str) -> None:
    """Postgres gives these rows an id itself. The same here, so the real writes can run."""
    with engine.begin() as conn:
        for table in tables:
            made_by = (
                conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL"
                    " ORDER BY type DESC",  # the table, then its indexes
                    (table,),
                )
                .scalars()
                .all()
            )
            conn.exec_driver_sql(f"DROP TABLE {table}")
            for sql in made_by:
                conn.exec_driver_sql(
                    sql.replace(
                        "\tid TEXT NOT NULL",
                        "\tid TEXT DEFAULT (lower(hex(randomblob(16)))) NOT NULL",
                    )
                )


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "dry.db")
    create_community_schema(eng)
    _ids_by_default(eng, "jobs", "notifications")
    ensure_owner(eng, owner_id=_OWNER, email="d@example.com")
    with eng.begin() as conn:
        conn.execute(
            insert(personas_t).values(
                id=_PERSONA, owner_id=_OWNER, yaml="identity:\n  name: Astrid\n"
            )
        )
        conn.execute(
            insert(credits_t).values(user_id=_OWNER, balance=0, allowance_period="2026-12")
        )
    yield eng
    eng.dispose()


class _Balance:
    """The cloud's rule for background work: an empty balance refuses the step."""

    def require_credits(self, *, rls_engine: Engine, user_id: str) -> int:
        with rls_engine.begin() as conn:
            balance = conn.execute(
                select(credits_t.c.balance).where(credits_t.c.user_id == user_id)
            ).scalar_one()
        if balance <= 0:
            raise CreditsExhaustedError("no credits", context={"user_id": user_id})
        return int(balance)

    def capture_up_to_idempotent(self, **_: object) -> tuple[int, int]:
        return 0, 0


class _Runner:
    """The work of a step: remembers what it was told, ends the way it is told to."""

    def __init__(self) -> None:
        self.told: list[str] = []
        self.ends = [RunStatus.COMPLETED]
        self.fails = False

    async def run(self, task: str, **_: object) -> Run:
        self.told.append(task)
        if self.fails:
            raise RuntimeError("the provider is down")
        status = self.ends.pop(0) if len(self.ends) > 1 else self.ends[0]
        at = datetime.now(UTC)
        return Run(
            persona_id=_PERSONA,
            task=task,
            status=status,
            steps=[Step(type=StepType.REASONING, content="a glass of water", tokens=10)],
            output="Time for a glass of water." if status is RunStatus.COMPLETED else None,
            started_at=at,
            finished_at=at,
        )

    def build(self, *_: object, **__: object) -> _Runner:
        return self


class _House:
    """One owner's background work, wired the way the worker wires it."""

    def __init__(self, engine: Engine, policy: CreditsPolicy | None = None) -> None:
        self.stops = KillSwitchStore(engine)
        self.engine = engine
        self.tasks = TaskStore(engine)
        self.schedules = ScheduleStore(engine)
        self.queue = JobQueue(engine)
        self.runner = _Runner()
        channel = UserEventChannel(epoch="dry")
        self._tab = channel.subscribe(_OWNER)
        registry = JobRegistry()
        register_scheduled_task_fire_handler(
            registry,
            task_store=self.tasks,
            queue=self.queue,
            schedule_store=self.schedules,
            rls_engine=engine,
            event_channel=channel,
        )
        checkpoints = CheckpointStore(engine)
        register_task_leg_handler(
            registry,
            task_store=self.tasks,
            checkpoint_store=checkpoints,
            runner_builder=self.runner,  # type: ignore[arg-type]
            continuation=TaskContinuation(
                task_store=self.tasks,
                queue=self.queue,
                checkpoint_store=checkpoints,
                schedule_store=self.schedules,
            ),
            rls_engine=engine,
            credits_policy=policy or _Balance(),  # type: ignore[arg-type]
            runnable_guard=self.stops,
            on_leg_settled=ReminderRanNotice(
                schedule_store=self.schedules, rls_engine=engine, event_channel=channel
            ).on_leg_settled,
            event_channel=channel,
        )
        self._executor = JobExecutor(
            queue=self.queue, registry=registry, rls_engine=engine, worker_id="w1"
        )

    def remind(
        self, *, key: str = "k1", one_time_at: datetime | None = None, bell: bool = True
    ) -> tuple[str, str]:
        """The calendar's door: a daily reminder, or one at ``one_time_at``."""
        made = create_user_schedule(
            self.engine,
            self.schedules,
            self.tasks,
            owner_id=_OWNER,
            pattern=RecurrencePattern(kind=RecurrenceKind.DAILY, hour=6, minute=0)
            if one_time_at is None
            else None,
            one_time_at=one_time_at,
            timezone="Europe/Oslo",
            persona_id=_PERSONA,
            subject="drink water",
            idempotency_key=key,
            now=datetime.now(UTC),
            notify_on_fire=bell,
        )
        return made.task_id, made.schedule_id

    def come_due(self, schedule_id: str, at: datetime | None = None) -> None:
        """What the scheduler queues when a reminder comes due."""
        at = at or datetime.now(UTC)
        schedule = self.schedules.get(_OWNER, schedule_id)
        self.queue.enqueue(
            type=schedule.target_job_type,
            owner_id=_OWNER,
            payload=fire_payload(schedule.id, at, schedule.payload_template),
            idempotency_key=fire_idempotency_key(schedule.id, at),
        )

    async def work(self, after: timedelta = _NOW) -> list[JobState]:
        """A worker runs every job that is due ``after`` from now, once; how each one ended."""
        until = datetime.now(UTC) + after
        ended: dict[str, JobState] = {}
        while (job := self._claim(until, but=ended)) is not None:
            ended[job.id] = await self._executor.execute(job)
        return list(ended.values())

    def _claim(self, until: datetime, *, but: Container[str] = ()) -> JobRecord | None:
        for row in self.jobs(state="queued"):
            due = aware_utc(row["scheduled_at"])
            assert due is not None
            if due > until or row["id"] in but:
                continue
            claimed = {"state": "claimed", "locked_by": "w1", "attempt": row["attempt"] + 1}
            with self.engine.begin() as conn:
                conn.execute(update(jobs_t).where(jobs_t.c.id == row["id"]).values(**claimed))
            return JobRecord.model_validate({**row, **claimed})
        return None

    def jobs(self, **where: str) -> list[dict[str, Any]]:
        query = select(jobs_t).order_by(jobs_t.c.created_at)
        for name, value in where.items():
            query = query.where(jobs_t.c[name] == value)
        with self.engine.begin() as conn:
            return [dict(row) for row in conn.execute(query).mappings()]

    def waiting_steps(self) -> list[dict[str, Any]]:
        return self.jobs(state="queued", type=TASK_LEG_JOB_TYPE)

    def bell(self) -> list[str]:
        with self.engine.begin() as conn:
            return sorted(conn.execute(select(notifications_t.c.message_key)).scalars())

    async def pings(self, kind: str) -> int:
        """How often an open tab was told about this kind of entry since the last look."""
        seen = 0
        while self._tab.qsize() > 0:
            seen += kind.encode() in await self._tab.next(timeout=0)
        return seen

    def state(self, task_id: str) -> tuple[TaskState, WaitKind | None]:
        task = self.tasks.get(_OWNER, task_id)
        return task.state, task.wait_kind

    def top_up(self, name: str = "tx1", *, at: datetime | None = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                insert(credit_transactions_t).values(
                    id=name,
                    user_id=_OWNER,
                    delta=500,
                    reason="topup",
                    created_at=at or datetime.now(UTC),
                )
            )
        self.set_credits(balance=500)

    def set_credits(self, **values: object) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(credits_t).values(**values))


@pytest.fixture
def house(engine: Engine) -> _House:
    return _House(engine)


# --- the step waits -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reminder_without_credits_waits_and_runs_after_the_top_up(house: _House) -> None:
    task_id, schedule_id = house.remind()
    house.come_due(schedule_id)

    assert await house.work() == [JobState.SUCCEEDED, JobState.QUEUED]  # the fire, its step

    assert house.runner.told == []
    assert house.bell() == [_PAUSED]  # and nothing says that it ran
    assert house.state(task_id) == (TaskState.WAITING, WaitKind.UNTIL_TIME)

    house.top_up()
    assert await house.work(timedelta(minutes=4)) == []
    assert await house.work(_LATER) == [JobState.SUCCEEDED]  # nobody pressed anything

    assert len(house.runner.told) == 1
    assert house.bell() == [_PAUSED, _RAN]
    assert house.state(task_id) == (TaskState.WAITING, WaitKind.UNTIL_TIME)  # until tomorrow


@pytest.mark.asyncio
async def test_a_one_time_task_is_not_lost(house: _House) -> None:
    due = datetime.now(UTC) + timedelta(hours=1)
    task_id, schedule_id = house.remind(one_time_at=due)
    house.come_due(schedule_id, due)
    await house.work()

    house.top_up()
    await house.work(_LATER)

    assert len(house.runner.told) == 1
    assert house.state(task_id) == (TaskState.COMPLETED, None)


@pytest.mark.asyncio
async def test_waiting_costs_no_retry_and_is_told_once(house: _House) -> None:
    """Two reminders of one person, looked at for an hour: one entry, one ping, all retries."""
    for key in ("k1", "k2"):
        house.come_due(house.remind(key=key)[1])
    await house.work()

    for _ in range(12):
        assert await house.work(_LATER) == [JobState.QUEUED, JobState.QUEUED]

    assert house.bell() == [_PAUSED]
    assert await house.pings("auto_topup") == 1
    for step in house.waiting_steps():
        assert step["attempt"] == 0
        assert "out of credits" in step["last_error"]
        assert (step["locked_by"], step["lease_expires_at"]) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("credits_came_from", ["a top-up", "the new month"])
async def test_the_next_time_without_credits_is_told_again(
    house: _House, credits_came_from: str
) -> None:
    """The month's free allowance leaves no transaction, so the month itself counts."""
    now = datetime.now(UTC)
    house.top_up("earlier", at=now - timedelta(days=3))
    house.set_credits(balance=0)
    _, schedule_id = house.remind()
    house.come_due(schedule_id, now)
    await house.work()

    if credits_came_from == "a top-up":
        house.top_up("later", at=now)
    else:
        house.set_credits(balance=300, allowance_period="2027-01")
    await house.work(_LATER)
    house.set_credits(balance=0)
    house.come_due(schedule_id, now + timedelta(days=1))
    await house.work()

    assert house.bell() == [_PAUSED, _PAUSED, _RAN]


@pytest.mark.asyncio
async def test_what_came_due_meanwhile_runs_once(house: _House) -> None:
    _, schedule_id = house.remind()
    for day in range(3):
        house.come_due(schedule_id, datetime.now(UTC) + timedelta(days=day))
        await house.work()
    assert len(house.waiting_steps()) == 1

    house.top_up()
    await house.work(_LATER)

    assert len(house.runner.told) == 1
    assert await house.pings("schedule_fired") == 1


@pytest.mark.asyncio
async def test_a_routine_whose_last_day_passed_while_it_waited_ends(house: _House) -> None:
    """The step that waited is the last one: no later day will come and carry the task on."""
    now = datetime.now(UTC)
    began = now - timedelta(days=5)
    schedule = build_backing_schedule(
        schedule_id="s1",
        owner_id=_OWNER,
        timezone="Europe/Oslo",
        recurrence=RecurrenceRule(
            freq=RecurrenceFreq.DAILY, byhour=(6,), byminute=(0,), until=now - timedelta(days=1)
        ),
        one_time_at=None,
        task_id="t1",
        now=began,
    )
    house.schedules.create(schedule, now=began)
    house.tasks.create(
        build_backing_task(
            task_id="t1",
            owner_id=_OWNER,
            persona_id=_PERSONA,
            contract=Contract(goal="drink water"),
            conversation_id=None,
            schedule_id="s1",
            now=began,
        )
    )
    house.come_due("s1", house.schedules.get(_OWNER, "s1").next_fire_at)
    await house.work()

    house.top_up()
    await house.work(_LATER)

    assert house.state("t1") == (TaskState.COMPLETED, None)


@pytest.mark.asyncio
async def test_a_bell_that_cannot_be_written_does_not_cost_the_step(
    house: _House, engine: Engine
) -> None:
    _, schedule_id = house.remind()
    house.come_due(schedule_id)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE notifications")

    assert await house.work() == [JobState.SUCCEEDED, JobState.QUEUED]
    assert house.waiting_steps()[0]["attempt"] == 0


@pytest.mark.asyncio
async def test_a_self_hosted_install_never_waits_for_credits(engine: Engine) -> None:
    house = _House(engine, UnlimitedCreditsPolicy())
    house.come_due(house.remind()[1])

    assert await house.work() == [JobState.SUCCEEDED, JobState.SUCCEEDED]
    assert house.bell() == [_RAN]


def test_only_the_worker_that_holds_a_job_can_postpone_it(house: _House) -> None:
    house.queue.enqueue(type="x", owner_id=_OWNER, payload={}, idempotency_key="x")
    job = house._claim(datetime.now(UTC) + _NOW)
    assert job is not None
    house.queue.mark_running(job_id=job.id, worker_id="w1")
    until = datetime.now(UTC) + _LATER

    held = house.queue.postpone(job_id=job.id, worker_id="w2", reason="no", until=until)

    assert held is False
    assert house.jobs()[0]["state"] == "running"


# --- a person's answer ----------------------------------------------------------------------


def _ask(house: _House, task_id: str) -> None:
    house.tasks.resume(_OWNER, task_id, now=datetime.now(UTC))
    house.tasks.begin_wait(_OWNER, task_id, WaitKind.ON_USER, now=datetime.now(UTC))


@pytest.mark.asyncio
async def test_an_answer_is_taken_in_before_its_step_waits(house: _House, engine: Engine) -> None:
    task_id, _ = house.remind()
    _ask(house, task_id)

    def _answer(words: str) -> bool:
        task = house.tasks.get(_OWNER, task_id)
        return reply_to_task(engine, _OWNER, task, words, now=datetime.now(UTC)).changed

    assert _answer("Two glasses, please.") is True
    assert await house.work() == [JobState.QUEUED]

    assert house.state(task_id) == (TaskState.ACTIVE, None)  # the question is closed
    assert _answer("Three!") is False  # refused, not dropped in silence

    house.top_up()
    await house.work(_LATER)
    assert len(house.runner.told) == 1
    assert "Two glasses, please." in house.runner.told[0]


@pytest.mark.asyncio
async def test_a_reminder_that_comes_due_adds_no_step_beside_a_waiting_answer(
    house: _House, engine: Engine
) -> None:
    """Two steps from the same notes: one would be thrown away, and it could be the answer.
    The answer's step has a key of its own because an older step had spent the first one, and
    a day later that older one is archived and its key is free again."""
    task_id, schedule_id = house.remind()
    _ask(house, task_id)
    old = Revived(reason="you pressed Resume", revived_at=datetime.now(UTC))
    with engine.begin() as conn:
        conn.execute(
            insert(jobs_t).values(
                id="older",
                type=TASK_LEG_JOB_TYPE,
                owner_id=_OWNER,
                payload=json.loads(
                    TaskLegPayload(
                        task_id=task_id, predecessor_seq=None, trigger=old
                    ).model_dump_json()
                ),
                idempotency_key=f"task:{task_id}:after:init",
                state="succeeded",
            )
        )
    task = house.tasks.get(_OWNER, task_id)
    reply_to_task(engine, _OWNER, task, "Two glasses, please.", now=datetime.now(UTC))
    await house.work()
    with engine.begin() as conn:
        conn.execute(jobs_t.delete().where(jobs_t.c.id == "older"))

    house.come_due(schedule_id)
    await house.work()

    assert [step["payload"]["trigger"]["kind"] for step in house.waiting_steps()] == ["user_reply"]


@pytest.mark.asyncio
@pytest.mark.parametrize("the_step_goes_back", ["after the answer is queued", "before it is"])
async def test_an_answer_given_while_a_worker_holds_the_step_leaves_one_step(
    house: _House, engine: Engine, monkeypatch: pytest.MonkeyPatch, the_step_goes_back: str
) -> None:
    """The worker holds the reminder's step to look at the credits. The answer cannot retire a
    held step, and both started from the same notes: one would be thrown away, and paid for."""
    task_id, schedule_id = house.remind()
    _ask(house, task_id)
    house.come_due(schedule_id)
    fire = house._claim(datetime.now(UTC) + _NOW)
    assert fire is not None
    await house._executor.execute(fire)
    step = house._claim(datetime.now(UTC) + _NOW)
    assert step is not None

    def _answer() -> None:
        task = house.tasks.get(_OWNER, task_id)
        reply_to_task(engine, _OWNER, task, "Two glasses, please.", now=datetime.now(UTC))

    if the_step_goes_back == "before it is":
        enqueue = JobQueue.enqueue
        house.queue.mark_running(job_id=step.id, worker_id="w1")

        def _just_before(self: JobQueue, **kwargs: Any) -> object:  # noqa: ANN401
            house.queue.postpone(
                job_id=step.id,
                worker_id="w1",
                reason="out of credits",
                until=datetime.now(UTC) + _LATER,
                gives_way_to="user_reply",
            )
            return enqueue(self, **kwargs)

        monkeypatch.setattr(JobQueue, "enqueue", _just_before)
        _answer()
    else:
        postpone = JobQueue.postpone

        def _just_after(self: JobQueue, **kwargs: Any) -> bool:  # noqa: ANN401
            _answer()
            return postpone(self, **kwargs)

        monkeypatch.setattr(JobQueue, "postpone", _just_after)
        await house._executor.execute(step)

    assert [s["payload"]["trigger"]["kind"] for s in house.waiting_steps()] == ["user_reply"]


@pytest.mark.asyncio
async def test_an_answer_does_not_retire_what_its_own_step_queued(
    house: _House, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process that queued the answer stalls. Its step runs meanwhile, and leaves a step
    for tomorrow behind: the second look must not take that one for an older step."""
    task_id, _ = house.remind()
    _ask(house, task_id)
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    enqueue = JobQueue.enqueue

    def _runs_at_once(self: JobQueue, **kwargs: Any) -> object:  # noqa: ANN401
        queued = enqueue(self, **kwargs)
        follow_up = TaskLegPayload(
            task_id=task_id,
            predecessor_seq=0,
            trigger=ScheduledFire(schedule_id=f"self:{task_id}", fire_time=tomorrow),
        )
        enqueue(
            self,
            type=TASK_LEG_JOB_TYPE,
            owner_id=_OWNER,
            payload=follow_up.model_dump(mode="json"),
            idempotency_key=f"task:{task_id}:after:0",
            scheduled_at=tomorrow,
        )
        return queued

    monkeypatch.setattr(JobQueue, "enqueue", _runs_at_once)
    task = house.tasks.get(_OWNER, task_id)
    reply_to_task(engine, _OWNER, task, "Two glasses, please.", now=datetime.now(UTC))

    kinds = {step["payload"]["trigger"]["kind"] for step in house.waiting_steps()}
    assert kinds == {"user_reply", "scheduled_fire"}


# --- a pause while a step waits ---------------------------------------------------------------


class _Pause:
    """The three ways to stop background work, each with the way to lift it."""

    def __init__(self, house: _House, which: str) -> None:
        self._house, self._which = house, which

    def press(self, task_id: str) -> None:
        now, stops = datetime.now(UTC), self._house.stops
        if self._which == "the task":
            task = self._house.tasks.get(_OWNER, task_id)
            assert pause_task(self._house.engine, _OWNER, task, now=now).changed
        elif self._which == "everything":
            stops.pause_owner(_OWNER, actor="user", now=now)
        else:
            stops.suspend_persona(_OWNER, _PERSONA, now=now)

    def lift(self, task_id: str) -> None:
        now, stops = datetime.now(UTC), self._house.stops
        if self._which == "the task":
            task = self._house.tasks.get(_OWNER, task_id)
            assert resume_task(self._house.engine, _OWNER, task, now=now).changed
        elif self._which == "everything":
            stops.resume_owner(_OWNER, now=now)
        else:
            stops.resume_persona(_OWNER, _PERSONA, now=now)


@pytest.fixture(params=["the task", "everything", "the persona"])
def pause(house: _House, request: pytest.FixtureRequest) -> _Pause:
    return _Pause(house, request.param)


@pytest.mark.asyncio
async def test_a_one_time_task_paused_while_it_waits_runs_after_the_pause(
    house: _House, pause: _Pause
) -> None:
    """Its time has passed, so nothing would ever have started it again."""
    due = datetime.now(UTC) + timedelta(hours=1)
    task_id, schedule_id = house.remind(one_time_at=due)
    house.come_due(schedule_id, due)
    await house.work()

    pause.press(task_id)
    house.top_up()
    assert await house.work(_LATER) == [JobState.QUEUED]  # nothing runs under the pause
    assert house.runner.told == []

    pause.lift(task_id)
    await house.work(_LATER)
    assert len(house.runner.told) == 1
    assert house.state(task_id) == (TaskState.COMPLETED, None)


@pytest.mark.asyncio
async def test_an_answer_given_before_the_pause_is_not_lost(
    house: _House, engine: Engine, pause: _Pause
) -> None:
    """The answer is written only in its own step."""
    task_id, _ = house.remind()
    _ask(house, task_id)
    task = house.tasks.get(_OWNER, task_id)
    assert reply_to_task(
        engine, _OWNER, task, "Two glasses, please.", now=datetime.now(UTC)
    ).changed

    pause.press(task_id)
    house.top_up()
    assert await house.work() == [JobState.QUEUED]
    assert house.state(task_id) == (TaskState.ACTIVE, None)  # taken in, the question is closed
    assert house.runner.told == []

    pause.lift(task_id)
    await house.work(_LATER)
    (told,) = house.runner.told
    assert "Two glasses, please." in told


@pytest.mark.asyncio
async def test_resume_lets_the_answer_go_on_at_once(house: _House, engine: Engine) -> None:
    """Resume queues a step for an active task. Beside the answer's own it would be a second."""
    house.top_up()
    task_id, _ = house.remind()
    _ask(house, task_id)
    task = house.tasks.get(_OWNER, task_id)
    reply_to_task(engine, _OWNER, task, "Two glasses, please.", now=datetime.now(UTC))
    the_task = _Pause(house, "the task")
    the_task.press(task_id)
    await house.work()

    the_task.lift(task_id)

    assert [step["payload"]["trigger"]["kind"] for step in house.waiting_steps()] == ["user_reply"]
    assert await house.work() == [JobState.SUCCEEDED]


@pytest.mark.asyncio
async def test_a_routine_paused_while_it_waits_goes_on_with_its_next_time(
    house: _House, pause: _Pause
) -> None:
    """A later time will come, so the one it missed is not made up for."""
    task_id, schedule_id = house.remind()
    house.come_due(schedule_id)
    await house.work()

    pause.press(task_id)
    assert await house.work(_LATER) == [JobState.SUCCEEDED]

    assert (house.runner.told, house.waiting_steps()) == ([], [])


# --- "ran" is said by a step that ran -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["the task is paused", "its last day has passed", "it fails"])
async def test_the_bell_never_says_that_a_step_ran_when_it_did_not(house: _House, why: str) -> None:
    house.top_up()
    task_id, schedule_id = house.remind()
    if why == "the task is paused":
        house.tasks.pause(_OWNER, task_id, now=datetime.now(UTC))
    elif why == "its last day has passed":
        past = ContractBounds(deadline=datetime.now(UTC) - timedelta(days=1))
        contract = house.tasks.get(_OWNER, task_id).contract.model_copy(update={"bounds": past})
        with house.engine.begin() as conn:
            conn.execute(update(tasks_t).values(contract_json=contract.model_dump(mode="json")))
    else:
        house.runner.fails = True
    house.come_due(schedule_id)

    await house.work()

    assert _RAN not in house.bell()


@pytest.mark.asyncio
async def test_work_of_several_steps_is_announced_once(house: _House) -> None:
    house.top_up()
    house.runner.ends = [RunStatus.MAX_STEPS_REACHED, RunStatus.COMPLETED]
    house.come_due(house.remind()[1])

    await house.work()

    assert len(house.runner.told) == 2
    assert await house.pings("schedule_fired") == 1


@pytest.mark.asyncio
async def test_a_reminder_with_its_bell_turned_off_stays_quiet(house: _House) -> None:
    house.top_up()
    house.come_due(house.remind(bell=False)[1])

    await house.work()

    assert len(house.runner.told) == 1
    assert house.bell() == []
