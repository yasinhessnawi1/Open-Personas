"""An approval answered while no worker runs task legs says the task carries on later (R9-358).

A "yes" to a pending approval, in the web chat or on the inbox card, runs the approved action
in the api process and queues the task's next leg. With no worker running, the approval
showed as done and the task then stood still without a word. D-ORCH-1: the approval is never
refused or delayed; the action runs and the leg is queued exactly as before (a worker that
comes back picks it up). Only afterwards is the shared presence check asked, and when no live
worker runs ``task_leg`` the resolver's note says so. A check that fails says nothing extra.

Driven through the real resolver, the real task store, hold and continuation on the
community engine; A0's enqueue is recorded rather than inserted (it is Postgres-only).
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger
from persona.approvals import (
    ActionProposal,
    LexiconReplyInterpreter,
    ProposalStatus,
)
from persona.jobs.worker_presence import SEEN_RECENTLY_SQL
from persona.tasks import (
    CheckpointKind,
    Contract,
    ContractBounds,
    Task,
    TaskCheckpoint,
    TaskState,
    WaitKind,
    checkpoint_id,
)
from persona.tools import ActionCategory
from persona_api.approvals import ApprovalResolver, ExecutedAction, InboxDecision
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.jobs.queue import JobQueue
from persona_api.services import task_control_service
from persona_api.services.worker_gate import (
    APPROVAL_DONE_NO_LIVE_WORKER,
    DECLINE_KEPT_NO_LIVE_WORKER,
    queued_leg_gate,
)
from persona_api.tasks.continuation import TaskContinuation
from persona_api.tasks.hold import APPROVAL_HELD_WHILE_PAUSED, TaskHold
from persona_api.tasks.store import CheckpointStore, TaskStore
from sqlalchemy import insert
from sqlalchemy.exc import OperationalError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from persona_api.approvals.resolver import ResolutionOutcome
    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
_OWNER = "user_noworker"
_PERSONA = "persona_noworker"
_QUEUED = ["task:t1:after:1 user_reply"]


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "noworker.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="n@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    yield eng
    eng.dispose()


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The legs queued, as ``"{key} {trigger kind}"`` (A0's enqueue is Postgres-only)."""
    keys: list[str] = []

    def _enqueue(self: JobQueue, **kwargs: object) -> None:  # noqa: ARG001
        trigger = dict(kwargs["payload"])["trigger"]  # type: ignore[call-overload]
        keys.append(f"{kwargs['idempotency_key']} {trigger['kind']}")

    monkeypatch.setattr(JobQueue, "enqueue", _enqueue)
    return keys


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


def _waiting_on_an_approval(engine: Engine) -> TaskStore:
    """A leg proposed an action and parked: the task waits on the user's answer."""
    store = TaskStore(engine)
    store.create(
        Task(
            id="t1",
            owner_id=_OWNER,
            persona_id=_PERSONA,
            contract=Contract(
                goal="pay the deposit", bounds=ContractBounds(total_budget_micros=50_000)
            ),
            state=TaskState.WAITING,
            wait_kind=WaitKind.ON_USER,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    task = store.get(_OWNER, "t1")
    CheckpointStore(engine).append(
        task,
        TaskCheckpoint(
            task_id="t1",
            leg_id=checkpoint_id("t1", CheckpointKind.LEG, 0),
            checkpoint_seq=0,
            progress_conclusions=("drafted the receipt email",),
            next_step="send the receipt once approved",
            updated_at=_NOW,
        ),
        spend={},
        now=_NOW,
    )
    return store


class _Approvals:
    """The approval store's surface the resolver uses, for one pending proposal."""

    def __init__(self) -> None:
        self.proposal = ActionProposal(
            proposal_id="p1",
            owner_id=_OWNER,
            task_id="t1",
            persona_id=_PERSONA,
            categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
            tool_name="send_email",
            arguments={"to": "landlord@example.com"},
            description="Email the landlord the deposit receipt",
            created_at=_NOW,
        )

    def get_proposal(self, owner_id: str, proposal_id: str) -> ActionProposal:  # noqa: ARG002
        return self.proposal

    def list_decisions(self, owner_id: str, proposal_id: str) -> list[object]:  # noqa: ARG002
        return []

    def record_decision(self, owner_id: str, decision: object) -> None:  # noqa: ARG002
        return None

    def transition_proposal(
        self,
        owner_id: str,  # noqa: ARG002
        proposal_id: str,  # noqa: ARG002
        *,
        expected: ProposalStatus | frozenset[ProposalStatus],
        new: ProposalStatus,
        now: datetime,  # noqa: ARG002
        version: int | None = None,  # noqa: ARG002
    ) -> ActionProposal | None:
        allowed = expected if isinstance(expected, frozenset) else frozenset({expected})
        if self.proposal.status not in allowed:
            return None
        self.proposal = self.proposal.model_copy(update={"status": new})
        return self.proposal


class _Executor:
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, tool_name: str, arguments: Mapping[str, Any]) -> ExecutedAction:  # noqa: ARG002
        self.calls += 1
        return ExecutedAction(summary="sent")


class _Unused:
    """The notifier: an approve or a deny never asks the user anything back."""


class _Gate:
    """A stand-in for the presence check: counts its calls, answers as told."""

    def __init__(self, answer: str | None = None, error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.calls = 0

    def __call__(self) -> str | None:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.answer


def _resolver(
    engine: Engine, executor: _Executor, gate: Callable[[], str | None] | None
) -> ApprovalResolver:
    tasks = TaskStore(engine)
    checkpoints = CheckpointStore(engine)
    return ApprovalResolver(
        approvals=_Approvals(),  # type: ignore[arg-type]
        tasks=tasks,
        checkpoints=checkpoints,
        continuation=TaskContinuation(
            task_store=tasks, queue=JobQueue(engine), checkpoint_store=checkpoints
        ),
        interpreter=LexiconReplyInterpreter(),
        executor=executor,
        notifier=_Unused(),  # type: ignore[arg-type]
        hold=TaskHold(engine),
        leg_worker_note=gate,
    )


async def _answer_in_chat(
    engine: Engine, executor: _Executor, gate: Callable[[], str | None] | None, reply: str
) -> ResolutionOutcome:
    return await _resolver(engine, executor, gate).resolve(
        _OWNER, "p1", reply, channel="chat", now=_NOW
    )


async def _decide_in_inbox(
    engine: Engine,
    executor: _Executor,
    gate: Callable[[], str | None] | None,
    decision: InboxDecision,
) -> ResolutionOutcome:
    return await _resolver(engine, executor, gate).resolve_structured(
        _OWNER, "p1", decision=decision, verbatim_reply=decision.value, channel="web", now=_NOW
    )


@pytest.mark.asyncio
async def test_a_yes_in_chat_with_no_worker_runs_the_action_queues_the_leg_and_says_so(
    engine: Engine, enqueued: list[str]
) -> None:
    _waiting_on_an_approval(engine)
    executor, gate = _Executor(), _Gate(answer=APPROVAL_DONE_NO_LIVE_WORKER)

    outcome = await _answer_in_chat(engine, executor, gate, "yes")

    assert (outcome.executed, outcome.resumed, executor.calls) == (True, True, 1)
    assert enqueued == _QUEUED
    assert outcome.note == APPROVAL_DONE_NO_LIVE_WORKER
    assert gate.calls == 1


@pytest.mark.asyncio
async def test_an_approval_on_the_inbox_card_with_no_worker_says_the_same(
    engine: Engine, enqueued: list[str]
) -> None:
    """The inbox decision shares the resolver, so the card carries the same note."""
    _waiting_on_an_approval(engine)
    executor, gate = _Executor(), _Gate(answer=APPROVAL_DONE_NO_LIVE_WORKER)

    outcome = await _decide_in_inbox(engine, executor, gate, InboxDecision.APPROVE)

    assert (outcome.executed, executor.calls, enqueued) == (True, 1, _QUEUED)
    assert outcome.note == APPROVAL_DONE_NO_LIVE_WORKER


@pytest.mark.asyncio
async def test_with_a_live_worker_the_answer_is_exactly_todays(
    engine: Engine, enqueued: list[str]
) -> None:
    _waiting_on_an_approval(engine)
    executor, gate = _Executor(), _Gate(answer=None)

    outcome = await _answer_in_chat(engine, executor, gate, "yes")

    assert (outcome.executed, outcome.resumed, outcome.note) == (True, True, "")
    assert (executor.calls, enqueued, gate.calls) == (1, _QUEUED, 1)


@pytest.mark.asyncio
async def test_without_a_gate_wired_the_answer_is_exactly_todays(
    engine: Engine, enqueued: list[str]
) -> None:
    _waiting_on_an_approval(engine)
    executor = _Executor()

    outcome = await _answer_in_chat(engine, executor, None, "yes")

    assert (outcome.executed, outcome.resumed, outcome.note) == (True, True, "")
    assert (executor.calls, enqueued) == (1, _QUEUED)


class _BrokenConn:
    def __enter__(self) -> _BrokenConn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, statement: object, params: dict[str, Any]) -> object:  # noqa: ARG002
        assert statement is SEEN_RECENTLY_SQL
        raise OperationalError("SELECT", {}, Exception("connection reset"))


class _BrokenEngine:
    """The presence table's engine, failing on the read (the real check fails open)."""

    dialect = SimpleNamespace(name="postgresql")

    def begin(self) -> _BrokenConn:
        return _BrokenConn()


@pytest.mark.asyncio
async def test_a_failed_check_says_nothing_extra_refuses_nothing_and_warns_once(
    engine: Engine, enqueued: list[str], warnings: list[str]
) -> None:
    """The real gate over a database that errors: the shared check logs its one warning."""
    _waiting_on_an_approval(engine)
    executor = _Executor()
    gate = queued_leg_gate(_BrokenEngine())  # type: ignore[arg-type]

    outcome = await _answer_in_chat(engine, executor, gate, "yes")

    assert (outcome.executed, outcome.resumed, outcome.note) == (True, True, "")
    assert (executor.calls, enqueued) == (1, _QUEUED)
    assert len(warnings) == 1
    assert "readiness" in warnings[0]


@pytest.mark.asyncio
async def test_a_gate_that_raises_never_turns_a_carried_out_approval_into_an_error(
    engine: Engine, enqueued: list[str], warnings: list[str]
) -> None:
    _waiting_on_an_approval(engine)
    executor, gate = _Executor(), _Gate(error=RuntimeError("presence check broke"))

    outcome = await _answer_in_chat(engine, executor, gate, "yes")

    assert (outcome.executed, outcome.resumed, outcome.note) == (True, True, "")
    assert (executor.calls, enqueued, gate.calls) == (1, _QUEUED, 1)
    # One warning names the kind of error and never its text.
    assert len(warnings) == 1
    assert "RuntimeError" in warnings[0]
    assert "presence check broke" not in warnings[0]


@pytest.mark.asyncio
async def test_a_declined_approval_with_no_worker_is_kept_and_says_the_task_waits(
    engine: Engine, enqueued: list[str]
) -> None:
    """R9-363: the decline is recorded and its leg queued as before; the note never says an
    action was done, because none was."""
    _waiting_on_an_approval(engine)
    executor, gate = _Executor(), _Gate(answer=APPROVAL_DONE_NO_LIVE_WORKER)

    outcome = await _answer_in_chat(engine, executor, gate, "no")

    assert (executor.calls, outcome.resumed, gate.calls) == (0, True, 1)
    assert outcome.note == DECLINE_KEPT_NO_LIVE_WORKER
    assert enqueued == _QUEUED  # the denial resumes the leg as before


@pytest.mark.asyncio
async def test_a_declined_approval_with_a_live_worker_adds_no_note(
    engine: Engine, enqueued: list[str]
) -> None:
    _waiting_on_an_approval(engine)

    outcome = await _answer_in_chat(engine, _Executor(), _Gate(answer=None), "no")

    assert (outcome.resumed, outcome.note, enqueued) == (True, "", _QUEUED)


@pytest.mark.asyncio
@pytest.mark.parametrize(("decision", "ran"), [(InboxDecision.APPROVE, 1), (InboxDecision.DENY, 0)])
async def test_an_answer_whose_leg_is_held_never_asks_the_gate(
    engine: Engine, enqueued: list[str], decision: InboxDecision, ran: int
) -> None:
    """No leg queued (the task is paused), so there is nothing for a worker to pick up yet."""
    store = _waiting_on_an_approval(engine)
    task_control_service.pause_task(engine, _OWNER, store.get(_OWNER, "t1"), now=_NOW)
    executor, gate = _Executor(), _Gate(answer=APPROVAL_DONE_NO_LIVE_WORKER)

    outcome = await _decide_in_inbox(engine, executor, gate, decision)

    assert (executor.calls, outcome.note, enqueued) == (ran, APPROVAL_HELD_WHILE_PAUSED, [])
    assert gate.calls == 0
