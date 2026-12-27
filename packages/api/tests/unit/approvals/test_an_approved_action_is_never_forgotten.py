"""An approved action is never forgotten because its answer was long (R9-417).

The action ran, and then the sentence about it did not fit in what a task keeps between its
steps. The write was refused after the action, so the approval stayed open in the record, no
next step was queued, and the person read that it didn't go through. Picked up again, the task
worked from notes that still asked for the action, and could run it a second time.

Now whatever goes wrong after the action, the task is told that it ran, the approval is used
up and the next step is queued. A process that dies while the action runs cannot do any of
that, so the next step is told before it starts that the action may have been done.

Driven through the real resolver, stores, hold and leg handler on the community engine; A0's
enqueue is recorded rather than inserted (it is Postgres-only).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from persona.approvals import ActionProposal, LexiconReplyInterpreter, ProposalStatus
from persona.errors import TaskLegFailedError
from persona.skills import count_tokens
from persona.tasks import (
    CheckpointKind,
    Contract,
    ContractBounds,
    Decision,
    ScheduledFire,
    Task,
    TaskCheckpoint,
    TaskState,
    WaitKind,
    checkpoint_id,
    checkpoint_kind,
    checkpoint_token_count,
)
from persona.tools import ActionCategory
from persona_api.approvals import ApprovalResolver, ApprovalStore, ExecutedAction, InboxDecision
from persona_api.approvals.record import AnswerNote, UnrecordedApprovals
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.jobs.queue import JobQueue
from persona_api.tasks import TaskLegHandler, TaskLegPayload
from persona_api.tasks.continuation import TaskContinuation
from persona_api.tasks.hold import APPROVAL_HELD_WHILE_PAUSED, TaskHold
from persona_api.tasks.store import CheckpointStore, TaskStore
from persona_runtime.agentic.run import Run, RunStatus
from persona_runtime.agentic.step import Step, StepType
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from persona_api.approvals.resolver import ResolutionOutcome
    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
_OWNER = "user_record"
_PERSONA = "persona_record"
_BUDGET = 2000  # what a task may keep between its steps, in tokens
_ACTION = "Email the landlord the deposit receipt"
_EARLIER = "the receipt is in the shared folder"
#: What a tool can answer: 3,000 words, about 4,000 tokens.
_LONG = " ".join(f"word{n}" for n in range(3000))

_Queued = list[tuple[str, dict[str, Any]]]


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "record.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="r@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    yield eng
    eng.dispose()


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> _Queued:
    """Every step queued, as its key and its payload."""
    steps: _Queued = []

    def _enqueue(self: JobQueue, **kwargs: Any) -> None:  # noqa: ANN401, ARG001
        steps.append((kwargs["idempotency_key"], kwargs["payload"]))

    monkeypatch.setattr(JobQueue, "enqueue", _enqueue)
    return steps


class _Executor:
    """The approved action: counts its runs and answers what it is told to."""

    def __init__(self, answer: str = "sent", *, during: Callable[[], object] | None = None) -> None:
        self.answer = answer
        self.during = during
        self.runs = 0

    async def execute(self, tool_name: str, arguments: Mapping[str, Any]) -> ExecutedAction:  # noqa: ARG002
        self.runs += 1
        if self.during is not None:
            self.during()
        return ExecutedAction(summary=self.answer)


class _Desk:
    """One task that waits for an answer, and everything that answers it and carries it on."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.tasks = TaskStore(engine)
        self.checkpoints = CheckpointStore(engine, token_budget=_BUDGET)
        self.approvals = ApprovalStore(engine)
        self.runner = _Runner()

    def ask(
        self,
        *,
        notes: tuple[str, ...] = (_EARLIER,),
        queries: tuple[str, ...] = (),
        action: str = _ACTION,
        **more: Any,  # noqa: ANN401
    ) -> _Desk:
        """A step asked for one action and the task waits for the answer."""
        self.tasks.create(
            Task(
                id="t1",
                owner_id=_OWNER,
                persona_id=_PERSONA,
                contract=Contract(
                    goal="get the deposit back", bounds=ContractBounds(total_budget_micros=50_000)
                ),
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        self.tasks.start(_OWNER, "t1", now=_NOW)
        self.checkpoints.append(
            self.tasks.get(_OWNER, "t1"),
            TaskCheckpoint(
                task_id="t1",
                leg_id=checkpoint_id("t1", CheckpointKind.LEG, 0),
                checkpoint_seq=0,
                progress_conclusions=notes,
                queries_run=queries,
                updated_at=_NOW,
                **more,
            ),
            spend={},
            now=_NOW,
        )
        self.tasks.begin_wait(_OWNER, "t1", WaitKind.ON_USER, now=_NOW)
        self.approvals.create_proposal(
            ActionProposal(
                proposal_id="p1",
                owner_id=_OWNER,
                task_id="t1",
                persona_id=_PERSONA,
                categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
                tool_name="send_email",
                arguments={"to": "landlord@example.com"},
                description=action,
                created_at=_NOW,
            )
        )
        return self

    async def answer(
        self, executor: _Executor, decision: InboxDecision = InboxDecision.APPROVE
    ) -> ResolutionOutcome:
        continuation = TaskContinuation(
            task_store=self.tasks,
            queue=JobQueue(self.engine),
            checkpoint_store=self.checkpoints,
        )
        resolver = ApprovalResolver(
            approvals=self.approvals,
            tasks=self.tasks,
            checkpoints=self.checkpoints,
            continuation=continuation,
            interpreter=LexiconReplyInterpreter(),
            executor=executor,
            notifier=None,  # type: ignore[arg-type]
            hold=TaskHold(self.engine),
        )
        return await resolver.resolve_structured(
            _OWNER,
            "p1",
            decision=decision,
            verbatim_reply=decision.value,
            channel="web",
            now=_NOW + timedelta(minutes=1),
        )

    async def step(self, payload: dict[str, Any]) -> None:
        """A worker runs one queued step, wired the way the worker wires it."""
        handler = TaskLegHandler(
            task_store=self.tasks,
            checkpoint_store=self.checkpoints,
            runner_builder=_Builder(self.runner),  # type: ignore[arg-type]
            continuation=TaskContinuation(
                task_store=self.tasks,
                queue=JobQueue(self.engine),
                checkpoint_store=self.checkpoints,
            ),
            tell_unrecorded_approvals=UnrecordedApprovals(
                approvals=self.approvals, tasks=self.tasks, checkpoints=self.checkpoints
            ).tell,
        )
        await handler.handle(TaskLegPayload.model_validate(payload), _Context())  # type: ignore[arg-type]

    @property
    def head(self) -> TaskCheckpoint:
        head = self.checkpoints.get_latest(_OWNER, "t1")
        assert head is not None
        return head

    @property
    def status(self) -> ProposalStatus:
        return self.approvals.get_proposal(_OWNER, "p1").status

    @property
    def state(self) -> tuple[TaskState, WaitKind | None, bool]:
        task = self.tasks.get(_OWNER, "t1")
        return task.state, task.wait_kind, task.paused


class _Runner:
    """The next step: remembers what it was told, does nothing."""

    def __init__(self) -> None:
        self.told: list[str] = []

    async def run(self, task: str, **_: object) -> Run:
        self.told.append(task)
        return Run(
            persona_id=_PERSONA,
            task=task,
            status=RunStatus.MAX_STEPS_REACHED,
            steps=[Step(type=StepType.REASONING, content="looking", tokens=10)],
            output=None,
            started_at=_NOW,
            finished_at=_NOW,
        )


class _Builder:
    def __init__(self, runner: _Runner) -> None:
        self._runner = runner

    def build(self, *_: object, **__: object) -> object:
        return self._runner


class _Context:
    owner_id = _OWNER
    job_id = "job-1"

    def meter(self, **_: object) -> None:
        return None


# --- a long answer --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_long_answer_is_shortened_and_everything_after_the_action_happens(
    engine: Engine, queued: _Queued
) -> None:
    desk, executor = _Desk(engine).ask(), _Executor(_LONG)

    outcome = await desk.answer(executor)

    assert (outcome.executed, outcome.resumed, executor.runs) == (True, True, 1)
    assert desk.status is ProposalStatus.CONSUMED
    assert [key for key, _ in queued] == ["task:t1:after:1"]
    earlier, ran = desk.head.progress_conclusions
    assert earlier == _EARLIER
    assert ran.startswith(f"Approved + executed: {_ACTION} → word0 word1 word2")
    assert ran.endswith("[cut here: the rest was too long to keep]")
    assert checkpoint_token_count(desk.head) <= _BUDGET


@pytest.mark.asyncio
@pytest.mark.parametrize(("filled", "folded"), [(0.8, False), (0.99, True)])
async def test_full_notes_make_room_for_what_just_happened(
    engine: Engine, queued: _Queued, filled: float, folded: bool
) -> None:
    """Each step leaves the notes up to 80 percent full, so 400 tokens were enough to fail."""
    findings: list[str] = []
    while count_tokens(" ".join(findings)) < _BUDGET * filled - 20:
        findings.append(f"finding {len(findings)} is settled")
    desk = _Desk(engine).ask(notes=tuple(findings), queries=("deposit interest rate",))

    outcome = await desk.answer(_Executor(" ".join(["done"] * 600)))

    assert (outcome.executed, desk.status, len(queued)) == (True, ProposalStatus.CONSUMED, 1)
    *kept, ran = desk.head.progress_conclusions
    assert ran.startswith(f"Approved + executed: {_ACTION} → done done")
    assert kept[0].endswith("earlier findings folded]") is folded  # only the oldest make room
    assert kept[1:] == findings[-len(kept) + 1 :]  # and the newest are all there
    assert desk.head.queries_run == ("deposit interest rate",)
    assert checkpoint_token_count(desk.head) <= _BUDGET


@pytest.mark.asyncio
@pytest.mark.usefixtures("queued")
@pytest.mark.parametrize("answer", ["sent", _LONG])
async def test_an_answer_keeps_what_the_task_learned_and_planned(
    engine: Engine, answer: str
) -> None:
    kept: dict[str, Any] = {
        "decisions": (
            Decision(decision="write by email", rationale="they never call back", leg_id="leg-1"),
        ),
        "lessons": ("the first address was wrong",),
        "current_plan": ("send the receipt", "ask for a date"),
        "event_log_cursor": "run-7",
    }
    desk = _Desk(engine).ask(queries=("deposit interest rate",), **kept)

    await desk.answer(_Executor(answer))

    assert {name: getattr(desk.head, name) for name in kept} == kept
    assert desk.head.queries_run == ("deposit interest rate",)
    assert checkpoint_token_count(desk.head) <= _BUDGET


@pytest.mark.asyncio
@pytest.mark.usefixtures("queued")
@pytest.mark.parametrize(
    ("lessons", "searches", "keeps_lessons"), [(40, 250, True), (260, 20, False)]
)
async def test_what_leaves_no_room_for_the_answer_goes_searches_first(
    engine: Engine, lessons: int, searches: int, keeps_lessons: bool
) -> None:
    learned = tuple(f"lesson {n} is learned" for n in range(lessons))
    asked = tuple(f"search {n} is done" for n in range(searches))
    desk = _Desk(engine).ask(notes=(), queries=asked, lessons=learned)

    await desk.answer(_Executor())

    assert desk.head.queries_run == ()
    assert desk.head.lessons == (learned if keeps_lessons else ())
    assert desk.head.progress_conclusions[-1] == f"Approved + executed: {_ACTION} → sent"


@pytest.mark.asyncio
@pytest.mark.usefixtures("queued")
async def test_a_long_answer_is_still_known_after_the_next_step(engine: Engine) -> None:
    """The next step folds the oldest notes until they are at 80 percent. A sentence that
    fills them would be folded away whole, together with the fact that the action ran."""
    from persona_runtime.legs import CompactingCheckpointWriter

    desk = _Desk(engine).ask()
    await desk.answer(_Executor(_LONG))

    after = await CompactingCheckpointWriter(token_budget=_BUDGET).write(
        task=desk.tasks.get(_OWNER, "t1"),
        prior=desk.head,
        run=Run(
            persona_id=_PERSONA,
            task="go on",
            status=RunStatus.COMPLETED,
            output="Asked the landlord for a date. " * 20,
            started_at=_NOW,
            finished_at=_NOW,
        ),
        leg_id=checkpoint_id("t1", CheckpointKind.LEG, 2),
        seq=2,
        now=_NOW,
    )

    assert any(note.startswith("Approved + executed: ") for note in after.progress_conclusions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "start", "end"),
    [
        (InboxDecision.APPROVE, "Approved + executed: ", " → sent"),
        (InboxDecision.DENY, "User denied: ", ". Adapt the plan or report."),
    ],
)
async def test_a_long_action_is_shortened_too_whatever_the_answer(
    engine: Engine,
    queued: _Queued,
    decision: InboxDecision,
    start: str,
    end: str,
) -> None:
    """What the person edited is described with everything in it, so it can be long as well."""
    desk = _Desk(engine).ask(action=f"Run `send_email` with {_LONG}")

    outcome = await desk.answer(_Executor(), decision)

    assert (outcome.resumed, len(queued)) == (True, 1)
    said = desk.head.progress_conclusions[-1]
    assert said.startswith(f"{start}Run `send_email` with word0 word1")
    assert said.endswith(f"[cut here: the rest was too long to keep]{end}")


# --- an answer that cannot be saved for another reason ----------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["half a character: \ud800", "the marker <|endoftext|> ends it"])
async def test_an_answer_that_cannot_be_stored_leaves_the_plain_fact(
    engine: Engine, queued: _Queued, answer: str
) -> None:
    desk, executor = _Desk(engine).ask(), _Executor(answer)

    outcome = await desk.answer(executor)

    assert (outcome.executed, outcome.resumed, executor.runs) == (True, True, 1)
    assert (desk.status, len(queued)) == (ProposalStatus.CONSUMED, 1)
    assert desk.head.progress_conclusions[0] == _EARLIER
    assert desk.head.progress_conclusions[1].startswith("Approved + executed: ")


@pytest.mark.asyncio
async def test_when_nothing_can_be_saved_the_next_step_itself_is_told(
    engine: Engine,
    queued: _Queued,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desk, executor = _Desk(engine).ask(), _Executor()

    def _down(*_: object, **__: object) -> None:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(CheckpointStore, "append_applied", _down)
    outcome = await desk.answer(executor)

    assert (outcome.executed, outcome.resumed, executor.runs) == (True, True, 1)
    assert desk.status is ProposalStatus.CONSUMED
    ((_, payload),) = queued
    assert payload["trigger"]["reply"] == (
        "approve (Approved + executed: `send_email`. Its result could not be saved here.)"
    )


@pytest.mark.asyncio
async def test_another_write_that_takes_the_head_first_does_not_cost_the_record(
    engine: Engine, queued: _Queued, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = _Desk(engine).ask()
    original = CheckpointStore.append_applied
    lost: list[int] = []

    def _loses_once(
        self: CheckpointStore, task: Task, checkpoint: TaskCheckpoint, **kwargs: object
    ) -> tuple[Task, bool]:
        if not lost:
            lost.append(checkpoint.checkpoint_seq)
            return task, False
        return original(self, task, checkpoint, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(CheckpointStore, "append_applied", _loses_once)
    outcome = await desk.answer(_Executor())

    assert (outcome.executed, lost, len(queued)) == (True, [1], 1)
    assert desk.head.progress_conclusions == (_EARLIER, f"Approved + executed: {_ACTION} → sent")


@pytest.mark.asyncio
@pytest.mark.usefixtures("queued")
async def test_a_task_cancelled_while_its_action_runs_still_answers_and_says_so_once(
    engine: Engine,
) -> None:
    """The record lands and then the finished task refuses it: that is not a failed answer."""
    desk = _Desk(engine).ask()
    executor = _Executor(during=lambda: desk.tasks.cancel(_OWNER, "t1", now=_NOW))

    outcome = await desk.answer(executor)

    assert (outcome.executed, executor.runs) == (True, 1)
    assert desk.status is ProposalStatus.CONSUMED
    assert desk.head.progress_conclusions == (_EARLIER, f"Approved + executed: {_ACTION} → sent")
    assert desk.tasks.get(_OWNER, "t1").state is TaskState.CANCELLED


@pytest.mark.asyncio
async def test_a_queue_that_fails_after_the_action_is_not_an_error_for_the_person(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, executor = _Desk(engine).ask(), _Executor()

    def _down(*_: object, **__: object) -> None:
        raise ConnectionError("the queue went away")

    monkeypatch.setattr(JobQueue, "enqueue", _down)
    outcome = await desk.answer(executor)

    assert (outcome.executed, outcome.resumed, executor.runs) == (True, False, 1)
    assert desk.status is ProposalStatus.CONSUMED
    assert desk.head.progress_conclusions[-1] == f"Approved + executed: {_ACTION} → sent"
    # An active task with nothing queued: the sweep for stranded tasks carries it on.
    assert desk.state == (TaskState.ACTIVE, None, False)


# --- a process that dies while the action runs --------------------------------------------------


async def _dies_while_it_runs(desk: _Desk) -> _Executor:
    def _killed() -> None:
        raise asyncio.CancelledError

    executor = _Executor(during=_killed)
    with pytest.raises(asyncio.CancelledError):
        await desk.answer(executor)
    return executor


@pytest.mark.asyncio
async def test_after_a_crash_the_answer_counts_once_and_the_task_no_longer_waits(
    engine: Engine, queued: _Queued
) -> None:
    desk = _Desk(engine).ask()
    executor = await _dies_while_it_runs(desk)

    # What the person can do: press Approve again. It is refused, so the action cannot repeat.
    again = await desk.answer(executor)

    assert (again.outcome, again.executed, again.note) == (None, False, "not_pending")
    assert (executor.runs, desk.status, queued) == (1, ProposalStatus.APPROVED, [])
    # Active with nothing queued is what the stranded sweep looks for, so nobody has to press.
    assert desk.state == (TaskState.ACTIVE, None, False)


@pytest.mark.asyncio
async def test_after_a_crash_the_next_step_is_told_before_it_starts(
    engine: Engine, queued: _Queued
) -> None:
    desk = _Desk(engine).ask()
    await _dies_while_it_runs(desk)
    fire = ScheduledFire(schedule_id="s1", fire_time=_NOW)
    payload = TaskLegPayload(task_id="t1", predecessor_seq=0, trigger=fire)

    await desk.step(payload.model_dump(mode="json"))

    # Nothing ran yet: the notes were told, and the same trigger is queued behind them.
    assert desk.runner.told == []
    assert desk.head.progress_conclusions == (
        _EARLIER,
        f"Approved, and started: {_ACTION}. What came of it was never recorded, so it may have"
        " been done. Check before doing it again, or ask the user.",
    )
    assert desk.status is ProposalStatus.CONSUMED
    ((key, again),) = queued
    assert (key, again["trigger"]["kind"]) == ("task:t1:after:1", "scheduled_fire")

    await desk.step(again)

    (told,) = desk.runner.told
    assert "it may have been done" in told
    assert len([note for note in desk.head.progress_conclusions if "may have" in note]) == 1


@pytest.mark.asyncio
async def test_a_second_crash_between_the_telling_and_the_queue_costs_no_work(
    engine: Engine, queued: _Queued, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step comes back, and its place in the notes is taken. Run there, its work would be
    thrown away and charged."""
    desk = _Desk(engine).ask()
    await _dies_while_it_runs(desk)
    fire = ScheduledFire(schedule_id="s1", fire_time=_NOW)
    payload = TaskLegPayload(task_id="t1", predecessor_seq=0, trigger=fire).model_dump(mode="json")

    def _killed(*_: object, **__: object) -> None:
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(JobQueue, "enqueue", _killed)
        with pytest.raises(asyncio.CancelledError):
            await desk.step(payload)
    assert (desk.head.checkpoint_seq, desk.status) == (1, ProposalStatus.CONSUMED)

    await desk.step(payload)

    assert desk.runner.told == []
    ((key, again),) = queued
    assert (key, again["predecessor_seq"]) == ("task:t1:after:1", 1)

    await desk.step(again)

    (told,) = desk.runner.told
    assert "it may have been done" in told
    assert desk.head.checkpoint_seq == 2  # and what it did is kept


@pytest.mark.asyncio
async def test_a_record_that_landed_before_the_crash_is_not_doubted(
    engine: Engine, queued: _Queued, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only using the approval up was missed, so the step just does that and goes on."""
    desk = _Desk(engine).ask()
    original = ApprovalStore.transition_proposal

    def _dies_at_the_end(self: ApprovalStore, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if kwargs["new"] is ProposalStatus.CONSUMED:
            raise ConnectionError("the database went away")
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ApprovalStore, "transition_proposal", _dies_at_the_end)
        outcome = await desk.answer(_Executor())
    assert (outcome.executed, outcome.resumed, desk.status) == (True, True, ProposalStatus.APPROVED)

    ((_, payload),) = queued
    await desk.step(payload)

    assert desk.status is ProposalStatus.CONSUMED
    (told,) = desk.runner.told
    assert f"Approved + executed: {_ACTION} → sent" in told
    assert "may have been done" not in told


@pytest.mark.asyncio
async def test_a_step_never_runs_untold(
    engine: Engine, queued: _Queued, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the notes cannot be told, the step fails and is tried again later instead."""
    desk = _Desk(engine).ask()
    await _dies_while_it_runs(desk)
    fire = ScheduledFire(schedule_id="s1", fire_time=_NOW)
    payload = TaskLegPayload(task_id="t1", predecessor_seq=0, trigger=fire)
    monkeypatch.setattr(
        CheckpointStore, "append_applied", lambda _self, task, *_a, **_k: (task, False)
    )

    with pytest.raises(TaskLegFailedError):
        await desk.step(payload.model_dump(mode="json"))

    assert (desk.runner.told, desk.status, queued) == ([], ProposalStatus.APPROVED, [])


@pytest.mark.asyncio
async def test_a_paused_task_keeps_waiting_until_its_action_is_done(
    engine: Engine, queued: _Queued
) -> None:
    """Resume queues a step for an active task, and none may start while the action runs."""
    desk = _Desk(engine).ask()
    desk.tasks.pause(_OWNER, "t1", now=_NOW)
    seen: list[tuple[TaskState, WaitKind | None, bool]] = []
    executor = _Executor(during=lambda: seen.append(desk.state))

    outcome = await desk.answer(executor)

    assert seen == [(TaskState.WAITING, WaitKind.ON_USER, True)]
    assert (outcome.executed, outcome.note, queued) == (True, APPROVAL_HELD_WHILE_PAUSED, [])
    assert desk.state == (TaskState.ACTIVE, None, True)
    assert checkpoint_kind("t1", desk.head.leg_id) is CheckpointKind.APPROVAL


# --- the sentence, and the worker that asks ---------------------------------------------------


def test_a_sentence_that_fits_is_left_exactly_as_it_was() -> None:
    note = AnswerNote(lead="Approved + executed: ", action=_ACTION, tool_name="t", result="sent")

    assert note.within(100) == f"Approved + executed: {_ACTION} → sent"


def test_the_worker_tells_a_task_before_its_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The check above is only worth something when the composed worker carries it."""
    from persona.jobs import JobRegistry
    from persona_api.background.worker_root import _register_task_leg_tenant
    from persona_api.config import APIConfig
    from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
    from sqlalchemy import create_engine

    class _Factory:
        metadata_resolver = None

        def build_task_recall(self, *_a: object, **_k: object) -> None:
            return None

        def build_task_episodic_store(self) -> object:
            return object()

    monkeypatch.setenv("PERSONA_TASK_CHECKPOINT_TOKEN_BUDGET", "777")
    registry = JobRegistry()
    _register_task_leg_tenant(
        registry,
        rls_engine=create_engine("sqlite://"),
        runtime_factory=_Factory(),  # type: ignore[arg-type]
        memory_backend=None,
        edition=None,
        audit_root=tmp_path,
        config=APIConfig(),
    )

    handler = registry.get(TASK_LEG_JOB_TYPE).handler
    tell = handler._tell_unrecorded_approvals  # type: ignore[attr-defined]  # noqa: SLF001
    assert isinstance(tell.__self__, UnrecordedApprovals)
    assert tell.__self__._checkpoints.token_budget == 777  # noqa: SLF001
    # R9-419: and it can see the question a step left open before it died.
    open_approval = handler._open_approval  # type: ignore[attr-defined]  # noqa: SLF001
    assert open_approval.__func__ is ApprovalStore.get_pending_for_task
