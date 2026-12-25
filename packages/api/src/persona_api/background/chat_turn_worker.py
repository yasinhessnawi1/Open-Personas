"""Detached chat-turn worker + in-process event bus (spec P1, T1+T2b, D-P1-detached-execution).

A chat turn executes as a detached ``asyncio.Task`` so a client disconnect
(navigate / reload / tab close) **no longer cancels it** — the persona keeps
working until it decides to stop. Mirrors ``RunRegistry`` (``run_worker.py``)
1:1; the chat-shaped differences:

- the live queue carries ``("event", RunEvent)`` / ``("chunk", StreamChunk)`` /
  ``("done", payload)`` / ``("error", payload)`` items + a ``None`` sentinel, so
  the SSE tail interleaves tool events and text deltas in true emission order and
  ends with the same ``done`` payload shape the old inline ``stream_chat`` sent;
- the ``tier`` event is **captured into the ``done`` payload** (not a frame),
  matching the inline contract (the router's real choice rides ``done``);
- there is **no** ``responses`` queue (no ask-user) and **no** ``CancelToken``
  (``ConversationLoop.turn`` exposes none — an explicit cancel is a task-level
  ``cancel()``, D-P1-cancel);
- the registry is keyed by **``conversation_id``** (one-active-turn — D-P1-one-active-turn).

Persistence is the injected :class:`ChatTurnSink` (``messages``-backed —
``MessagesTurnSink``). Checkpoints are **throttled** (D-P1-cadence): a tool event
flushes immediately; text deltas debounce by char-count / wall-time (never
per-token). On CLEAN completion the worker finalizes, **deducts credits** (the
D-08-6 revision — bill regardless of client presence, D-P1-billing-contract),
runs the best-effort ``on_complete`` hook (an edit re-title), and emits ``done``;
cancel/error finalize the partial WITHOUT billing, with two exceptions, each charged once
under a key rooted on the turn's assistant message id: a person's stop, for the part used
(TC0), and an error raised after the loop served and priced the answer (R9-316: its
write-back was refused), only on a surface that keeps the streamed text on an error (the
web chat, not the connectors).
In-process + single-worker
(D-08-5); a restart loses the task — the checkpointed partial remains, reconciled
to ``interrupted`` by the startup sweep (D-P1-restart-sweep).
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Protocol

from persona.logging import get_logger
from persona_runtime.interaction_scope import (
    InteractionRef,
    bind_interaction,
    reset_interaction,
)

from persona_api.background.shutdown import cancel_and_wait
from persona_api.config import DEFAULT_CHAT_TURN_SHUTDOWN_TIMEOUT_S
from persona_api.errors import TurnAlreadyActiveError
from persona_api.middleware.rls_context import current_user_id
from persona_api.sandbox import (
    SandboxRequestContext,
    reset_sandbox_request_context,
    set_sandbox_request_context,
)
from persona_api.services.closing import close_quietly
from persona_api.services.turn_charge import CHAT_TURN_REASON, TurnCharger
from persona_api.services.user_facing_errors import (
    TURN_UNSAVED_CODE,
    TURN_UNSAVED_MESSAGE,
    owner_on_free_plan,
    user_facing_error_message,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from contextvars import Token
    from typing import Any

    from persona.backends import StreamChunk
    from persona.billing import BillingConfig
    from persona.schema.conversation import Conversation
    from persona_runtime.agentic.events import RunEvent
    from persona_runtime.loop import ConversationLoop
    from sqlalchemy import Engine

    from persona_api.billing import StripeGateway
    from persona_api.editions.credits_policy import CreditsPolicy
    from persona_api.initiative.verb_service import InitiativeVerbService
    from persona_api.jobs.queue import JobQueue
    from persona_api.services.origination_service import OriginationService
    from persona_api.services.task_reschedule_service import TaskRescheduleService
    from persona_api.services.task_steering_service import TaskSteeringService

_log = get_logger("api.chat_turn_worker")

__all__ = ["ChatTurnHandle", "ChatTurnRegistry", "ChatTurnSink", "served_turn_billing_key"]

# Throttle knobs (D-P1-cadence): flush a text checkpoint at most this often.
# Never per-token; a tool event always flushes immediately regardless.
_CHECKPOINT_CHAR_THRESHOLD = 256
_CHECKPOINT_INTERVAL_S = 1.0

#: How long to wait before each question to OpenRouter for the real cost of a stopped call
#: (TC0). Its record is not there at once; after the last try the estimate is charged.
_STOPPED_COST_WAITS_S = (1.0, 4.0)

# The bare ledger reason of a chat turn (the shared charger's flat-floor reason).
_FLAT_CHARGE_REASON = CHAT_TURN_REASON


def _loop_served(loop: object) -> bool:
    """Whether the loop served (and priced) its answer before it failed (R9-316).

    ``is True``: a loop shape without the R9-316 surface (or a mock whose attribute is
    merely truthy) keeps the old uncharged error.
    """
    return getattr(loop, "last_turn_served", False) is True


def _held_by(loop: object) -> dict[str, str]:
    """The waiting decision of a turn that ended unfinished (``held_if_unfinished``)."""
    held = getattr(loop, "held_if_unfinished", None)
    return held if isinstance(held, dict) else {}


def served_turn_billing_key(assistant_message_id: str) -> str:
    """The idempotency key of a stopped turn (TC0) or one whose write-back failed (R9-316).

    Rooted on the turn's assistant message id, which is minted per turn
    (``msg_<uuid4>``) and never reused (a regenerate mints a new one), so the key is
    unique across the whole ledger as R9-196 requires, and the same turn can never
    be charged twice.
    """
    return f"{_FLAT_CHARGE_REASON}:{assistant_message_id}"


#: R9-333: the ``kind`` of the entry that ends a saved turn's event log with its outcome.
#: The persisted log (``messages.stream_events``, served to the web as ``events``) is
#: the turn's stream; the live error frame reaches only a client still listening, so a
#: turn the user must be told about also writes that frame's code here, where a page
#: refresh or a reattach after a dropped stream reads it.
TURN_OUTCOME_KIND = "turn_outcome"


def turn_outcome_entry(code: str) -> dict[str, object]:
    """The event-log entry that saves a turn's outcome on its message row (R9-333)."""
    return {"kind": TURN_OUTCOME_KIND, "code": code}


class ChatTurnSink(Protocol):
    """The persistence seam the worker calls (``MessagesTurnSink`` is the impl).

    Both methods are **sync** (the worker runs them inline, like ``RunRegistry``'s
    ``_persist_*``). ``finalize``'s ``status`` ∈ {complete, cancelled, error}.
    """

    def checkpoint(
        self,
        *,
        conversation_id: str,
        assistant_message_id: str,
        content: str,
        events: list[dict[str, object]],
    ) -> None:
        """Persist the in-progress partial (throttled cadence is the worker's call)."""
        ...

    def finalize(
        self,
        *,
        conversation_id: str,
        assistant_message_id: str,
        conversation: Conversation,
        status: str,
        content: str,
        events: list[dict[str, object]],
        tier: str | None = None,
        held: dict[str, str] | None = None,
    ) -> None:
        """Write the terminal turn (``complete`` finalizes + updates conversation state)."""
        ...


class ChatTurnHandle:
    """The in-process state of one running chat turn (one per conversation)."""

    def __init__(self, conversation_id: str, owner_id: str, assistant_message_id: str) -> None:
        self.conversation_id = conversation_id
        self.owner_id = owner_id
        self.assistant_message_id = assistant_message_id
        #: Live tail: events / chunks / done / error in emission order, ``None``-terminated.
        self.events: asyncio.Queue[tuple[str, object] | None] = asyncio.Queue()
        self.task: asyncio.Task[None] | None = None
        #: Spec R7 (R7-D-4): the durable long-op concurrency slot token held for this
        #: turn's lifetime. Reserved in ``start_chat_turn`` (pre-persist) and released
        #: in ``_run_turn``'s terminal ``finally`` — so a client disconnect (the turn
        #: keeps running, detached) never frees the slot early, and a crash/error/cancel
        #: still releases it. ``None`` = no cap wired (community / uncapped).
        self.op_token: str | None = None
        #: Accumulating partial response (the checkpoint source of truth).
        self._content: list[str] = []
        self.event_log: list[dict[str, object]] = []
        #: Set by :meth:`ChatTurnRegistry.request_cancel` to distinguish an
        #: explicit user cancel (→ finalize ``cancelled``) from a shutdown cancel.
        self.cancel_requested = False
        #: The turn's task has taken its first step (:meth:`ChatTurnRegistry._run_turn`).
        #: A task cancelled before that never runs at all, so nothing would be cleaned up.
        self.began = False
        #: A person stopped this turn (:meth:`ChatTurnRegistry.request_stop`), so the part it
        #: used is charged. A turn cancelled for a delete is not.
        self.stopped = False
        #: The answer is saved as ``complete`` and charged; only its follow-up steps are
        #: left (the task it agreed to create, a reschedule). A user's stop comes too late, and a
        #: reader that is stopped has a whole answer in :attr:`content` (R9-412).
        self.completed = False
        #: Whether this turn's clean completion newly queued a ``title_refresh`` job.
        #: Read by the edit re-title hook, which runs after it (PR #73 review L1).
        self.title_refresh_queued = False
        # Throttle accounting (D-P1-cadence).
        self._chars_since_flush = 0
        self._last_flush = 0.0

    @property
    def content(self) -> str:
        return "".join(self._content)


class ChatTurnRegistry:
    """App-scoped registry of in-flight chat turns. Single-worker, in-process (D-08-5).

    Keyed by ``conversation_id`` — the one-active-turn invariant (D-P1-one-active-turn).
    ``credits_policy`` (+ ``rls_engine`` for its scope) wires the deduct on the
    detached completion path (D-P1-billing-contract); ``None`` → no billing
    (the unit-test / community-unmetered shape).
    """

    def __init__(
        self,
        *,
        sink: ChatTurnSink,
        rls_engine: Engine | None = None,
        credits_policy: CreditsPolicy | None = None,
        gateway: StripeGateway | None = None,
        credits_per_turn: int = 1,
        proportional_credits: bool = True,
        max_turn_credits: int = 500,
        billing_config: BillingConfig | None = None,
        job_queue: JobQueue | None = None,
        origination_service: OriginationService | None = None,
        task_steering_service: TaskSteeringService | None = None,
        task_reschedule_service: TaskRescheduleService | None = None,
        initiative_verb_service: InitiativeVerbService | None = None,
        delivers_images: bool = True,
        delivers_streamed_text_on_error: bool = False,
        shutdown_timeout_s: float = DEFAULT_CHAT_TURN_SHUTDOWN_TIMEOUT_S,
    ) -> None:
        if shutdown_timeout_s <= 0:
            msg = "shutdown_timeout_s must be positive"
            raise ValueError(msg)
        self._sink = sink
        # R9-313: how long ``aclose`` waits for the cancelled turns, all together.
        self._shutdown_timeout_s = shutdown_timeout_s
        # R9-308: whether this registry's surface can show a generated image. Bound onto
        # each turn's request context, where the chat image charge reads it; the connector
        # registry passes False, so a persona's image on Telegram is made and not charged.
        self._delivers_images = delivers_images
        # R9-316: whether the user still has the streamed text when a turn ends on an error
        # frame. The web chat keeps what streamed on screen, so a turn that failed only at
        # its write-back was delivered and is charged (``_bill_served_failure``). A connector
        # sends only the failure message (``_collect_reply`` drops the text), so nothing
        # was delivered and nothing is charged (D-ORCH-11-18-y). Off unless a surface says.
        self._delivers_streamed_text_on_error = delivers_streamed_text_on_error
        self._engine = rls_engine
        # Spec M4 T7b: the Stripe gateway drives Pro auto-top-up off the hot path (fired
        # after a deduct that CROSSES below $2). None → community/flag-off (no auto-top-up).
        self._gateway = gateway
        self._topup_tasks: set[asyncio.Task[None]] = set()
        # The turn's price and deduct (R9-315: shared with the delegated voice turn).
        # Spec M2 (D-M2-5): proportional to the loop's recorded turn cost, floored at
        # ``credits_per_turn``; ``proportional_credits=False`` is the pre-M2 flat charge
        # (the rollback hatch, PERSONA_API_PROPORTIONAL_CREDITS). Spec M2 review: the
        # proportional amount is clamped to ``max_turn_credits`` (<= 0 disables it).
        # Spec M3 (T1b): the ONE credit formula + ``BillingConfig`` (markup, default
        # 1.0, byte-identical to the pre-M3 ceil); chat carries no per-call infra.
        self._charger = TurnCharger(
            credits_policy=credits_policy,
            rls_engine=rls_engine,
            reason=CHAT_TURN_REASON,
            credits_per_turn=credits_per_turn,
            proportional_credits=proportional_credits,
            max_turn_credits=max_turn_credits,
            billing_config=billing_config,
        )
        # Spec K2 (T8d): off-critical-path synthesis enqueue at the turn boundary.
        # Relocated from the old inline ``stream_turn`` to the detached worker's
        # clean-completion path; ``None`` → no-op (D-K2-2).
        self._job_queue = job_queue
        # Spec A4 (A4-D-X): on a confirm turn the loop emits a ``task_originated`` event;
        # this service creates the A2 task + A1 schedule on the clean-completion path.
        # ``None`` → no-op (the unmetered/unit-test shape).
        self._origination_service = origination_service
        # Spec A4 (T9b): apply a conversational steering verb (pause/resume/cancel) to a live task.
        self._task_steering_service = task_steering_service
        # Spec A8 (T6): apply a user-confirmed conversational reschedule through the CAS door.
        self._task_reschedule_service = task_reschedule_service
        # Spec A5 (T10): applies the initiative-verb family (dial + ledger-anchored
        # confirm/decline). None → the events are ignored (the pre-activation posture).
        self._initiative_verb_service = initiative_verb_service
        self._handles: dict[str, ChatTurnHandle] = {}
        # TC0: stopped turns whose charge waits for OpenRouter's real cost.
        self._unsettled: dict[asyncio.Task[None], tuple[ChatTurnHandle, ConversationLoop]] = {}

    @property
    def delivers_images(self) -> bool:
        """Whether turns run here can show a generated image (R9-308)."""
        return self._delivers_images

    @property
    def delivers_streamed_text_on_error(self) -> bool:
        """Whether an errored turn's streamed text still reaches the user (R9-316)."""
        return self._delivers_streamed_text_on_error

    def get(self, conversation_id: str) -> ChatTurnHandle | None:
        return self._handles.get(conversation_id)

    def start(
        self,
        *,
        conversation_id: str,
        owner_id: str,
        assistant_message_id: str,
        loop: ConversationLoop,
        conversation: Conversation,
        user_message: str,
        on_complete: Callable[[], Awaitable[None]] | None = None,
        op_token: str | None = None,
        **turn_kwargs: object,
    ) -> ChatTurnHandle:
        """Create a handle and launch the turn as a detached ``asyncio.Task``.

        ``on_complete`` is an optional best-effort async hook run AFTER a clean
        completion (an edited first message queues its re-title); its failure
        never affects the turn. ``op_token``
        (R7-D-4) is the durable long-op concurrency slot reserved by the caller
        pre-persist; the worker releases it in its terminal ``finally``. Raises
        :class:`TurnAlreadyActiveError` if a turn is already running for this
        conversation (block, don't queue — D-P1-one-active-turn).
        """
        if conversation_id in self._handles:
            raise TurnAlreadyActiveError(
                "a turn is already running for this conversation",
                context={"conversation_id": conversation_id},
            )
        handle = ChatTurnHandle(conversation_id, owner_id, assistant_message_id)
        handle.op_token = op_token
        self._handles[conversation_id] = handle
        handle.task = asyncio.create_task(
            self._run_turn(handle, loop, conversation, user_message, on_complete, turn_kwargs)
        )
        return handle

    def request_cancel(self, conversation_id: str) -> bool:
        """Explicit user cancel (mirrors ``/runs/{id}/cancel``): flag + cancel the task.

        Returns ``True`` if a live turn was cancelled. The flag tells ``_run_turn``
        to finalize ``cancelled`` (vs a shutdown cancel, which does not finalize).
        A turn that has not begun is only flagged: it ends itself at its start.
        """
        handle = self._handles.get(conversation_id)
        if handle is None or handle.task is None or handle.task.done():
            return False
        handle.cancel_requested = True
        if handle.began:
            handle.task.cancel()
        return True

    def request_stop(self, conversation_id: str, *, message_id: str | None = None) -> bool:
        """A person's stop: :meth:`request_cancel`, but never of a turn that has completed (TC0).

        A stop that lands while a completed turn runs its follow-up steps would drop the
        task its saved and charged answer says was created. Such a turn counts as ended.
        A stopped turn is charged for the part it used (:meth:`_bill_stopped_turn`).
        Deleting the conversation or persona still uses ``request_cancel``, which stops both
        and charges nothing. With ``message_id`` only the turn writing that message is
        stopped, so a stop that arrives late cannot end the next answer.
        """
        handle = self._handles.get(conversation_id)
        if handle is None or handle.completed:
            return False
        if message_id is not None and message_id != handle.assistant_message_id:
            return False
        if not self.request_cancel(conversation_id):
            return False
        handle.stopped = True
        return True

    async def _run_turn(
        self,
        handle: ChatTurnHandle,
        loop: ConversationLoop,
        conversation: Conversation,
        user_message: str,
        on_complete: Callable[[], Awaitable[None]] | None,
        turn_kwargs: dict[str, object],
    ) -> None:
        """Drive the loop, stream to the queue, checkpoint, finalize, bill, end the stream.

        Runs OUTSIDE any request scope, so it binds the owner's RLS contextvar
        (else the checkpoint/finalize/deduct writes scope to '' and affect 0 rows)
        and a per-conversation sandbox context for the file/code tools — the
        ``run_worker._run`` discipline verbatim. Both are reset in ``finally``.
        """
        handle.began = True
        token = current_user_id.set(handle.owner_id)
        sandbox_token = set_sandbox_request_context(
            SandboxRequestContext(
                owner_id=handle.owner_id,
                conversation_id=handle.conversation_id,
                delivers_images=self._delivers_images,
            )
        )
        interaction_token: Token[InteractionRef | None] | None = None
        handle._last_flush = time.monotonic()
        # R9-020: snapshot the PRE-turn message count now — the loop appends this
        # turn's user+assistant pair to ``conversation.messages`` while it runs, so
        # a post-loop ``len()`` is the new total, not the prior one. The durable
        # truth after a clean completion is exactly ``prior + 2`` (open_turn's two
        # rows, finalized), which is what the title-refresh crossing window needs.
        prior_message_count = len(conversation.messages)
        tier = "frontier"  # fallback; replaced by the router's real choice (tier event)
        routing: dict[str, object] | None = None
        last_chunk: StreamChunk | None = None
        error_message: str | None = None
        error_is_user_facing = False
        # R9-316: the loop raised AFTER it served and priced the answer (its write-back
        # was refused). Charged once below on a surface that delivered the streamed text.
        served_before_failure = False
        originated: Mapping[str, Any] | None = None
        steered: Mapping[str, Any] | None = None
        rescheduled: Mapping[str, Any] | None = None
        initiative_verbed: Mapping[str, Any] | None = None

        async def _on_event(event: RunEvent) -> None:
            nonlocal tier, routing, originated, steered, rescheduled, initiative_verbed
            if event.type == "tier":
                # The router's tier choice rides the terminal `done` payload — it
                # is NOT a frame and NOT in the persisted event-log (it lives on
                # the `tier_used` column via finalize).
                tier = str(event.data.get("tier", tier))
                routing = event.data.get("routing")  # Spec 31; may be None
                return
            if event.type == "task_originated":
                # Spec A4: an internal create-instruction, not an SSE frame — captured here,
                # acted on the clean-completion path (after the confirm turn is persisted). The
                # runtime loop knows neither the tenant nor the message id; the worker injects
                # both from its handle (owner_id = RLS scope; assistant_message_id = the primary
                # idempotency anchor — this confirm turn's stable id).
                originated = {
                    **event.data,
                    "owner_id": handle.owner_id,
                    "assistant_message_id": handle.assistant_message_id,
                }
                return
            if event.type == "task_steering":
                # Spec A4 (T9b): an internal pause/resume/cancel instruction — the worker injects
                # the tenant + conversation/persona (so a failed cancel can surface an
                # un-suppressible account on this conversation) and applies it on completion.
                steered = {
                    **event.data,
                    "owner_id": handle.owner_id,
                    "conversation_id": handle.conversation_id,
                    "persona_id": conversation.persona_id,
                }
                return
            if event.type == "initiative_verb":
                # Spec A5 (T10): a dial/confirm/decline instruction — the worker injects the
                # tenant + persona and applies it on the clean-completion path.
                initiative_verbed = {
                    **event.data,
                    "owner_id": handle.owner_id,
                    "persona_id": conversation.persona_id,
                }
                return
            if event.type == "task_rescheduled":
                # Spec A8 (T6): a user-confirmed conversational reschedule — the worker injects the
                # tenant and applies it through the CAS door on the clean-completion path.
                rescheduled = {**event.data, "owner_id": handle.owner_id}
                return
            handle.event_log.append(event.model_dump(mode="json"))
            await handle.events.put(("event", event))
            self._checkpoint(handle, force=True)  # tool events flush immediately

        status = "complete"
        try:
            # R9-253: a direct write here names its interaction (initiative's gate). Bound
            # inside the try, so a raise cannot skip the cleanup in its finally.
            interaction_token = bind_interaction("conversation", handle.conversation_id)
            try:
                if handle.cancel_requested:  # stopped before the turn began
                    raise asyncio.CancelledError
                # ``turn_kwargs`` (turn_has_image / images / documents /
                # document_context) is built + validated by ``start_chat_turn`` and
                # forwarded opaquely; the worker stays loop-signature-agnostic.
                async for chunk in loop.turn(conversation, user_message, _on_event, **turn_kwargs):  # type: ignore[arg-type]
                    last_chunk = chunk
                    if chunk.delta:
                        handle._content.append(chunk.delta)
                        handle.event_log.append({"kind": "text", "delta": chunk.delta})
                        handle._chars_since_flush += len(chunk.delta)
                    await handle.events.put(("chunk", chunk))
                    self._checkpoint(handle, force=False)  # throttled
                if handle.cancel_requested and not handle.stopped:
                    # The loop finished a task change before it let the cancel through
                    # (TC0). A person's stop then came too late, but a delete still counts.
                    status = "cancelled"
            except asyncio.CancelledError:
                # Explicit user cancel → finalize the partial as ``cancelled`` (billed
                # below only for a person's stop). A shutdown cancel (aclose) is NOT a
                # user cancel: re-raise so the task ends without a terminal write.
                if not handle.cancel_requested:
                    raise
                status = "cancelled"
            except Exception as exc:  # noqa: BLE001 — a background task must never crash silently
                _log.error(
                    "chat turn {cid} failed: {err}", cid=handle.conversation_id, err=str(exc)
                )
                status = "error"
                served_before_failure = _loop_served(loop)
                # R9-097: the FULL exception is logged above and stays the
                # diagnostic record; what reaches the user is sanitised. A tier
                # exhaustion stringifies to the provider names, model ids, tier
                # and error classes it tried — our vendor mix and routing
                # strategy, shown to anyone who hits a busy moment, and useless
                # to them besides. Unmapped exceptions pass through unchanged.
                safe = user_facing_error_message(
                    exc, on_free_plan=self._on_free_plan(handle.owner_id)
                )
                # R9-097 (remainder): whether the text is SHOWABLE travels with it.
                # A consumer outside this process cannot re-derive it from the
                # string, and the connector proved why that matters: it received
                # this message and, unable to tell a sanitised sentence from a raw
                # exception, discarded every one in favour of generic copy. So a
                # capacity blip on Telegram read "something went wrong on my end"
                # while the same blip in the web app said the models were busy and
                # to try again shortly. The flag lets a remote surface forward the
                # good sentence and keep falling back for everything else.
                error_message = safe or str(exc)
                error_is_user_facing = safe is not None

            # R9-033 defense-in-depth: a "complete" turn whose accumulated
            # content is empty must NEVER persist as a silent empty assistant
            # bubble. The runtime's own guards (the wrapper's empty-stream
            # fallback + the loop's EmptyCompletionError) normally error such
            # turns before this point; if one still slips through:
            #
            # - a turn that did real TOOL work and whose runtime write-back
            #   left honest text on the conversation (the no-visible-text
            #   marker) persists THAT text — the transcript shows what the
            #   loop recorded, not an empty row;
            # - otherwise the turn is finalized as an ``error`` (the SAME
            #   terminal shape a loop exception produces — the R9-022-aligned
            #   state the UI already renders as a retryable failure) with a
            #   WARNING naming the persona/conversation.
            if status == "complete" and not handle.content.strip():
                fallback_text = self._runtime_final_text(conversation)
                if fallback_text and self._had_tool_activity(handle):
                    handle._content.append(fallback_text)
                else:
                    _log.warning(
                        "empty assistant reply reached persistence — finalizing the "
                        "turn as an error instead of a silent empty message; "
                        "persona={pid} conversation={cid} message={mid}",
                        pid=conversation.persona_id,
                        cid=handle.conversation_id,
                        mid=handle.assistant_message_id,
                    )
                    status = "error"
                    error_message = "the model returned an empty reply"

            held = _held_by(loop) if status != "complete" else {}
            self._sink.finalize(
                conversation_id=handle.conversation_id,
                assistant_message_id=handle.assistant_message_id,
                conversation=conversation,
                status=status,
                content=handle.content,
                events=self._saved_event_log(
                    handle, status=status, served_before_failure=served_before_failure
                ),
                tier=tier,
                **({"held": held} if held else {}),
            )
            if status == "complete":
                handle.completed = True
                self._deduct(handle, loop)
                self._enqueue_synthesis(handle, conversation)
                self._enqueue_title_refresh(handle, prior_message_count)
                await self._originate_task(originated)
                await self._apply_steering(steered)
                await self._apply_reschedule(rescheduled)
                await self._apply_initiative_verb(initiative_verbed)
                await self._run_on_complete(on_complete, handle)
                await handle.events.put(
                    ("done", self._done_payload(loop, last_chunk, tier, routing))
                )
            elif status == "cancelled" and handle.stopped:
                self._settle_stopped_turn(handle, loop)
            elif status == "error":
                if served_before_failure:
                    self._bill_served_failure(handle, loop)
                await handle.events.put(
                    (
                        "error",
                        self._error_frame(
                            served_before_failure=served_before_failure,
                            message=error_message,
                            user_facing=error_is_user_facing,
                        ),
                    )
                )
        finally:
            if interaction_token is not None:
                reset_interaction(interaction_token)
            reset_sandbox_request_context(sandbox_token)
            # Spec R7 (R7-D-4): free the durable long-op slot on EVERY terminal path
            # (clean / cancel / error / shutdown) so the per-user cap doesn't ratchet
            # shut. Best-effort — a release failure must never crash the worker teardown
            # (the TTL staleness sweep in ``admit_long_op`` is the crash-safety backstop).
            self._release_op_slot(handle)
            current_user_id.reset(token)
            self._handles.pop(handle.conversation_id, None)
            await handle.events.put(None)  # end-of-stream sentinel for the SSE tail
            # R9-408: the turn's connections close with it. Last, so a slow server holds up
            # neither the end of the stream nor the next message.
            await close_quietly(loop)

    @staticmethod
    def _runtime_final_text(conversation: Conversation) -> str:
        """The loop's own write-back text for this turn, if any (R9-033).

        On a clean completion the runtime loop appends the turn's assistant
        message (including its no-visible-text marker for tool-only turns) to
        ``conversation.messages``. Returns that text stripped, or ``""`` when
        the tail is not a plain-text assistant message.
        """
        if not conversation.messages:
            return ""
        final = conversation.messages[-1]
        if final.role != "assistant" or not isinstance(final.content, str):
            return ""
        return final.content.strip()

    @staticmethod
    def _had_tool_activity(handle: ChatTurnHandle) -> bool:
        """``True`` iff the turn's event log records at least one tool dispatch (R9-033)."""
        return any(ev.get("type") in {"tool_calling", "tool_result"} for ev in handle.event_log)

    def _on_free_plan(self, owner_id: str) -> bool:
        """Whether ``owner_id`` is on the free plan (R9-097 message selection).

        Delegates to the shared helper: agentic runs and task legs render the
        same two capacity messages, so the plan lookup that chooses between them
        belongs beside the messages rather than on this one worker.
        """
        return owner_on_free_plan(self._engine, owner_id)

    def _release_op_slot(self, handle: ChatTurnHandle) -> None:
        if self._engine is None or handle.op_token is None:
            return
        from persona.concurrency import release_long_op  # noqa: PLC0415

        try:
            release_long_op(rls_engine=self._engine, user_id=handle.owner_id, op_id=handle.op_token)
        except Exception as exc:  # noqa: BLE001 — teardown must never crash
            _log.warning(
                "chat turn concurrency-slot release failed cid={cid}: {err}",
                cid=handle.conversation_id,
                err=str(exc),
            )

    def _checkpoint(self, handle: ChatTurnHandle, *, force: bool) -> None:
        """Persist the partial — immediately when ``force`` (tool event), else throttled."""
        now = time.monotonic()
        if (
            not force
            and handle._chars_since_flush < _CHECKPOINT_CHAR_THRESHOLD
            and (now - handle._last_flush) < _CHECKPOINT_INTERVAL_S
        ):
            return
        self._sink.checkpoint(
            conversation_id=handle.conversation_id,
            assistant_message_id=handle.assistant_message_id,
            content=handle.content,
            events=handle.event_log,
        )
        handle._chars_since_flush = 0
        handle._last_flush = now

    def _deduct(
        self,
        handle: ChatTurnHandle,
        loop: ConversationLoop,
        *,
        billing_key: str | None = None,
    ) -> None:
        """Bill one turn on clean completion (D-P1-billing-contract; D-08-6 revision).

        R9-316: with ``billing_key`` the same charge goes through the idempotent
        deduct and capture (one ledger row per key), which is how a turn whose
        write-back failed after serving (:meth:`_bill_served_failure`) and a stopped turn
        (:meth:`_bill_stopped_turn`) are billed.
        Without it (a clean completion) the plain deduct runs, unchanged.

        Fires regardless of client presence (the turn ran), via the owner's bound
        RLS scope. ``None`` policy/engine: no billing (unit / community-unmetered).

        The amount and the deduct are the shared :class:`TurnCharger` (R9-315: a
        delegated voice turn is charged by the same code): proportional to the loop's
        recorded turn cost with the ``credits_per_turn`` floor and the
        ``max_turn_credits`` ceiling (Spec M2 D-M2-5, M3 T1b); an exhausted balance
        never discards the completed turn (R2 F-04) and a rejected proportional charge
        captures what is left (M2 review C1); a day-cap refusal is logged, not raised
        (M2 review I3), so the turn's side effects still land.

        Spec M4 T7b: a charge that went through may have CROSSED the $2 floor, so the
        Pro auto-top-up is fired OFF the hot path (``old_balance = new_balance +
        amount``; the crossing guard and the Pro/opted-in gate live in
        ``maybe_auto_topup``, a no-op for everyone else).
        """
        charged = self._charger.charge(
            loop,
            owner_id=handle.owner_id,
            conversation_id=handle.conversation_id,
            billing_key=billing_key,
        )
        if charged is not None:
            self._schedule_auto_topup(
                user_id=handle.owner_id,
                old_balance=charged.new_balance + charged.amount,
                new_balance=charged.new_balance,
            )

    def _served_and_delivered(self, *, served_before_failure: bool) -> bool:
        """Whether a failed turn's answer reached the user: the one R9-316 condition.

        True when the loop served the answer before it failed AND this surface keeps
        the streamed text on screen after an error frame (the web chat). Both the
        charge (:meth:`_bill_served_failure`) and the ``turn_unsaved`` frame
        (:meth:`_error_frame`) read it, so a turn is charged exactly when it is told
        its answer was delivered.
        """
        return served_before_failure and self._delivers_streamed_text_on_error

    def _saved_event_log(
        self, handle: ChatTurnHandle, *, status: str, served_before_failure: bool
    ) -> list[dict[str, object]]:
        """The event log the terminal write saves on the turn's message row.

        R9-333: a turn whose error frame says ``turn_unsaved`` (:meth:`_error_frame`)
        ends its saved log with that outcome (:func:`turn_outcome_entry`), so a client
        that missed the frame (a page refresh, or a reattach after the stream dropped
        just before it) still tells the user the answer was delivered and offers no
        retry. Every other turn saves its log as streamed. Returns a new list; the
        handle's own log is never changed.
        """
        if status == "error" and self._served_and_delivered(
            served_before_failure=served_before_failure
        ):
            return [*handle.event_log, turn_outcome_entry(TURN_UNSAVED_CODE)]
        return handle.event_log

    def _error_frame(
        self, *, served_before_failure: bool, message: str | None, user_facing: bool
    ) -> dict[str, object]:
        """The terminal ``error`` frame of a failed turn.

        R9-316 / ASK-50: a turn whose answer was served before it failed, on a surface
        that keeps the streamed text on screen, is charged once
        (:meth:`_bill_served_failure`). The owner approved that charge on the condition
        that the user is told the answer was delivered, so they do not send it again
        and pay twice. That turn gets its own code (``turn_unsaved``) for the web
        client to branch on, and a plain sentence that is safe to show. The sentence
        never claims a charge, so it holds in every deployment and when the charge is
        refused or fails. Every other failure keeps the ``turn_failed`` frame
        unchanged, and so does every connector.
        """
        if self._served_and_delivered(served_before_failure=served_before_failure):
            return {
                "error": TURN_UNSAVED_CODE,
                "message": TURN_UNSAVED_MESSAGE,
                "user_facing": True,
            }
        return {
            "error": "turn_failed",
            "message": message or "turn failed",
            "user_facing": user_facing,
        }

    def _bill_served_failure(self, handle: ChatTurnHandle, loop: ConversationLoop) -> None:
        """Charge a turn that failed AFTER its answer was served and priced (R9-316).

        The loop's write-back failed after the answer streamed: the episodic write
        was refused (a forgotten conversation), or the TurnLog insert was refused
        (RLS WITH CHECK under ``persona_app``, or the foreign key, once the
        conversation row is gone; or a database fault). A conversation DELETE in
        this process cancels its live turn first, so that turn ends ``cancelled``
        and free; this covers the rest. On a surface that keeps the streamed text
        on screen (``delivers_streamed_text_on_error``, the web chat) the user has
        the answer and the provider is paid (D-M3-1), so the turn is charged from
        the loop's priced figure, the same amount a clean completion would pay,
        through the idempotent deduct keyed on the turn's assistant message id
        (:func:`served_turn_billing_key`), so it is charged exactly once. A surface
        that drops the text on an error frame (the connectors) delivered nothing and
        charges nothing (D-ORCH-11-18-y).

        The turn still ends as an error and nothing else of the completion path runs
        (no synthesis, no title, no origination). A failure here (the owner's account
        erased in the same moment, the database unreachable) is logged and never
        stops the error event reaching the stream.
        """
        if not self._served_and_delivered(served_before_failure=_loop_served(loop)):
            _log.info(
                "chat turn failed, but its answer was not both served and kept on screen "
                "(this surface drops the text on an error), so it is not charged; "
                "owner={owner} conversation={conv} message={mid}",
                owner=handle.owner_id,
                conv=handle.conversation_id,
                mid=handle.assistant_message_id,
            )
            return
        _log.warning(
            "chat turn failed after its answer was served; charging its served usage "
            "once; owner={owner} conversation={conv} message={mid}",
            owner=handle.owner_id,
            conv=handle.conversation_id,
            mid=handle.assistant_message_id,
        )
        try:
            self._deduct(
                handle,
                loop,
                billing_key=served_turn_billing_key(handle.assistant_message_id),
            )
        except Exception as exc:  # noqa: BLE001  # billing must never swallow the error event
            _log.opt(exception=True).error(
                "charging a served turn that failed at write-back did not complete: "
                "{err_type}; owner={owner} conversation={conv} message={mid}",
                err_type=type(exc).__name__,
                owner=handle.owner_id,
                conv=handle.conversation_id,
                mid=handle.assistant_message_id,
            )

    def _settle_stopped_turn(self, handle: ChatTurnHandle, loop: ConversationLoop) -> None:
        """Charge a stopped turn now, or as soon as OpenRouter has said what it cost (TC0).

        The question is asked beside the turn, so the person never waits for it: the stream
        ends and the conversation is free at once.
        """
        if not getattr(loop, "stopped_call_cost_unknown", False):
            self._bill_stopped_turn(handle, loop)
            return
        task = asyncio.create_task(self._bill_when_cost_is_known(handle, loop))
        self._unsettled[task] = (handle, loop)
        task.add_done_callback(lambda done: self._unsettled.pop(done, None))

    async def _bill_when_cost_is_known(
        self, handle: ChatTurnHandle, loop: ConversationLoop
    ) -> None:
        try:
            for wait_s in _STOPPED_COST_WAITS_S:
                await asyncio.sleep(wait_s)
                await loop.ask_stopped_call_cost()
                if not loop.stopped_call_cost_unknown:
                    break
        except Exception as exc:  # noqa: BLE001 - the estimate is charged instead
            _log.warning(
                "asking for a stopped call's cost failed: {err_type}; message={mid}",
                err_type=type(exc).__name__,
                mid=handle.assistant_message_id,
            )
        self._bill_stopped_turn(handle, loop)

    def _bill_stopped_turn(self, handle: ChatTurnHandle, loop: ConversationLoop) -> None:
        """Charge the part of a stopped turn that was used, once (TC0, D-OWNER-12-25-d).

        The normal price of what the loop says was used
        (:meth:`ConversationLoop.price_turn_so_far`); a turn stopped before it used anything
        is free. Keyed on the assistant message id (:func:`served_turn_billing_key`), so the
        credit entry names the saved message. That message is saved by now, so a failure here
        is logged, never raised. Binds the owner itself: it also runs outside the turn.
        """
        token = current_user_id.set(handle.owner_id)
        try:
            loop.price_turn_so_far()
            if loop.last_turn_cost_cents is not None:
                self._deduct(
                    handle,
                    loop,
                    billing_key=served_turn_billing_key(handle.assistant_message_id),
                )
        except Exception as exc:  # noqa: BLE001 - billing must never stop the stream's end
            _log.opt(exception=True).error(
                "charging a stopped turn did not complete: "
                "{err_type}; owner={owner} conversation={conv} message={mid}",
                err_type=type(exc).__name__,
                owner=handle.owner_id,
                conv=handle.conversation_id,
                mid=handle.assistant_message_id,
            )
        finally:
            current_user_id.reset(token)

    def _schedule_auto_topup(self, *, user_id: str, old_balance: int, new_balance: int) -> None:
        """Fire the Pro auto-top-up trigger OFF the hot path (Spec M4, T7b).

        Detaches a task that runs :func:`maybe_auto_topup` on a worker thread
        (``asyncio.to_thread``) so the Stripe round-trip never blocks the event loop or the
        turn's completion. The trigger is a no-op for everyone except a Pro, opted-in user who
        just crossed below $2 (the guards live in the trigger). Community/flag-off
        (``gateway is None``) → not scheduled. Any error inside is swallowed (a completed turn
        must never be broken by a billing side effect); the task is tracked to avoid GC.
        """
        if self._gateway is None or self._engine is None:
            return
        gateway = self._gateway
        engine = self._engine

        async def _run() -> None:
            from persona_api.billing.autotopup import maybe_auto_topup  # noqa: PLC0415

            try:
                await asyncio.to_thread(
                    maybe_auto_topup,
                    rls_engine=engine,
                    gateway=gateway,
                    user_id=user_id,
                    old_balance=old_balance,
                    new_balance=new_balance,
                )
            except Exception:  # noqa: BLE001 — a billing side effect must never break the turn
                _log.opt(exception=True).warning("auto-top-up task failed for owner={}", user_id)

        try:
            task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            return  # no running loop (never on the async completion path) — skip the convenience
        self._topup_tasks.add(task)
        task.add_done_callback(self._topup_tasks.discard)

    def _enqueue_synthesis(self, handle: ChatTurnHandle, conversation: Conversation) -> None:
        """Enqueue off-critical-path conversation synthesis at the turn boundary (K2 T8d).

        Relocated from the old inline ``stream_turn`` persist-after-final block to
        the detached worker's clean-completion path (D-P1-detached-execution): the
        K2 turn-end trigger still fires exactly once per completed turn, now
        regardless of client presence. Additive + no-op without a queue; the
        durable job re-reads the marker and synthesises the delta (D-K2-2). NEVER
        blocks/affects the reply already streamed.

        ``message_count`` scopes the idempotency key: ``conversation.messages`` is
        the prior count (loaded before ``open_turn`` appended the turn), so the
        completed turn is ``+1`` — mirroring the old ``prior_msg_count + 1``.
        """
        from persona_api.services.synthesis_trigger import (  # noqa: PLC0415
            enqueue_conversation_synthesis,
        )

        enqueue_conversation_synthesis(
            self._job_queue,
            owner_id=handle.owner_id,
            conversation_id=handle.conversation_id,
            persona_id=conversation.persona_id,
            message_count=len(conversation.messages) + 1,
        )

    def _enqueue_title_refresh(self, handle: ChatTurnHandle, prior_message_count: int) -> None:
        """Enqueue a whole-conversation title refresh at threshold crossings (R9-020).

        Same clean-completion boundary as synthesis; additive + no-op without a
        queue. ``prior_message_count`` is the pre-turn snapshot from ``_run_turn``
        (taken before the loop mutated the conversation), so the completed turn
        grew the durable total ``prior → prior + 2`` — the crossing window the
        trigger evaluates against ``TITLE_REFRESH_THRESHOLDS``. NEVER blocks/affects
        the reply already streamed.
        """
        from persona_api.services.title_trigger import (  # noqa: PLC0415
            enqueue_conversation_title_refresh,
        )

        handle.title_refresh_queued = enqueue_conversation_title_refresh(
            self._job_queue,
            owner_id=handle.owner_id,
            conversation_id=handle.conversation_id,
            previous_count=prior_message_count,
            new_count=prior_message_count + 2,
        )

    async def _run_on_complete(
        self, on_complete: Callable[[], Awaitable[None]] | None, handle: ChatTurnHandle
    ) -> None:
        """Best-effort post-completion hook (an edit re-title). Never fails the turn."""
        if on_complete is None:
            return
        try:
            await on_complete()
        except Exception as exc:  # noqa: BLE001  # the hook is best-effort
            _log.warning(
                "chat turn on_complete hook failed cid={cid}: {err}",
                cid=handle.conversation_id,
                err=str(exc),
            )

    async def _originate_task(self, originated: Mapping[str, Any] | None) -> None:
        """Spec A4: create the confirmed standing task (idempotent + failure-visible).

        The service owns the invariants (idempotency, failure-visibility); this is the thin
        clean-completion call. ``None`` event or unconfigured service → no-op. The service does
        not raise on a create failure (it surfaces a FAILURE-class account instead), so a stray
        exception here is a bug we log rather than letting it crash the turn's terminal events.
        """
        if originated is None or self._origination_service is None:
            return
        try:
            await self._origination_service.originate(originated)
        except Exception as exc:  # noqa: BLE001 — the service self-reports failures; never crash the turn
            _log.error("task origination raised unexpectedly: {err}", err=str(exc))

    async def _apply_initiative_verb(self, verbed: Mapping[str, Any] | None) -> None:
        """Spec A5 (T10): apply a captured initiative verb (dial / confirm / decline)."""
        if verbed is None or self._initiative_verb_service is None:
            return
        try:
            await self._initiative_verb_service.apply(
                owner_id=str(verbed["owner_id"]),
                persona_id=str(verbed["persona_id"]),
                verb=str(verbed["verb"]),
                notice_id=(str(verbed["notice_id"]) if verbed.get("notice_id") else None),
            )
        except Exception as exc:  # noqa: BLE001 — a verb miss must not crash the turn
            _log.warning("initiative verb application failed: {err}", err=str(exc))

    async def _apply_steering(self, steered: Mapping[str, Any] | None) -> None:
        """Spec A4 (T9b): apply a captured pause/resume/cancel to the live task (best-effort)."""
        if steered is None or self._task_steering_service is None:
            return
        try:
            await self._task_steering_service.steer(steered)
        except Exception as exc:  # noqa: BLE001 — a steering miss (e.g. already terminal) must not crash the turn
            _log.warning("task steering failed: {err}", err=str(exc))

    async def _apply_reschedule(self, rescheduled: Mapping[str, Any] | None) -> None:
        """Spec A8 (T6): apply a user-confirmed reschedule through the CAS door (best-effort).

        The service is sync (a fast CAS update + audit); run it off the event loop. It self-guards
        a missing task/schedule as a logged no-op, so a stray exception here is only logged.
        """
        if rescheduled is None or self._task_reschedule_service is None:
            return
        try:
            await asyncio.to_thread(self._task_reschedule_service.reschedule, rescheduled)
        except Exception as exc:  # noqa: BLE001 — a reschedule miss must not crash the turn
            _log.warning("task reschedule failed: {err}", err=str(exc))

    @staticmethod
    def _done_payload(
        loop: ConversationLoop,
        last_chunk: StreamChunk | None,
        tier: str,
        routing: dict[str, object] | None,
    ) -> dict[str, object]:
        """Build the terminal ``done`` payload (parity with the old inline stream_chat)."""
        usage = last_chunk.usage if last_chunk is not None else None
        done: dict[str, object] = {
            "usage": (
                {"prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens}
                if usage is not None
                else {}
            ),
            "tier": tier,
            "format_hints": {},  # D-08-3: the API echoes empty; connectors populate
        }
        if routing is not None:
            done["routing"] = routing
        snapshot_fn = getattr(loop, "budget_snapshot", None)
        budget = snapshot_fn() if callable(snapshot_fn) else None
        if budget is not None:
            done["budget"] = budget
        return done

    async def aclose(self) -> None:
        """Cancel all in-flight turn tasks on shutdown (D-08-5: lost, but checkpointed).

        Shutdown cancellation is NOT a user cancel — the tasks end without a
        terminal finalize; the startup sweep (D-P1-restart-sweep) reconciles the
        ``running`` rows to ``interrupted`` on next boot.

        R9-313: the wait is bounded, once for all turns together. A cancel lands only at an
        ``await``, and some undo paths deliberately wait out a database write in a thread
        without forwarding the cancel (the R9-308 image hold), so a write that hangs would
        otherwise hold up the whole shutdown. A turn still running at the bound is given up
        on and logged; its database work is bounded by the engines' ``statement_timeout``.
        ``asyncio.wait`` rather than ``wait_for``: on timeout ``wait_for`` cancels the task
        again and waits for that cancel to land, which is exactly what cannot happen here.
        """
        live = {
            handle.task: (
                f"conversation={handle.conversation_id} owner={handle.owner_id} "
                f"message={handle.assistant_message_id}"
            )
            for handle in list(self._handles.values())
            if handle.task is not None and not handle.task.done()
        }
        await cancel_and_wait(live, timeout=self._shutdown_timeout_s, what="chat turn")
        # TC0: a stopped turn still waiting for its real cost is charged its estimate now.
        for task, (handle, loop) in list(self._unsettled.items()):
            if not task.done():
                task.cancel()
                self._bill_stopped_turn(handle, loop)
