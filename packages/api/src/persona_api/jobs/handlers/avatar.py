"""The avatar-generation job handler — A0's first durable tenant (Spec A0, T9).

Replaces the create-path ``BackgroundTasks`` avatar hook with a durable job: an
avatar survives an api restart between create and generation, and the handler
proves the **at-least-once contract** (criterion 2) — a re-delivery (handler
retry OR lease-expiry reclaim) leaves EXACTLY ONE valid avatar, never a duplicate.

**Path selection is automatic (no cutover flag).** The create and regenerate
routes ask :func:`avatar_queue_available`: a job is enqueued iff THIS process's
worker has the ``avatar_generation`` handler registered, which is the strongest
form of "enqueue implies handler" (R9-013) because it reads the registry that
will actually run the job rather than re-deriving its preconditions. Without a
consuming worker (community without one, keyless boots) the routes keep the
in-request path. ``PERSONA_API_AVATAR_INLINE_ONLY`` is the explicit opt-out.

**Idempotency mechanism — SKIP-IF-ALREADY-SET (declared at registration).**
``personas.avatar_url`` is the durable marker for a create-time job: the handler
no-ops if it is already set, so the common re-delivery (the side effect completed
before the crash) re-runs as a true no-op — no wasteful regeneration, no orphan
bytes. The rarer kill-between-generate-and-set case re-generates; the generator
persists at a deterministic per-persona path so the re-gen OVERWRITES rather than
orphaning, and the ``WHERE avatar_url IS NULL`` compare-and-set sets exactly one
url even under concurrent re-delivery. A **regeneration** job carries its own
idempotency key (``avatar:{persona_id}:regen:{the job before it}``) and replaces the
current avatar unconditionally: the marker would otherwise dedupe it into a
silent no-op, which is exactly what the queued regenerate did before this.
Avatar generation is non-deterministic, so the gate is "one valid avatar_url, no
corruption," not "byte-identical output."

The concrete provider wiring (an :class:`AvatarGenerator` over the imagegen
service) is composed at the worker root; this module is mechanism-agnostic over
that seam.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable  # noqa: TC003 - pydantic reads the field type
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from persona.errors import (
    CreditsExhaustedError,
    DailySpendCapExceededError,
    PermanentJobError,
    PersonaError,
)
from persona.jobs import SHORT_LEASE, JobPayload, JobState, JobTypeSpec, RetryPolicy
from persona.logging import get_logger
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update

from persona_api.db.models import personas
from persona_api.services import persona_service

_log = get_logger("api.jobs.avatar")

if TYPE_CHECKING:
    from persona.jobs import JobContext, JobRegistry

    from persona_api.jobs.queue import JobQueue, JobRecord

__all__ = [
    "AVATAR_JOB_TYPE",
    "AvatarGenerationHandler",
    "AvatarGenerationPayload",
    "AvatarGenerator",
    "AvatarResult",
    "AvatarStatus",
    "JobTypeCarrier",
    "avatar_billing_key",
    "avatar_idempotency_key",
    "avatar_queue_available",
    "avatar_queue_ready",
    "avatar_status_from_job",
    "enqueue_avatar_generation",
    "latest_avatar_job",
    "register_avatar_handler",
]

AVATAR_JOB_TYPE = "avatar_generation"

#: What the read side tells the web about the latest avatar job for a persona.
#: ``pending`` = queued or running (keep polling); ``failed`` = dead-lettered or
#: permanently failed (stop polling, say so); ``None`` = nothing in flight.
AvatarStatus = Literal["pending", "failed"]

_PENDING_STATES = frozenset({JobState.QUEUED, JobState.CLAIMED, JobState.RUNNING})
_FAILED_STATES = frozenset({JobState.FAILED, JobState.DEAD})


@runtime_checkable
class JobTypeCarrier(Protocol):
    """Anything that can say which job types it will consume (the in-process worker handle)."""

    @property
    def job_types(self) -> frozenset[str]: ...


def avatar_queue_ready(*, image_backend: object | None, file_storage: object | None) -> bool:
    """The registration-side gate: can a worker in this process generate avatars at all?

    The ``avatar_generation`` tenant registers iff the image backend and the file
    storage its generator needs are composed. There is no flag in this predicate
    any more: the worker registers the handler whenever it CAN run it, and the
    producer decides by asking the worker what it registered
    (:func:`avatar_queue_available`).
    """
    return image_backend is not None and file_storage is not None


def avatar_queue_available(
    *, job_queue: object | None, in_process_worker: object | None, inline_only: bool
) -> bool:
    """The producer-side gate: may the route enqueue an ``avatar_generation`` job?

    True iff a queue exists, a worker runs in this process, that worker carries
    the avatar handler, and the operator has not opted out
    (``PERSONA_API_AVATAR_INLINE_ONLY``). Reading the worker's registered types is
    what makes "enqueue implies handler" structural: a job is never enqueued into
    a process that cannot consume it (the R9-013 poison loop), and a queue object
    without a consumer (a community boot that never started the worker) is not
    mistaken for a durable path.
    """
    if inline_only or job_queue is None or not isinstance(in_process_worker, JobTypeCarrier):
        return False
    return AVATAR_JOB_TYPE in in_process_worker.job_types


def avatar_idempotency_key(persona_id: str, *, regen_token: str | None = None) -> str:
    """The avatar job's dedup key (D-A0-X-...).

    The create-time key fires exactly once per persona. A regeneration carries a
    ``regen_token``, the id of the job before it, so it is never deduped against the
    create job or an earlier regeneration, only against one asked for at the same moment.
    """
    if regen_token is None:
        return f"avatar:{persona_id}:create"
    return f"avatar:{persona_id}:regen:{regen_token}"


def avatar_billing_key(persona_id: str, *, regen_token: str | None = None) -> str:
    """The idempotent ledger key for one avatar charge (Spec M3, D-M3-R5).

    The create-time key is ``avatar:{persona_id}`` (unchanged from the request
    path, so existing ledger rows keep deduping a redelivered create). A
    regeneration is a new generation the owner asked for, so it carries its own
    key and is charged in its own right.
    """
    if regen_token is None:
        return f"avatar:{persona_id}"
    return f"avatar:{persona_id}:regen:{regen_token}"


class AvatarGenerationPayload(JobPayload):
    """The avatar job payload.

    ``regenerate`` + ``request_id`` distinguish an owner-requested regeneration
    from the create-time job; ``after`` is the job before it. All default so rows
    enqueued before they existed still parse.

    ``after`` keys the job and ``request_id`` the charge. They are two because a job's key
    can come back once the older jobs are archived, and the ledger would take a charge
    under a key it has seen for a repeat and let the picture go free.
    """

    persona_id: str
    regenerate: bool = False
    request_id: str | None = None
    after: str | None = None

    @property
    def regen_token(self) -> str | None:
        """The per-request token a regeneration is charged under; ``None`` for a create job."""
        return self.request_id if self.regenerate else None


def _no_payment() -> None:
    """What a generator without a billing seam has to settle or give back."""


class AvatarResult(BaseModel):
    """The outcome of one avatar generation (the generator's return).

    The owner's credits are still held. The handler calls ``settle`` once the persona points
    at the picture, or ``release`` when it does not; neither raises.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    avatar_url: str
    cost_micros: int = 0
    provider: str = ""
    settle: Callable[[], None] = _no_payment
    release: Callable[[], None] = _no_payment


@runtime_checkable
class AvatarGenerator(Protocol):
    """Generates and persists an avatar; returns its url, or ``None`` if declined.

    ``None`` is a no-op outcome (no backend configured, content rejected) — NOT a
    failure: the persona simply keeps no avatar. Implementations MUST persist at a
    deterministic per-persona path so a re-delivery's regeneration overwrites
    rather than orphaning bytes, and MUST hold and charge under ``billing_key``
    so a redelivery does not double-charge. An owner who cannot pay is an error
    (``CreditsExhaustedError``, ``DailySpendCapExceededError``), before anything is made.
    """

    async def generate(
        self, *, persona_id: str, owner_id: str, yaml_str: str, billing_key: str
    ) -> AvatarResult | None: ...

    def discard(self, *, persona_id: str, owner_id: str) -> None:
        """Remove what a generation stored, and its tool log, for a persona deleted meanwhile."""
        ...


class AvatarGenerationHandler:
    """Idempotent avatar generation. Skip-if-set + compare-and-set on create; replace on regen."""

    def __init__(self, *, generator: AvatarGenerator) -> None:
        self._generator = generator

    async def handle(self, payload: AvatarGenerationPayload, context: JobContext) -> None:
        persona_id = payload.persona_id
        # Skip-if-already-set: the durable idempotency no-op. Owner-scoped read.
        with context.connection() as conn:
            row = conn.execute(
                select(personas.c.avatar_url, personas.c.yaml).where(personas.c.id == persona_id)
            ).one_or_none()
        if row is None:
            return  # persona deleted between enqueue and run — nothing to do.
        if row.avatar_url is not None and not payload.regenerate:
            return  # already generated — true no-op (no re-gen, no orphan).

        try:
            result = await self._generator.generate(
                persona_id=persona_id,
                owner_id=context.owner_id,
                yaml_str=row.yaml,
                billing_key=avatar_billing_key(persona_id, regen_token=payload.regen_token),
            )
        except Exception as exc:
            # A provider error is still audited (R9-383): a persona that went meanwhile must
            # not keep that line. Raised as before, so a live persona's job is retried.
            await self._discard_if_deleted(persona_id, context)
            if _is_final(exc):
                raise PermanentJobError(str(exc) or type(exc).__name__) from exc
            raise
        if result is None:
            # Generation declined (no backend / rejected): no avatar, no error. A refusal is
            # audited too, so a persona that went meanwhile loses that line (R9-383).
            await self._discard_if_deleted(persona_id, context)
            return

        # Create: compare-and-set, only if STILL null, so a concurrent re-delivery
        # that also generated cannot overwrite — exactly one avatar_url wins.
        # Regenerate: the owner asked for a new portrait, so the current one is
        # replaced whatever it was. ``avatar_source`` is co-written ``'generated'``
        # in the SAME ``.values(...)`` (Spec R3, R3-D-3) so the "exactly one
        # avatar_url wins" invariant extends to provenance — no window where the
        # url is set but provenance is NULL. The Art. 50 disclosure derives from it.
        stmt = update(personas).where(personas.c.id == persona_id)
        if not payload.regenerate:
            stmt = stmt.where(personas.c.avatar_url.is_(None))
        try:
            context.meter(
                amount_micros=result.cost_micros,
                kind="model",
                detail={"provider": result.provider, "surface": "avatar"},
            )
            with context.connection() as conn:
                updated = conn.execute(
                    stmt.values(avatar_url=result.avatar_url, avatar_source="generated")
                ).rowcount
        except BaseException:
            result.release()
            raise
        # Zero rows: the persona went, or already has a picture. This one is shown to nobody,
        # so nobody pays for it.
        if updated:
            result.settle()
        else:
            result.release()
        # Spec P6 (D4-d): announce "persona is ready" only when THIS delivery set
        # the avatar (a compare-and-set loser doesn't double-signal; the (owner,
        # kind, ref_id) idempotency key dedups regardless). Best-effort in its OWN
        # owner-scoped transaction (context.connection()), separate from the avatar
        # write above — a feed-write failure can never fail the job (D-P6-12).
        if updated:
            try:
                with context.connection() as conn:
                    persona_service.write_persona_ready(conn, persona_id)
            except Exception as exc:  # noqa: BLE001 — advisory; never fail the job
                _log.warning(
                    "persona-ready notification write failed persona={pid}: {err}",
                    pid=persona_id,
                    err=str(exc),
                )
        else:
            await self._discard_if_deleted(persona_id, context)

    async def _discard_if_deleted(self, persona_id: str, context: JobContext) -> None:
        """Remove what the generation left if the persona went while it ran (R9-284, R9-383).

        That is the new bytes, which landed in a folder its delete had already removed, and the
        tool audit line the generation wrote on every outcome, into a JSONL log its erasure may
        already have removed. Rows on the Postgres tool audit backend are not removed here (the
        request role may only insert them); the erasure's late_writes step and its sweep do.
        Called whenever this delivery set no avatar: on a compare-and-set lost to another
        delivery, a decline or a failure the persona is still here and nothing is touched. A
        failure here is logged and the job goes on as it would have, because a retry would find
        no persona and do nothing. The folder then stays on disk (the orphan sweep
        covers database rows only); a tool log is caught by the erasure sweep's backstop.

        A failure of the persona check itself deletes nothing and is logged by its error class
        only: the job keeps its outcome, and the retry policy the error it would have seen.
        Cancellation is not an ``Exception`` and goes through.
        """
        try:
            with context.connection() as conn:
                row = conn.execute(select(personas.c.id).where(personas.c.id == persona_id)).first()
        except Exception as exc:  # noqa: BLE001 - logged; must not change the job's outcome
            _log.warning(
                "could not check whether the persona of an avatar job is gone persona={pid}: {err}",
                pid=persona_id,
                err=type(exc).__name__,
            )
            return
        if row is not None:
            return
        try:
            await asyncio.to_thread(
                self._generator.discard, persona_id=persona_id, owner_id=context.owner_id
            )
        except (OSError, PersonaError) as exc:
            _log.warning(
                "could not remove the avatar of a deleted persona persona={pid}: {err}",
                pid=persona_id,
                err=type(exc).__name__,
            )


def _is_final(exc: Exception) -> bool:
    """Whether the job must not try again.

    The owner cannot pay for the picture, or it timed out: a timed-out picture may be made and
    billed to us all the same, so another try can cost and last as much again (R9-388).
    """
    if isinstance(exc, (CreditsExhaustedError, DailySpendCapExceededError, TimeoutError)):
        return True
    return isinstance(exc, PersonaError) and exc.context.get("reason") == "timeout"


def register_avatar_handler(registry: JobRegistry, generator: AvatarGenerator) -> None:
    """Register the avatar handler on ``registry`` with its declared idempotency.

    Idempotency mechanism = skip-if-already-set (the ``avatar_url`` marker) for a
    create job, a key of its own for a regeneration; the proof is the
    forced-redelivery test (criterion 2). Short lease (seconds-scale), a small
    retry budget.
    """
    registry.register(
        JobTypeSpec(
            type=AVATAR_JOB_TYPE,
            payload_model=AvatarGenerationPayload,
            handler=AvatarGenerationHandler(generator=generator),
            idempotency_key=_job_key,
            retry=RetryPolicy(max_attempts=3),
            lease=SHORT_LEASE,
        )
    )


def _job_key(payload: AvatarGenerationPayload) -> str:
    """The key a job is queued under. A regeneration from before ``after`` keeps its own."""
    return avatar_idempotency_key(
        payload.persona_id, regen_token=payload.after or payload.regen_token
    )


def latest_avatar_job(queue: JobQueue, *, owner_id: str, persona_id: str) -> JobRecord | None:
    """The persona's newest avatar job, the create-time one included."""
    return queue.latest(
        owner_id=owner_id,
        job_type=AVATAR_JOB_TYPE,
        idempotency_key_prefix=f"avatar:{persona_id}:",
    )


def enqueue_avatar_generation(
    queue: JobQueue, *, persona_id: str, owner_id: str, regen_token: str | None = None
) -> None:
    """Enqueue an avatar job. ``owner_id`` is the authenticated owner.

    Without ``regen_token`` this is the create-time job: a duplicate enqueue (same
    persona) is a no-op via the idempotency key, safe to call on every create.
    With one it is an owner-requested regeneration, charged under that token. None is
    queued while an avatar of this persona is being made (R9-400). The key names the job
    before it, so two requests at the same moment build the same key and the queue keeps
    one. The worker runs it; the avatar appears on a later GET.
    """
    after = None
    if regen_token is not None:
        latest = latest_avatar_job(queue, owner_id=owner_id, persona_id=persona_id)
        if avatar_status_from_job(latest) == "pending":
            return
        after = latest.id if latest is not None else "first"
    payload = AvatarGenerationPayload(
        persona_id=persona_id,
        regenerate=regen_token is not None,
        request_id=regen_token,
        after=after,
    )
    queue.enqueue(
        type=AVATAR_JOB_TYPE,
        owner_id=owner_id,
        payload=payload.model_dump(exclude_defaults=True),
        idempotency_key=_job_key(payload),
    )


def avatar_status_from_job(record: JobRecord | None) -> AvatarStatus | None:
    """Map the latest avatar job for a persona onto what the web should do about it.

    Queued, claimed or running → ``"pending"`` (keep polling). Dead-lettered or
    permanently failed → ``"failed"`` (stop polling; the persona keeps the default
    avatar and the page can say so). Succeeded, or no job at all → ``None``.
    """
    if record is None:
        return None
    if record.state in _PENDING_STATES:
        return "pending"
    if record.state in _FAILED_STATES:
        return "failed"
    return None
