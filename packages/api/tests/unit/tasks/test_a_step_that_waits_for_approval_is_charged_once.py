"""The work before an approval is kept, counted and charged once (R9-419).

A step works, then wants to do something only the person may allow. What it did until then is
charged at its real cost through the charge every step has, counts toward the task's budget and
is there for the next step, whatever the answer is. The question reaches the person even when
the charge fails.

Driven through the real step handler, stores, park and resolver on the community engine; A0's
enqueue is recorded rather than inserted (it is Postgres-only) and the ledger is a fake that
honours the billing key.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from persona.approvals import ActionProposal, LexiconReplyInterpreter, ProposalStatus
from persona.errors import CheckpointTooLargeError, GatedActionProposedError
from persona.schema.tools import ToolCall, ToolResult
from persona.tasks import (
    CheckpointKind,
    Contract,
    ContractBounds,
    ScheduledFire,
    Task,
    TaskCheckpoint,
    TaskKind,
    TaskState,
    WaitKind,
    checkpoint_id,
)
from persona.tools import ActionCategory
from persona_api.approvals import ApprovalResolver, ApprovalStore, ExecutedAction, InboxDecision
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.jobs.queue import JobQueue
from persona_api.services.llm_usage_collector import _active_sink
from persona_api.services.task_control_service import cancel_task, pause_task, resume_task
from persona_api.tasks import TaskLegHandler, TaskLegPayload
from persona_api.tasks.continuation import TaskContinuation
from persona_api.tasks.handler import _LegCost
from persona_api.tasks.hold import APPROVAL_HELD_AT_THE_CAP, TaskHold
from persona_api.tasks.store import CheckpointStore, TaskStore
from persona_runtime.agentic.run import Run, RunGatedError, RunStatus, StepUsage
from persona_runtime.agentic.step import Step, StepType
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from persona_api.approvals.resolver import ResolutionOutcome
    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
_OWNER = "user_gate"
_PERSONA = "persona_gate"
_FIRE = ScheduledFire(schedule_id="s1", fire_time=_NOW)
_ASKS = "Waiting for your approval: Email the landlord"
_REASON = "task_leg_background:actual_openrouter"

_Queued = list[dict[str, Any]]


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "gate.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="g@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    yield eng
    eng.dispose()


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> _Queued:
    steps: _Queued = []

    def _enqueue(self: JobQueue, **kwargs: Any) -> None:  # noqa: ANN401, ARG001
        steps.append(kwargs["payload"])

    monkeypatch.setattr(JobQueue, "enqueue", _enqueue)
    return steps


class _Ledger:
    """Metered credits: takes what is left at most, and each billing key once."""

    def __init__(self) -> None:
        self.balance = 100
        self.rows: dict[str, tuple[str, int]] = {}
        self.calls = 0
        self.down = False

    def require_credits(self, **_: object) -> int:
        return self.balance

    def capture_up_to_idempotent(
        self, *, amount: int, reason: str, billing_key: str, **_: object
    ) -> tuple[int, int]:
        self.calls += 1
        if self.down:
            raise ConnectionError("the ledger is away")
        if billing_key in self.rows:
            return 0, self.balance
        taken = min(amount, self.balance)
        self.balance -= taken
        self.rows[billing_key] = (reason, taken)
        return taken, self.balance


class _Persona:
    """Searches, then asks to send the email; after the answer it finishes."""

    def __init__(self, approvals: ApprovalStore) -> None:
        self._approvals = approvals
        self.told: list[str] = []
        self.asks = True
        self.searches_first = True
        self.during: Callable[[], object] = lambda: None

    def build(self, *_: object, **__: object) -> _Persona:
        return self

    async def run(self, task: str, *, on_step_usage: object = None, **_: object) -> Run:
        self.told.append(task)
        assert callable(on_step_usage)
        steps: list[Step] = []
        if self.asks and self.searches_first:
            await on_step_usage(_usage(0, cost_usd=0.02))
            steps.append(
                Step(
                    type=StepType.TOOL_CALL,
                    tool_calls=[ToolCall(name="web_search", args={"query": "rules"}, call_id="c")],
                    results=[
                        ToolResult(
                            tool_name="web_search", call_id="c", content="four weeks at most"
                        )
                    ],
                    tokens=10,
                )
            )
        await on_step_usage(_usage(1, cost_usd=0.01 if self.asks else 0.004))
        self.during()
        if self.asks:
            self._ask(task, steps)
        return Run(
            persona_id=_PERSONA,
            task=task,
            status=RunStatus.COMPLETED,
            steps=[Step(type=StepType.FINAL, content="done", tokens=10)],
            output="done",
            started_at=_NOW,
            finished_at=_NOW,
        )

    def _ask(self, task: str, steps: list[Step]) -> None:
        # One open question per task: a step that runs again finds its own. The store looks
        # it up on Postgres, by a constraint name that SQLite does not report.
        open_already = self._approvals.get_pending_for_task(_OWNER, "t1")
        proposal = open_already or self._approvals.create_proposal(
            ActionProposal(
                proposal_id="p1",
                owner_id=_OWNER,
                task_id="t1",
                persona_id=_PERSONA,
                categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
                tool_name="send_email",
                arguments={"to": "landlord@example.com"},
                description="Email the landlord",
                created_at=_NOW,
            )
        )
        gate = GatedActionProposedError(
            "gated",
            context={
                "proposal_id": proposal.proposal_id,
                "tool": "send_email",
                "description": "Email the landlord",
            },
        )
        raise RunGatedError(
            gate,
            Run(
                persona_id=_PERSONA,
                task=task,
                status=RunStatus.CANCELLED,
                steps=steps,
                started_at=_NOW,
                finished_at=_NOW,
            ),
        )


def _usage(step: int, *, cost_usd: float) -> StepUsage:
    return StepUsage(
        step=step,
        provider="openrouter",
        model="some/model",
        prompt_tokens=10,
        completion_tokens=10,
        cost_usd=cost_usd,
    )


class _Email:
    def __init__(self) -> None:
        self.sent = 0

    async def execute(self, tool_name: str, arguments: Mapping[str, Any]) -> ExecutedAction:  # noqa: ARG002
        self.sent += 1
        return ExecutedAction(summary="sent")


class _Context:
    owner_id = _OWNER
    job_id = "job-1"

    def meter(self, **_: object) -> None:
        return None


class _House:
    """One task, the worker that runs its steps and the person who answers."""

    def __init__(self, engine: Engine, *, budget_micros: int = 50_000) -> None:
        self.engine = engine
        self.tasks = TaskStore(engine)
        self.checkpoints = CheckpointStore(engine)
        self.approvals = ApprovalStore(engine)
        self.ledger = _Ledger()
        self.persona = _Persona(self.approvals)
        self.email = _Email()
        self.announced: list[str] = []
        self.tasks.create(
            Task(
                id="t1",
                owner_id=_OWNER,
                persona_id=_PERSONA,
                kind=TaskKind.STANDING,
                contract=Contract(
                    goal="get the deposit back",
                    bounds=ContractBounds(total_budget_micros=budget_micros),
                ),
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        self.tasks.start(_OWNER, "t1", now=_NOW)

    @property
    def task(self) -> Task:
        return self.tasks.get(_OWNER, "t1")

    def _continuation(self) -> TaskContinuation:
        return TaskContinuation(
            task_store=self.tasks,
            queue=JobQueue(self.engine),
            checkpoint_store=self.checkpoints,
        )

    async def announce(self, _owner: str, proposal_id: str) -> None:
        self.announced.append(proposal_id)

    async def step(self, payload: dict[str, Any] | None = None) -> None:
        first = TaskLegPayload(task_id="t1", predecessor_seq=None, trigger=_FIRE)
        await TaskLegHandler(
            task_store=self.tasks,
            checkpoint_store=self.checkpoints,
            runner_builder=self.persona,  # type: ignore[arg-type]
            continuation=self._continuation(),
            credits_policy=self.ledger,  # type: ignore[arg-type]
            rls_engine=self.engine,
            on_approval_parked=self.announce,
            open_approval=self.approvals.get_pending_for_task,
        ).handle(
            first if payload is None else TaskLegPayload.model_validate(payload),
            _Context(),  # type: ignore[arg-type]
        )

    async def answer(self, decision: InboxDecision) -> ResolutionOutcome:
        return await ApprovalResolver(
            approvals=self.approvals,
            tasks=self.tasks,
            checkpoints=self.checkpoints,
            continuation=self._continuation(),
            interpreter=LexiconReplyInterpreter(),
            executor=self.email,
            notifier=None,  # type: ignore[arg-type]
            hold=TaskHold(self.engine),
        ).resolve_structured(
            _OWNER,
            "p1",
            decision=decision,
            verbatim_reply=decision.value,
            channel="web",
            now=_NOW + timedelta(minutes=1),
        )

    def assert_waits_for_the_answer(self) -> None:
        assert (self.task.state, self.task.wait_kind) == (TaskState.WAITING, WaitKind.ON_USER)
        assert self.approvals.get_proposal(_OWNER, "p1").status is ProposalStatus.PENDING
        assert self.announced == ["p1"]


@pytest.fixture
def house(engine: Engine, queued: _Queued) -> _House:  # noqa: ARG001 - records the enqueues
    return _House(engine)


@pytest.mark.asyncio
async def test_the_work_before_the_question_is_charged_and_counted(house: _House) -> None:
    await house.step()

    house.assert_waits_for_the_answer()
    assert house.ledger.rows == {"t1:leg:0": (_REASON, 3)}  # 2 cents and 1 cent
    assert house.task.ledger.model_micros == 300
    head = house.checkpoints.get_latest(_OWNER, "t1")
    assert head is not None
    assert (head.checkpoint_seq, head.blocked_on) == (0, _ASKS)  # one record, not two


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "sent"), [(InboxDecision.APPROVE, 1), (InboxDecision.DENY, 0)]
)
async def test_the_answer_changes_nothing_about_the_charge(
    house: _House, queued: _Queued, decision: InboxDecision, sent: int
) -> None:
    await house.step()

    await house.answer(decision)

    assert house.email.sent == sent
    assert house.ledger.rows == {"t1:leg:0": (_REASON, 3)}
    house.persona.asks = False
    ((payload),) = queued
    await house.step(payload)
    assert "four weeks at most" in house.persona.told[1]  # the next step has the work
    assert house.task.state is TaskState.COMPLETED
    # The next step pays for itself only: 0.4 cents, rounded up like every step.
    assert [taken for _, taken in house.ledger.rows.values()] == [3, 1]
    assert house.task.ledger.model_micros == 340


def _dies(*_: object, **__: object) -> None:
    raise asyncio.CancelledError  # what no handler of ordinary errors catches


async def _step_that_dies_at(house: _House, owner: type, name: str) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(owner, name, _dies)
        with pytest.raises(asyncio.CancelledError):
            await house.step()


@pytest.mark.asyncio
async def test_a_step_that_died_before_the_task_waited_only_asks(house: _House) -> None:
    """Its work is saved and its question is open, so there is nothing left to work out."""
    await _step_that_dies_at(house, TaskStore, "begin_wait")
    assert house.task.state is TaskState.ACTIVE
    assert house.announced == []
    house.persona.asks = False  # it would finish now, and leave the question behind

    await house.step()

    house.assert_waits_for_the_answer()
    assert len(house.persona.told) == 1
    assert house.ledger.calls == 1
    assert house.ledger.rows == {"t1:leg:0": (_REASON, 3)}
    assert house.task.ledger.model_micros == 300
    await house.answer(InboxDecision.APPROVE)
    assert house.email.sent == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("asks", [True, False])
@pytest.mark.parametrize("where", ["_settle_run_record", "_record_milestone"])
async def test_what_comes_after_the_work_is_saved_cannot_cost_the_charge(
    house: _House, where: str, asks: bool
) -> None:
    house.persona.asks = asks

    await _step_that_dies_at(house, TaskLegHandler, where)

    assert house.ledger.rows == {"t1:leg:0": (_REASON, 3 if asks else 1)}


@pytest.mark.asyncio
async def test_the_check_of_what_is_done_is_in_the_one_charge(
    house: _House, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is a model call too, made after the step's own work was saved."""
    house.persona.asks = False

    async def _checks(*_: object) -> None:
        sink = _active_sink.get()
        assert sink is not None  # still inside what the step is charged for
        sink.record(
            provider="openrouter",
            model="some/model",
            prompt_tokens=10,
            completion_tokens=10,
            cost_usd=0.02,
        )

    monkeypatch.setattr(TaskLegHandler, "_settle_criteria", _checks)
    await house.step()

    assert house.ledger.rows == {"t1:leg:0": (_REASON, 3)}  # 0.4 and 2 cents


@pytest.mark.asyncio
async def test_a_step_that_died_before_it_told_the_person_only_asks(house: _House) -> None:
    await _step_that_dies_at(house, _House, "announce")
    assert house.task.state is TaskState.WAITING

    await house.step()

    house.assert_waits_for_the_answer()
    assert len(house.persona.told) == 1


@pytest.mark.asyncio
async def test_a_step_delivered_again_after_the_answer_does_not_ask_again(
    house: _House,
) -> None:
    await house.step()
    await house.answer(InboxDecision.APPROVE)

    await house.step()

    assert house.announced == ["p1"]
    assert house.email.sent == 1
    assert len(house.persona.told) == 1


@pytest.mark.asyncio
async def test_a_paused_task_is_not_set_to_wait_by_a_step_delivered_again(house: _House) -> None:
    await _step_that_dies_at(house, TaskStore, "begin_wait")
    pause_task(house.engine, _OWNER, house.task, now=_NOW)

    await house.step()

    assert (house.task.state, house.announced) == (TaskState.ACTIVE, [])


def _another_write(house: _House) -> None:
    house.checkpoints.append(
        house.task,
        TaskCheckpoint(
            task_id="t1",
            leg_id=checkpoint_id("t1", CheckpointKind.REPLY, 0),
            checkpoint_seq=0,
            progress_conclusions=("The user replied: hurry",),
            updated_at=_NOW,
        ),
        spend={},
        now=_NOW,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dies", [False, True])
async def test_a_step_whose_place_was_taken_is_not_charged_and_still_asks(
    house: _House, dies: bool
) -> None:
    """Its work is in no record, so nobody pays for it; the other write stays as it is."""
    house.persona.during = lambda: _another_write(house)
    if dies:
        await _step_that_dies_at(house, TaskStore, "begin_wait")
    await house.step()

    house.assert_waits_for_the_answer()
    assert len(house.persona.told) == 1
    assert house.ledger.rows == {}
    assert house.task.ledger.model_micros == 0
    head = house.checkpoints.get_latest(_OWNER, "t1")
    assert head is not None
    assert head.progress_conclusions == ("The user replied: hurry",)
    assert head.blocked_on == _ASKS


@pytest.mark.asyncio
async def test_a_price_that_cannot_be_read_does_not_cost_the_question(
    house: _House, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unpriced(*_: object) -> None:
        raise ValueError("no price")

    monkeypatch.setattr(_LegCost, "result", _unpriced)
    await house.step()

    house.assert_waits_for_the_answer()
    assert house.ledger.rows == {}


@pytest.mark.asyncio
async def test_a_question_on_the_first_step_is_charged_for_that_one_call(house: _House) -> None:
    house.persona.searches_first = False

    await house.step()

    house.assert_waits_for_the_answer()
    assert house.ledger.rows == {"t1:leg:0": (_REASON, 1)}


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["too few credits", "no ledger"])
async def test_a_charge_that_falls_short_does_not_cost_the_question(
    house: _House, trouble: str
) -> None:
    house.ledger.balance = 2
    house.ledger.down = trouble == "no ledger"

    await house.step()

    house.assert_waits_for_the_answer()
    assert house.ledger.calls == 1
    assert house.ledger.balance == (2 if house.ledger.down else 0)  # never below zero
    await house.answer(InboxDecision.APPROVE)
    assert house.email.sent == 1


@pytest.mark.asyncio
async def test_notes_that_cannot_be_saved_cost_neither_the_question_nor_a_credit(
    house: _House, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next step takes this place in the notes, and with it this charge's key."""

    def _refuses(*_: object, **__: object) -> None:
        raise CheckpointTooLargeError("too large")

    monkeypatch.setattr(CheckpointStore, "append_applied", _refuses)
    await house.step()

    house.assert_waits_for_the_answer()
    assert house.ledger.rows == {}


@pytest.mark.asyncio
async def test_work_that_reaches_the_budget_still_gets_its_answer_and_then_waits(
    engine: Engine, queued: _Queued
) -> None:
    house = _House(engine, budget_micros=300)
    await house.step()
    house.assert_waits_for_the_answer()

    outcome = await house.answer(InboxDecision.APPROVE)

    assert house.email.sent == 1
    assert outcome.note == APPROVAL_HELD_AT_THE_CAP
    assert (house.task.paused, queued) == (True, [])


@pytest.mark.asyncio
async def test_a_task_cancelled_while_it_works_is_charged_and_stays_cancelled(
    house: _House, queued: _Queued
) -> None:
    house.persona.during = lambda: cancel_task(house.engine, _OWNER, house.task, now=_NOW)

    await house.step()

    assert house.task.state is TaskState.CANCELLED
    assert house.ledger.rows == {"t1:leg:0": (_REASON, 3)}
    assert queued == []


@pytest.mark.asyncio
async def test_a_task_paused_while_it_works_goes_on_from_the_kept_work(
    house: _House, queued: _Queued
) -> None:
    house.persona.during = lambda: pause_task(house.engine, _OWNER, house.task, now=_NOW)
    await house.step()
    assert (house.task.state, house.task.paused) == (TaskState.ACTIVE, True)
    assert house.ledger.rows == {"t1:leg:0": (_REASON, 3)}

    resume_task(house.engine, _OWNER, house.task, now=_NOW, queue=JobQueue(house.engine))
    house.persona.during, house.persona.asks = (lambda: None), False
    ((payload),) = queued
    await house.step(payload)

    assert "four weeks at most" in house.persona.told[1]
    assert set(house.ledger.rows) == {"t1:leg:0", "t1:leg:1"}
