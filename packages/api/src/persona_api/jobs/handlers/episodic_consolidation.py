"""The episodic-consolidation job handler — K8's sleep-time engine as an A0 tenant.

The exact shape of K7's ``graph_consolidation`` tenant (the ratified trigger
pattern, K8-D-8): enqueued from the synthesis tail (the moment this persona's
memory got dirty), coalesced by watermark bucket, deferred to the idle
boundary, owner-scoped through the worker's RLS chokepoint. The engine itself
(``persona.stores.engine``) is deterministic and idempotent — a re-delivery
re-runs a pass that converges to zero new writes — the second line behind
A0's ``ON CONFLICT`` dedup.

Gating (the built-but-inert guard): the handler is registered AND the
synthesis-tail trigger fires only when ``PERSONA_EPISODIC_ENGINE_ENABLED``
(the ``EpisodicSettings.engine_enabled`` kill switch) is on. Engine failure is
fail-soft by design: no gists ⇒ recall over raw chunks; a turn is never
touched (the engine exists entirely off the turn path).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from persona.backends.multi_model import ProviderFailure, provider_failure
from persona.jobs import MEDIUM_LEASE, JobPayload, JobState, JobTypeSpec, RetryPolicy
from persona.logging import get_logger
from sqlalchemy import select

from persona_api.db.models import personas
from persona_api.jobs.held import PROVIDER_ERRORS, PROVIDER_RECHECK, wait_for_the_provider
from persona_api.jobs.queue import HELD_PRIORITY
from persona_api.services.background_billing import bill_background_llm
from persona_api.services.background_limit import release_if_lifted
from persona_api.services.llm_usage_collector import collect_llm_usage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from persona.audit import AuditLogger
    from persona.jobs import JobContext, JobRegistry
    from persona.stores.backend import Backend
    from persona.stores.engine import EpisodicConsolidationReport
    from persona.stores.summarizer import Summarizer
    from persona_runtime.cost import CostSource
    from sqlalchemy import Engine

    from persona_api.editions.credits_policy import CreditsPolicy
    from persona_api.jobs.queue import JobQueue
    from persona_api.services.background_limit import HeldUntil

__all__ = [
    "EPISODIC_CONSOLIDATION_JOB_TYPE",
    "EpisodicConsolidationHandler",
    "EpisodicConsolidationJobPayload",
    "EpisodicEngineRunner",
    "build_core_block_refresher",
    "enqueue_episodic_consolidation",
    "episodic_consolidation_idempotency_key",
    "register_episodic_consolidation_handler",
]

EPISODIC_CONSOLIDATION_JOB_TYPE = "episodic_consolidation"

_logger = get_logger("jobs.episodic_consolidation")


class EpisodicConsolidationJobPayload(JobPayload):
    """Which persona + idle-window bucket this run coalesces to.

    ``watermark_bucket`` scopes the A0 idempotency key so a burst of turn-tail
    enqueues within one bucket collapses to a single run (the D-K2-2 pattern);
    the engine derives its real watermark from gist coverage at run time.
    """

    persona_id: str
    watermark_bucket: str


def episodic_consolidation_idempotency_key(payload: EpisodicConsolidationJobPayload) -> str:
    """``episodic_consolidation:{persona}:{bucket}`` — one run per persona per bucket."""
    return f"episodic_consolidation:{payload.persona_id}:{payload.watermark_bucket}"


def _held_prefix(persona_id: str) -> str:
    """What the keys of a persona's held passes begin with."""
    return f"{EPISODIC_CONSOLIDATION_JOB_TYPE}:held:{persona_id}:"


@runtime_checkable
class EpisodicEngineRunner(Protocol):
    """The core engine port (``persona.stores.engine.EpisodicConsolidationEngine``)."""

    async def run(self, owner_id: str, persona_id: str) -> EpisodicConsolidationReport: ...


class EpisodicConsolidationHandler:
    """Owner-scoped engine run: cluster → gists + graph candidates, metered."""

    def __init__(
        self,
        *,
        engine: EpisodicEngineRunner,
        core_refresher: Callable[[str, str], Awaitable[None]] | None = None,
        credits_policy: CreditsPolicy | None = None,
        rls_engine: Engine | None = None,
        cost_source: CostSource | None = None,
        floor: int = 1,
        queue: JobQueue | None = None,
        held_until: HeldUntil | None = None,
    ) -> None:
        self._engine = engine
        # R9-094: the limit for background work (``None``: there is none), and where a pass
        # that has to wait for the next month is queued.
        self._queue = queue
        self._held_until = held_until
        # K9 (K9-D-10): the always-in-context core block is refreshed on THIS background
        # cadence — never the turn path (acceptance-7). ``None`` ⇒ no refresh (byte-identical);
        # a refresh failure must NOT fail the consolidation job (fail-soft below).
        self._core_refresher = core_refresher
        # Spec M3 (T5): OWNER-billed, idempotent. Both None → no billing. The engine's
        # summarizer runs through a usage-collecting backend (wired at the root), so the
        # ``collect_llm_usage`` block below captures this op's real summarizer cost.
        self._credits_policy = credits_policy
        self._rls_engine = rls_engine
        self._cost_source = cost_source
        self._floor = floor

    @staticmethod
    def _persona_exists(context: JobContext, persona_id: str) -> bool:
        """Whether this owner still has this persona. Named owner: community has no RLS."""
        with context.connection() as conn:
            row = conn.execute(
                select(personas.c.id).where(
                    personas.c.id == persona_id, personas.c.owner_id == context.owner_id
                )
            ).first()
        return row is not None

    def _leave_for_later(
        self, payload: EpisodicConsolidationJobPayload, context: JobContext
    ) -> bool:
        """Whether one held pass does this one's work later (R9-094).

        One per persona: a pass takes in everything new since the last one, so while one waits
        no other is needed.
        """
        if (
            self._queue is None
            or self._held_until is None
            or context.priority == HELD_PRIORITY  # it waited already
        ):
            return False
        prefix = _held_prefix(payload.persona_id)
        waiting = self._queue.latest(
            owner_id=context.owner_id,
            job_type=EPISODIC_CONSOLIDATION_JOB_TYPE,
            idempotency_key_prefix=prefix,
        )
        if waiting is not None and waiting.state is JobState.QUEUED:
            return True
        until = self._held_until(context.owner_id, payload.persona_id)
        if until is None:
            return False
        self._queue.hold(
            type=EPISODIC_CONSOLIDATION_JOB_TYPE,
            owner_id=context.owner_id,
            payload=payload.model_dump(),
            idempotency_key=f"{prefix}{until:%Y-%m-%d}",
            until=until,
        )
        # Lifted while this job was looking? Then no release comes for the one just held.
        release_if_lifted(
            self._queue,
            context.owner_id,
            held_until=self._held_until,
            work_id=payload.persona_id,
        )
        return True

    async def _run(
        self, payload: EpisodicConsolidationJobPayload, context: JobContext
    ) -> tuple[EpisodicConsolidationReport, bool]:
        """The pass itself, and whether another held one has to do the rest (R9-094).

        The engine reports a failed model call as a skipped window and goes on. A held pass that
        got nothing done in an outage waits. One that wrote some summaries is charged for them
        and ends, so what is left needs a job, and a charge, of its own. A summary the model
        refuses is left to a later pass, as always.
        """
        held = context.priority == HELD_PRIORITY
        try:
            report = await self._engine.run(context.owner_id, payload.persona_id)
        except PROVIDER_ERRORS as exc:
            if not held:
                raise
            wait = wait_for_the_provider(
                EPISODIC_CONSOLIDATION_JOB_TYPE,
                context,
                provider_failure(exc),
                error=type(exc).__name__,
            )
            if wait is None:
                raise
            raise wait from exc
        failures = {skipped.provider_failure for skipped in report.skipped}
        later = next(
            (f for f in (ProviderFailure.OUTAGE, ProviderFailure.UNKNOWN) if f in failures), None
        )
        if not held or later is None:
            return report, False
        if report.gists_written:
            return report, True
        wait = wait_for_the_provider(
            EPISODIC_CONSOLIDATION_JOB_TYPE, context, later, error="no summary was written"
        )
        if wait is not None:
            raise wait
        return report, False

    def _hold_the_rest(self, payload: EpisodicConsolidationJobPayload, context: JobContext) -> None:
        """Queue one held pass for the summaries this one could not write (R9-094)."""
        if self._queue is None:
            return
        self._queue.hold(
            type=EPISODIC_CONSOLIDATION_JOB_TYPE,
            owner_id=context.owner_id,
            payload=payload.model_dump(),
            idempotency_key=f"{_held_prefix(payload.persona_id)}after:{context.job_id}",
            until=datetime.now(UTC) + PROVIDER_RECHECK,
        )

    async def handle(self, payload: EpisodicConsolidationJobPayload, context: JobContext) -> None:
        # This job is queued with an idle delay, so a persona deleted soon after a turn always
        # leaves one to run. Stop before any model call or graph merge (R9-284): the database
        # refuses its memory writes (migration 062), but not the cost of getting that far.
        if not self._persona_exists(context, payload.persona_id):
            _logger.info(
                "episodic_consolidation skipped: the persona no longer exists",
                owner_id=context.owner_id,
                persona_id=payload.persona_id,
            )
            return
        if self._leave_for_later(payload, context):
            return
        # The engine is async end-to-end (summarizer awaits; the sync graph
        # merge is to_thread'd inside) — the RLS contextvar the executor bound
        # propagates through both, so every write stays owner-scoped.
        with collect_llm_usage() as usage:
            report, is_unfinished = await self._run(payload, context)
            # Once per backlog: an unfinished pass leaves it to the one that does the rest.
            if self._core_refresher is not None and not is_unfinished:
                try:
                    # Asked again: the pass above takes minutes and this is another model call.
                    if self._persona_exists(context, payload.persona_id):
                        await self._core_refresher(context.owner_id, payload.persona_id)
                except Exception:  # noqa: BLE001 — a core-block refresh must never fail the job
                    _logger.opt(exception=True).warning(
                        "core-block refresh failed; prior block stays "
                        f"(owner={context.owner_id} persona={payload.persona_id})",
                    )
        # Spec M3 (T5): owner-bill the summarizer's real cost, idempotent + fail-soft.
        totals = usage.totals()
        bill_background_llm(
            credits_policy=self._credits_policy,
            rls_engine=self._rls_engine,
            owner_id=context.owner_id,
            provider=totals.provider,
            model=totals.model,
            prompt_tokens=totals.prompt_tokens,
            completion_tokens=totals.completion_tokens,
            cost_usd=totals.cost_usd,
            failed_tries=totals.failed_tries,
            surface="episodic_consolidation",
            billing_key=context.idempotency_key,
            cost_source=self._cost_source,
            floor=self._floor,
        )
        if is_unfinished:
            self._hold_the_rest(payload, context)
        _logger.info(
            "episodic_consolidation ran",
            owner_id=context.owner_id,
            persona_id=payload.persona_id,
            windows=report.windows_formed,
            gists=report.gists_written,
            candidates=report.candidates_emitted,
            skipped=len(report.skipped),
        )
        context.meter(
            amount_micros=0,
            kind="model",
            detail={
                "surface": "episodic_consolidation",
                "windows": str(report.windows_formed),
                "gists": str(report.gists_written),
                "candidates": str(report.candidates_emitted),
                "skipped": str(len(report.skipped)),
            },
        )


def build_core_block_refresher(
    *, summarizer: Summarizer, backend: Backend, audit_logger: AuditLogger
) -> Callable[[str, str], Awaitable[None]]:
    """The K9 core-block background refresher (K9-D-10) — rides the K8 engine cadence.

    Selects the persona's most-recent RAW episodic chunks (from-originals; K8's ``recent``) as
    the summary sources and appends a new core-block version. Gated by ``core_enabled``; a
    persona with no episodic memory yet is a no-op (empty sources ⇒ prior block stays).
    """
    from datetime import UTC, datetime

    from persona.recall.config import RecallSettings
    from persona.recall.core_memory import refresh_core_block
    from persona.stores.connector_chunks import recent_summarisable
    from persona.stores.core_memory import CoreMemoryStore

    settings = RecallSettings()

    async def refresh(owner_id: str, persona_id: str) -> None:  # noqa: ARG001 — owner via RLS GUC
        if not settings.core_enabled:
            return
        sources = recent_summarisable(
            backend, persona_id=persona_id, limit=settings.core_max_sources
        )
        store = CoreMemoryStore(backend=backend, audit_logger=audit_logger)
        await refresh_core_block(
            persona_id,
            summarizer=summarizer,
            sources=sources,
            store=store,
            target_tokens=settings.core_token_budget,
            now=datetime.now(UTC),
        )

    return refresh


def register_episodic_consolidation_handler(
    registry: JobRegistry,
    *,
    engine: EpisodicEngineRunner,
    core_refresher: Callable[[str, str], Awaitable[None]] | None = None,
    credits_policy: CreditsPolicy | None = None,
    rls_engine: Engine | None = None,
    cost_source: CostSource | None = None,
    floor: int = 1,
    queue: JobQueue | None = None,
    held_until: HeldUntil | None = None,
) -> None:
    """Register the sleep-time engine tenant (Spec K8, K8-D-8; K9-D-10 core-block refresh)."""
    registry.register(
        JobTypeSpec(
            type=EPISODIC_CONSOLIDATION_JOB_TYPE,
            payload_model=EpisodicConsolidationJobPayload,
            handler=EpisodicConsolidationHandler(
                engine=engine,
                core_refresher=core_refresher,
                credits_policy=credits_policy,
                rls_engine=rls_engine,
                cost_source=cost_source,
                floor=floor,
                queue=queue,
                held_until=held_until,
            ),
            idempotency_key=episodic_consolidation_idempotency_key,
            retry=RetryPolicy(max_attempts=2),
            lease=MEDIUM_LEASE,
        )
    )


def enqueue_episodic_consolidation(
    queue: JobQueue,
    *,
    owner_id: str,
    persona_id: str,
    delay_seconds: float,
    bucket_seconds: float,
    now: datetime | None = None,
) -> None:
    """Enqueue a coalesced engine run (the synthesis-tail/turn-tail trigger).

    ``watermark_bucket`` coalesces a burst to one run per persona;
    ``scheduled_at`` defers it to the idle boundary. An identical re-enqueue
    within the bucket is A0's ``ON CONFLICT`` no-op. Off the critical path.
    """
    moment = now or datetime.now(UTC)
    bucket = str(int(moment.timestamp() // bucket_seconds)) if bucket_seconds > 0 else "0"
    payload = EpisodicConsolidationJobPayload(persona_id=persona_id, watermark_bucket=bucket)
    queue.enqueue(
        type=EPISODIC_CONSOLIDATION_JOB_TYPE,
        owner_id=owner_id,
        payload=payload.model_dump(),
        idempotency_key=episodic_consolidation_idempotency_key(payload),
        scheduled_at=moment + timedelta(seconds=delay_seconds),
    )
