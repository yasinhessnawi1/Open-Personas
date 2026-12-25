"""The durable approval store — RLS-scoped, audited, at-most-once (Spec A3, T6).

:class:`ApprovalStore` owns the ``approval_proposals`` + ``approval_decisions`` rows: it
records the gated proposal, runs the **atomic status CAS** that makes approval execution
at-most-once, appends the verbatim decisions (the audit trail), and reads the one pending
proposal a reply resolves. Like :class:`persona_api.tasks.TaskStore` it runs **owner-scoped
through RLS** (every operation re-binds ``app.current_user_id`` via ``rls_connection``), so a
cross-tenant reach hits zero rows.

Discipline held here (mirrors ``TaskStore``):

* **CQS** — reads only read; mutators write and return the persisted entity as confirmation.
* **One ``AuditEvent`` per mutation** — exactly one ``audit_log`` row per create / transition /
  decision (best-effort, never breaks the op).
* **The status CAS is the at-most-once enforcement (A3-D-X-approved-execution).**
  :meth:`transition_proposal` is a single ``UPDATE ... WHERE id=:id AND status=:expected
  RETURNING`` — the DB serialises two concurrent transitions on one proposal (a racing
  double-approve, or approve-vs-expire) so exactly one wins; the loser gets ``None``. This is
  the same effectively-once shape as ``CheckpointStore.append``'s head CAS — a read-check-then-
  update would reopen the double-execution hole A3 exists to close.
* **One-pending-aware create.** A second ``pending`` proposal on a task trips the partial-unique
  index; the store surfaces that as the *existing* pending proposal (idempotent — the task's
  single referent), never a raw ``IntegrityError`` (criterion 4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from persona.approvals import ActionProposal, ApprovalDecision, ProposalStatus
from persona.errors import ApprovalNotFoundError
from persona.logging import get_logger
from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from persona_api.approvals.serde import (
    as_utc,
    decision_values,
    proposal_values,
    row_to_decision,
    row_to_proposal,
)
from persona_api.db.engine import aware_utc, rls_connection
from persona_api.db.models import approval_decisions as decisions_t
from persona_api.db.models import approval_proposals as proposals_t
from persona_api.db.models import connector_conversations as connector_conversations_t
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import tasks as tasks_t
from persona_api.services import audit_service

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from sqlalchemy import ColumnElement, Connection, Engine

__all__ = ["ApprovalStore", "AskedQuestion", "on_the_same_screen", "remember_asked_in"]

_log = get_logger("api.approvals.store")

#: The partial-unique index that enforces one pending proposal per task (criterion 4).
_ONE_PENDING_CONSTRAINT = "uq_one_pending_proposal_per_task"


@dataclass(frozen=True)
class AskedQuestion:
    """The last question about a proposal, read together with the version it asks about."""

    message_id: str | None
    delivered_at: datetime | None
    version: int


def remember_asked_in(
    proposal: ActionProposal, conn: Connection, conversation_id: str, message_id: str
) -> None:
    """Note where the question was asked last: that is the message an answer stands under.

    On the connection that saves the message, which is the owner's (RLS). ``proposal`` is what the
    message describes: when the action was edited since, the message asks about nothing any more.
    """
    conn.execute(
        update(proposals_t)
        .where(
            proposals_t.c.id == proposal.proposal_id,
            proposals_t.c.payload_version == proposal.version,
        )
        .values(
            asked_in_conversation_id=conversation_id,
            asked_in_message_id=message_id,
            asked_in_delivered_at=None,
        )
    )


def on_the_same_screen(column: ColumnElement[str], conversation_id: str) -> ColumnElement[bool]:
    """Whether ``column`` is this conversation, or one the person reads in the same chat.

    One chat of a chat app holds a conversation for each persona, all on one screen.
    """
    here, beside = connector_conversations_t.alias(), connector_conversations_t.alias()
    conversations = (
        select(beside.c.conversation_id)
        .join(
            here,
            (beside.c.owner_id == here.c.owner_id)
            & (beside.c.platform == here.c.platform)
            & (beside.c.channel_key == here.c.channel_key),
        )
        .where(here.c.conversation_id == conversation_id)
    )
    return or_(column == conversation_id, column.in_(conversations))


class ApprovalStore:
    """Owner-scoped, audited store over ``approval_proposals`` + ``approval_decisions``.

    Construct with the ``persona_app`` RLS engine — every operation re-binds the owner's GUC,
    so the store can never reach another tenant's rows.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    # --- reads (CQS: no writes) --------------------------------------------

    def get_proposal(self, owner_id: str, proposal_id: str) -> ActionProposal:
        """Fetch one proposal. Raises :class:`ApprovalNotFoundError` on a miss (no oracle)."""
        with rls_connection(self._engine, owner_id) as conn:
            row = (
                conn.execute(select(proposals_t).where(proposals_t.c.id == proposal_id))
                .mappings()
                .first()
            )
        if row is None:
            raise ApprovalNotFoundError("proposal not found", context={"proposal_id": proposal_id})
        return row_to_proposal(row)

    def get_pending_for_task(self, owner_id: str, task_id: str) -> ActionProposal | None:
        """The task's single pending proposal (the one referent a reply resolves), or ``None``."""
        with rls_connection(self._engine, owner_id) as conn:
            row = (
                conn.execute(
                    select(proposals_t).where(
                        proposals_t.c.task_id == task_id,
                        proposals_t.c.status == ProposalStatus.PENDING.value,
                    )
                )
                .mappings()
                .first()
            )
        return row_to_proposal(row) if row is not None else None

    def list_pending_for_owner(self, owner_id: str) -> list[ActionProposal]:
        """Every pending proposal across the owner's tasks (the A6 inbox), oldest first.

        RLS-scoped to the owner. Ordered by ``created_at`` so the longest-waiting (nearest to the
        expiry sweep) sits first — the inbox's triage order.
        """
        with rls_connection(self._engine, owner_id) as conn:
            rows = (
                conn.execute(
                    select(proposals_t)
                    .where(
                        # belt and braces: explicit owner predicate + RLS (Spec W1 T5).
                        proposals_t.c.owner_id == owner_id,
                        proposals_t.c.status == ProposalStatus.PENDING.value,
                    )
                    .order_by(proposals_t.c.created_at.asc())
                )
                .mappings()
                .all()
            )
        return [row_to_proposal(r) for r in rows]

    def list_recently_resolved_for_owner(
        self, owner_id: str, *, limit: int = 10
    ) -> list[ActionProposal]:
        """The owner's most recently DECIDED proposals, newest first (the inbox's "handled" half).

        Everything that is no longer ``pending``: approved, modified, denied, expired, consumed.
        Without this the inbox could only ever show open proposals, so what the record said about
        a decision lived exactly as long as the browser tab did. Reopening the page now shows
        the same sentence the decision showed, read back from the durable row.

        RLS-scoped, with the explicit owner predicate alongside it (Spec W1 T5). Ordered by
        ``updated_at`` (the status-change time), so the thing just decided sits first.
        """
        with rls_connection(self._engine, owner_id) as conn:
            rows = (
                conn.execute(
                    select(proposals_t)
                    .where(
                        proposals_t.c.owner_id == owner_id,
                        proposals_t.c.status != ProposalStatus.PENDING.value,
                    )
                    .order_by(proposals_t.c.updated_at.desc())
                    .limit(limit)
                )
                .mappings()
                .all()
            )
        return [row_to_proposal(r) for r in rows]

    def list_edited_proposal_ids(
        self, owner_id: str, proposal_ids: Sequence[str]
    ) -> frozenset[str]:
        """Which of these proposals carry a user edit, from the durable decision trail.

        A ``modify`` decision row is the permanent evidence that the user changed the action
        before saying yes. The proposal's own status carries that too (``modified``), but only
        until execution consumes it, and ``consumed`` alone cannot tell an edited action from
        an as-proposed one. This read is what lets a reopened record still say "with your
        edits" a week later.

        One query for the whole page (never one per row). An empty input asks nothing.
        """
        if not proposal_ids:
            return frozenset()
        with rls_connection(self._engine, owner_id) as conn:
            rows = conn.execute(
                select(decisions_t.c.proposal_id)
                .where(
                    decisions_t.c.owner_id == owner_id,
                    decisions_t.c.proposal_id.in_(list(proposal_ids)),
                    decisions_t.c.type == "modify",
                )
                .distinct()
            ).all()
        return frozenset(str(r[0]) for r in rows)

    def list_started_for_task(
        self, owner_id: str, task_id: str
    ) -> list[tuple[ActionProposal, datetime]]:
        """The task's approved actions that were never used up, each with when it was approved.

        The green light lasts only while the action runs: once the task knows what came of it,
        the proposal is ``consumed``. One that is read here outside of that moment was cut off
        by a process that died (R9-417). Oldest first; almost always empty.
        """
        with rls_connection(self._engine, owner_id) as conn:
            rows = (
                conn.execute(
                    select(proposals_t)
                    .where(
                        proposals_t.c.owner_id == owner_id,
                        proposals_t.c.task_id == task_id,
                        proposals_t.c.status.in_(
                            sorted(s.value for s in ProposalStatus.executable())
                        ),
                    )
                    .order_by(proposals_t.c.updated_at.asc())
                )
                .mappings()
                .all()
            )
        return [(row_to_proposal(r), cast("datetime", aware_utc(r["updated_at"]))) for r in rows]

    def list_pending_for_conversation(
        self, owner_id: str, conversation_id: str
    ) -> list[ActionProposal]:
        """The pending proposals that can be answered in this conversation, newest first.

        The A6 chat-twin reader. A proposal belongs to the conversation its question was asked in
        (R9-406), or, for one asked before that was remembered, to its task's. The task is parked
        ``waiting(on_user)`` (the shape a gated leg leaves; ``state='waiting'`` /
        ``wait_kind='on_user'`` mirror ``TaskState.WAITING`` / ``WaitKind.ON_USER``). RLS-scoped
        through both tables. No schema invariant forbids >1 task per conversation, so there can be
        several: which one a reply is about is for the caller to say (R9-405).
        """
        with rls_connection(self._engine, owner_id) as conn:
            rows = (
                conn.execute(
                    select(proposals_t)
                    .select_from(proposals_t.join(tasks_t, proposals_t.c.task_id == tasks_t.c.id))
                    .where(
                        func.coalesce(
                            proposals_t.c.asked_in_conversation_id, tasks_t.c.conversation_id
                        )
                        == conversation_id,
                        proposals_t.c.status == ProposalStatus.PENDING.value,
                        tasks_t.c.state == "waiting",
                        tasks_t.c.wait_kind == "on_user",
                    )
                    .order_by(proposals_t.c.created_at.desc())
                )
                .mappings()
                .all()
            )
        return [row_to_proposal(r) for r in rows]

    def asked_in(self, owner_id: str, proposal_id: str) -> str | None:
        """The conversation the question was asked in, or ``None`` if it was not or it is gone."""
        with rls_connection(self._engine, owner_id) as conn:
            # The join: a community database from before the column has it without a foreign key,
            # so there the id outlives a deleted conversation.
            return conn.execute(
                select(conversations_t.c.id)
                .join(proposals_t, proposals_t.c.asked_in_conversation_id == conversations_t.c.id)
                .where(proposals_t.c.id == proposal_id)
            ).scalar()

    def asked_by(self, owner_id: str, message_id: str) -> str | None:
        """The proposal whose question this message is, whatever its status, or ``None``."""
        with rls_connection(self._engine, owner_id) as conn:
            return conn.execute(
                select(proposals_t.c.id).where(proposals_t.c.asked_in_message_id == message_id)
            ).scalar()

    def question(self, owner_id: str, proposal_id: str) -> AskedQuestion:
        """The last question about this proposal. One read: an edit takes the question away in the
        same write that raises the version, so what is returned here belongs together."""
        with rls_connection(self._engine, owner_id) as conn:
            row = conn.execute(
                select(
                    proposals_t.c.asked_in_message_id,
                    proposals_t.c.asked_in_delivered_at,
                    proposals_t.c.payload_version,
                ).where(proposals_t.c.id == proposal_id)
            ).one()
        delivered_at = row.asked_in_delivered_at
        return AskedQuestion(
            message_id=row.asked_in_message_id,
            delivered_at=as_utc(delivered_at) if delivered_at is not None else None,
            version=row.payload_version,
        )

    def mark_delivered(self, owner_id: str, message_id: str, *, now: datetime) -> None:
        """Note that a chat app has taken this question. A no-op for any other message."""
        with rls_connection(self._engine, owner_id) as conn:
            conn.execute(
                update(proposals_t)
                .where(proposals_t.c.asked_in_message_id == message_id)
                .values(asked_in_delivered_at=now)
            )

    def forget_questions(self, owner_id: str, conversation_id: str, *, keep: str | None) -> None:
        """Another message goes out in this chat, so a yes there is no longer about a question.

        The message id goes too, and not only the time: a question on its way is then not marked
        as delivered afterwards. ``keep`` is the id of the message that goes out.
        """
        others = [] if keep is None else [proposals_t.c.asked_in_message_id != keep]
        with rls_connection(self._engine, owner_id) as conn:
            conn.execute(
                update(proposals_t)
                .where(
                    proposals_t.c.owner_id == owner_id,
                    on_the_same_screen(proposals_t.c.asked_in_conversation_id, conversation_id),
                    *others,
                )
                .values(asked_in_message_id=None, asked_in_delivered_at=None)
            )

    def list_decisions(self, owner_id: str, proposal_id: str) -> list[ApprovalDecision]:
        """The append-only decisions for a proposal, oldest first (the audit trail)."""
        with rls_connection(self._engine, owner_id) as conn:
            rows = (
                conn.execute(
                    select(decisions_t)
                    .where(decisions_t.c.proposal_id == proposal_id)
                    .order_by(decisions_t.c.decided_at.asc())
                )
                .mappings()
                .all()
            )
        return [row_to_decision(r) for r in rows]

    # --- mutations (CQS: return the persisted entity as confirmation) -------

    def create_proposal(self, proposal: ActionProposal) -> ActionProposal:
        """Record a gated proposal; idempotent against the one-pending index (criterion 4).

        On a one-pending conflict (a second open proposal on the task — a re-delivered gated
        leg) the existing pending proposal is returned as the task's single referent, never a
        raw ``IntegrityError``. Any other integrity error (a bad FK) propagates.
        """
        try:
            with rls_connection(self._engine, proposal.owner_id) as conn:
                conn.execute(insert(proposals_t).values(**proposal_values(proposal)))
        except IntegrityError as exc:
            if self._is_one_pending_conflict(exc):
                existing = self.get_pending_for_task(proposal.owner_id, proposal.task_id)
                if existing is not None:
                    _log.info(
                        "proposal create no-op (one pending per task)",
                        task_id=proposal.task_id,
                        existing_id=existing.proposal_id,
                    )
                    return existing
            raise
        self._audit(
            proposal.owner_id,
            "approval.proposal.create",
            proposal.proposal_id,
            {"task_id": proposal.task_id, "status": proposal.status.value},
        )
        return proposal

    def transition_proposal(
        self,
        owner_id: str,
        proposal_id: str,
        *,
        expected: ProposalStatus | frozenset[ProposalStatus],
        new: ProposalStatus,
        now: datetime,
        version: int | None = None,
    ) -> ActionProposal | None:
        """Atomic status CAS (A3-D-X-approved-execution): the at-most-once enforcement point.

        ``UPDATE ... SET status=:new WHERE id=:id AND status IN :expected RETURNING``: exactly
        one of two concurrent transitions out of ``expected`` wins (the DB serialises the row);
        the loser returns ``None``. Only the transition that wins should run the side effect
        (e.g. replay the approved payload), so a racing double-approve cannot double-execute.

        ``expected`` takes a SET as well as a single status so the consume step can name
        :meth:`ProposalStatus.executable` (approved **or** modified) as one predicate rather
        than spelling the members out at the call site and forgetting one. A set is still a
        single CAS: ``IN`` narrows the same one row, and only one caller can leave it.

        Args:
            owner_id: The RLS scope.
            proposal_id: The proposal to transition.
            expected: The status, or set of statuses, the row must currently hold.
            new: The status to move it to.
            now: The transition time (tz-aware UTC).
            version: The payload version the row must still have. Given before an execution, so
                neither the arguments from before an edit nor new ones nobody saw can run.

        Returns:
            The post-transition :class:`ActionProposal`, or ``None`` if no row was in an
            ``expected`` state (already transitioned / lost the race) or at ``version``.
        """
        same_version = [] if version is None else [proposals_t.c.payload_version == version]
        allowed = frozenset({expected}) if isinstance(expected, ProposalStatus) else expected
        with rls_connection(self._engine, owner_id) as conn:
            row = (
                conn.execute(
                    update(proposals_t)
                    .where(
                        proposals_t.c.id == proposal_id,
                        proposals_t.c.status.in_(sorted(s.value for s in allowed)),
                        *same_version,
                    )
                    .values(status=new.value, updated_at=now)
                    .returning(*proposals_t.c)
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        proposal = row_to_proposal(row)
        self._audit(
            owner_id,
            f"approval.proposal.{new.value}",
            proposal_id,
            {"from": ",".join(sorted(s.value for s in allowed)), "to": new.value},
        )
        return proposal

    def revise_pending_payload(
        self,
        owner_id: str,
        proposal_id: str,
        *,
        arguments: dict[str, Any],
        description: str,
        now: datetime,
    ) -> ActionProposal | None:
        """Update a *pending* proposal's payload in place (the material-modify re-confirm path).

        A material edit revises the recorded payload + description and keeps the proposal
        ``pending`` (the single open state) for re-confirmation — it never opens a second
        proposal. Returns the revised proposal, or ``None`` if it was no longer pending.
        The question asked before was about the old payload, so it goes in the same write.
        """
        with rls_connection(self._engine, owner_id) as conn:
            row = (
                conn.execute(
                    update(proposals_t)
                    .where(
                        proposals_t.c.id == proposal_id,
                        proposals_t.c.status == ProposalStatus.PENDING.value,
                    )
                    .values(
                        arguments_json=arguments,
                        description=description,
                        updated_at=now,
                        payload_version=proposals_t.c.payload_version + 1,
                        asked_in_message_id=None,
                        asked_in_delivered_at=None,
                    )
                    .returning(*proposals_t.c)
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        proposal = row_to_proposal(row)
        self._audit(
            owner_id, "approval.proposal.revised", proposal_id, {"task_id": proposal.task_id}
        )
        return proposal

    def mark_reminded(
        self, owner_id: str, proposal_id: str, *, now: datetime
    ) -> ActionProposal | None:
        """CAS the remind-once marker (A3-D-2, T9): fire a reminder exactly once.

        ``UPDATE ... SET reminded_at=:now WHERE id=:id AND status='pending' AND reminded_at IS
        NULL RETURNING`` — the ``reminded_at IS NULL`` guard makes a double-sweep a no-op (only
        the first sweep wins). Status stays ``pending`` (the one-pending index is undisturbed).

        Returns the proposal if this sweep claimed the reminder, else ``None`` (already
        reminded / no longer pending).
        """
        with rls_connection(self._engine, owner_id) as conn:
            row = (
                conn.execute(
                    update(proposals_t)
                    .where(
                        proposals_t.c.id == proposal_id,
                        proposals_t.c.status == ProposalStatus.PENDING.value,
                        proposals_t.c.reminded_at.is_(None),
                    )
                    .values(reminded_at=now, updated_at=now)
                    .returning(*proposals_t.c)
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        proposal = row_to_proposal(row)
        self._audit(
            owner_id, "approval.proposal.reminded", proposal_id, {"task_id": proposal.task_id}
        )
        return proposal

    def record_decision(self, owner_id: str, decision: ApprovalDecision) -> ApprovalDecision:
        """Append a decision (verbatim reply + channel) — the audit trail (criterion 9).

        Append-only: a clarify-then-approve keeps both rows. The composite FK pins this row's
        ``owner_id`` to its proposal's owner (a cross-owner decision is impossible).
        """
        with rls_connection(self._engine, owner_id) as conn:
            conn.execute(insert(decisions_t).values(**decision_values(decision, owner_id)))
        self._audit(
            owner_id,
            f"approval.decision.{decision.type.value}",
            decision.proposal_id,
            {"channel": decision.channel},
        )
        return decision

    # --- internals ----------------------------------------------------------

    @staticmethod
    def _is_one_pending_conflict(exc: IntegrityError) -> bool:
        """True iff the integrity error is the one-pending partial-unique index violation."""
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        return constraint == _ONE_PENDING_CONSTRAINT

    def _audit(self, owner_id: str, action: str, target: str, metadata: dict[str, str]) -> None:
        audit_service.record(
            engine=self._engine,
            user_id=owner_id,
            action=action,
            target=target,
            metadata=metadata,
        )
