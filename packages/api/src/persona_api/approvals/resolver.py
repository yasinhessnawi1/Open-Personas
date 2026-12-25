"""The approval resolver — reply → floor → replay → resolution checkpoint → resume (Spec A3, T8).

The orchestrator that closes the approval loop (A3-D-X-approved-execution). A reply arrives on
some channel; the resolver:

1. **reads** the task's one pending proposal (idempotent — a reply for an already-resolved
   proposal is a no-op);
2. **interprets** the reply through the model :class:`ReplyInterpreter`, then **the floor**
   (:func:`persona.approvals.resolve_reply`) — the reply NEVER bypasses the floor's
   default-to-deny / clarify-once / material-modify-re-confirm bound;
3. **records** the verbatim decision (the audit trail);
4. **resolves**:
   - **approve** (or an immaterial **modify**) → the **at-most-once execution gate** (the
     proposal CAS ``pending → approved``, or ``pending → modified`` when what is about to run
     is the user's edited payload). Only the winner **replays the EXACT recorded payload
     verbatim** (the model never re-derives), folds the result into a **resolution
     checkpoint** (the A2 ``CheckpointStore.append`` CAS), resumes the task, and marks the
     proposal ``consumed`` (admitted from either green light via
     :meth:`ProposalStatus.executable`). Once the action has run, none of the three can
     fail the answer or keep another from happening (R9-417);
   - **deny** → the CAS ``pending → denied`` gates a one-time denial checkpoint + resume (the
     leg adapts gracefully — denial is information, not an error);
   - **material modify** → revise the pending payload + re-confirm (stays pending);
   - **clarify** → ask once more (stays pending).

The two-layer at-most-once (the proposal CAS gating execution + the checkpoint CAS gating the
durable progress) guarantees an approved action runs **exactly once** under a duplicated reply
or a re-delivered resume. A process that dies while the action runs leaves the proposal
``approved``, and the task's next step is told so before it starts
(:class:`~persona_api.approvals.record.UnrecordedApprovals`).

Execution, interpretation, and the C0 ask are injected seams (:class:`ActionExecutor` /
:class:`ReplyInterpreter` / :class:`ApprovalNotifier`) so the orchestration is testable
against real stores with fakes for the edges.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from persona.approvals import (
    ActionProposal,
    ApprovalDecision,
    DecisionType,
    InterpretedIntent,
    Materiality,
    ProposalStatus,
    RawInterpretation,
    ResolvedReply,
    resolve_reply,
)
from persona.logging import get_logger
from persona.tasks import UserReply, pointers_from_artifacts
from persona_runtime.interaction_scope import bind_interaction, reset_interaction

from persona_api.approvals.record import AnswerNote, record_answer

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from persona.approvals import ReplyInterpreter
    from persona.schema.tools import PersistedArtifact
    from persona.tasks import ArtifactPointer
    from pydantic import JsonValue

    from persona_api.approvals.store import ApprovalStore
    from persona_api.tasks.continuation import TaskContinuation
    from persona_api.tasks.hold import TaskHold
    from persona_api.tasks.store import CheckpointStore, TaskStore

__all__ = [
    "ACTION_CHANGED",
    "ActionExecutor",
    "ApprovalNotifier",
    "ApprovalResolver",
    "announce_parked_proposal",
    "ExecutedAction",
    "InboxDecision",
    "ResolutionOutcome",
]


class InboxDecision(StrEnum):
    """An explicit, structured approval decision from the A6 inbox (no NL, no model).

    Maps to a deterministic :class:`RawInterpretation` at confidence 1.0 — the click IS the
    interpretation — which runs through the SAME :func:`resolve_reply` floor as a chat reply.
    (No ``clarify``: the inbox never asks a question back at itself.)
    """

    APPROVE = "approve"
    DENY = "deny"
    MODIFY = "modify"


_log = get_logger("api.approvals.resolver")

#: The note when the action was edited after the person saw it: nothing ran, they must look again.
ACTION_CHANGED = "changed"


@dataclass(frozen=True)
class ExecutedAction:
    """What replaying one approved action produced: a summary, and any files it persisted.

    ``artifacts`` is the Spec-28 channel (R9-162). An approved ``file_write`` or
    ``generate_image`` writes real bytes into the workspace, and before this the resolution
    checkpoint recorded only a sentence about it: the file existed and the task's pointer
    list did not know. Empty for the tools that produce only text, which is most of them.
    ``failed`` says the action did not work; ``summary`` then tells the next leg why.
    """

    summary: str
    artifacts: tuple[PersistedArtifact, ...] = ()
    failed: bool = False


class ActionExecutor(Protocol):
    """Executes the EXACT recorded payload verbatim and returns what the replay produced.

    The api wires a plain (un-gated) ``Toolbox`` dispatch — the approval *is* the
    authorisation, so execution does not re-gate. The model never re-derives the call.
    """

    async def execute(
        self, tool_name: str, arguments: Mapping[str, JsonValue]
    ) -> ExecutedAction: ...


class ApprovalNotifier(Protocol):
    """The C0 persona-voiced messages of the approval loop (Originator-backed in the api)."""

    async def ask(self, proposal: ActionProposal) -> None: ...

    async def reconfirm(self, proposal: ActionProposal) -> None: ...

    async def clarify(self, proposal: ActionProposal) -> None: ...

    async def remind(self, proposal: ActionProposal) -> None: ...

    async def expired(self, proposal: ActionProposal) -> None: ...


@dataclass(frozen=True)
class ResolutionOutcome:
    """What a resolve did: enough for tests + observability without over-building.

    ``executed`` means the approved action was run, once. ``failed`` means it was run and did not
    work, so nobody may be told that it did (R9-406).
    """

    outcome: DecisionType | None  # the floor verdict; None on an idempotent no-op
    executed: bool = False
    failed: bool = False
    executed_arguments: Mapping[str, JsonValue] | None = None
    resumed: bool = False
    note: str = ""


async def announce_parked_proposal(
    approvals: ApprovalStore,
    notifier: ApprovalNotifier,
    *,
    owner_id: str,
    proposal_id: str,
) -> None:
    """Voice the C0 "may I do X?" for a proposal that is STILL pending.

    One implementation, two callers: :meth:`ApprovalResolver.announce` and the leg handler's
    notify-on-park hook in ``worker_root``. It is a module function rather than a method
    because the hook has a store and a notifier and none of the resolver's other six
    collaborators, and building a whole resolver to reach one guard is how the second copy
    came to exist in the first place.

    **The guard is the point.** Until 2026-09-15 the wired path was a near-duplicate of this
    that omitted the ``PENDING`` check, so a re-delivered leg job could voice "may I do X?"
    for a proposal the user had already answered. The resolver's copy had the check and no
    callers; the hook had callers and no check (part1 F6, which the sweep recorded as an
    unwired feature and which was really a wired duplicate of one).
    """
    proposal = approvals.get_proposal(owner_id, proposal_id)
    if proposal.status is ProposalStatus.PENDING:
        await notifier.ask(proposal)


class ApprovalResolver:
    """Closes the approval loop: reply → floor → verbatim replay → resolution checkpoint."""

    def __init__(
        self,
        *,
        approvals: ApprovalStore,
        tasks: TaskStore,
        checkpoints: CheckpointStore,
        continuation: TaskContinuation,
        interpreter: ReplyInterpreter,
        executor: ActionExecutor,
        notifier: ApprovalNotifier,
        hold: TaskHold | None = None,
        leg_worker_note: Callable[[], str | None] | None = None,
    ) -> None:
        self._hold = hold
        # R9-358, R9-363: asked only after an answered approval's next leg was queued; a note
        # code when no live worker runs legs, else None. None here (every harness, and an
        # edition with the presence check off): nothing is asked.
        self._leg_worker_note = leg_worker_note
        self._approvals = approvals
        self._tasks = tasks
        self._checkpoints = checkpoints
        self._continuation = continuation
        self._interpreter = interpreter
        self._executor = executor
        self._notifier = notifier

    async def announce(self, owner_id: str, proposal_id: str) -> None:
        """Originate the persona-voiced C0 ask for a freshly-parked proposal (the leg gated)."""
        await announce_parked_proposal(
            self._approvals, self._notifier, owner_id=owner_id, proposal_id=proposal_id
        )

    async def resolve(
        self,
        owner_id: str,
        proposal_id: str,
        reply: str,
        channel: str,
        *,
        now: datetime,
        version: int | None = None,
    ) -> ResolutionOutcome:
        """Resolve a natural-language reply against the pending proposal (the chat twin).

        ``version`` is the payload version the answered question asked about. When the action has
        been edited since, nothing runs and the person is asked about the new one.

        Idempotent; the floor is never bypassed. The model interpretation is the ONLY difference
        from the inbox path — both converge on :meth:`_apply_resolved` (same floor, CAS, record).
        """
        proposal = self._approvals.get_proposal(owner_id, proposal_id)
        if proposal.status is not ProposalStatus.PENDING:
            # A reply for an already-resolved proposal (a re-delivered C1 webhook) — no-op.
            _log.info(
                "resolve no-op (not pending)", proposal_id=proposal_id, status=proposal.status
            )
            return ResolutionOutcome(outcome=None, note="not_pending")
        if version in (None, proposal.version):
            raw = await self._interpreter.interpret(reply, proposal)
            outcome = await self._apply_resolved(
                owner_id, proposal, raw, verbatim_reply=reply, channel=channel, now=now
            )
        else:
            outcome = ResolutionOutcome(outcome=None, note=ACTION_CHANGED)
        if outcome.note == ACTION_CHANGED:
            await self._notifier.reconfirm(self._approvals.get_proposal(owner_id, proposal_id))
        return outcome

    async def resolve_structured(
        self,
        owner_id: str,
        proposal_id: str,
        *,
        decision: InboxDecision,
        edited_arguments: Mapping[str, JsonValue] | None = None,
        verbatim_reply: str,
        channel: str,
        now: datetime,
        version: int | None = None,
    ) -> ResolutionOutcome:
        """Resolve an explicit, structured decision from the A6 inbox (the twin of :meth:`resolve`).

        The click IS the interpretation: a deterministic :class:`RawInterpretation` at confidence
        1.0, fed through the SAME :func:`resolve_reply` floor — genuine twin-parity, not a divergent
        path (a material modify still re-confirms; the model cannot manufacture an approval). No
        model call. Idempotent + exactly-one-winner identically to :meth:`resolve` (the status
        pre-check + the ``transition_proposal`` CAS): a concurrent chat+inbox double-resolve has one
        winner; the loser is a clean ``not_pending`` no-op (the surface reflects 'already handled'
        from the durable record).

        ``version`` is the payload version the card showed. An approve or an edit of an older one is
        refused (``changed``); a denial runs nothing, so it counts for any version.
        """
        proposal = self._approvals.get_proposal(owner_id, proposal_id)
        if proposal.status is not ProposalStatus.PENDING:
            _log.info(
                "resolve_structured no-op (not pending)",
                proposal_id=proposal_id,
                status=proposal.status,
            )
            return ResolutionOutcome(outcome=None, note="not_pending")
        if decision is not InboxDecision.DENY and version not in (None, proposal.version):
            return ResolutionOutcome(outcome=None, note=ACTION_CHANGED)
        raw = _raw_from_decision(decision, edited_arguments)
        return await self._apply_resolved(
            owner_id, proposal, raw, verbatim_reply=verbatim_reply, channel=channel, now=now
        )

    async def _apply_resolved(
        self,
        owner_id: str,
        proposal: ActionProposal,
        raw: RawInterpretation,
        *,
        verbatim_reply: str,
        channel: str,
        now: datetime,
    ) -> ResolutionOutcome:
        """Apply an interpretation through the floor → record → dispatch (shared by both twins).

        The one path both the NL reply and the structured inbox decision converge on: the floor
        (never bypassed), the durable verbatim decision record, and the outcome dispatch.
        """
        prior_decisions = self._approvals.list_decisions(owner_id, proposal.proposal_id)
        clarifications_used = sum(1 for d in prior_decisions if d.type is DecisionType.CLARIFY)
        # A material edit revised this payload earlier and is now being re-confirmed, so the
        # plain "approve" arriving here is an approval OF THE USER'S OWN VERSION of the action.
        # The durable record has to say so; the decision trail is where that is already written.
        already_edited = any(d.type is DecisionType.MODIFY for d in prior_decisions)
        resolved = resolve_reply(
            raw, original_arguments=proposal.arguments, clarifications_used=clarifications_used
        )
        if resolved.outcome is DecisionType.MODIFY and dict(
            resolved.edited_arguments or {}
        ) == dict(proposal.arguments):
            # "Approve with my changes" with nothing changed: a yes to exactly this payload, so
            # neither the decision trail nor the status may speak of an edit (R9-431).
            resolved = ResolvedReply(outcome=DecisionType.APPROVE)
        self._approvals.record_decision(
            owner_id,
            ApprovalDecision(
                decision_id=f"dec_{uuid.uuid4().hex}",
                proposal_id=proposal.proposal_id,
                type=resolved.outcome,
                verbatim_reply=verbatim_reply,
                channel=channel,
                edited_arguments=resolved.edited_arguments,
                decided_at=now,
            ),
        )
        if resolved.outcome is DecisionType.APPROVE:
            return await self._execute_and_resume(
                owner_id,
                proposal,
                proposal.arguments,
                verbatim_reply,
                now,
                carries_edit=already_edited,
            )
        if resolved.outcome is DecisionType.MODIFY:
            return await self._handle_modify(owner_id, proposal, resolved, verbatim_reply, now)
        if resolved.outcome is DecisionType.DENY:
            return await self._deny_and_resume(owner_id, proposal, verbatim_reply, now)
        # CLARIFY — ask once more; the proposal stays pending (the floor caps this at one).
        await self._notifier.clarify(proposal)
        return ResolutionOutcome(outcome=DecisionType.CLARIFY, note="clarified")

    # --- the resolution paths ----------------------------------------------

    async def _handle_modify(
        self,
        owner_id: str,
        proposal: ActionProposal,
        resolved: ResolvedReply,
        reply: str,
        now: datetime,
    ) -> ResolutionOutcome:
        edited = dict(resolved.edited_arguments or {})
        if resolved.materiality is Materiality.MATERIAL:
            # Revise the recorded payload in place + re-confirm (stays pending — never executes
            # a materially-changed action without a fresh confirmation).
            revised = self._approvals.revise_pending_payload(
                owner_id,
                proposal.proposal_id,
                arguments=edited,
                description=f"Run `{proposal.tool_name}` with {edited}",
                now=now,
            )
            if revised is not None:
                await self._notifier.reconfirm(revised)
            return ResolutionOutcome(outcome=DecisionType.MODIFY, note="reconfirm")
        # Immaterial edit → execute the edited payload directly (phrasing change). It is still
        # the user's own wording that goes out, so the record lands MODIFIED, not APPROVED.
        return await self._execute_and_resume(
            owner_id, proposal, edited, reply, now, carries_edit=True
        )

    async def _execute_and_resume(
        self,
        owner_id: str,
        proposal: ActionProposal,
        exec_arguments: Mapping[str, JsonValue],
        reply: str,
        now: datetime,
        *,
        carries_edit: bool,
    ) -> ResolutionOutcome:
        """The at-most-once execution gate: CAS-win → verbatim replay → resolution checkpoint.

        ``carries_edit`` picks which green light the record keeps: ``modified`` when the payload
        about to run is the user's edited version (an immaterial edit executing straight away, or
        the re-confirmation of a material one), ``approved`` when it is the action exactly as the
        persona proposed it. Both execute identically and both consume; the difference is only
        what the record can tell you afterwards, which until now it could not.
        """
        decided = ProposalStatus.MODIFIED if carries_edit else ProposalStatus.APPROVED
        approved = self._approvals.transition_proposal(
            owner_id,
            proposal.proposal_id,
            expected=ProposalStatus.PENDING,
            new=decided,
            now=now,
            version=proposal.version,
        )
        if approved is None:
            current = self._approvals.get_proposal(owner_id, proposal.proposal_id)
            if current.status is ProposalStatus.PENDING:  # edited between the read and here
                return ResolutionOutcome(outcome=None, note=ACTION_CHANGED)
            # Lost the CAS race (a concurrent/duplicated approve already won) — do NOT execute.
            _log.info("execute skipped (lost approve CAS)", proposal_id=proposal.proposal_id)
            return ResolutionOutcome(outcome=DecisionType.APPROVE, executed=False, note="race_lost")

        self._stop_waiting(owner_id, proposal.task_id, now)
        # Verbatim replay, the EXACT recorded payload, never re-derived by the model.
        # R9-253: every proposal is one task leg's, and the replay runs off that leg with
        # nothing bound, so it is bound to the task here: an approved direct write then names
        # the task and records its disclosure fact, as it would have inside the leg.
        interaction_token = bind_interaction("task", proposal.task_id)
        try:
            result = await self._executor.execute(proposal.tool_name, exec_arguments)
        finally:
            reset_interaction(interaction_token)
        # R9-417: the action ran, so nothing below may raise or keep the rest from happening.
        # An error here read as "it didn't go through", and what was left undone let the
        # task ask for the same action again.
        headline = "Approved with your edits" if carries_edit else "Approved"
        answer = AnswerNote(
            lead=f"{headline} + executed: ",
            action=proposal.description,
            tool_name=proposal.tool_name,
            result=result.summary,
        )
        recorded = self._write_resolution_checkpoint(
            proposal, answer, produced=pointers_from_artifacts(result.artifacts), now=now
        )
        resumed, note = self._carry_on(
            owner_id, proposal.task_id, _told(reply, answer, recorded=recorded), now
        )
        if recorded or resumed:
            # Only once the notes or the queued step say that it ran. Until then the open
            # green light is what makes the next step ask (UnrecordedApprovals).
            self._use_up(owner_id, proposal, now)
        if resumed:
            note = await self._note_if_no_live_worker(proposal.task_id)
        _log.info(
            "approved action executed",
            proposal_id=proposal.proposal_id,
            task_id=proposal.task_id,
            resumed=resumed,
            failed=result.failed,
        )
        return ResolutionOutcome(
            outcome=DecisionType.APPROVE,
            executed=True,
            failed=result.failed,
            executed_arguments=dict(exec_arguments),
            resumed=resumed,
            note=note,
        )

    async def _deny_and_resume(
        self, owner_id: str, proposal: ActionProposal, reply: str, now: datetime
    ) -> ResolutionOutcome:
        """Denial is first-class: CAS-gate a one-time denial checkpoint + resume (leg adapts)."""
        denied = self._approvals.transition_proposal(
            owner_id,
            proposal.proposal_id,
            expected=ProposalStatus.PENDING,
            new=ProposalStatus.DENIED,
            now=now,
        )
        if denied is None:
            return ResolutionOutcome(outcome=DecisionType.DENY, resumed=False, note="race_lost")
        answer = AnswerNote(
            lead="User denied: ",
            action=proposal.description,
            tool_name=proposal.tool_name,
            tail=". Adapt the plan or report.",
        )
        recorded = self._write_resolution_checkpoint(proposal, answer, now=now)
        resumed, note = self._carry_on(
            owner_id, proposal.task_id, _told(reply, answer, recorded=recorded), now
        )
        if resumed and await self._note_if_no_live_worker(proposal.task_id):
            from persona_api.services.worker_gate import DECLINE_KEPT_NO_LIVE_WORKER

            note = DECLINE_KEPT_NO_LIVE_WORKER  # R9-363: declined, so no action was done
        return ResolutionOutcome(outcome=DecisionType.DENY, resumed=resumed, note=note)

    def _stop_waiting(self, owner_id: str, task_id: str, now: datetime) -> None:
        """The answer is here, so the task stops waiting for it before the action runs.

        It used to wait until the next step began. A process that died while the action ran
        then left a task that asked for an answer it already had, and that only a person
        could move. Now it is an active task with nothing queued, which the stranded sweep
        carries on by itself. A paused task is left as it is: Resume queues a step for an
        active task, and none may start while the action runs. Best effort: a task that does
        not wait any more, or a failed write, changes nothing about the answer.
        """
        try:
            if not self._tasks.get(owner_id, task_id).paused:
                self._tasks.resume(owner_id, task_id, now=now)
        except Exception as exc:  # noqa: BLE001 - the action must run either way
            _log.info(
                "the task was not moved before its approved action ({error})",
                task_id=task_id,
                error=type(exc).__name__,
            )

    def _carry_on(self, owner_id: str, task_id: str, reply: str, now: datetime) -> tuple[bool, str]:
        """:meth:`_resume_or_hold`, for an answer that is carried out: it never raises.

        When no step could be queued the task is active with nothing queued, and the stranded
        sweep carries it on.
        """
        try:
            return self._resume_or_hold(owner_id, task_id, reply, now)
        except Exception:  # noqa: BLE001 - the answer is carried out; never a 500
            _log.exception("answer carried out but no next step was queued", task_id=task_id)
            return False, ""

    def _use_up(self, owner_id: str, proposal: ActionProposal, now: datetime) -> None:
        """Mark the proposal ``consumed``; one that stays open is closed before the next step."""
        try:
            self._approvals.transition_proposal(
                owner_id,
                proposal.proposal_id,
                # The one admission predicate: whichever green light the decision wrote, it
                # consumes. Naming the set here is what keeps `modified` from being a status
                # that executes and then never reaches the terminal it is supposed to reach.
                expected=ProposalStatus.executable(),
                new=ProposalStatus.CONSUMED,
                now=now,
            )
        except Exception:  # noqa: BLE001 - the action ran; answer, never a 500
            _log.exception(
                "approved action ran but its proposal stayed open",
                proposal_id=proposal.proposal_id,
            )

    def _resume_or_hold(
        self, owner_id: str, task_id: str, reply: str, now: datetime
    ) -> tuple[bool, str]:
        """Queue the next leg, or hold it when the task cannot run (R9-239 part 1).

        The decision has been carried out and folded into the head by now. A paused task's
        leg would be consumed at the claim, and a task that parked on this approval and was
        paused afterwards would stay WAITING with nothing left to move it; at the cap the leg
        would run at zero budget. So the task is held ACTIVE under its pause instead, where
        Resume or Raise cap carries it on from this decision (D-ORCH-11-18-d (2)). Returns
        whether a leg was queued and the note (a code the web renders) the user is shown.

        The hold decides again after it moves the task (PR 34 review): a Resume or Raise cap
        that landed after the read below leaves the task carried on, which is answered as an
        ordinary resumed approval. The action has already run, so a hold that fails is logged
        and answered with ``hold_failed`` rather than raised: the inbox must not show an
        error for a decision that was carried out.
        """
        if self._hold is not None:
            from persona_api.tasks.hold import APPROVAL_HOLD_FAILED, HoldOutcome, held_approval_note

            reason = self._hold.reason(owner_id, self._tasks.get(owner_id, task_id))
            if reason is not None:
                try:
                    where = self._hold.hold(owner_id, task_id, reason, now=now)
                except Exception:  # noqa: BLE001 - the decision ran; answer, never a 500
                    _log.exception("approval carried out but the hold failed", task_id=task_id)
                    return False, APPROVAL_HOLD_FAILED
                if where is HoldOutcome.CARRIED_ON:
                    return True, ""
                if where is HoldOutcome.FINISHED:
                    return False, ""
                return False, held_approval_note(reason)
        self._continuation.resume(owner_id, task_id, UserReply(reply=reply), now=now)
        return True, ""

    async def _note_if_no_live_worker(self, task_id: str) -> str:
        """The note for an answer whose leg was queued while no live worker runs legs (R9-358).

        The decision is carried out and the leg is queued by now, and neither is taken back: a
        worker that comes back picks the leg up. This only decides whether the user is also told the
        task carries on once background work is running again. A check that failed answers
        ``None`` (it logged its own warning), so nothing extra is said. The check is blocking,
        so it runs off the loop; anything it raises is logged and answered with no note, since
        an approval that was carried out must never come back as an error.
        """
        if self._leg_worker_note is None:
            return ""
        try:
            note = await asyncio.to_thread(self._leg_worker_note)
        except Exception as exc:  # noqa: BLE001 - the approval ran; answer, never a 500
            _log.warning(
                "worker presence check after an approval failed ({error}); no note added",
                task_id=task_id,
                error=type(exc).__name__,
            )
            return ""
        return note or ""

    def _write_resolution_checkpoint(
        self,
        proposal: ActionProposal,
        answer: AnswerNote,
        *,
        now: datetime,
        produced: Sequence[ArtifactPointer] = (),
    ) -> bool:
        """Fold the resolution into a new checkpoint; whether the task's notes hold it now."""
        return record_answer(
            self._tasks, self._checkpoints, proposal, answer, now=now, produced=produced
        )


def _told(reply: str, answer: AnswerNote, *, recorded: bool) -> str:
    """The person's reply as the next step reads it, with the answer the notes lack."""
    return reply if recorded else f"{reply} ({answer.plain})"


def _raw_from_decision(
    decision: InboxDecision, edited_arguments: Mapping[str, JsonValue] | None
) -> RawInterpretation:
    """Build the deterministic confidence-1.0 interpretation for a structured inbox decision.

    The inbox click is unambiguous, so it enters the floor at full confidence — but the floor still
    governs (a material modify re-confirms; there is no way to skip it). A ``modify`` without edits
    is a caller error (the inbox must supply the edited payload).
    """
    if decision is InboxDecision.APPROVE:
        return RawInterpretation(intent=InterpretedIntent.APPROVE, confidence=1.0)
    if decision is InboxDecision.DENY:
        return RawInterpretation(intent=InterpretedIntent.DENY, confidence=1.0)
    if edited_arguments is None:
        msg = "a MODIFY inbox decision requires edited_arguments"
        raise ValueError(msg)
    return RawInterpretation(
        intent=InterpretedIntent.MODIFY, confidence=1.0, edited_arguments=edited_arguments
    )
