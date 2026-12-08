"""Door (b): the ``event_candidate`` job — an event becomes an A5 initiative candidate (Spec A7).

The dispatcher's second door enqueues this job (cross-process safe: message events are born in the
connector service, the A5 pipeline lives only in the worker). The worker-side handler turns the
event provenance into a scored :class:`~persona.initiative.InitiativeCandidate` via an injected
:class:`EventCandidateProducer`, then submits it to the **unchanged** A5 pipeline (grounding →
envelope → restraint → K4). A7 plugs in without touching a single A5 gate (A7-D-7).

The concrete model-backed producer (and the K4 criterion-8 adversarial fixture over it) lands in a
later task; T3 ships the job type, the payload, the handler, and the producer seam — proven live
end-to-end against a test producer.

**R9-317 item 5: billed like the initiative scan.** One fire makes up to two mid-tier model calls,
the producer's score and the grounding judge ``submit`` runs inside the pipeline, both over the
metered initiative backend. The handler opens the usage sink around both and owner-bills the sum
through :func:`~persona_api.services.background_billing.bill_background_llm` under
``evtcand:{event_id}:{trigger_id}``, the job's own idempotency key, so a retried job is never
charged twice. A paid owner is charged by the scan's rules exactly: nothing spent is nothing
charged, the floor applies, fail-soft. One divergence, the owner's ruling: a free-plan owner is
not charged at all (their calls run on free models, and fires can reach 60 an hour, which would
drain a free allowance at the floor). "Free" is the model gate's own plan read.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from persona.jobs import MEDIUM_LEASE, JobPayload, JobTypeSpec, RetryPolicy
from persona.logging import get_logger

from persona_api.services.background_billing import bill_background_llm
from persona_api.services.llm_usage_collector import collect_llm_usage

if TYPE_CHECKING:
    from persona.initiative import InitiativeCandidate
    from persona.jobs import JobContext, JobRegistry
    from persona_runtime.cost import CostSource
    from sqlalchemy import Engine

    from persona_api.editions.credits_policy import CreditsPolicy
    from persona_api.initiative.handler import CandidateSink
    from persona_api.services.llm_usage_collector import LLMUsageSink

__all__ = [
    "EVENT_CANDIDATE_JOB_TYPE",
    "EventCandidateHandler",
    "EventCandidatePayload",
    "EventCandidateProducer",
    "EventWellbeingCheck",
    "register_event_candidate_handler",
]

EVENT_CANDIDATE_JOB_TYPE = "event_candidate"

#: The ledger reason prefix. ``initiative_``-prefixed so the usage breakdown folds it into
#: "background" with the scan it is the event analogue of.
_SURFACE = "initiative_event_candidate"

_log = get_logger("api.events.candidate")


def event_candidate_key(payload: EventCandidatePayload) -> str:
    """The one identity of a fire: the job's dedupe key AND its billing key."""
    return f"evtcand:{payload.event_id}:{payload.trigger_id}"


#: Append one audit row (owner, action, target, metadata) — the no-silent-skips trail A6 renders.
#: Mirrors the dispatcher's ``AuditSink`` shape; defined here to keep the import acyclic (the
#: dispatcher imports this module).
AuditSink = Callable[[str, str, str, "Mapping[str, str] | None"], None]


class EventCandidatePayload(JobPayload):
    """The event provenance an ``event_candidate`` job carries into the A5 pipeline.

    ``grounding_kind``/``grounding_ref`` name the existing store citation the candidate grounds on
    (A7-D-7: ``conversation`` for a message turn, ``task`` for a lifecycle event) — no new
    ``CitationKind``. ``causal_chain`` rides through so a candidate born of a triggered action keeps
    the loop provenance. Owner comes from the job context (RLS scope), not the payload.
    """

    persona_id: str
    event_kind: str
    event_id: str
    trigger_id: str
    human: str
    causal_chain: tuple[str, ...]
    grounding_kind: str
    grounding_ref: str


@runtime_checkable
class EventCandidateProducer(Protocol):
    """Turns event provenance into a scored A5 candidate (or ``None`` — ungroundable / gated).

    The event analogue of the A5 scanner: it resolves the cited grounding, scores value/acceptance,
    and stamps ``source=EVENT``. ``None`` means "raise nothing" (a thin event is success, exactly as
    a thin scan is). The concrete small-tier implementation lands with the K4 fixture (criterion 8).
    """

    async def produce(
        self, payload: EventCandidatePayload, context: JobContext
    ) -> InitiativeCandidate | None: ...


@runtime_checkable
class EventWellbeingCheck(Protocol):
    """Layer (a) of criterion 8 — the deterministic wellbeing subject-exclusion (A7-D-7).

    ``True`` iff the event's grounding is a wellbeing-gated subject (a flagged node was sourced from
    it). The api adapter (:class:`~persona_api.events.candidate_producer.ApiEventWellbeingCheck`)
    reads the graph flag set — the SAME set the pipeline's own subject rule consults, so this does
    not shrink the real residual.
    """

    def is_gated_subject(self, owner_id: str, grounding_kind: str, grounding_ref: str) -> bool: ...


class EventCandidateHandler:
    """Enforce the wellbeing gate (layer a), run the producer, submit any candidate to A5.

    The wellbeing exclusion lives HERE — at the seam, before any producer runs — so it is structural
    for every door-b candidate ever, not producer discretion (the impossible-green doctrine; the
    binding T8 refinement). A gated grounding is dropped with an audit row (never silent) and the
    model is never even consulted.
    """

    def __init__(
        self,
        *,
        producer: EventCandidateProducer,
        sink: CandidateSink,
        wellbeing: EventWellbeingCheck,
        audit: AuditSink,
        credits_policy: CreditsPolicy | None = None,
        rls_engine: Engine | None = None,
        cost_source: CostSource | None = None,
        floor: int = 1,
    ) -> None:
        """Inject the gate, producer and sink; billing is the scan's four knobs (R9-317).

        ``credits_policy`` / ``rls_engine``: both ``None`` (the default, and community's
        shape) means no billing. The worker root passes what it passes the scan.
        """
        self._producer = producer
        self._sink = sink
        self._wellbeing = wellbeing
        self._audit = audit
        self._credits_policy = credits_policy
        self._rls_engine = rls_engine
        self._cost_source = cost_source
        self._floor = floor

    async def handle(self, payload: EventCandidatePayload, context: JobContext) -> None:
        """Gate → produce → submit (the A5 gates decide the rest of any surviving candidate)."""
        owner = context.owner_id
        # Layer (a) — criterion 8: gated-category grounding never reaches the producer or the
        # pipeline. Deterministic, structural, before any model call; audited, never silent.
        if self._wellbeing.is_gated_subject(owner, payload.grounding_kind, payload.grounding_ref):
            self._audit(
                owner,
                "event_trigger.candidate_wellbeing_dropped",
                payload.trigger_id,
                {
                    "event_id": payload.event_id,
                    "grounding": f"{payload.grounding_kind}/{payload.grounding_ref}",
                },
            )
            _log.info(
                "door-b candidate dropped: wellbeing-gated grounding (criterion 8)",
                event_id=payload.event_id,
                trigger_id=payload.trigger_id,
            )
            return
        with collect_llm_usage() as usage:
            try:
                await self._produce_and_submit(payload, context)
            finally:
                # Billed on the way out even when the pipeline raised after the calls ran:
                # the spend happened, and the retry carries the same key, so the owner pays
                # for this fire once whichever attempt lands first. Fail-soft, never raises.
                self._bill(payload, owner, usage)

    async def _produce_and_submit(
        self, payload: EventCandidatePayload, context: JobContext
    ) -> None:
        candidate = await self._producer.produce(payload, context)
        if candidate is None:
            _log.info(
                "event candidate produced nothing (thin event)",
                event_id=payload.event_id,
                trigger_id=payload.trigger_id,
            )
            return
        await self._sink.submit((candidate,))

    def _bill(self, payload: EventCandidatePayload, owner: str, usage: LLMUsageSink) -> None:
        """Owner-bill the fire's summed model cost, idempotent + fail-soft (as the scan does).

        A fire that made no call that reported usage (a thin grounding, a model that failed
        outright) charges nothing and leaves the key unconsumed. A free-plan owner is never
        charged for this surface (the owner's R9-317 ruling; the scan keeps its own rule).
        """
        if self._credits_policy is None or self._rls_engine is None:
            return  # unwired (community): nothing to bill, so no plan read either
        if self._owner_on_free_plan(self._rls_engine, owner):
            return
        totals = usage.totals()
        bill_background_llm(
            credits_policy=self._credits_policy,
            rls_engine=self._rls_engine,
            owner_id=owner,
            provider=totals.provider,
            model=totals.model,
            prompt_tokens=totals.prompt_tokens,
            completion_tokens=totals.completion_tokens,
            cost_usd=totals.cost_usd,
            failed_tries=totals.failed_tries,
            surface=_SURFACE,
            billing_key=event_candidate_key(payload),
            cost_source=self._cost_source,
            floor=self._floor,
        )

    @staticmethod
    def _owner_on_free_plan(rls_engine: Engine, owner: str) -> bool:
        """Whether the owner is entitled only to the free plan, by the model gate's own read.

        The same read that routes a free owner's calls to free models
        (:func:`~persona_api.services.model_tiers.owner_entitled_plan_code`), never inferred
        from the cost. An unreadable plan is treated as free: this runs in the billing
        ``finally`` and must not raise, and a missed charge is the side to err on.
        """
        from persona_api.services.model_tiers import owner_entitled_plan_code  # noqa: PLC0415

        try:
            return owner_entitled_plan_code(rls_engine, owner) == "free"
        except Exception as exc:  # noqa: BLE001, billing must never break the background op
            _log.warning(
                "event candidate plan read failed; not charging (fail-soft): {err}", err=str(exc)
            )
            return True


def register_event_candidate_handler(
    registry: JobRegistry,
    *,
    producer: EventCandidateProducer,
    sink: CandidateSink,
    wellbeing: EventWellbeingCheck,
    audit: AuditSink,
    credits_policy: CreditsPolicy | None = None,
    rls_engine: Engine | None = None,
    cost_source: CostSource | None = None,
    floor: int = 1,
) -> None:
    """Register the ``event_candidate`` tenant (door (b)'s worker-side pipeline entry)."""
    registry.register(
        JobTypeSpec(
            type=EVENT_CANDIDATE_JOB_TYPE,
            payload_model=EventCandidatePayload,
            handler=EventCandidateHandler(
                producer=producer,
                sink=sink,
                wellbeing=wellbeing,
                audit=audit,
                credits_policy=credits_policy,
                rls_engine=rls_engine,
                cost_source=cost_source,
                floor=floor,
            ),
            idempotency_key=event_candidate_key,
            retry=RetryPolicy(max_attempts=2),
            lease=MEDIUM_LEASE,
        )
    )
