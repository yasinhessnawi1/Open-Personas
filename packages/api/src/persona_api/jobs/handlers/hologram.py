"""The hologram-design job: a persona's made 3D figure (Spec HG0).

Follows the avatar job: the route enqueues only when this process's worker carries the
handler (:func:`hologram_queue_available`), otherwise it runs the same work in the request
path. The work itself, and the rule that it is never charged to the user, is in
:mod:`persona_api.services.hologram_design_service`.

Idempotent by the fingerprint in the payload: a design is only written over the hologram it
was asked to replace, so a job that runs again after its write finds another one and stops.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from persona.errors import PermanentJobError, PersonaError
from persona.jobs import MEDIUM_LEASE, JobPayload, JobTypeSpec, RetryPolicy
from persona.logging import get_logger

from persona_api.jobs.handlers.avatar import JobTypeCarrier, avatar_status_from_job
from persona_api.services import hologram_design_service, persona_service

if TYPE_CHECKING:
    from persona.backends.protocol import ChatBackend
    from persona.jobs import JobContext, JobRegistry

    from persona_api.jobs.queue import JobQueue, JobRecord

__all__ = [
    "HOLOGRAM_JOB_TYPE",
    "HologramDesignHandler",
    "HologramDesignPayload",
    "HologramJobError",
    "HologramStatus",
    "enqueue_hologram_create",
    "enqueue_hologram_remake",
    "hologram_queue_available",
    "hologram_status",
    "register_hologram_handler",
]

HOLOGRAM_JOB_TYPE = "hologram_design"

#: Runs one design may take. Each can cost two long model calls.
MAX_RUNS = 2

#: ``pending``: being made. ``failed``: the last one failed and nothing replaced it since.
HologramStatus = Literal["pending", "failed"]

_log = get_logger("api.jobs.hologram")


class HologramJobError(PersonaError):
    """A design attempt failed and may be tried again. Carries the error's type only."""


class HologramDesignPayload(JobPayload):
    """The job payload.

    ``replaces`` is the fingerprint of the hologram the persona had when this was asked for;
    ``request`` tells one owner request from the next (``None``: the create-time design).
    ``runs`` is how many runs it had before it had to wait, because the job that waits for it
    starts counting its own attempts from one again.
    """

    persona_id: str
    replaces: str = persona_service.NO_HOLOGRAM
    request: str | None = None
    runs: int = 0


def _key_prefix(persona_id: str) -> str:
    return f"hologram:{persona_id}:"


def _key(payload: HologramDesignPayload) -> str:
    step = "create" if payload.request is None else f"make:{payload.request}"
    return f"{_key_prefix(payload.persona_id)}{step}"


def hologram_queue_available(*, job_queue: object | None, in_process_worker: object | None) -> bool:
    """Whether a design may be enqueued: a started worker here must be able to run it."""
    return (
        job_queue is not None
        and isinstance(in_process_worker, JobTypeCarrier)
        and HOLOGRAM_JOB_TYPE in in_process_worker.job_types
    )


class HologramDesignHandler:
    """Designs and stores one hologram; fails the job with the error's type only.

    A design can hold a worker slot for minutes, so this worker makes at most
    ``MAX_AT_ONCE`` and one per user. A job over that ends at once and queues itself again for
    a little later, so it waits without a slot. The queue's own claim limits cover all job
    types together and cannot say this for one type.

    With ``enabled`` false every job ends here, without a model call and without a failure.
    """

    MAX_AT_ONCE = 2
    WAIT_S = 30

    def __init__(self, *, backend: ChatBackend, queue: JobQueue, enabled: bool = True) -> None:
        self._backend = backend
        self._queue = queue
        self._enabled = enabled
        self._owners: set[str] = set()

    async def handle(self, payload: HologramDesignPayload, context: JobContext) -> None:
        if not self._enabled:
            _log.info("hologram design skipped: switched off", persona_id=payload.persona_id)
            return
        owner_id = context.owner_id
        if owner_id in self._owners or len(self._owners) >= self.MAX_AT_ONCE:
            self._wait(payload, context)
            return
        self._owners.add(owner_id)
        try:
            await self._make(payload, context)
        finally:
            self._owners.discard(owner_id)

    def _wait(self, payload: HologramDesignPayload, context: JobContext) -> None:
        """Queue the same design again for later. The key names this job, so once per job."""
        later = payload.model_copy(update={"runs": payload.runs + context.attempt - 1})
        self._queue.enqueue(
            type=HOLOGRAM_JOB_TYPE,
            owner_id=context.owner_id,
            payload=later.model_dump(exclude_defaults=True),
            idempotency_key=f"{_key(payload)}:after:{context.job_id}",
            scheduled_at=datetime.now(UTC) + timedelta(seconds=self.WAIT_S),
        )

    async def _make(self, payload: HologramDesignPayload, context: JobContext) -> None:
        # No context.meter and no billing: the user is never charged for a hologram.
        try:
            await hologram_design_service.make_hologram(
                connect=context.connection,
                backend=self._backend,
                owner_id=context.owner_id,
                persona_id=payload.persona_id,
                replaces=payload.replaces,
            )
        except hologram_design_service.HologramDesignError as exc:
            # It already had its repair attempt; the same model would be asked the same again.
            _warn(payload.persona_id, exc)
            msg = "the model wrote no usable hologram"
            raise PermanentJobError(msg) from None
        except Exception as exc:  # noqa: BLE001 - re-raised without its text, which the queue stores
            _warn(payload.persona_id, exc)
            if payload.runs + context.attempt >= MAX_RUNS:
                raise PermanentJobError(type(exc).__name__) from None
            raise HologramJobError(type(exc).__name__) from None


def _warn(persona_id: str, exc: Exception) -> None:
    _log.warning(
        "hologram design failed persona={pid} error={err}",
        pid=persona_id,
        err=type(exc).__name__,
    )


def register_hologram_handler(
    registry: JobRegistry, *, backend: ChatBackend, queue: JobQueue, enabled: bool = True
) -> None:
    """Register the handler, with at most ``MAX_RUNS`` runs for a design."""
    registry.register(
        JobTypeSpec(
            type=HOLOGRAM_JOB_TYPE,
            payload_model=HologramDesignPayload,
            handler=HologramDesignHandler(backend=backend, queue=queue, enabled=enabled),
            idempotency_key=_key,
            retry=RetryPolicy(max_attempts=MAX_RUNS),
            lease=MEDIUM_LEASE,
        )
    )


def _enqueue(queue: JobQueue, *, owner_id: str, payload: HologramDesignPayload) -> None:
    queue.enqueue(
        type=HOLOGRAM_JOB_TYPE,
        owner_id=owner_id,
        payload=payload.model_dump(exclude_defaults=True),
        idempotency_key=_key(payload),
    )


def _latest(queue: JobQueue, *, owner_id: str, persona_id: str) -> JobRecord | None:
    return queue.latest(
        owner_id=owner_id,
        job_type=HOLOGRAM_JOB_TYPE,
        idempotency_key_prefix=_key_prefix(persona_id),
    )


def enqueue_hologram_create(queue: JobQueue, *, owner_id: str, persona_id: str) -> None:
    """Enqueue the create-time design, once per persona."""
    _enqueue(queue, owner_id=owner_id, payload=HologramDesignPayload(persona_id=persona_id))


def enqueue_hologram_remake(
    queue: JobQueue, *, owner_id: str, persona_id: str, replaces: str
) -> bool:
    """Enqueue a design the owner asked for; ``False`` when one is already being made.

    The key names the job before it, so two requests at the same moment build the same key
    and the queue keeps one.
    """
    latest = _latest(queue, owner_id=owner_id, persona_id=persona_id)
    if avatar_status_from_job(latest) == "pending":
        return False
    payload = HologramDesignPayload(
        persona_id=persona_id,
        replaces=replaces,
        request=latest.id if latest is not None else "first",
    )
    _enqueue(queue, owner_id=owner_id, payload=payload)
    return True


def hologram_status(
    queue: JobQueue, *, owner_id: str, persona_id: str, stored: str
) -> HologramStatus | None:
    """Where the newest design stands; ``stored`` is the fingerprint of the hologram now.

    A failure is only told while the persona still has the hologram that was to be replaced:
    once the owner has chosen another, it is not worth saying any more.
    """
    latest = _latest(queue, owner_id=owner_id, persona_id=persona_id)
    status = avatar_status_from_job(latest)
    if latest is None or status != "failed":
        return status
    replaced = latest.payload.get("replaces", persona_service.NO_HOLOGRAM)
    return "failed" if replaced == stored else None
