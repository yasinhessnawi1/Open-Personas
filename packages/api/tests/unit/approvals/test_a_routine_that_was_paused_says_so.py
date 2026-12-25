"""A routine that stops by itself tells the person, and stops coming due (R9-423).

Two things pause a task without anyone pressing Pause: it reached its spending limit, or an
approval nobody answered expired. A routine made in the calendar has no conversation, so the
message about the limit was dropped, and in both cases its schedule went on firing.

Driven on the community engine: the real gate the worker builds, enforcer, sweep, stores and
message writer. Only the memory behind the message and A0's enqueue are stand-ins.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from persona.approvals import ActionProposal, ProposalStatus
from persona.schedules import RecurrenceFreq, RecurrenceRule
from persona.tasks import Contract, ContractBounds, Task, TaskState, WaitKind
from persona.tools import ActionCategory
from persona_api.approvals import ApprovalStore, ApprovalSweeper, ApprovalSweepRunner
from persona_api.approvals.budget import BudgetEnforcer, ExtensionOutcome
from persona_api.background import worker_root
from persona_api.config import Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import messages as messages_t
from persona_api.db.models import personas as personas_t
from persona_api.db.models import tasks as tasks_t
from persona_api.jobs.queue import JobQueue
from persona_api.schedules import ScheduleStore
from persona_api.services.origination_adapters import OriginatorApprovalNotifier
from persona_api.tasks.hold import TaskHold
from persona_api.tasks.scheduled_task_builders import build_backing_schedule, build_backing_task
from persona_api.tasks.store import TaskStore
from sqlalchemy import insert, select, update

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
_OWNER = "user_cap"
_PERSONA = "persona_cap"
_CAP = 100_000  # ten dollars in the ledger's unit


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "cap.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="c@example.com")
    with eng.begin() as conn:
        conn.execute(
            insert(personas_t).values(
                id=_PERSONA, owner_id=_OWNER, yaml="identity:\n  name: Astrid\n"
            )
        )
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def queued(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The steps queued, by the kind of what woke them."""
    kinds: list[str] = []

    def _enqueue(self: JobQueue, **kwargs: Any) -> None:  # noqa: ANN401, ARG001
        kinds.append(kwargs["payload"]["trigger"]["kind"])

    monkeypatch.setattr(JobQueue, "enqueue", _enqueue)
    return kinds


def _routine(engine: Engine, *, spent: int = _CAP) -> Task:
    """A daily routine from the calendar, in the middle of a step, with ``spent`` on it."""
    ScheduleStore(engine).create(
        build_backing_schedule(
            schedule_id="s1",
            owner_id=_OWNER,
            timezone="Europe/Oslo",
            recurrence=RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(9,), byminute=(0,)),
            one_time_at=None,
            task_id="t1",
            now=_NOW,
        ),
        now=_NOW,
    )
    tasks = TaskStore(engine)
    tasks.create(
        build_backing_task(
            task_id="t1",
            owner_id=_OWNER,
            persona_id=_PERSONA,
            contract=Contract(
                goal="read the news", bounds=ContractBounds(total_budget_micros=_CAP)
            ),
            conversation_id=None,
            schedule_id="s1",
            now=_NOW,
        )
    )
    tasks.resume(_OWNER, "t1", now=_NOW)
    with engine.begin() as conn:
        conn.execute(update(tasks_t).values(ledger_model_micros=spent))
    return tasks.get(_OWNER, "t1")


def _paused(engine: Engine) -> tuple[bool, bool]:
    """Whether the task is paused, and whether its schedule is."""
    return (
        TaskStore(engine).get(_OWNER, "t1").paused,
        ScheduleStore(engine).get(_OWNER, "s1").paused,
    )


def _messages(engine: Engine) -> list[str]:
    with engine.begin() as conn:
        return list(conn.execute(select(messages_t.c.content)).scalars())


@pytest.mark.asyncio
async def test_a_routine_at_its_limit_writes_to_the_person_and_stops_coming_due(
    engine: Engine, tmp_path: Path, queued: list[str]
) -> None:
    task = _routine(engine)
    gate, _ = worker_root._build_budget_gate(  # noqa: SLF001
        rls_engine=engine,
        task_store=TaskStore(engine),
        memory_backend=MagicMock(),
        edition=Edition.community,
        audit_root=tmp_path,
        audit_logger=None,
        live_sessions=None,
        channels=None,
        emit_task_updated=lambda *_: None,
    )

    assert await gate(_OWNER, task, _NOW) is True

    assert _paused(engine) == (True, True)
    (told,) = _messages(engine)
    assert told.startswith("I've reached the budget you set for this task.")

    enforcer = BudgetEnforcer(engine=engine, tasks=TaskStore(engine), queue=JobQueue(engine))
    raised = enforcer.extend(_OWNER, "t1", 20_000, now=_NOW)

    assert raised.outcome is ExtensionOutcome.APPLIED
    assert _paused(engine) == (False, False)
    assert ScheduleStore(engine).get(_OWNER, "s1").next_fire_at is not None
    assert queued == ["revived"]


def test_a_limit_raised_while_the_pause_is_being_written_leaves_the_schedule_on(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Raise cap lands after the task is paused and before its schedule is."""
    task = _routine(engine)
    enforcer = BudgetEnforcer(engine=engine, tasks=TaskStore(engine), queue=JobQueue(engine))
    pause = ScheduleStore.pause

    def _raised_first(self: ScheduleStore, *args: Any, **kwargs: Any) -> object:  # noqa: ANN401
        raised = enforcer.extend(_OWNER, "t1", 20_000, now=_NOW)
        assert raised.outcome is ExtensionOutcome.APPLIED
        return pause(self, *args, **kwargs)

    monkeypatch.setattr(ScheduleStore, "pause", _raised_first)

    enforcer.enforce(_OWNER, task, now=_NOW)

    assert _paused(engine) == (False, False)
    assert ScheduleStore(engine).get(_OWNER, "s1").next_fire_at is not None


def test_a_routine_below_its_limit_is_left_alone(engine: Engine) -> None:
    task = _routine(engine, spent=_CAP // 2)
    enforcer = BudgetEnforcer(engine=engine, tasks=TaskStore(engine), queue=JobQueue(engine))

    assert enforcer.enforce(_OWNER, task, now=_NOW) is False
    assert _paused(engine) == (False, False)


def test_a_limit_that_cannot_be_read_still_pauses_the_schedule(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plain pause an answer saved at the limit falls back to."""
    task = _routine(engine)

    def _fails(*_: object, **__: object) -> bool:
        raise RuntimeError("audit is down")

    monkeypatch.setattr(BudgetEnforcer, "enforce", _fails)

    TaskHold(engine)._pause_at_the_cap(_OWNER, task, now=_NOW)  # noqa: SLF001

    assert _paused(engine) == (True, True)


@pytest.mark.asyncio
async def test_a_routine_whose_approval_expired_says_that_it_is_paused(engine: Engine) -> None:
    _routine(engine, spent=0)
    tasks, approvals = TaskStore(engine), ApprovalStore(engine)
    tasks.begin_wait(_OWNER, "t1", WaitKind.ON_USER, now=_NOW)
    approvals.create_proposal(
        ActionProposal(
            proposal_id="p1",
            owner_id=_OWNER,
            task_id="t1",
            persona_id=_PERSONA,
            categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
            tool_name="send_email",
            arguments={},
            description="Email the news to Kari",
            created_at=_NOW,
        )
    )
    leader = MagicMock()
    leader.try_become_leader.return_value = True
    runner = ApprovalSweepRunner(
        sweeper=ApprovalSweeper(
            dispatch_engine=engine, approvals=approvals, tasks=tasks, rls_engine=engine
        ),
        leader=leader,
        notifier=OriginatorApprovalNotifier(
            rls_engine=engine, episodic=MagicMock(), edition=Edition.community, tasks=tasks
        ),
    )

    await runner.run_once(now=_NOW + timedelta(hours=73))

    assert approvals.get_proposal(_OWNER, "p1").status is ProposalStatus.EXPIRED
    assert _paused(engine) == (True, True)
    assert tasks.get(_OWNER, "t1").state is TaskState.WAITING
    assert _messages(engine) == [
        "The request to email the news to Kari expired, so I didn't do it, and the task is "
        "paused. You can start it again on the task page."
    ]
