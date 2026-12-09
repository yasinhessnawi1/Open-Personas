"""The ``delegated_turn`` A0 handler — voice's ask executed on the chat pipeline (Spec A9, T5).

Under the A9 delegation architecture voice never executes with the mid model: a confirmed spoken
task/schedule/autonomy ask crosses as a durable ``delegated_turn`` job (T4), and THIS handler runs
it through the **one audited path** — ``RuntimeFactory.build_conversation_loop`` on the frontier
tier (real tools / K4 / approvals / R7), the same ``ConversationLoop`` an interactive chat turn uses
(A9-D-7). The mid model never parses-for-execution; the frontier re-parses the **verbatim ask**.

The confirmation the chat flow would normally get from a typed "yes" was already given **by voice**
(the spoken echo + "yes", ``provenance=voice``). So the handler drives ``loop.turn(verbatim_ask)``
once — the full pipeline — and:

* if the frontier recognised a **standing intent** (it echoed a pending contract proposal), the
  handler creates it through the **unchanged** ``OriginationService.originate`` (the one create door
  chat uses) — voice's confirmation stands in for the chat "yes"; **no fake user turn**, loop.py
  untouched;
* if the ask was a **now-action**, the loop executed it inline (or blocked on an approval/budget
  gate).

The **outcome** (``succeeded`` / ``blocked_on_approval`` / ``failed``) is recorded durably as a
final assistant message on the call conversation — carrying ``delegation_outcome`` +
``provenance=voice`` + the ``delegation_key`` — BOTH the audit turn AND T6's grounded text (A9-D-7
condition 1: what was ACTUALLY done, never a replay of the echo; condition 2: a blocked turn hands
back the honest-incomplete line, never a fake done). A ``delegated_turn.execute`` ``audit_log`` row
(actor ``voice_delegated``, mirroring A10's ``user_via_ui``) records the consent-vs-execution trail.

The handler is idempotent (A0 at-least-once): the origination key is derived from the delegation key
(stable across worker retries), so a re-run converges on one task; the outcome message is keyed by
``delegation_key`` too. Registered in ``worker_root`` as the task-leg tenant's sibling.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from persona.billing import PlanCode
from persona.errors import CreditsExhaustedError
from persona.jobs import (
    AUTO_TOPUP_JOB_TYPE,
    DELEGATED_TURN_JOB_TYPE,
    LONG_LEASE,
    DelegatedTurnPayload,
    JobTypeSpec,
    RetryPolicy,
    auto_topup_idempotency_key,
    delegated_turn_idempotency_key,
    make_auto_topup_payload,
)
from persona.logging import get_logger
from persona.schema.conversation import Conversation, ConversationMessage
from persona_runtime.interaction_scope import bind_interaction, reset_interaction
from persona_runtime.task_origination import ContractDraft, build_task_originated_event
from sqlalchemy import insert, select, text

from persona_api.billing.messages import CREDITS_EXHAUSTED_DETAIL
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.services import audit_service
from persona_api.services.message_metadata import metadata_from_channel
from persona_api.services.model_tiers import owner_entitled_plan_code
from persona_api.services.origination_service import OriginationService, OriginationStatus
from persona_api.services.turn_charge import delegated_turn_billing_key

if TYPE_CHECKING:
    from persona.jobs import JobContext, JobRegistry
    from sqlalchemy import Engine

    from persona_api.jobs.queue import JobQueue
    from persona_api.services.runtime_factory import RuntimeFactory
    from persona_api.services.task_steering_service import TaskSteeringService
    from persona_api.services.turn_charge import TurnCharger

__all__ = [
    "DelegatedTurnHandler",
    "DelegatedTurnOutcome",
    "TopupTrigger",
    "crosses_auto_topup_line",
    "delegated_turn_queue_ready",
    "queue_topup_trigger",
    "register_delegated_turn_handler",
]

_log = get_logger("api.delegated_turn")

#: The audit-log actor for a voice delegation (mirrors A10's ``user_via_ui`` — A9-D-7 condition 3).
_AUDIT_ACTOR = "voice_delegated"
#: The message ``channel`` modality marking a delegated turn's outcome (attributable, distinct from
#: the V9 ``voice`` transcript turns on the same conversation — the concurrency guard).
_MODALITY = "voice_delegated"
#: Deterministic user-before-assistant ordering offset (mirrors the V9 transcript writer).
_ONE_MICROSECOND = timedelta(microseconds=1)
#: R9-315: the outcome of a delegated turn refused for an empty balance (chat's 402 copy).
#: The ``source`` a delegated charge's auto-top-up trigger names (log attribution only).
_TOPUP_SOURCE = "delegated_turn"
_OUT_OF_CREDITS = f"I couldn't do that, so nothing was changed. {CREDITS_EXHAUSTED_DETAIL}"


class DelegatedTurnOutcome(StrEnum):
    """The durable outcome of a delegated turn (A9-D-7 — T6 reads this to speak the hand-back)."""

    SUCCEEDED = "succeeded"
    BLOCKED_ON_APPROVAL = "blocked_on_approval"
    FAILED = "failed"


class DelegatedTurnHandler:
    """Runs a confirmed spoken ask through the frontier chat pipeline (A9-D-7).

    Args:
        runtime_factory: The app runtime factory — builds the SAME ``ConversationLoop`` an
            interactive chat turn uses (the one audited path; owner-scoped via the executor's
            ``current_user_id`` binding).
        origination_service: The unchanged A4 create door (idempotent + failure-visible).
        steering_service: The unchanged A4 steering door — applies a delegated pause/resume (T7).
        rls_engine: The owner-scoped engine (reads the executor's GUC) for loading the conversation,
            persisting the outcome message, and reading the persona name.
        turn_charger: The chat turn's charge (R9-315): the same pre-flight balance check, price
            and deduct a web chat turn gets (built unfloored, D-ORCH-12-08-a). Required, so an
            unbilled delegated turn is a stated choice (a charger with no credits policy), never
            a forgotten argument.
        topup_trigger: Enqueues the auto-top-up job when a charge crosses the low-balance line
            (Spec M5); ``None`` where no auto-top-up tenant is registered (billing inactive).
    """

    def __init__(
        self,
        *,
        runtime_factory: RuntimeFactory,
        origination_service: OriginationService,
        steering_service: TaskSteeringService,
        rls_engine: Engine,
        turn_charger: TurnCharger,
        topup_trigger: TopupTrigger | None = None,
    ) -> None:
        self._factory = runtime_factory
        self._charger = turn_charger
        self._topup_trigger = topup_trigger
        self._origination = origination_service
        self._steering = steering_service
        self._engine = rls_engine

    async def handle(self, payload: DelegatedTurnPayload, context: JobContext) -> None:
        """Execute the delegated turn on the frontier + record the durable outcome (A9-D-7).

        The executor has already bound ``current_user_id`` to the job owner, so the loop's stores +
        the engine reads below are owner-scoped. At-least-once safe: origination is keyed on the
        delegation, and the outcome message is idempotent on ``delegation_key``.

        R9-315: on a paid plan the turn is charged as the chat turn it is. The balance is checked
        before any model runs (chat's 402 pre-flight), and a turn whose outcome is not a failure
        is charged once, keyed on the job id, so the job's retries never charge twice
        (:meth:`_charge_turn`).
        """
        owner_id = context.owner_id
        conversation_id = payload.conversation_id
        persona_id = payload.persona_id
        delegation_key = delegated_turn_idempotency_key(payload)
        billing_key = delegated_turn_billing_key(context.job_id)

        # The owner approved this charge on the basis that free plans are unaffected: a free
        # owner's turn runs on free models and costs the house nothing, so it is neither
        # refused for credits nor charged. Paid plans follow the chat rules.
        billed = not self._on_free_plan(owner_id, conversation_id)
        if billed and not self._has_credits(owner_id, conversation_id, billing_key):
            outcome, grounded = DelegatedTurnOutcome.FAILED, _OUT_OF_CREDITS
        else:
            outcome, grounded = await self._run_turn(
                payload,
                owner_id=owner_id,
                delegation_key=delegation_key,
                billing_key=billing_key if billed else None,
                job_id=context.job_id,
            )
        self._record_outcome(
            owner_id=owner_id,
            conversation_id=conversation_id,
            persona_id=persona_id,
            delegation_key=delegation_key,
            outcome=outcome,
            grounded=grounded,
            verbatim_ask=payload.verbatim_ask,
        )

    async def _run_turn(
        self,
        payload: DelegatedTurnPayload,
        *,
        owner_id: str,
        delegation_key: str,
        billing_key: str | None,
        job_id: str,
    ) -> tuple[DelegatedTurnOutcome, str]:
        """Run the loop, resolve the outcome, then charge it (``billing_key`` None: unbilled).

        The charge comes AFTER the outcome is resolved, and only for an outcome that is not
        a failure: a turn whose hand-back is a failure line (a refused create, a raise while
        resolving, a loop failure) delivered nothing, so it is not charged (D-ORCH-11-18-y).
        """
        conversation_id = payload.conversation_id
        persona_id = payload.persona_id
        loop: object | None = None
        turn_completed = False
        served: object | None = None
        try:
            loop = await self._factory.build_conversation_loop(persona_id)
            conversation = self._load_conversation(conversation_id, persona_id)

            events: list[dict[str, object]] = []
            reply: list[str] = []

            async def _on_event(event: object) -> None:
                data = getattr(event, "model_dump", None)
                events.append(data(mode="json") if callable(data) else {"type": str(event)})

            # R9-253: a direct write in this turn names its conversation (initiative's gate).
            interaction_token = bind_interaction("conversation", conversation_id)
            try:
                async for chunk in loop.turn(conversation, payload.verbatim_ask, _on_event):
                    delta = getattr(chunk, "delta", None)
                    if delta:
                        reply.append(delta)
                    served = getattr(chunk, "served", None) or served
            finally:
                reset_interaction(interaction_token)
            turn_completed = True

            reply_text = "".join(reply).strip()
            outcome, grounded = await self._resolve_outcome(
                conversation=conversation,
                events=events,
                reply_text=reply_text,
                owner_id=owner_id,
                conversation_id=conversation_id,
                persona_id=persona_id,
                delegation_key=delegation_key,
            )
        except Exception as exc:  # noqa: BLE001 — a delegated-turn failure must be recorded, never crash the worker
            _log.error(
                "delegated turn failed conversation={cid}: {err}", cid=conversation_id, err=str(exc)
            )
            if turn_completed or _loop_served(loop):
                # R9-316 / D-ORCH-11-18-y: chat charges a served turn only where the user kept
                # the answer. Here the outcome is the failure line, so nothing was delivered.
                _log.info(
                    "delegated turn failed after its answer was served; its outcome is the "
                    "failure line, not the answer, so it is not charged; owner={owner} "
                    "conversation={conv}",
                    owner=owner_id,
                    conv=conversation_id,
                )
            return (
                DelegatedTurnOutcome.FAILED,
                "I ran into a problem setting that up, so nothing was changed.",
            )
        if billing_key is not None and outcome is not DelegatedTurnOutcome.FAILED:
            self._charge_turn(
                loop,
                conversation=conversation,
                events=events,
                reply_text=reply_text,
                owner_id=owner_id,
                conversation_id=conversation_id,
                billing_key=billing_key,
                job_id=job_id,
                served=_served_identity(served, events),
            )
        return outcome, grounded

    def _on_free_plan(self, owner_id: str, conversation_id: str) -> bool:
        """Whether the owner is on the free plan, by the plan gate's own read (R9-315).

        The same entitlement :func:`select_plan_tier_registry` chooses the models from, so a
        "free" owner here is one whose turn ran on the free-only models. If the plan cannot
        be read the turn is not charged: the owner approved charging delegated turns only on
        the condition that free plans are never charged, so the fail-safe leans their way.
        """
        try:
            return owner_entitled_plan_code(self._engine, owner_id) == PlanCode.free
        except Exception as exc:  # noqa: BLE001  # a plan lookup must never fail the turn
            _log.warning(
                "delegated turn plan lookup failed, so it is not charged: {err_type}; "
                "owner={owner} conversation={conv}",
                err_type=type(exc).__name__,
                owner=owner_id,
                conv=conversation_id,
            )
            return True

    def _has_credits(self, owner_id: str, conversation_id: str, billing_key: str) -> bool:
        """Chat's pre-flight balance check, before any model runs (R9-315).

        Chat answers 402 before the turn starts when the balance is empty; a delegated turn
        does not run either, and records the failure with the same out-of-credits line.

        A retry of a job that is already charged is not refused: its first try did the work
        and its charge may be what emptied the balance, so refusing it would record "nothing
        was changed" over a task that was set up. The retry charges nothing (the same key,
        the job id). A new job, even for the same ask, has its own key and is refused.
        """
        try:
            self._charger.require_credits(owner_id)
        except CreditsExhaustedError:
            if self._already_charged(billing_key):
                return True
            _log.info(
                "delegated turn refused: no credits; owner={owner} conversation={conv}",
                owner=owner_id,
                conv=conversation_id,
            )
            return False
        return True

    def _already_charged(self, billing_key: str) -> bool:
        """Whether the ledger already holds this job's charge (owner-scoped read)."""
        with self._engine.begin() as conn:
            row = conn.execute(
                text("SELECT 1 FROM credit_transactions WHERE billing_key = :k LIMIT 1"),
                {"k": billing_key},
            ).first()
        return row is not None

    def _charge_turn(
        self,
        loop: object,
        *,
        conversation: Conversation,
        events: list[dict[str, object]],
        reply_text: str,
        owner_id: str,
        conversation_id: str,
        billing_key: str,
        job_id: str,
        served: tuple[str, str],
    ) -> None:
        """Charge a turn whose outcome was not a failure, as chat prices it (R9-315).

        The amount is :meth:`TurnCharger.price` on an unfloored charger (D-ORCH-12-08-a: no
        new minimum charge): the priced cost marked up and rounded up, clamped to the per-turn
        ceiling, and nothing for a zero-cost or unpriced turn. It goes through the idempotent
        deduct keyed on the job id (``billing_key``), so a retry charges nothing.

        Chat finalizes an empty reply with no tool work as an error and charges nothing
        (R9-033); the same turn here is not charged either. A charge that crosses the
        low-balance line enqueues the auto-top-up job, as voice does (Spec M5). A billing
        failure is logged and never turns a done task into a failed one.
        """
        if not reply_text and not (
            _had_tool_activity(events) and _runtime_final_text(conversation)
        ):
            _log.warning(
                "delegated turn produced no reply and no tool work, so it is not charged "
                "(chat finalizes it as an error); owner={owner} conversation={conv}",
                owner=owner_id,
                conv=conversation_id,
            )
            return
        self._note_unpriced(loop, owner_id=owner_id, conversation_id=conversation_id, served=served)
        try:
            charged = self._charger.charge(
                loop,
                owner_id=owner_id,
                conversation_id=conversation_id,
                billing_key=billing_key,
            )
        except Exception as exc:  # noqa: BLE001  # billing must never fail the delegated turn
            _log.opt(exception=True).error(
                "charging a delegated turn did not complete: {err_type}; owner={owner} "
                "conversation={conv}",
                err_type=type(exc).__name__,
                owner=owner_id,
                conv=conversation_id,
            )
            return
        if charged is not None:
            self._trigger_topup(
                owner_id=owner_id,
                conversation_id=conversation_id,
                job_id=job_id,
                old_balance=charged.new_balance + charged.amount,
                new_balance=charged.new_balance,
            )

    def _note_unpriced(
        self, loop: object, *, owner_id: str, conversation_id: str, served: tuple[str, str]
    ) -> None:
        """Log a paid turn that prices to 0 for want of a price, so a pricing gap shows.

        With no floor (D-ORCH-12-08-a), a turn whose basis is ``unpriced`` or whose cost is
        missing is charged nothing; this INFO line names the served provider and model (never
        any user text), so a model missing from the price tables is visible in the logs.
        """
        priced = self._charger.price(loop)
        if priced.amount > 0:
            return
        if priced.cost_cents is not None and priced.cost_basis not in (None, "unpriced"):
            return  # a real zero cost (a free model), not a pricing gap
        provider, model = served
        _log.info(
            "delegated turn priced to 0 credits for want of a price: basis={basis} "
            "provider={provider} model={model}; owner={owner} conversation={conv}",
            basis=priced.cost_basis or "missing",
            provider=provider,
            model=model,
            owner=owner_id,
            conv=conversation_id,
        )

    def _trigger_topup(
        self,
        *,
        owner_id: str,
        conversation_id: str,
        job_id: str,
        old_balance: int,
        new_balance: int,
    ) -> None:
        """Enqueue the auto-top-up job when a charge crossed the low-balance line (Spec M5).

        Its own failure is logged as such and never touches the charge already made.
        """
        if self._topup_trigger is None or not crosses_auto_topup_line(old_balance, new_balance):
            return
        try:
            self._topup_trigger(
                owner_id=owner_id,
                job_id=job_id,
                old_balance=old_balance,
                new_balance=new_balance,
            )
        except Exception as exc:  # noqa: BLE001  # a top-up enqueue must never fail the turn
            _log.opt(exception=True).error(
                "enqueueing the auto-top-up after a delegated charge did not complete: "
                "{err_type}; owner={owner} conversation={conv}",
                err_type=type(exc).__name__,
                owner=owner_id,
                conv=conversation_id,
            )

    async def _resolve_outcome(
        self,
        *,
        conversation: Conversation,
        events: list[dict[str, object]],
        reply_text: str,
        owner_id: str,
        conversation_id: str,
        persona_id: str,
        delegation_key: str,
    ) -> tuple[DelegatedTurnOutcome, str]:
        """Apply steering / create a standing intent / read a now-action — the delegated outcome."""
        # A blocked approval/budget gate ⇒ honest incomplete (A9-D-7 cond. 2), never a fake done.
        if _blocked_on_approval(events):
            name = self._persona_name(persona_id)
            return (
                DelegatedTurnOutcome.BLOCKED_ON_APPROVAL,
                f"I've started it. It needs your OK in your chat with {name}.",
            )
        # A9-T7: a spoken STEERING ask — the frontier emitted a ``task_steering`` (pause/resume)
        # that rides the SAME delegation crossing. Apply it through the unchanged steering door.
        steer = _steering_event(events)
        if steer is not None:
            steered = await self._steering.steer(
                {
                    **steer,
                    "owner_id": owner_id,
                    "conversation_id": conversation_id,
                    "persona_id": persona_id,
                }
            )
            # R9-241, D-ORCH-11-18-e (1): the control's note is spoken whenever it has one
            # (a refusal, or a resume that took under a paused autonomy), never "Done" over it.
            if steered is not None and steered.note:
                return DelegatedTurnOutcome.SUCCEEDED, steered.note
            verb = str(steer.get("verb", "updated"))
            return DelegatedTurnOutcome.SUCCEEDED, f"Done. I've {_verb_past(verb)} that task."
        # A cancel / reschedule the frontier surfaced as a pending confirmation (destructive, so it
        # asks first). Voice is a poor medium for that confirm — hand back the honest-incomplete
        # line so the user resolves it in chat (A9-D-4 applied to destructive steering).
        if _pending_confirm(conversation):
            return (
                DelegatedTurnOutcome.BLOCKED_ON_APPROVAL,
                "I've teed that change up. Confirm it in your chat with "
                f"{self._persona_name(persona_id)} and I'll apply it.",
            )
        # A standing intent: the frontier echoed a pending contract proposal. Voice already
        # confirmed it (provenance=voice), so create through the unchanged origination door.
        draft = _pending_contract_proposal(conversation)
        if draft is not None:
            event = build_task_originated_event(
                draft=draft,
                owner_id=owner_id,
                persona_id=persona_id,
                persona_name=self._persona_name(persona_id),
                conversation_id=conversation_id,
                # Stable anchor: keyed on the delegation, so a worker retry converges on one task.
                assistant_message_id=delegation_key,
            )
            result = await self._origination.originate(dict(event.data))
            if result.status in (OriginationStatus.CREATED, OriginationStatus.IDEMPOTENT):
                goal = result.task.contract.goal if result.task is not None else draft.goal
                return DelegatedTurnOutcome.SUCCEEDED, f"Done. I've set that up: {goal}."
            return (
                DelegatedTurnOutcome.FAILED,
                "I couldn't set that up just now, so nothing was scheduled.",
            )
        # A now-action executed inline — the loop's own reply is the grounded result.
        if reply_text:
            return DelegatedTurnOutcome.SUCCEEDED, reply_text
        return DelegatedTurnOutcome.SUCCEEDED, "Done."

    def _load_conversation(self, conversation_id: str, persona_id: str) -> Conversation:
        """Materialise the call's conversation from the DB (owner-scoped by the executor GUC)."""
        with self._engine.begin() as conn:
            conv = (
                conn.execute(select(conversations_t).where(conversations_t.c.id == conversation_id))
                .mappings()
                .first()
            )
            rows = (
                conn.execute(
                    select(messages_t)
                    .where(messages_t.c.conversation_id == conversation_id)
                    .order_by(messages_t.c.created_at.asc())
                )
                .mappings()
                .all()
            )
        messages = [
            ConversationMessage(
                role=str(r["role"]),  # type: ignore[arg-type]
                content=str(r["content"]),
                created_at=_aware(r["created_at"]),
                # The persisted runtime metadata (channel["runtime_metadata"], the R4
                # rail-escape fix) — so a pending contract proposal echoed on a prior
                # turn is still visible to this handler's confirm read.
                metadata=metadata_from_channel(r.get("channel")),
            )
            for r in rows
            if str(r["role"]) in ("user", "assistant", "system")
        ]
        return Conversation(
            conversation_id=conversation_id,
            persona_id=str(conv["persona_id"]) if conv is not None else persona_id,
            messages=messages,
            compacted_summary=str(conv["compacted_summary"]) if conv is not None else "",
            compacted_up_to=int(conv["compacted_up_to"]) if conv is not None else 0,
        )

    def _record_outcome(
        self,
        *,
        owner_id: str,
        conversation_id: str,
        persona_id: str,
        delegation_key: str,
        outcome: DelegatedTurnOutcome,
        grounded: str,
        verbatim_ask: str,
    ) -> None:
        """Persist the outcome message (T6's grounded text) + the ``delegated_turn.execute`` row."""
        self._persist_outcome_message(
            conversation_id=conversation_id,
            content=grounded,
            outcome=outcome,
            delegation_key=delegation_key,
        )
        audit_service.record(
            engine=self._engine,
            user_id=owner_id,
            action="delegated_turn.execute",
            target=conversation_id,
            metadata={
                "actor": _AUDIT_ACTOR,
                "provenance": "voice",
                "persona_id": persona_id,
                "outcome": outcome.value,
                "delegation_key": delegation_key,
                "verbatim_ask": verbatim_ask[:500],
            },
        )

    def _persist_outcome_message(
        self,
        *,
        conversation_id: str,
        content: str,
        outcome: DelegatedTurnOutcome,
        delegation_key: str,
    ) -> None:
        """Append the final assistant outcome message (idempotent on ``delegation_key``).

        Distinct ``msg_{uuid4}`` id + a monotonic timestamp (the delegated turn runs after the voice
        turns; a per-write offset keeps ordering deterministic) + a ``voice_delegated`` modality on
        ``channel`` — so it never collides with the V9 ``VoiceTranscriptWriter`` turns on the same
        live conversation (distinct ids, ordered ts, attributable — the concurrency guard).
        """
        now = datetime.now(UTC)
        channel = {
            "modality": _MODALITY,
            "delegation_outcome": outcome.value,
            "provenance": "voice",
            "delegation_key": delegation_key,
        }
        with self._engine.begin() as conn:
            # Idempotent: skip if this delegation already recorded an outcome (worker retry).
            existing = conn.execute(
                text(
                    "SELECT 1 FROM messages WHERE conversation_id = :c "
                    "AND channel->>'delegation_key' = :k LIMIT 1"
                ),
                {"c": conversation_id, "k": delegation_key},
            ).first()
            if existing is not None:
                return
            conn.execute(
                insert(messages_t).values(
                    id=f"msg_{uuid.uuid4().hex}",
                    conversation_id=conversation_id,
                    role="assistant",
                    content=content,
                    created_at=now + _ONE_MICROSECOND,
                    channel=channel,
                )
            )

    def _persona_name(self, persona_id: str) -> str:
        """Best-effort persona display name from the ``personas`` row (fallback: the id)."""
        try:
            import yaml as _yaml

            with self._engine.begin() as conn:
                row = (
                    conn.execute(text("SELECT yaml FROM personas WHERE id = :p"), {"p": persona_id})
                    .mappings()
                    .first()
                )
            if row is not None:
                raw = _yaml.safe_load(str(row["yaml"])) or {}
                name = (raw.get("identity") or {}).get("name")
                if isinstance(name, str) and name:
                    return name
        except Exception:  # noqa: BLE001 — a name lookup must never break the delegated turn
            _log.warning("delegated-turn persona name lookup failed persona={p}", p=persona_id)
        return persona_id


class TopupTrigger(Protocol):
    """Enqueues the auto-top-up evaluation for a balance crossing (Spec M5)."""

    def __call__(self, *, owner_id: str, job_id: str, old_balance: int, new_balance: int) -> None:
        """Enqueue one trigger for this job's crossing."""
        ...


def crosses_auto_topup_line(old_balance: int, new_balance: int) -> bool:
    """Whether a charge took the balance across the auto-top-up line (``maybe_auto_topup``'s)."""
    from persona_api.billing.autotopup import AUTO_TOPUP_THRESHOLD_CREDITS  # noqa: PLC0415

    return old_balance >= AUTO_TOPUP_THRESHOLD_CREDITS > new_balance


def queue_topup_trigger(queue: JobQueue) -> TopupTrigger:
    """The auto-top-up enqueue a delegated charge uses: voice's job, from the api side.

    The same canonical payload and key voice's ``enqueue_auto_topup`` writes (``persona.jobs``
    ``make_auto_topup_payload`` / ``auto_topup_idempotency_key``), with the job id standing in
    for voice's call id and turn 0, so a retried job enqueues one trigger. The api worker's
    ``auto_topup_trigger`` tenant then decides eligibility and charges; this never calls
    Stripe.
    """

    def _trigger(*, owner_id: str, job_id: str, old_balance: int, new_balance: int) -> None:
        trigger = make_auto_topup_payload(
            old_balance=old_balance,
            new_balance=new_balance,
            source=_TOPUP_SOURCE,
            call_id=job_id,
            turn_seq=0,
        )
        queue.enqueue(
            type=AUTO_TOPUP_JOB_TYPE,
            owner_id=owner_id,
            payload=trigger.model_dump(),
            idempotency_key=auto_topup_idempotency_key(trigger),
        )

    return _trigger


def _served_identity(served: object | None, events: list[dict[str, object]]) -> tuple[str, str]:
    """The (provider, model) that served the turn, for logs: the chain's stamp, else the tier."""
    provider = getattr(served, "provider", None)
    model = getattr(served, "model", None)
    if isinstance(provider, str) and isinstance(model, str):
        return provider, model
    for event in events:
        data = event.get("data")
        if event.get("type") == "tier" and isinstance(data, dict):
            return "unknown", f"tier:{data.get('tier', 'unknown')}"
    return "unknown", "unknown"


def _loop_served(loop: object) -> bool:
    """Whether the loop served (and priced) its answer before it failed (R9-316)."""
    return getattr(loop, "last_turn_served", False) is True


def _had_tool_activity(events: list[dict[str, object]]) -> bool:
    """Whether the turn dispatched a tool (the chat worker's R9-033 test)."""
    return any(event.get("type") in {"tool_calling", "tool_result"} for event in events)


def _runtime_final_text(conversation: Conversation) -> str:
    """The loop's own write-back text for the turn, if any (the chat worker's R9-033 read)."""
    if not conversation.messages:
        return ""
    final = conversation.messages[-1]
    if final.role != "assistant" or not isinstance(final.content, str):
        return ""
    return final.content.strip()


def _pending_contract_proposal(conversation: Conversation) -> ContractDraft | None:
    """The pending A4 contract proposal on the last assistant turn, if the frontier echoed one.

    Mirrors the chat loop's ``_pending_contract_draft`` read (the ``contract_proposal`` metadata the
    contract gate sets), decoupled so this handler does not import a private loop helper.
    """
    for message in reversed(conversation.messages):
        if message.role != "assistant":
            continue
        raw = message.metadata.get("contract_proposal")
        return ContractDraft.model_validate_json(raw) if isinstance(raw, str) else None
    return None


def _blocked_on_approval(events: list[dict[str, object]]) -> bool:
    """Whether the turn blocked on an approval / budget gate (A3/R7 → honest incomplete)."""
    for event in events:
        if event.get("type") == "asking_user":
            return True
        data = event.get("data")
        if isinstance(data, dict) and data.get("status") == "awaiting_approval":
            return True
    return False


def _steering_event(events: list[dict[str, object]]) -> dict[str, object] | None:
    """The ``task_steering`` event data (verb + task_id) the frontier emitted, if any (A9-T7)."""
    for event in events:
        if event.get("type") == "task_steering":
            data = event.get("data")
            if isinstance(data, dict):
                return dict(data)
    return None


def _pending_confirm(conversation: Conversation) -> bool:
    """Whether the frontier left a destructive steering confirm pending (cancel / reschedule).

    A cancel asks a consequence-aware confirmation (``cancel_proposal``) and a reschedule re-echoes
    the new clause (``reschedule_proposal``) before applying — both need a "yes" the headless
    delegated turn does not supply, so they hand back the honest-incomplete line (A9-T7).
    """
    for message in reversed(conversation.messages):
        if message.role != "assistant":
            continue
        return bool(
            message.metadata.get("cancel_proposal") or message.metadata.get("reschedule_proposal")
        )
    return False


def _verb_past(verb: str) -> str:
    """A spoken past-tense for a steering verb (``pause`` → ``paused``)."""
    return {"pause": "paused", "resume": "resumed", "cancel": "cancelled"}.get(verb, "updated")


def _aware(value: object) -> datetime:
    """Coerce a DB timestamp to tz-aware UTC (community SQLite returns naive)."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.now(UTC)


def delegated_turn_queue_ready(
    *, runtime_factory: object | None, memory_backend: object | None
) -> bool:
    """Whether a worker composed from these can run ``delegated_turn`` jobs (R9-344).

    The turn runs on the runtime factory's loop, and its failure notifier writes through the
    memory backend, so both are needed. The worker root registers the tenant iff this holds,
    and raises an operator alert at startup when it does not on a deployment that talks to a
    voice service: voice is a separate process that cannot read this worker's registry, so
    the worker is the side that has to say that a spoken ask would dead-letter here.
    """
    return runtime_factory is not None and memory_backend is not None


def register_delegated_turn_handler(
    registry: JobRegistry,
    *,
    runtime_factory: RuntimeFactory,
    origination_service: OriginationService,
    steering_service: TaskSteeringService,
    rls_engine: Engine,
    turn_charger: TurnCharger,
    topup_trigger: TopupTrigger | None,
) -> None:
    """Register the ``delegated_turn`` tenant (A9-D-5/D-7): voice's ask on the chat pipeline.

    ``turn_charger`` charges each delegated turn as the chat turn it is (R9-315);
    ``topup_trigger`` enqueues the auto-top-up job on a crossing (``None``: no tenant for it).
    """
    registry.register(
        JobTypeSpec(
            type=DELEGATED_TURN_JOB_TYPE,
            payload_model=DelegatedTurnPayload,
            handler=DelegatedTurnHandler(
                runtime_factory=runtime_factory,
                origination_service=origination_service,
                steering_service=steering_service,
                rls_engine=rls_engine,
                turn_charger=turn_charger,
                topup_trigger=topup_trigger,
            ),
            idempotency_key=delegated_turn_idempotency_key,
            retry=RetryPolicy(max_attempts=3),
            lease=LONG_LEASE,
        )
    )
