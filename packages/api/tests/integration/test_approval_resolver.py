"""The approval loop end-to-end: verbatim replay + two-layer at-most-once + the floor (Spec A3, T8).

Drives the :class:`ApprovalResolver` against **real** stores (the proposal CAS + the checkpoint
CAS are the at-most-once spine — fakes would not exercise them), with fakes for the injected
edges (execution / interpretation / C0). The properties the spec exists for:

- **Verbatim proposal-replay** — on approval the *exact* recorded ``(tool_name, arguments)``
  executes (approve A → execute A, never A′); the model never re-derives.
- **Two-layer at-most-once** — a duplicated approval reply (the status pre-check) and a raced
  approve CAS each execute the action **once** and append **one** resolution checkpoint.
- **The floor is never bypassed** — deny / clarify-once-then-deny / material-modify-re-confirm
  all route through :func:`resolve_reply`.
"""

# ruff: noqa: ARG001 — ``migrated_engine`` is a dependency-ordering fixture param.
from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime

import pytest
from persona.approvals import (
    ActionProposal,
    InterpretedIntent,
    ProposalStatus,
    RawInterpretation,
)
from persona.schema.tools import PersistedArtifact
from persona.tasks import ArtifactPointer, Contract, Task, TaskCheckpoint
from persona.tools import ActionCategory
from persona_api.approvals import (
    ApprovalResolver,
    ApprovalStore,
    ExecutedAction,
    InboxDecision,
)
from persona_api.tasks.continuation import TaskContinuation
from persona_api.tasks.hold import APPROVAL_HELD_WHILE_PAUSED, TaskHold
from persona_api.tasks.store import CheckpointStore, TaskStore
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_NOW = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
_ARGS = {"to": "bob@example.com", "subject": "the appeal", "amount": 1500}


@pytest.fixture
def app_engine(migrated_engine: Engine) -> Iterator[Engine]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set; skipping resolver test")
    engine = create_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield engine
    engine.dispose()


class _FakeExecutor:
    """Records the verbatim payloads it was asked to replay."""

    def __init__(self, artifacts: tuple[PersistedArtifact, ...] = ()) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._artifacts = artifacts
        self.answers = "sent"

    async def execute(self, tool_name: str, arguments: Mapping) -> ExecutedAction:
        self.calls.append((tool_name, dict(arguments)))
        return ExecutedAction(summary=self.answers, artifacts=self._artifacts)


class _FakeInterpreter:
    """Returns a fixed model reading (the floor bounds it)."""

    def __init__(self, raw: RawInterpretation) -> None:
        self._raw = raw

    async def interpret(self, reply: str, proposal: ActionProposal) -> RawInterpretation:  # noqa: ARG002
        return self._raw


class _FakeNotifier:
    def __init__(self) -> None:
        self.asks = 0
        self.reconfirms = 0
        self.clarifies = 0

    async def ask(self, proposal: ActionProposal) -> None:  # noqa: ARG002
        self.asks += 1

    async def reconfirm(self, proposal: ActionProposal) -> None:  # noqa: ARG002
        self.reconfirms += 1

    async def clarify(self, proposal: ActionProposal) -> None:  # noqa: ARG002
        self.clarifies += 1


class _FakeQueue:
    """Records resume enqueues (the continuation's leg-enqueue seam)."""

    def __init__(self) -> None:
        self.enqueued: list[dict] = []

    def count_spent_attempts(self, **_: object) -> int:
        """Spec W1 (D-W1-29): the resume seam asks how many attempts are spent at the head.
        Every resume here lands on a fresh head (the resolver wrote a resolution checkpoint
        first), so the answer is always none, and the key carries no suffix."""
        return 0

    def retire_queued(self, **_: object) -> int:
        """R9-239: a reply retires a stale queued Revived; this fake holds none."""
        return 0

    def count_live_attempts(self, **_: object) -> int:
        return 0

    def bring_forward(self, **_: object) -> bool:
        return False

    def mark_asked_for(self, **_: object) -> int:
        return 0

    def enqueue(self, **kwargs: object) -> None:
        self.enqueued.append(kwargs)


def _seed(engine: Engine, user: str, persona: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, :e)"),
            {"u": user, "e": f"{user}@example.com"},
        )
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :o, 'name: x')"),
            {"p": persona, "o": user},
        )


def _waiting_task(tasks: TaskStore, *, owner: str, persona: str, task_id: str) -> None:
    """Create a task and park it ``waiting(on_user)`` (the gated-leg end state)."""
    tasks.create(
        Task(
            id=task_id,
            owner_id=owner,
            persona_id=persona,
            contract=Contract(goal="win the appeal"),
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    tasks.start(owner, task_id, now=_NOW)
    from persona.tasks import WaitKind

    tasks.begin_wait(owner, task_id, WaitKind.ON_USER, now=_NOW)


def _proposal(owner: str, persona: str, task_id: str, pid: str = "p1") -> ActionProposal:
    return ActionProposal(
        proposal_id=pid,
        owner_id=owner,
        task_id=task_id,
        persona_id=persona,
        categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
        tool_name="send_email",
        arguments=_ARGS,
        description="Send an email to bob@example.com",
        created_at=_NOW,
    )


def _resolver(
    engine: Engine,
    interp: _FakeInterpreter,
    *,
    artifacts: tuple[PersistedArtifact, ...] = (),
    hold: TaskHold | None = None,
    **extra: object,
) -> tuple:
    approvals = ApprovalStore(engine)
    tasks = TaskStore(engine)
    checkpoints = CheckpointStore(engine)
    queue = _FakeQueue()
    continuation = TaskContinuation(task_store=tasks, queue=queue, checkpoint_store=checkpoints)  # type: ignore[arg-type]
    executor = _FakeExecutor(artifacts)
    notifier = _FakeNotifier()
    resolver = ApprovalResolver(
        approvals=approvals,
        tasks=tasks,
        checkpoints=checkpoints,
        continuation=continuation,
        interpreter=interp,
        executor=executor,
        notifier=notifier,
        hold=hold,
    )
    return resolver, approvals, checkpoints, executor, notifier, queue


def _approve() -> _FakeInterpreter:
    return _FakeInterpreter(RawInterpretation(intent=InterpretedIntent.APPROVE, confidence=0.95))


# --- what the resolution carries forward (Spec W1, D-W1-16) -----------------


async def test_the_resolution_checkpoint_carries_the_query_and_source_ledgers(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """An approval decision is not a leg: it asks the world nothing, so what earlier legs
    already searched and read must survive it untouched.

    Dropping them here would be invisible and expensive: every approved task would come
    back with empty ledgers and re-run every search it had already run, while its
    conclusions still claimed the work was done.
    """
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, checkpoints, _e, _n, _q = _resolver(app_engine, _approve())
    tasks = TaskStore(app_engine)
    _waiting_task(tasks, owner="user_a", persona="persona_a", task_id="t1")
    task = tasks.get("user_a", "t1")
    checkpoints.append(
        task,
        TaskCheckpoint(
            task_id="t1",
            leg_id="t1:leg:0",
            checkpoint_seq=0,
            progress_conclusions=("the board rules in writing",),
            queries_run=("husleieloven deposit interest",),
            sources_seen=("https://lovdata.no/a",),
            updated_at=_NOW,
        ),
        spend={},
        now=_NOW,
    )
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "yes send it", "telegram", now=_NOW)

    head = checkpoints.get_latest("user_a", "t1")
    assert head is not None
    assert head.leg_id.startswith("t1:approval:")  # the resolution, not the leg
    assert head.queries_run == ("husleieloven deposit interest",)
    assert head.sources_seen == ("https://lovdata.no/a",)
    # R9-220, on Postgres's JSONB: two checkpoints, one of them a leg.
    assert checkpoints.count_legs("user_a", "t1") == 1


async def test_an_approval_answered_after_a_pause_is_carried_out_and_held(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-239 part 1, on Postgres under RLS: the task parked on the approval, the user paused
    it, then approved. The action runs once, no leg is queued (the claim would consume it),
    and the task is held ACTIVE under its pause so Resume carries it on (D-ORCH-11-18-d (2))."""
    from persona.tasks import TaskState

    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, _c, executor, _n, queue = _resolver(
        app_engine, _approve(), hold=TaskHold(app_engine)
    )
    tasks = TaskStore(app_engine)
    _waiting_task(tasks, owner="user_a", persona="persona_a", task_id="t1")
    tasks.pause("user_a", "t1", now=_NOW)
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    outcome = await resolver.resolve("user_a", "p1", "yes send it", "telegram", now=_NOW)

    assert (len(executor.calls), outcome.resumed, outcome.note, queue.enqueued) == (
        1,
        False,
        APPROVAL_HELD_WHILE_PAUSED,
        [],
    )
    task = tasks.get("user_a", "t1")
    assert (task.state, task.paused) == (TaskState.ACTIVE, True)


# --- verbatim proposal-replay -----------------------------------------------


async def test_approval_replays_exact_payload(migrated_engine: Engine, app_engine: Engine) -> None:
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, checkpoints, executor, _n, queue = _resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    outcome = await resolver.resolve("user_a", "p1", "yes send it", "telegram", now=_NOW)

    assert outcome.executed is True
    # Byte-match: the EXACT proposal payload executed — approve A → execute A, never A′.
    assert executor.calls == [("send_email", _ARGS)]
    # Folded into a resolution checkpoint (head advanced, the conclusion recorded).
    head = checkpoints.get_latest("user_a", "t1")
    assert head is not None
    assert any("Approved + executed" in c for c in head.progress_conclusions)
    # Proposal consumed (the at-most-once terminal); the task resumed.
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED
    assert len(queue.enqueued) == 1


async def test_an_answer_postgres_refuses_still_leaves_the_record_that_it_ran(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-417: JSONB takes no NUL character, so a note holding this answer cannot be saved.

    The action ran all the same: the task is told so in a plain sentence, the proposal is
    used up, and the next step is queued.
    """
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, checkpoints, executor, _n, queue = _resolver(app_engine, _approve())
    executor.answers = "sent\x00 with a stray byte"
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    outcome = await resolver.resolve("user_a", "p1", "yes send it", "telegram", now=_NOW)

    assert (outcome.executed, outcome.resumed, len(executor.calls)) == (True, True, 1)
    head = checkpoints.get_latest("user_a", "t1")
    assert head is not None
    assert head.progress_conclusions[-1].startswith("Approved + executed")
    assert "`send_email`" in head.progress_conclusions[-1]
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED
    assert len(queue.enqueued) == 1


# --- two-layer at-most-once -------------------------------------------------


async def test_duplicated_reply_executes_once(migrated_engine: Engine, app_engine: Engine) -> None:
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, checkpoints, executor, _n, queue = _resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    first = await resolver.resolve("user_a", "p1", "yes", "telegram", now=_NOW)
    # The duplicated C1 reply — the status pre-check no-ops it (proposal is consumed).
    second = await resolver.resolve("user_a", "p1", "yes", "telegram", now=_NOW)

    assert first.executed is True
    assert second.executed is False
    assert len(executor.calls) == 1  # executed exactly once
    assert checkpoints.list_recent("user_a", "t1", limit=10).__len__() == 1  # one resolution cp
    assert len(queue.enqueued) == 1  # one resume


async def test_raced_approve_cas_executes_once(migrated_engine: Engine, app_engine: Engine) -> None:
    # The true-concurrency guard: two resolutions both past the status pre-check (both saw
    # pending) race the proposal CAS — exactly one wins and executes.
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, checkpoints, executor, _n, _q = _resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    proposal = approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    first = await resolver._execute_and_resume(
        "user_a", proposal, _ARGS, "yes", _NOW, carries_edit=False
    )
    second = await resolver._execute_and_resume(
        "user_a", proposal, _ARGS, "yes", _NOW, carries_edit=False
    )

    assert first.executed is True
    assert second.executed is False  # lost the CAS race — no second execution
    assert len(executor.calls) == 1
    assert len(checkpoints.list_recent("user_a", "t1", limit=10)) == 1


# --- the floor is never bypassed --------------------------------------------


async def test_denial_does_not_execute_and_resumes(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _seed(migrated_engine, "user_a", "persona_a")
    deny = _FakeInterpreter(RawInterpretation(intent=InterpretedIntent.DENY, confidence=0.9))
    resolver, approvals, checkpoints, executor, _n, queue = _resolver(app_engine, deny)
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    outcome = await resolver.resolve("user_a", "p1", "nei, vent", "telegram", now=_NOW)

    assert outcome.executed is False
    assert executor.calls == []
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.DENIED
    head = checkpoints.get_latest("user_a", "t1")
    assert head is not None
    assert any("denied" in c.lower() for c in head.progress_conclusions)
    assert len(queue.enqueued) == 1  # the leg resumes to adapt to the denial


async def test_ambiguous_clarifies_once_then_denies(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _seed(migrated_engine, "user_a", "persona_a")
    ambiguous = _FakeInterpreter(
        RawInterpretation(intent=InterpretedIntent.AMBIGUOUS, confidence=0.2)
    )
    resolver, approvals, _cp, executor, notifier, _q = _resolver(app_engine, ambiguous)
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    first = await resolver.resolve("user_a", "p1", "hmm", "telegram", now=_NOW)
    second = await resolver.resolve("user_a", "p1", "kanskje", "telegram", now=_NOW)

    assert first.outcome.value == "clarify"
    assert notifier.clarifies == 1
    # The second ambiguous reply denies (clarify-once-then-deny) — never approves.
    assert second.outcome.value == "deny"
    assert executor.calls == []


async def test_material_modify_reconfirms_without_executing(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _seed(migrated_engine, "user_a", "persona_a")
    modify = _FakeInterpreter(
        RawInterpretation(
            intent=InterpretedIntent.MODIFY,
            confidence=0.95,
            edited_arguments={**_ARGS, "amount": 3000},  # a material change (amount)
        )
    )
    resolver, approvals, _cp, executor, notifier, _q = _resolver(app_engine, modify)
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "yes but 3000kr", "telegram", now=_NOW)

    assert executor.calls == []  # a material edit never executes without re-confirmation
    assert notifier.reconfirms == 1
    proposal = approvals.get_proposal("user_a", "p1")
    assert proposal.status is ProposalStatus.PENDING  # still open, awaiting the re-confirm
    assert proposal.arguments["amount"] == 3000  # the payload was revised in place


async def test_immaterial_modify_executes_edited_payload(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _seed(migrated_engine, "user_a", "persona_a")
    edited = {**_ARGS, "subject": "the appeal (final)"}  # a phrasing change → immaterial
    modify = _FakeInterpreter(
        RawInterpretation(intent=InterpretedIntent.MODIFY, confidence=0.95, edited_arguments=edited)
    )
    resolver, approvals, _cp, executor, _n, _q = _resolver(app_engine, modify)
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "yes, tweak the subject", "telegram", now=_NOW)

    # The EDITED payload executes verbatim (the immaterial phrasing change).
    assert executor.calls == [("send_email", edited)]
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED


# --- the A6 inbox twin: resolve_structured through the SAME floor (Spec A6, B3) -------------


async def test_structured_approve_replays_exact_payload(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The inbox APPROVE (no model) executes the EXACT recorded payload — twin of the NL approve."""
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, _cp, executor, _n, _q = _resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    out = await resolver.resolve_structured(
        "user_a",
        "p1",
        decision=InboxDecision.APPROVE,
        verbatim_reply="approve",
        channel="web",
        now=_NOW,
    )

    assert out.executed is True
    assert executor.calls == [("send_email", _ARGS)]  # verbatim — no model re-derivation
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED


async def test_structured_material_modify_reconfirms_without_executing(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """A structured MODIFY still hits the floor: a material edit re-confirms, never executes."""
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, _cp, executor, notifier, _q = _resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    edited = {**_ARGS, "to": "eve@example.com"}  # a material change (recipient)
    out = await resolver.resolve_structured(
        "user_a",
        "p1",
        decision=InboxDecision.MODIFY,
        edited_arguments=edited,
        verbatim_reply="change recipient",
        channel="web",
        now=_NOW,
    )

    assert out.outcome is not None
    assert out.outcome.value == "modify"
    assert notifier.reconfirms == 1
    assert executor.calls == []  # the floor governs the inbox too — no bypass
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.PENDING


async def test_dual_resolution_inbox_then_chat_resolves_once(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """Idempotent convergence: inbox approves, a later chat reply is a clean 'already handled'."""
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, _cp, executor, _n, _q = _resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    inbox = await resolver.resolve_structured(
        "user_a",
        "p1",
        decision=InboxDecision.APPROVE,
        verbatim_reply="approve",
        channel="web",
        now=_NOW,
    )
    chat = await resolver.resolve("user_a", "p1", "yes", "chat", now=_NOW)  # the twin, second

    assert inbox.executed is True
    assert chat.outcome is None  # reflects, never errors
    assert chat.note == "not_pending"
    assert executor.calls == [("send_email", _ARGS)]  # executed EXACTLY once


async def test_concurrent_chat_and_inbox_resolve_execute_once(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The race, run TRULY concurrently: both surfaces past the pre-check contend the CAS →
    exactly one winner executes, the loser reflects; one execution, one resolution checkpoint."""
    import asyncio

    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, checkpoints, executor, _n, _q = _resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    inbox, chat = await asyncio.gather(
        resolver.resolve_structured(
            "user_a",
            "p1",
            decision=InboxDecision.APPROVE,
            verbatim_reply="approve",
            channel="web",
            now=_NOW,
        ),
        resolver.resolve("user_a", "p1", "yes", "chat", now=_NOW),
    )

    executed = [r for r in (inbox, chat) if r.executed]
    assert len(executed) == 1  # exactly one winner
    assert len(executor.calls) == 1  # one execution — the CAS held under concurrency
    assert len(checkpoints.list_recent("user_a", "t1", limit=10)) == 1  # one resolution checkpoint
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED


async def test_an_approved_action_that_writes_a_file_leaves_a_pointer(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-162: an approved ``file_write`` puts the file in the task's pointer list.

    Before this the resolution checkpoint recorded a SENTENCE about the file and the pointer
    list stayed empty, so the next leg was told nothing had been produced and the completion
    report listed no artifacts for work the user had explicitly approved.
    """
    _seed(migrated_engine, "user_a", "persona_a")
    produced = PersistedArtifact(
        workspace_path="uploads/appeal.pdf", mime_type="application/pdf", size_bytes=2048
    )
    resolver, approvals, checkpoints, _e, _n, _q = _resolver(
        app_engine, _approve(), artifacts=(produced,)
    )
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "yes send it", "telegram", now=_NOW)

    head = checkpoints.get_latest("user_a", "t1")
    assert head is not None
    assert [(p.kind, p.ref) for p in head.artifact_pointers] == [
        ("workspace", "uploads/appeal.pdf")
    ]


async def test_a_denial_carries_the_prior_pointers_through_unchanged(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """A denial executes nothing, so it neither adds nor loses a pointer."""
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, checkpoints, _e, _n, _q = _resolver(
        app_engine,
        _FakeInterpreter(RawInterpretation(intent=InterpretedIntent.DENY, confidence=0.9)),
    )
    tasks = TaskStore(app_engine)
    _waiting_task(tasks, owner="user_a", persona="persona_a", task_id="t1")
    task = tasks.get("user_a", "t1")
    checkpoints.append(
        task,
        TaskCheckpoint(
            task_id="t1",
            leg_id="t1:leg:0",
            checkpoint_seq=0,
            artifact_pointers=(ArtifactPointer(kind="workspace", ref="notes/earlier.md"),),
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "no, do not send it", "telegram", now=_NOW)

    head = checkpoints.get_latest("user_a", "t1")
    assert head is not None
    assert [p.ref for p in head.artifact_pointers] == ["notes/earlier.md"]


# --- what the record says about an EDITED approval (part1 F10) ------------------------------


class _ScriptedInterpreter:
    """Returns one reading per reply, in order (the last one repeats).

    A two-reply conversation needs two readings (the edit, then the confirmation) and the
    point of the test is that the SECOND reply travels the real chain, not that some state was
    set by hand in between.
    """

    def __init__(self, *readings: RawInterpretation) -> None:
        self._readings = list(readings)
        self._seen = 0

    async def interpret(self, reply: str, proposal: ActionProposal) -> RawInterpretation:  # noqa: ARG002
        index = min(self._seen, len(self._readings) - 1)
        self._seen += 1
        return self._readings[index]


class _StatusProbeExecutor:
    """Reads the proposal's durable status from INSIDE the replay.

    ``modified`` only exists between the decision and the consume CAS, which is a few
    milliseconds of wall clock and the entire point of the finding: the status the record keeps
    while the action runs is what tells "approved as proposed" from "approved with my edits".
    Asserting after the fact would only ever see ``consumed``, so the probe looks while it is
    there. The approval's own execution is the real trigger chain; nothing here forces a state.
    """

    def __init__(self, approvals: ApprovalStore, owner_id: str, proposal_id: str) -> None:
        self._approvals = approvals
        self._owner_id = owner_id
        self._proposal_id = proposal_id
        self.calls: list[tuple[str, dict]] = []
        self.status_during_replay: ProposalStatus | None = None

    async def execute(self, tool_name: str, arguments: Mapping) -> ExecutedAction:
        self.calls.append((tool_name, dict(arguments)))
        self.status_during_replay = self._approvals.get_proposal(
            self._owner_id, self._proposal_id
        ).status
        return ExecutedAction(summary="sent")


def _probe_resolver(
    engine: Engine, interp: _FakeInterpreter | _ScriptedInterpreter
) -> tuple[ApprovalResolver, ApprovalStore, _StatusProbeExecutor, _FakeNotifier, CheckpointStore]:
    """A resolver whose executor reports the status the record holds mid-replay."""
    approvals = ApprovalStore(engine)
    tasks = TaskStore(engine)
    checkpoints = CheckpointStore(engine)
    continuation = TaskContinuation(
        task_store=tasks,
        queue=_FakeQueue(),  # type: ignore[arg-type]
        checkpoint_store=checkpoints,
    )
    executor = _StatusProbeExecutor(approvals, "user_a", "p1")
    notifier = _FakeNotifier()
    resolver = ApprovalResolver(
        approvals=approvals,
        tasks=tasks,
        checkpoints=checkpoints,
        continuation=continuation,
        interpreter=interp,
        executor=executor,
        notifier=notifier,
    )
    return resolver, approvals, executor, notifier, checkpoints


async def test_an_edited_approval_lands_modified_and_still_executes(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """An immaterial edit runs the user's wording, and the record says it was the user's."""
    _seed(migrated_engine, "user_a", "persona_a")
    edited = {**_ARGS, "subject": "the appeal (final)"}  # phrasing → immaterial → executes
    modify = _FakeInterpreter(
        RawInterpretation(intent=InterpretedIntent.MODIFY, confidence=0.95, edited_arguments=edited)
    )
    resolver, approvals, executor, _n, _cp = _probe_resolver(app_engine, modify)
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "yes, tweak the subject", "telegram", now=_NOW)

    assert executor.calls == [("send_email", edited)]  # it really ran, on the edited payload
    assert executor.status_during_replay is ProposalStatus.MODIFIED
    # And the consume CAS admits MODIFIED, so an edited approval still reaches the terminal.
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED


async def test_an_as_proposed_approval_still_lands_approved(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The plain yes is untouched: approving what the persona asked for stays ``approved``."""
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, executor, _n, _cp = _probe_resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "yes", "telegram", now=_NOW)

    assert executor.calls == [("send_email", _ARGS)]
    assert executor.status_during_replay is ProposalStatus.APPROVED
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED


async def test_the_reconfirmed_material_edit_lands_modified(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The whole chain: a material edit re-confirms, and the yes that follows is still an edit.

    This is the case the plain reading misses. The user changed the amount, said yes to their
    own version a moment later, and until now the record of that was indistinguishable from
    approving the persona's original figure.
    """
    _seed(migrated_engine, "user_a", "persona_a")
    conversation = _ScriptedInterpreter(
        RawInterpretation(
            intent=InterpretedIntent.MODIFY,
            confidence=0.95,
            edited_arguments={**_ARGS, "amount": 3000},  # material → re-confirm, no execution
        ),
        RawInterpretation(intent=InterpretedIntent.APPROVE, confidence=0.95),
    )
    resolver, approvals, executor, notifier, checkpoints = _probe_resolver(app_engine, conversation)
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "yes but 3000kr", "telegram", now=_NOW)
    assert notifier.reconfirms == 1
    assert executor.calls == []
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.PENDING

    # The user confirms the revised action: a second reply down the SAME live chain.
    await resolver.resolve("user_a", "p1", "yes", "telegram", now=_NOW)

    assert executor.calls == [("send_email", {**_ARGS, "amount": 3000})]
    assert executor.status_during_replay is ProposalStatus.MODIFIED
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED
    # The reopened task record says so too, not only the approval row.
    latest = checkpoints.get_latest("user_a", "t1")
    assert latest is not None
    assert "Approved with your edits" in latest.progress_conclusions[-1]


async def test_an_as_proposed_approval_does_not_claim_an_edit_in_the_task_record(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The conclusion a reopened task shows must not say "with your edits" for a plain yes."""
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, _e, _n, checkpoints = _probe_resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve("user_a", "p1", "yes", "telegram", now=_NOW)

    latest = checkpoints.get_latest("user_a", "t1")
    assert latest is not None
    assert latest.progress_conclusions[-1].startswith("Approved + executed")


async def test_the_structured_inbox_edit_lands_modified_too(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """Twin parity: the inbox click that carries an edit records the same thing chat does."""
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, executor, _n, _cp = _probe_resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    edited = {**_ARGS, "body": "shorter"}  # phrasing → immaterial
    await resolver.resolve_structured(
        "user_a",
        "p1",
        decision=InboxDecision.MODIFY,
        edited_arguments=edited,
        verbatim_reply="tighten it",
        channel="web",
        now=_NOW,
    )

    assert executor.status_during_replay is ProposalStatus.MODIFIED
    assert approvals.get_proposal("user_a", "p1").status is ProposalStatus.CONSUMED


async def test_an_inbox_edit_that_changes_nothing_is_a_plain_approval(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-431: neither the status nor the trail a reopened card reads may claim an edit."""
    _seed(migrated_engine, "user_a", "persona_a")
    resolver, approvals, executor, _n, _cp = _probe_resolver(app_engine, _approve())
    _waiting_task(TaskStore(app_engine), owner="user_a", persona="persona_a", task_id="t1")
    approvals.create_proposal(_proposal("user_a", "persona_a", "t1"))

    await resolver.resolve_structured(
        "user_a",
        "p1",
        decision=InboxDecision.MODIFY,
        edited_arguments=dict(_ARGS),
        verbatim_reply="modify",
        channel="web",
        now=_NOW,
    )

    assert executor.calls == [("send_email", _ARGS)]
    assert executor.status_during_replay is ProposalStatus.APPROVED
    assert approvals.list_edited_proposal_ids("user_a", ["p1"]) == frozenset()
