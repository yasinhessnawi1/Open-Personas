"""The durable task stores — RLS-scoped, audited (Spec A2, T5).

:class:`TaskStore` owns the task entity (CRUD + lifecycle transitions);
:class:`CheckpointStore` owns the append-only checkpoint sequence + the atomic CAS write
that advances the head and accrues the ledger. Both run **owner-scoped through RLS** (every
operation re-binds ``app.current_user_id`` via :func:`~persona_api.db.engine.rls_connection`),
so a cross-tenant reach hits zero rows — the standing adversarial guarantee.

Discipline held here (mirrors A1's ``ScheduleStore``):

* **CQS** — reads only read; mutators write and return the post-mutation :class:`Task` as the
  *confirmation* of the new state, never a query result.
* **One ``AuditEvent`` per mutation** — exactly one ``audit_log`` row per create/transition/
  append (best-effort, never breaks the op — the project's auditability posture).
* **The entity is the source of truth for legality** — transitions call the frozen
  :class:`Task` methods (which raise :class:`~persona.errors.TaskStateError`); the store only
  persists what the entity produced.

**The CAS append (the durable half of A2-R-4).** :meth:`CheckpointStore.append` does the
load-bearing atomic write in ONE transaction: ``INSERT ... ON CONFLICT (task_id,
checkpoint_seq) DO NOTHING`` + an ``UPDATE tasks SET head_checkpoint_seq, ledger_* WHERE
head_checkpoint_seq IS NOT DISTINCT FROM :predecessor``. A re-delivered leg's checkpoint
no-ops the INSERT and the head CAS matches no row → a clean no-op (no double checkpoint, no
double-counted spend). The pure ``Task.advance_checkpoint`` guards the happy path
(strict-successor / non-terminal); the durable CAS handles concurrent re-delivery. The audit
fires only on a real append. (The audit row is a separate best-effort write per the
established ``audit_service`` posture; the load-bearing atomicity is checkpoint + ledger.)
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

from persona.errors import TaskNotFoundError, TaskStateError
from persona.logging import get_logger
from persona.tasks import (
    DEFAULT_CHECKPOINT_TOKEN_BUDGET,
    TERMINAL_STATES,
    AcceptanceStatus,
    CheckpointKind,
    Task,
    checkpoint_id_prefix,
    enforce_checkpoint_budget,
)
from persona.tasks import settle_criteria as gate_criteria
from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from persona_api.db.engine import rls_connection
from persona_api.db.models import audit_log as audit_log_t
from persona_api.db.models import event_triggers as event_triggers_t
from persona_api.db.models import task_checkpoints as checkpoints_t
from persona_api.db.models import tasks as tasks_t
from persona_api.services import audit_service
from persona_api.tasks.serde import (
    checkpoint_values,
    row_to_checkpoint,
    row_to_task,
    task_values,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from persona.tasks import (
        CriterionClaim,
        LegEvidence,
        RejectedClaim,
        SpendKind,
        TaskCheckpoint,
        WaitKind,
    )
    from sqlalchemy import Connection, Engine

__all__ = ["STUCK_AUDIT_ACTION", "CheckpointStore", "TaskStore"]

_log = get_logger("api.tasks.store")

#: The audit action a stuck park writes (R9-219): which dead job it parked on, at which head,
#: or a null job when no job died and trying again cannot help (R9-294).
#: The revival sweep reads it when the dead job's own key no longer matches the head, which
#: is what a leg leaves behind when it appended its checkpoint and then kept failing.
STUCK_AUDIT_ACTION = "task.stuck"

#: How many times a transition decides again after losing a race (R9-247). A race is a
#: window of milliseconds between two controls, so a second read almost always settles it;
#: the bound only stops a pathological flapping row from looping forever.
_TRANSITION_ATTEMPTS = 3


def _as_id_list(value: object) -> list[str]:
    """Coerce a stored JSON id array to ``list[str]`` (community SQLite may hand back text)."""
    if isinstance(value, str):
        loaded = json.loads(value)
        return [str(v) for v in loaded] if isinstance(loaded, list) else []
    if isinstance(value, list):
        return [str(v) for v in value]
    return []


class TaskStore:
    """Owner-scoped, audited CRUD + lifecycle over the ``tasks`` table.

    Construct with the ``persona_app`` RLS engine — every operation re-binds the owner's GUC,
    so the store can never reach another tenant's rows.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # --- reads (CQS: no writes) --------------------------------------------

    def get(self, owner_id: str, task_id: str) -> Task:
        """Fetch one task. Raises :class:`TaskNotFoundError` on a miss (no oracle)."""
        with rls_connection(self._engine, owner_id) as conn:
            row = conn.execute(select(tasks_t).where(tasks_t.c.id == task_id)).mappings().first()
        if row is None:
            raise TaskNotFoundError("task not found", context={"task_id": task_id})
        return row_to_task(row)

    def went_on_after(self, owner_id: str, task_id: str, *, job_id: str) -> bool:
        """Whether a newer leg was queued for the task after this one of its leg jobs."""
        from persona_api.tasks.live_legs import latest_legs

        latest = latest_legs(self._engine, owner_id, [task_id]).get(task_id)
        return latest is not None and latest.id != job_id

    def watches_events(self, owner_id: str, task_id: str) -> bool:
        """Whether an event trigger, paused or not, belongs to the task (a standing watch)."""
        with rls_connection(self._engine, owner_id) as conn:
            found = conn.execute(
                select(event_triggers_t.c.id).where(event_triggers_t.c.task_id == task_id).limit(1)
            ).first()
        return found is not None

    def list_for_owner(self, owner_id: str) -> list[Task]:
        """All of the owner's tasks, newest first.

        Belt and braces (the nav-counts rule, Spec W1 T5): the explicit ``owner_id`` predicate
        is the only scoping on the community engine (no RLS there), and under RLS the policy
        enforces it again even if a future edit dropped the predicate.
        """
        with rls_connection(self._engine, owner_id) as conn:
            rows = (
                conn.execute(
                    select(tasks_t)
                    .where(tasks_t.c.owner_id == owner_id)
                    .order_by(tasks_t.c.created_at.desc())
                )
                .mappings()
                .all()
            )
        return [row_to_task(r) for r in rows]

    def get_by_schedule_id(self, owner_id: str, schedule_id: str) -> Task | None:
        """The task backed by ``schedule_id``, or ``None`` (R9-037's delete-side linkage read).

        Rides the existing partial ``idx_tasks_schedule`` index. Used to capture the
        schedule→task linkage BEFORE a schedule delete — ``tasks.schedule_id`` has an
        ``ON DELETE SET NULL`` FK, so the linkage is unrecoverable once the delete commits.
        """
        with rls_connection(self._engine, owner_id) as conn:
            row = (
                conn.execute(select(tasks_t).where(tasks_t.c.schedule_id == schedule_id))
                .mappings()
                .first()
            )
        return None if row is None else row_to_task(row)

    # --- mutations (CQS: return the post-mutation Task as confirmation) -----

    def create(self, task: Task) -> Task:
        """Persist a new task. Audits ``task.create``."""
        with rls_connection(self._engine, task.owner_id) as conn:
            conn.execute(insert(tasks_t).values(**task_values(task)))
        self._audit(task.owner_id, "task.create", task)
        return task

    def start(self, owner_id: str, task_id: str, *, now: datetime) -> Task:
        """``DEFINED → ACTIVE``."""
        return self._transition(owner_id, task_id, "task.start", lambda t: t.start(now=now))

    def begin_wait(self, owner_id: str, task_id: str, kind: WaitKind, *, now: datetime) -> Task:
        """``ACTIVE → WAITING(kind)``."""
        return self._transition(
            owner_id, task_id, "task.begin_wait", lambda t: t.begin_wait(kind, now=now)
        )

    def resume(self, owner_id: str, task_id: str, *, now: datetime) -> Task:
        """``WAITING → ACTIVE``."""
        return self._transition(owner_id, task_id, "task.resume", lambda t: t.resume(now=now))

    def complete(self, owner_id: str, task_id: str, *, now: datetime) -> Task:
        """``ACTIVE → COMPLETED``."""
        return self._transition(owner_id, task_id, "task.complete", lambda t: t.complete(now=now))

    def fail(self, owner_id: str, task_id: str, *, now: datetime) -> Task:
        """``ACTIVE | WAITING → FAILED``."""
        return self._transition(owner_id, task_id, "task.fail", lambda t: t.fail(now=now))

    def cancel(self, owner_id: str, task_id: str, *, now: datetime) -> Task:
        """``→ CANCELLED`` from any non-terminal state."""
        return self._transition(owner_id, task_id, "task.cancel", lambda t: t.cancel(now=now))

    def pause(self, owner_id: str, task_id: str, *, now: datetime) -> Task:
        """Set the ``paused`` overlay."""
        return self._transition(owner_id, task_id, "task.pause", lambda t: t.pause(now=now))

    def unpause(self, owner_id: str, task_id: str, *, now: datetime) -> Task:
        """Clear the ``paused`` overlay."""
        return self._transition(owner_id, task_id, "task.unpause", lambda t: t.unpause(now=now))

    def cas_unpause(self, owner_id: str, task_id: str, *, now: datetime) -> bool:
        """Atomically clear the ``paused`` overlay iff it is set (the A3 budget-extend gate).

        ``UPDATE ... SET paused=false WHERE id=:id AND paused=true`` — exactly one of two
        concurrent un-pauses wins (the DB serialises the row); the loser sees rowcount 0. This
        is the at-most-once gate the A3 budget extension keys on, so a duplicated extension
        reply cannot double-extend (only the un-pause winner applies the budget bump). Returns
        whether this call cleared the overlay.
        """
        with rls_connection(self._engine, owner_id) as conn:
            result = conn.execute(
                update(tasks_t)
                .where(tasks_t.c.id == task_id, tasks_t.c.paused.is_(True))
                .values(paused=False, updated_at=now)
            )
        if result.rowcount != 1:
            return False
        self._audit(owner_id, "task.unpause", self.get(owner_id, task_id))
        return True

    def cas_pause(self, conn: Connection, owner_id: str, task: Task, *, now: datetime) -> bool:
        """Set the ``paused`` overlay iff clear and the task is live, on the caller's connection.

        For a caller that already holds the task row's lock (the budget gate, R9-158), so the
        pause and its ``task.pause`` audit row commit with the decision that led to them. On
        SQLite a write from a second connection would wait on that same lock, so both are
        written here, on ``conn``. Returns whether this call set the overlay.
        """
        result = conn.execute(
            update(tasks_t)
            .where(
                tasks_t.c.id == task.id,
                tasks_t.c.owner_id == owner_id,
                tasks_t.c.paused.is_(False),
                tasks_t.c.state.not_in([s.value for s in TERMINAL_STATES]),
            )
            .values(paused=True, updated_at=now)
        )
        if result.rowcount != 1:
            return False
        conn.execute(
            insert(audit_log_t).values(
                id=f"audit_{uuid.uuid4().hex}",
                user_id=owner_id,
                action="task.pause",
                target=task.id,
                metadata={"state": task.state.value, "persona_id": task.persona_id},
            )
        )
        return True

    def record_stuck(self, owner_id: str, task_id: str, *, head: str, job_id: str | None) -> None:
        """Record that a stuck park parked on dead job ``job_id`` at head ``head`` (R9-219).

        ``job_id`` is ``None`` when the park has no dead job behind it (R9-294).

        Written on the owner's scope explicitly: the dead-leg sweep runs with no ambient
        tenant, so the audit service's ambient-scope write would be refused by RLS and
        swallowed, and the revival sweep would then find nothing. Best-effort all the same:
        the park is the durable outcome; a missing record only costs the automatic retry,
        which the user can still take with Pick up.
        """
        try:
            with rls_connection(self._engine, owner_id) as conn:
                conn.execute(
                    insert(audit_log_t).values(
                        id=f"audit_{uuid.uuid4().hex}",
                        user_id=owner_id,
                        action=STUCK_AUDIT_ACTION,
                        target=task_id,
                        metadata={"head": head, "job_id": job_id},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - the park stands either way
            _log.warning(
                "could not record the stuck park task_id={tid}: {err}", tid=task_id, err=str(exc)
            )

    def record_run(self, owner_id: str, task_id: str, run_id: str) -> None:
        """Link a leg's agentic run to the task by appending to ``run_ids``.

        A task leg executes a real agentic run; ``run_ids`` is the linkage the Tasks
        surface drills through to the Spec-08 run viewer. Read-modify-write inside ONE
        row-locked transaction (``SELECT ... FOR UPDATE``) — the column is JSON, so an
        append is not a single atomic statement on both dialects. Appending the SAME id
        twice is a no-op, so a caller may safely retry.

        Args:
            owner_id: The RLS scope (the task's owner).
            task_id: The task to link.
            run_id: The ``runs`` row id to append.

        Raises:
            TaskNotFoundError: If the task is not visible to ``owner_id``.
        """
        with rls_connection(self._engine, owner_id) as conn:
            row = conn.execute(
                select(tasks_t.c.run_ids).where(tasks_t.c.id == task_id).with_for_update()
            ).first()
            if row is None:
                raise TaskNotFoundError("task not found", context={"task_id": task_id})
            existing = _as_id_list(row[0])
            if run_id in existing:
                return
            conn.execute(
                update(tasks_t).where(tasks_t.c.id == task_id).values(run_ids=[*existing, run_id])
            )
        audit_service.record(
            engine=self._engine,
            user_id=owner_id,
            action="task.record_run",
            target=task_id,
            metadata={"run_id": run_id},
        )

    def settle_criteria(
        self, owner_id: str, task_id: str, claims: Sequence[CriterionClaim], evidence: LegEvidence
    ) -> tuple[RejectedClaim, ...]:
        """Run acceptance claims through the core gate and persist what it accepts (R9-164).

        The gate (:func:`persona.tasks.acceptance.settle_criteria`) is what decides; this
        method is the durable half. Read-modify-write inside ONE row-locked transaction
        (``SELECT ... FOR UPDATE``), because the contract is a JSON column and two legs of the
        same task settling different criteria must not clobber each other. The re-read inside
        the lock is what makes that true: the claims are applied to the contract as it stands
        NOW, not as it stood when the leg started.

        ``Task.settle_criteria`` re-checks the ids and statements against that contract, so a
        status is the only thing this call can change even if the criteria were assembled
        elsewhere. Statuses only ever move forward (pending to done/failed, failed to done);
        the gate refuses anything else.

        Args:
            owner_id: The RLS scope (the task's owner).
            task_id: The task whose criteria are being settled.
            claims: What the assessor proposed.
            evidence: The durable facts about the leg the claims come from.

        Returns:
            The refused claims, with reasons, for the caller to log. Empty when everything
            landed or nothing was claimed.

        Raises:
            TaskNotFoundError: If the task is not visible to ``owner_id``.
        """
        if not claims:
            return ()
        with rls_connection(self._engine, owner_id) as conn:
            row = (
                conn.execute(select(tasks_t).where(tasks_t.c.id == task_id).with_for_update())
                .mappings()
                .first()
            )
            if row is None:
                raise TaskNotFoundError("task not found", context={"task_id": task_id})
            current = row_to_task(row)
            criteria, rejected = gate_criteria(current.contract, claims, evidence)
            settled = current.settle_criteria(criteria, now=current.updated_at)
            if settled is current:
                return rejected
            conn.execute(
                update(tasks_t)
                .where(tasks_t.c.id == task_id)
                .values(contract_json=settled.contract.model_dump(mode="json"))
            )
        audit_service.record(
            engine=self._engine,
            user_id=owner_id,
            action="task.settle_criteria",
            target=task_id,
            metadata={
                "settled": ",".join(
                    f"{c.id}={c.status.value}"
                    for c in settled.contract.acceptance_criteria
                    if c.status is not AcceptanceStatus.PENDING
                ),
                "rejected": str(len(rejected)),
            },
        )
        return rejected

    # --- internals ----------------------------------------------------------

    def _transition(
        self, owner_id: str, task_id: str, action: str, apply: Callable[[Task], Task]
    ) -> Task:
        """Fetch → apply the entity transition (may raise) → compare-and-set → audit.

        R9-247: the write lands only over the state it was decided from. A writer that
        committed in between (the leg's ``complete`` under a Pause, the user's Pause under the
        leg's ``begin_wait``) makes the compare miss; the transition then re-reads and decides
        again, so the entity's own guards judge the fresh row (a Pause on a task that has just
        completed raises, a completion on a task that has just been paused still completes).
        """
        for _ in range(_TRANSITION_ATTEMPTS):
            current = self.get(owner_id, task_id)
            updated = apply(current)
            if self._persist_state(owner_id, task_id, updated, read=current):
                self._audit(owner_id, action, updated)
                return updated
            _log.info("task transition lost a race; deciding again", task_id=task_id, action=action)
        raise TaskStateError(
            "the task kept changing while this transition was decided",
            context={"task_id": task_id, "action": action},
        )

    def _persist_state(self, owner_id: str, task_id: str, task: Task, *, read: Task) -> bool:
        """RLS-scoped compare-and-set of the transition columns over the state ``read`` held.

        Returns whether the write landed. A miss on a row that still exists is a lost race
        (the caller re-decides); a miss on a row that is gone raises NotFound.
        """
        with rls_connection(self._engine, owner_id) as conn:
            result = conn.execute(
                update(tasks_t)
                .where(
                    tasks_t.c.id == task_id,
                    tasks_t.c.state == read.state.value,
                    tasks_t.c.paused.is_(read.paused),
                    tasks_t.c.wait_kind.is_not_distinct_from(
                        read.wait_kind.value if read.wait_kind is not None else None
                    ),
                )
                .values(
                    state=task.state.value,
                    paused=task.paused,
                    wait_kind=task.wait_kind.value if task.wait_kind is not None else None,
                    updated_at=task.updated_at,
                )
            )
            if result.rowcount == 1:
                return True
            exists = conn.execute(select(tasks_t.c.id).where(tasks_t.c.id == task_id)).first()
        if exists is None:
            raise TaskNotFoundError("task not found", context={"task_id": task_id})
        return False

    def _audit(self, owner_id: str, action: str, task: Task) -> None:
        audit_service.record(
            engine=self._engine,
            user_id=owner_id,
            action=action,
            target=task.id,
            metadata={"state": task.state.value, "persona_id": task.persona_id},
        )


class CheckpointStore:
    """Owner-scoped append-only checkpoint sequence + the atomic CAS write (A2-R-4)."""

    def __init__(
        self, engine: Engine, *, token_budget: int = DEFAULT_CHECKPOINT_TOKEN_BUDGET
    ) -> None:
        self._engine = engine
        self._budget = token_budget

    @property
    def token_budget(self) -> int:
        """What :meth:`append` lets a checkpoint hold, for a writer that must fit in it."""
        return self._budget

    # --- reads (CQS) --------------------------------------------------------

    def get_latest(self, owner_id: str, task_id: str) -> TaskCheckpoint | None:
        """The head checkpoint for a task, or ``None`` before the first leg."""
        with rls_connection(self._engine, owner_id) as conn:
            row = (
                conn.execute(
                    select(checkpoints_t)
                    .where(checkpoints_t.c.task_id == task_id)
                    .order_by(checkpoints_t.c.checkpoint_seq.desc())
                    .limit(1)
                )
                .mappings()
                .first()
            )
        return row_to_checkpoint(row) if row is not None else None

    def list_recent(self, owner_id: str, task_id: str, *, limit: int) -> list[TaskCheckpoint]:
        """The most-recent ``limit`` checkpoints, newest first (the last-N window source)."""
        with rls_connection(self._engine, owner_id) as conn:
            rows = (
                conn.execute(
                    select(checkpoints_t)
                    .where(checkpoints_t.c.task_id == task_id)
                    .order_by(checkpoints_t.c.checkpoint_seq.desc())
                    .limit(limit)
                )
                .mappings()
                .all()
            )
        return [row_to_checkpoint(r) for r in rows]

    def count_legs(self, owner_id: str, task_id: str) -> int:
        """How many legs ran on this task: checkpoints a leg wrote, not every checkpoint (R9-220).

        The head sequence also counts the records written between legs (an obstacle, an
        answered approval, a saved reply), so a task that asked for approval twice reached its
        leg cap four checkpoints early. The kind is read from the ``leg_id`` inside the
        checkpoint (the one field this table's JSON is filtered on), minted by
        :func:`persona.tasks.checkpoint_id`.
        """
        prefix = checkpoint_id_prefix(task_id, CheckpointKind.LEG)
        with rls_connection(self._engine, owner_id) as conn:
            count = conn.execute(
                select(func.count())
                .select_from(checkpoints_t)
                .where(
                    checkpoints_t.c.task_id == task_id,
                    checkpoints_t.c.checkpoint_json["leg_id"]
                    .as_string()
                    .startswith(prefix, autoescape=True),
                )
            ).scalar_one()
        return int(count)

    # --- the atomic CAS append (mutation) -----------------------------------

    def append(
        self,
        task: Task,
        checkpoint: TaskCheckpoint,
        *,
        spend: Mapping[SpendKind, int] | None = None,
        now: datetime,
    ) -> Task:
        """Append ``checkpoint`` and advance the head + ledger atomically (A2-R-4).

        **The CAS predecessor is the checkpoint's OWN predecessor (``seq - 1``)** — the
        job-creation anchor, NOT the live ``task.head``. A re-delivered leg carries the same
        ``checkpoint_seq`` (the job payload fixes it), so once the first delivery advanced the
        head the CAS (``head IS NOT DISTINCT FROM seq-1``) matches no row → a clean no-op. The
        durable CAS is the **single** idempotency mechanism (no second job-layer check). The
        budget gate runs first (so an oversized checkpoint writes nothing); ``advance_checkpoint``
        is the entity guard on the applied path (the durable head was ``seq-1`` → it is valid).

        Args:
            task: The current durable task (freshly fetched; head = ``seq-1`` on a fresh leg).
            checkpoint: The checkpoint to append; ``checkpoint_seq`` is the job-fixed anchor.
            spend: Per-kind leg spend to accrue into the ledger this append.
            now: The write time.

        Returns:
            The post-append task (head advanced + ledger accrued), or — on a re-delivery
            no-op — the current durable task.

        Raises:
            CheckpointTooLargeError: If the checkpoint's accumulating core exceeds the budget.
        """
        return self.append_applied(task, checkpoint, spend=spend, now=now)[0]

    def append_applied(
        self,
        task: Task,
        checkpoint: TaskCheckpoint,
        *,
        spend: Mapping[SpendKind, int] | None = None,
        now: datetime,
    ) -> tuple[Task, bool]:
        """:meth:`append`, and whether the compare-and-set applied (PR 34 review, E).

        A caller that must not claim it wrote something it did not (a saved reply on a
        double submit) reads the flag; a leg's re-delivery is content with :meth:`append`.
        """
        enforce_checkpoint_budget(checkpoint, token_budget=self._budget)
        seq = checkpoint.checkpoint_seq
        predecessor = seq - 1 if seq > 0 else None
        new_ledger = task.ledger
        for kind, micros in (spend or {}).items():
            new_ledger = new_ledger.record(kind, micros)

        with rls_connection(self._engine, task.owner_id) as conn:
            conn.execute(
                pg_insert(checkpoints_t)
                # The row id is minted here rather than by Postgres's server default, in the
                # same text form, so the community engine (which has no such default) can
                # write a checkpoint too.
                .values(id=str(uuid.uuid4()), **checkpoint_values(checkpoint, task.owner_id))
                .on_conflict_do_nothing(constraint="uq_task_checkpoints_task_seq")
            )
            result = conn.execute(
                update(tasks_t)
                .where(
                    tasks_t.c.id == task.id,
                    tasks_t.c.head_checkpoint_seq.is_not_distinct_from(predecessor),
                )
                .values(
                    head_checkpoint_seq=seq,
                    ledger_model_micros=new_ledger.model_micros,
                    ledger_sandbox_micros=new_ledger.sandbox_micros,
                    ledger_external_micros=new_ledger.external_micros,
                    updated_at=now,
                )
            )
            applied = result.rowcount == 1

        if applied:
            # The durable head was seq-1 → the entity's strict-successor guard is satisfied.
            advanced = task.advance_checkpoint(seq, now=now)
            for kind, micros in (spend or {}).items():
                advanced = advanced.record_spend(kind, micros, now=now)
            self._audit_append(task.owner_id, advanced, checkpoint)
            return advanced, True
        # Re-delivery: the head already advanced past seq-1 → a clean no-op (the CAS truth).
        _log.info(
            "checkpoint append no-op (re-delivery)",
            task_id=task.id,
            checkpoint_seq=seq,
        )
        return self._read_task(task.owner_id, task.id), False

    # --- internals ----------------------------------------------------------

    def _read_task(self, owner_id: str, task_id: str) -> Task:
        with rls_connection(self._engine, owner_id) as conn:
            row = conn.execute(select(tasks_t).where(tasks_t.c.id == task_id)).mappings().first()
        if row is None:
            raise TaskNotFoundError("task not found", context={"task_id": task_id})
        return row_to_task(row)

    def _audit_append(self, owner_id: str, task: Task, checkpoint: TaskCheckpoint) -> None:
        metadata: dict[str, Any] = {
            "checkpoint_seq": str(checkpoint.checkpoint_seq),
            "content_hash": checkpoint.content_hash,
            "ledger_total_micros": str(task.ledger.total_micros),
        }
        audit_service.record(
            engine=self._engine,
            user_id=owner_id,
            action="checkpoint.append",
            target=task.id,
            metadata=metadata,
        )
