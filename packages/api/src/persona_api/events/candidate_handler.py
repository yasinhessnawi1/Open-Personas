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
charged twice. Nothing spent is nothing charged, and billing is fail-soft, as for the scan. Where
it differs, by ruling:

* **No minimum** (D-ORCH-12-08-b): a newly charged surface has no 1-credit floor. The marked-up
  cost is rounded up to whole credits; a zero or unpriced cost writes no ledger row at all.
* **Free plans are not charged** (D-OWNER-12-08-b): their calls run on free models, and fires
  can reach 60 an hour. Their calls are still counted on the free-model daily meter. "Free" is
  the model gate's own plan read, taken once at billing time, not per call.
* **Paused or dial OFF never runs** (D-ORCH-12-08-b): like the scan, the handler exits before
  any model call when the owner has paused autonomy or the persona's initiative dial is OFF,
  audited. The pipeline would discard such a candidate anyway, but only after both calls spent.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from persona.initiative import InitiativeDial
from persona.jobs import MEDIUM_LEASE, JobPayload, JobTypeSpec, RetryPolicy
from persona.logging import get_logger

from persona_api.events.provenance import (
    EVENT_TRIGGER_CANDIDATE_DIAL_OFF_DROPPED,
    EVENT_TRIGGER_CANDIDATE_PAUSED_DROPPED,
)
from persona_api.services.background_billing import (
    bill_background_llm,
    meter_background_free_model,
)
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

#: Is this owner's autonomy paused (A6-D-8)? The scan's ``pause_check`` shape.
PauseCheck = Callable[[str], bool]

#: The persona's initiative dial, ``(owner, persona) -> dial``. The scan's ``dial_reader``.
DialReader = Callable[[str, str], InitiativeDial]


def _never_paused(_owner_id: str) -> bool:
    return False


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
        floor: int = 0,
        pause_check: PauseCheck = _never_paused,
        dial_reader: DialReader | None = None,
    ) -> None:
        """Inject the gates, producer and sink, and the billing knobs (R9-317).

        ``credits_policy`` / ``rls_engine``: both ``None`` (the default, and community's
        shape) means no billing. ``floor`` is 0 for this surface (D-ORCH-12-08-b).
        ``pause_check`` / ``dial_reader``: the scan's own gates; the worker root passes the
        same objects. ``dial_reader=None`` reads no dial (tests that do not care).
        """
        self._producer = producer
        self._sink = sink
        self._wellbeing = wellbeing
        self._audit = audit
        self._credits_policy = credits_policy
        self._rls_engine = rls_engine
        self._cost_source = cost_source
        self._floor = floor
        self._pause_check = pause_check
        self._dial_reader = dial_reader

    async def handle(self, payload: EventCandidatePayload, context: JobContext) -> None:
        """Gate → produce → submit (the A5 gates decide the rest of any surviving candidate)."""
        owner = context.owner_id
        if self._initiative_is_off(payload, owner):
            return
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

    def _initiative_is_off(self, payload: EventCandidatePayload, owner: str) -> bool:
        """The scan's two gates, before any model call: paused owner, then dial OFF.

        Checked per run, not at enqueue, so a job queued (or retrying) before the owner
        paused, or before the dial went OFF, still spends nothing. Audited, never silent.
        """
        action = None
        if self._pause_check(owner):
            action = EVENT_TRIGGER_CANDIDATE_PAUSED_DROPPED
        elif (
            self._dial_reader is not None
            and self._dial_reader(owner, payload.persona_id) is InitiativeDial.OFF
        ):
            action = EVENT_TRIGGER_CANDIDATE_DIAL_OFF_DROPPED
        if action is None:
            return False
        # The closed A7 vocabulary; metadata is CANDIDATE_INITIATIVE_OFF_METADATA_KEYS.
        self._audit(
            owner,
            action,
            payload.trigger_id,
            {"event_id": payload.event_id, "persona_id": payload.persona_id},
        )
        _log.info(
            "door-b candidate dropped before any model call: {action}",
            action=action,
            event_id=payload.event_id,
            trigger_id=payload.trigger_id,
        )
        return True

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
        outright), or whose marked-up cost rounds to 0 credits, writes no ledger row and
        leaves the key unconsumed. A free-plan owner is never charged for this surface, but
        the calls still count on the free-model daily meter. The plan is read here, once, at
        billing time: a plan change in the middle of a fire is judged by the plan now.
        """
        if self._credits_policy is None or self._rls_engine is None:
            return  # unwired (community): nothing to bill, so no plan read either
        totals = usage.totals()
        if self._owner_on_free_plan(self._rls_engine, owner):
            meter_background_free_model(
                rls_engine=self._rls_engine,
                provider=totals.provider,
                model=totals.model,
                prompt_tokens=totals.prompt_tokens,
                completion_tokens=totals.completion_tokens,
                cost_usd=totals.cost_usd,
                failed_tries=totals.failed_tries,
            )
            return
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
            skip_zero_charge=True,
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
    floor: int = 0,
    pause_check: PauseCheck = _never_paused,
    dial_reader: DialReader | None = None,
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
                pause_check=pause_check,
                dial_reader=dial_reader,
            ),
            idempotency_key=event_candidate_key,
            retry=RetryPolicy(max_attempts=2),
            lease=MEDIUM_LEASE,
        )
    )
