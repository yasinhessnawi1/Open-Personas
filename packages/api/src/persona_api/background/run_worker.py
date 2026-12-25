"""Background agentic-run worker + in-process event bus (spec 08, T11, D-08-5).

A run executes as an ``asyncio.Task``. Its lifecycle state lives in a per-run
:class:`RunHandle`:

- an **event queue** (``asyncio.Queue[RunEvent | None]``) — the loop's
  ``on_event`` pushes each event; the SSE ``/events`` endpoint drains it; a
  ``None`` sentinel signals end-of-stream.
- a **response queue** (``asyncio.Queue[str]``) — ``/respond`` pushes the user's
  answer; the loop's ``user_respond`` callback awaits it (D-06-10).
- a **CancelToken** — ``/cancel`` flips it; the loop stops at the next step
  boundary (D-06-7).

Each step is persisted to ``runs.steps`` as it accumulates (crash-viewable, not
resumable — S08-2), and the final ``Run`` (status/output) is written on
completion. In-process + single-worker (S08-4); a process restart loses the
task but the persisted steps remain viewable.

The §11 fallback (ask-user terminates the run, user responds as a new run) is
available if the blocking callback proves fragile — not the v0.1 default.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from persona.billing import BillingConfig, credits_charged
from persona.errors import DailySpendCapExceededError
from persona.logging import get_logger
from persona_runtime.agentic.run import CancelToken, RunStatus
from persona_runtime.cost import PricedRound, price_rounds
from persona_runtime.interaction_scope import (
    InteractionRef,
    bind_interaction,
    reset_interaction,
)
from sqlalchemy import text

from persona_api.background.shutdown import cancel_and_wait
from persona_api.config import DEFAULT_RUN_SHUTDOWN_TIMEOUT_S
from persona_api.middleware.rls_context import current_user_id
from persona_api.sandbox import (
    SandboxRequestContext,
    reset_sandbox_request_context,
    set_sandbox_request_context,
)
from persona_api.services import notifications_service, run_record
from persona_api.services.closing import close_quietly
from persona_api.services.persona_service import persona_name_from_yaml
from persona_api.services.synthesis_trigger import enqueue_run_synthesis
from persona_api.services.user_facing_errors import (
    owner_on_free_plan,
    user_facing_error_message,
    user_facing_error_message_for,
)


def _error_class_of(event: RunEvent) -> str | None:
    """The failure class an ``error`` frame carries, when it carries one.

    ``RunEvent.data`` is ``dict[str, Any]`` by design, so this is where the value is
    narrowed to what the message catalogue takes. An older frame, or one from a loop
    that recorded no class, simply has none and its message stands.
    """
    value = event.data.get("error_class")
    return value if isinstance(value, str) else None


# Spec P6 (D4-c): terminal run status → (bell level, i18n key). Copy is stored
# locale-neutral (P6-D-5); the web resolves the key. A status not here is not
# surfaced (e.g. a non-terminal that slips through).
_RUN_TERMINAL_COPY: dict[str, tuple[str, str]] = {
    "completed": ("success", "notifications.run.completed"),
    "error": ("error", "notifications.run.failed"),
    "cancelled": ("info", "notifications.run.cancelled"),
    "max_steps_reached": ("warning", "notifications.run.maxSteps"),
}


if TYPE_CHECKING:
    from contextvars import Token

    from persona_runtime.agentic.events import RunEvent
    from persona_runtime.agentic.loop import AgenticLoop
    from persona_runtime.agentic.run import Run, StepUsage
    from persona_runtime.cost import CostSource
    from sqlalchemy import Engine

    from persona_api.billing import StripeGateway
    from persona_api.editions.credits_policy import CreditsPolicy
    from persona_api.jobs.queue import JobQueue
    from persona_api.realtime.channel import UserEventChannel
    from persona_api.services.within_runtime_origination import WithinRuntimeOriginator

_log = get_logger("api.run_worker")

__all__ = ["RunHandle", "RunRegistry"]


class RunHandle:
    """The in-process state of one running agentic run."""

    def __init__(self, run_id: str, owner_id: str) -> None:
        self.run_id = run_id
        self.owner_id = owner_id
        self.events: asyncio.Queue[RunEvent | None] = asyncio.Queue()
        self.responses: asyncio.Queue[str] = asyncio.Queue()
        self.cancel_token = CancelToken()
        self.task: asyncio.Task[None] | None = None
        #: Spec R7 (R7-D-4): the durable long-op concurrency slot held for this run's
        #: lifetime; reserved in ``start_run`` (pre-persist), released in ``_run``'s
        #: terminal ``finally``. ``None`` = no cap wired (community / uncapped).
        self.op_token: str | None = None

    async def on_event(self, event: RunEvent) -> None:
        """The loop's event callback: publish to the SSE queue."""
        await self.events.put(event)

    async def user_respond(self, _question: str) -> str:
        """The loop's ask-user callback: block until ``/respond`` pushes an answer."""
        return await self.responses.get()


class _RunBillingWatcher:
    """Meters an agentic run per step + cuts it off on exhaustion (Spec M3, T4a).

    The run's ``on_step_usage`` callback (mirrors ``_BoxWatcher``'s ``on_event``,
    D-06-7): each completed step's model-call usage is priced like a chat turn
    (``compute_turn_cost`` — OpenRouter ``usage.cost`` actual preferred; else the
    resolver estimate; else the floor) and CAPTURED incrementally (``capture_up_to``
    — floored, caller-paid, never negative). When the balance can't cover the step
    (a partial capture) or hits 0, the run's :class:`CancelToken` is flipped, so the
    loop stops at the NEXT step boundary — the in-flight step finishes cleanly, and a
    runaway loop cannot consume unbounded uncharged cost. The DB write is offloaded
    off the event loop so the per-step billing never stalls other background tasks.

    R9-299: the loop also reports its two summary calls. The best-effort ``summary`` is
    the run's deliverable and is charged like a step. A ``compaction`` is not a step,
    and the floor is the per-step infra charge (D-M3-4 amendment), so it pays no floor
    of its own: it is held and priced with the NEXT usage, in one ``price_rounds`` call
    with one ceil and one floor. :meth:`flush` charges whatever is still held when the
    run ends, so a run that stops straight after a compaction still pays for it once.

    R9-317: a ``tool`` usage (a model call a dispatched tool made, ``text_summarize``) is
    held the same way: it is not a step, so it pays no floor of its own (D-OWNER-12-08-b).
    """

    def __init__(
        self,
        *,
        policy: CreditsPolicy,
        rls_engine: Engine,
        owner_id: str,
        cancel_token: CancelToken,
        cost_source: CostSource | None,
        billing_config: BillingConfig,
        floor: int,
        gateway: StripeGateway | None = None,
    ) -> None:
        self._policy = policy
        self._engine = rls_engine
        self._owner = owner_id
        self._cancel = cancel_token
        self._cost_source = cost_source
        self._config = billing_config
        self._floor = floor
        # Spec M4 T7b: Pro auto-top-up off the hot path — fired when a per-step capture
        # CROSSES below $2. None → community/flag-off (no auto-top-up).
        self._gateway = gateway
        self._topup_tasks: set[asyncio.Task[None]] = set()
        #: Compactions (R9-299) and tools' own model calls (R9-317) reported since the
        #: last charge, waiting for the next usage to share its floor. Replaced, never
        #: mutated in place.
        self._held: tuple[PricedRound, ...] = ()

    async def on_step_usage(self, usage: StepUsage) -> None:
        # Each round is priced at its own served model, so the step's failed tries that
        # cost tokens are charged at their own model too (D-ORCH-11-18-s).
        priced = PricedRound(
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cost_usd=usage.cost_usd,
            provider=usage.provider,
            model=usage.model,
            failed_tries=usage.failed_tries,
        )
        # A compaction and a tool's own model call (R9-317) are not steps: no floor of
        # their own, priced with the next usage (D-OWNER-12-08-b).
        if usage.call in ("compaction", "tool"):
            self._held = (*self._held, priced)
            return
        rounds = (*self._held, priced)
        self._held = ()
        await self._charge(rounds)

    async def flush(self) -> None:
        """Charge the compactions still held when the run ends (R9-299).

        Called from the worker's terminal ``finally``. Nothing held charges nothing, so
        a second call is a no-op.
        """
        if not self._held:
            return
        rounds = self._held
        self._held = ()
        await self._charge(rounds)

    async def _charge(self, rounds: tuple[PricedRound, ...]) -> None:
        """Price ``rounds`` together and capture them: one ceil, one floor."""
        cost_cents, basis = price_rounds(
            rounds,
            source=self._cost_source,
            surface="agentic_run",
        )
        charge = credits_charged(
            provider_cents=cost_cents,
            infra_flat_cents=0.0,  # infra via the per-step floor (D-M3-4 amendment)
            markup=self._config.credit_markup,
            floor=self._floor,
        )
        try:
            captured, new_balance = await asyncio.to_thread(
                self._policy.capture_up_to,
                rls_engine=self._engine,
                user_id=self._owner,
                amount=charge,
                reason=f"agentic_run:{basis}",
                cost_cents=cost_cents,
                cost_basis=basis,
            )
        except DailySpendCapExceededError:
            # The per-UTC-day spend cap was hit (the policy already audited the
            # refusal). Cut the run off at the next step boundary.
            _log.warning(
                "agentic run hit the daily spend cap; cutting off owner={owner}", owner=self._owner
            )
            self._cancel.cancel()
            return
        # Spec M4 T7b: a per-step capture may have CROSSED the $2 floor — fire the Pro
        # auto-top-up OFF the hot path (detached; the next step never waits on Stripe).
        # ``old_balance = new_balance + captured`` (the pre-capture total).
        self._schedule_auto_topup(old_balance=new_balance + captured, new_balance=new_balance)
        if captured < charge or new_balance <= 0:
            # Balance exhausted — capture ≤ balance landed (floored at 0, never
            # negative); flip the token so the run stops at the next step boundary.
            _log.warning(
                "agentic run credits exhausted; cutting off at the next step boundary "
                "owner={owner} captured={captured} charge={charge} balance={balance}",
                owner=self._owner,
                captured=captured,
                charge=charge,
                balance=new_balance,
            )
            self._cancel.cancel()

    def _schedule_auto_topup(self, *, old_balance: int, new_balance: int) -> None:
        """Fire the Pro auto-top-up trigger OFF the hot path (Spec M4, T7b).

        Detaches a task that runs :func:`maybe_auto_topup` on a worker thread so the Stripe
        round-trip never blocks the run's step loop. A no-op for everyone except a Pro,
        opted-in owner who just crossed below $2 (the guards live in the trigger). Community /
        flag-off (``gateway is None``) → not scheduled. Errors are swallowed (a run's billing
        side effect must never break the run); the task is tracked to avoid GC.
        """
        if self._gateway is None:
            return
        gateway = self._gateway
        engine = self._engine
        owner = self._owner

        async def _run() -> None:
            from persona_api.billing.autotopup import maybe_auto_topup  # noqa: PLC0415

            try:
                await asyncio.to_thread(
                    maybe_auto_topup,
                    rls_engine=engine,
                    gateway=gateway,
                    user_id=owner,
                    old_balance=old_balance,
                    new_balance=new_balance,
                )
            except Exception:  # noqa: BLE001 — a billing side effect must never break the run
                _log.opt(exception=True).warning(
                    "auto-top-up task failed for owner={owner}", owner=owner
                )

        try:
            task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            return  # no running loop — skip the convenience
        self._topup_tasks.add(task)
        task.add_done_callback(self._topup_tasks.discard)


class RunRegistry:
    """App-scoped registry of in-flight runs. Single-worker, in-process (S08-4)."""

    def __init__(
        self,
        rls_engine: Engine,
        *,
        job_queue: JobQueue | None = None,
        origination: WithinRuntimeOriginator | None = None,
        event_channel: UserEventChannel | None = None,
        credits_policy: CreditsPolicy | None = None,
        gateway: StripeGateway | None = None,
        cost_source: CostSource | None = None,
        billing_config: BillingConfig | None = None,
        agentic_floor: int = 1,
        shutdown_timeout_s: float = DEFAULT_RUN_SHUTDOWN_TIMEOUT_S,
    ) -> None:
        if shutdown_timeout_s <= 0:
            msg = "shutdown_timeout_s must be positive"
            raise ValueError(msg)
        # R9-313: how long ``aclose`` waits for the cancelled runs, all together.
        self._shutdown_timeout_s = shutdown_timeout_s
        self._engine = rls_engine
        self._handles: dict[str, RunHandle] = {}
        # Spec M4 T7b: the Stripe gateway drives Pro auto-top-up off the hot path (fired
        # after a per-step capture that CROSSES below $2). None → community/flag-off.
        self._gateway = gateway
        # Spec M3 (T4a): incremental caller-paid billing. ``credits_policy`` None →
        # no billing (unit/community-unmetered shape). ``cost_source`` None → the
        # static-only pricing default (OpenRouter actuals pass through; static-table
        # providers priced; catalog-only models fall to the floor). The floor is the
        # per-step minimum (each step is one floored LLM call — infra via the floor,
        # D-M3-4 amendment).
        self._credits_policy = credits_policy
        self._cost_source = cost_source
        self._billing_config = billing_config or BillingConfig()
        self._agentic_floor = agentic_floor
        # Spec A11: the in-process SSE bus. A committed run_terminal notification pings
        # the owner's open tabs live (notification.created); ``None`` → durable-only.
        self._event_channel = event_channel
        # Spec K2 (T8d): durable queue for off-critical-path synthesis at run-end
        # (None until composed → safe no-op). Additive to the registry.
        self._job_queue = job_queue
        # Optional within-runtime origination (Spec C0, T7). ``None`` → no
        # origination (existing behaviour, byte-unchanged — criterion 10); when
        # injected, a completed run originates its conclusion as a delivered
        # message (criterion 7). Additive + best-effort: never fails the run.
        self._origination = origination

    def get(self, run_id: str) -> RunHandle | None:
        return self._handles.get(run_id)

    def start(
        self,
        *,
        run_id: str,
        owner_id: str,
        loop: AgenticLoop,
        task_text: str,
        op_token: str | None = None,
    ) -> RunHandle:
        """Create a handle and launch the run as an ``asyncio.Task``.

        ``op_token`` (R7-D-4) is the durable long-op concurrency slot reserved by the
        caller pre-persist; the worker releases it in its terminal ``finally``.
        """
        handle = RunHandle(run_id, owner_id)
        handle.op_token = op_token
        self._handles[run_id] = handle
        handle.task = asyncio.create_task(self._run(handle, loop, task_text))
        return handle

    async def _run(self, handle: RunHandle, loop: AgenticLoop, task_text: str) -> None:
        """The task body: drive the loop, persist progress + final Run, end the stream.

        The background task runs OUTSIDE any request scope, so it sets the RLS
        contextvar to the run's owner for its own DB writes — otherwise the
        checkout listener scopes to '' and RLS silently blocks the persistence
        UPDATEs (verified: a background UPDATE with no scope affects 0 rows).
        The loop's own store calls (memory_chunks) are likewise scoped to the
        owner via this contextvar — correct, since the run acts as the owner.
        """
        token = current_user_id.set(handle.owner_id)
        # Bind the per-request sandbox context for the run's lifetime, mirroring
        # chat_service.stream_chat. The file tools (file_read / file_write) and
        # code_execution read this contextvar to resolve their scoped root /
        # session: file_read/file_write fail CLOSED when nothing is bound (the
        # post-security-fix behaviour), so a run with no context bound errors on
        # every file tool. The owner is the run's owner (file-tool root →
        # <workspace_root>/<owner_id>/<persona_id>); the conversation_id slot is
        # the run_id so the run gets its OWN sandbox session (session_id =
        # owner_id:run_id), distinct from any chat conversation. Isolation is
        # intact: the root never escapes the run's owner/persona. Reset in the
        # finally regardless of completion / cancellation / error.
        sandbox_token = set_sandbox_request_context(
            SandboxRequestContext(owner_id=handle.owner_id, conversation_id=handle.run_id)
        )
        interaction_token: Token[InteractionRef | None] | None = None
        # Accumulate the per-step event log so a restart mid-run leaves the run
        # VIEWABLE (S08-2: progress visible, not resumable). The final Run (with
        # the authoritative Step objects) overwrites this on completion.
        event_log: list[dict[str, object]] = []
        # R9-097 on the LIVE path. The loop describes a failure honestly, and the raw
        # text names our providers, model ids and routing strategy. It used to reach
        # nobody because a failure left as an exception and no ``error`` frame was ever
        # streamed; now one is, and it goes to the watching reader AND into the snapshot
        # a reopen reads until the terminal write replaces it. So the frame is rewritten
        # here, with the same sentence ``persist_final`` will store, and the full text
        # stays in the log line the failure handler already writes. The plan lookup is a
        # DB read, so it happens at most once per run rather than once per frame.
        free_plan: bool | None = None

        async def _on_event(event: RunEvent) -> None:
            nonlocal free_plan
            if event.type == "error":
                if free_plan is None:
                    free_plan = owner_on_free_plan(self._engine, handle.owner_id)
                safe = user_facing_error_message_for(_error_class_of(event), on_free_plan=free_plan)
                if safe is not None:
                    event = event.model_copy(update={"data": {**event.data, "message": safe}})
            await handle.on_event(event)
            event_log.append(event.model_dump(mode="json"))
            self._persist_progress(handle.run_id, event_log)

        # Spec M3 (T4a): the per-step billing watcher (caller-paid incremental
        # deduct + exhaustion cutoff). None policy → no billing (unit/community).
        billing_watcher = (
            _RunBillingWatcher(
                policy=self._credits_policy,
                rls_engine=self._engine,
                owner_id=handle.owner_id,
                cancel_token=handle.cancel_token,
                cost_source=self._cost_source,
                billing_config=self._billing_config,
                floor=self._agentic_floor,
                gateway=self._gateway,
            )
            if self._credits_policy is not None
            else None
        )
        try:
            # R9-253: a direct write here names its interaction (initiative's gate). Bound
            # inside the try, so a raise cannot skip the cleanup in its finally.
            interaction_token = bind_interaction("agentic_run", handle.run_id)
            if billing_watcher is not None:
                run = await loop.run(
                    task_text,
                    on_event=_on_event,
                    user_respond=handle.user_respond,
                    cancel_token=handle.cancel_token,
                    on_step_usage=billing_watcher.on_step_usage,
                )
            else:
                # No billing wired — keep the call byte-identical to pre-M3 so a loop
                # double without ``on_step_usage`` (unit tests) is unaffected.
                run = await loop.run(
                    task_text,
                    on_event=_on_event,
                    user_respond=handle.user_respond,
                    cancel_token=handle.cancel_token,
                )
            # Persist by the API's run_id (the DB row), NOT run.id — the loop
            # assigns its own internal id, distinct from the API's row id.
            self._persist_final(handle.run_id, run)
            # Spec K2 (T8d): a completed agentic run feeds synthesis (D-06-8 — what
            # the run revealed about the user enters the graph, criterion 12). A run
            # that broke revealed nothing, and it used to leave as an exception, so it
            # never reached this line; it returns as an ERROR run now (R9-180) and the
            # rule stays what it always was in practice.
            if run.status is not RunStatus.ERROR:
                enqueue_run_synthesis(
                    self._job_queue,
                    owner_id=handle.owner_id,
                    run_id=handle.run_id,
                    persona_id=run.persona_id,
                )

            # Within-runtime origination (Spec C0, T7, criterion 7): a completed
            # run originates its conclusion as a delivered message, pushed inline
            # on this run's open stream BEFORE the end sentinel. Best-effort — a
            # failure logs and never flips the completed run to error.
            await self._maybe_originate(handle, run)
        except Exception as exc:  # noqa: BLE001 — a background task must never crash silently
            _log.error("agentic run {rid} failed: {err}", rid=handle.run_id, err=str(exc))
            # R9-097 (remainder): ``runs.error`` is rendered on the run page, so it
            # is a USER surface, not only a diagnostic one. A tier exhaustion
            # stringifies to our provider names, model ids and routing strategy;
            # the chat path stopped showing that and this path had not. The full
            # exception is in the log line directly above, which is where diagnosis
            # belongs. Exceptions this module does not rewrite pass through
            # unchanged, so nothing already-useful is genericised away.
            self._persist_error(
                handle.run_id,
                user_facing_error_message(
                    exc, on_free_plan=owner_on_free_plan(self._engine, handle.owner_id)
                )
                or str(exc),
            )
        finally:
            try:
                # R9-299: a compaction the run never got past is still owed. First, while
                # the owner's scope is still bound; billing here must never break the
                # teardown. Its own ``finally`` holds the teardown, because the capture
                # is an ``await``: a second cancellation landing there is not an
                # ``Exception`` and would otherwise skip every line below.
                if billing_watcher is not None:
                    try:
                        await billing_watcher.flush()
                    except Exception as exc:  # noqa: BLE001 - teardown must never crash
                        _log.warning(
                            "agentic run could not charge its held compaction rid={rid}: {err}",
                            rid=handle.run_id,
                            err=str(exc),
                        )
            finally:
                if interaction_token is not None:
                    reset_interaction(interaction_token)
                reset_sandbox_request_context(sandbox_token)
                # Spec R7 (R7-D-4): free the durable long-op slot on EVERY terminal path
                # (clean / cancel / error / shutdown). Best-effort: teardown must never
                # crash (the TTL staleness sweep in ``admit_long_op`` is the crash
                # backstop).
                self._release_op_slot(handle)
                current_user_id.reset(token)
                await handle.events.put(None)  # end-of-stream sentinel for SSE
                await close_quietly(loop)  # R9-408: the run's connections close with it

    def _release_op_slot(self, handle: RunHandle) -> None:
        if handle.op_token is None:
            return
        from persona.concurrency import release_long_op  # noqa: PLC0415

        try:
            release_long_op(rls_engine=self._engine, user_id=handle.owner_id, op_id=handle.op_token)
        except Exception as exc:  # noqa: BLE001 — teardown must never crash
            _log.warning(
                "agentic run concurrency-slot release failed rid={rid}: {err}",
                rid=handle.run_id,
                err=str(exc),
            )

    async def _maybe_originate(self, handle: RunHandle, run: Run) -> None:
        """Fire within-runtime origination on a completed run (Spec C0, T7).

        Best-effort and additive: no-op when origination is not wired or the run
        did not complete; a failure logs and never propagates (origination must
        never turn a completed run into an errored one — criterion 10).
        """
        if self._origination is None or run.status is not RunStatus.COMPLETED:
            return
        try:
            conversation_id = await self._origination.originate_run_conclusion(handle, run)
            if conversation_id is not None:
                # The terminal write already happened (above), and the originated event
                # never enters the event log, so the record would otherwise never say the
                # persona spoke. Stamp it now that the message has actually landed; a
                # reopened run then tells the same story as the live stream did.
                run_record.persist_origination(
                    self._engine,
                    run_id=handle.run_id,
                    run=run,
                    conversation_id=conversation_id,
                )
        except Exception as exc:  # noqa: BLE001 — origination is additive; never fail the run
            _log.warning(
                "within-runtime origination failed run={rid}: {err}",
                rid=handle.run_id,
                err=str(exc),
            )

    def _persist_progress(self, run_id: str, event_log: list[dict[str, object]]) -> None:
        """Snapshot the event log to runs.steps as it grows (crash-viewable).

        Delegates to :mod:`persona_api.services.run_record` — the ONE writer of the runs
        row, shared with the background task leg so the two execution paths cannot drift
        into two different records. The owner scope is the ambient one this worker binds
        for the run's lifetime (``current_user_id``), so no explicit owner is passed.
        """
        run_record.persist_progress(self._engine, run_id=run_id, event_log=event_log)

    def _persist_final(self, run_id: str, run: Run) -> None:
        run_record.persist_final(self._engine, run_id=run_id, run=run)
        # Server-authored run-terminal notification (P6-D-3/D4-c) — separate,
        # best-effort side-effect AFTER the authoritative persist commits.
        self._notify_run_terminal(run_id, str(run.status))

    def _persist_error(self, run_id: str, message: str) -> None:
        run_record.persist_error(self._engine, run_id=run_id, message=message)
        self._notify_run_terminal(run_id, str(RunStatus.ERROR))

    def _notify_run_terminal(self, run_id: str, status: str) -> None:
        """Write the durable run-terminal bell notification (Spec P6, D4-c).

        Server-authored so the owner is notified even off-view / on another device
        (the cross-device feed). Idempotent via the ``(owner, kind, ref_id)`` key —
        a retry / restart re-run is a no-op (P6-D-11). **Best-effort: NEVER raises**
        — the run persist above is authoritative and must not fail because the bell
        row couldn't be written (D-P6-12). Owner comes from the RLS contextvar the
        worker binds for the run's lifetime; ``persona`` name (for the copy) is read
        RLS-scoped by ``run_id`` so it covers both the final + error paths.
        """
        copy = _RUN_TERMINAL_COPY.get(status)
        if copy is None:
            return
        owner_id = current_user_id.get()
        if not owner_id:
            return
        level, message_key = copy
        try:
            # One owner-scoped transaction, separate from the run persist above:
            # look up the persona name for the copy, then the idempotent write.
            with self._engine.begin() as conn:
                row = conn.execute(
                    text(
                        "SELECT p.yaml FROM runs r "
                        "JOIN personas p ON p.id = r.persona_id AND p.owner_id = r.owner_id "
                        "WHERE r.id = :rid"
                    ),
                    {"rid": run_id},
                ).first()
                params: dict[str, str] = {}
                if row is not None and row.yaml:
                    name = persona_name_from_yaml(row.yaml)
                    if name:
                        params["persona"] = name
                notifications_service.create_notification(
                    conn=conn,
                    owner_id=owner_id,
                    kind="run_terminal",
                    ref_id=run_id,
                    level=level,
                    message_key=message_key,
                    params=params,
                )
            # Spec A11: the write above COMMITS on the `with` block exit; emit the live
            # bell ping AFTER commit so the client's refetch finds the row (post-commit
            # rule). Still inside the advisory guard — a publish never fails the persist.
            notifications_service.publish_notification_created(
                self._event_channel, owner_id=owner_id, kind="run_terminal", ref_id=run_id
            )
        except Exception as exc:  # noqa: BLE001 — advisory; never fail the run persist
            _log.warning(
                "run-terminal notification write failed run={rid}: {err}",
                rid=run_id,
                err=str(exc),
            )

    async def aclose(self) -> None:
        """Cancel all in-flight run tasks on shutdown (S08-2: lost, but viewable).

        R9-313: bounded like the chat turns. Every run is told to stop (its cancel token, for
        the loop's next step boundary) and cancelled, then they are waited for together, at
        most ``shutdown_timeout_s``. A run still going at the bound is logged and left; the
        restart sweep marks its row on the next boot.
        """
        live: dict[asyncio.Future[Any], str] = {}
        for handle in list(self._handles.values()):
            if handle.task is not None and not handle.task.done():
                handle.cancel_token.cancel()
                live[handle.task] = f"run={handle.run_id} owner={handle.owner_id}"
        await cancel_and_wait(live, timeout=self._shutdown_timeout_s, what="agentic run")


# Re-export the callback aliases for the service's type hints.
OnEvent = "Callable[[RunEvent], Awaitable[None]]"
UserRespond = "Callable[[str], Awaitable[str]]"
