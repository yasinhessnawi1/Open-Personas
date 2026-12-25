"""Which job types a live worker can run: the presence table both sides read (R9-347).

Voice enqueues a durable ``delegated_turn`` job from its own process and cannot ask the api
whether a worker will run it (persona_voice does not import persona_api). Without an answer,
a call with no worker behind it is told "I'm setting that up" and the job stays queued for
ever. So the worker publishes the job types its registry carries to ``worker_job_types``, one
row per type, and refreshes ``last_seen_at`` from its poll loop; voice asks whether the type it
is about to enqueue was seen within :data:`PRESENCE_FRESHNESS_SECONDS` and, when it was not,
says at once that the task could not be set up.

The table holds no user data: job type names and a timestamp. It is api-owned (the canonical
model and migration 073 live in persona_api); the statements live here, in core, so the writer
(the api worker) and the reader (voice) share one copy. ``last_seen_at`` is written with the
database's ``now()`` and compared with the database's ``now()``, so the worker's and voice's
host clocks never meet.

R9-353: the web chat and the chat connectors queue the same kinds of work (task legs, the
scheduled-fire bridge), so the fail-open question voice asked is answered once, here:
:func:`worker_readiness` reads a sequence of job types in one short transaction and never
raises. What the user is then told lives beside it: :data:`NO_LIVE_WORKER_NOTE` for a chat
reply or a tool result, :data:`TASK_NOT_SET_UP_SPOKEN_INSTRUCTION` for voice, and (R9-358)
:data:`APPROVAL_DONE_NO_LIVE_WORKER_NOTE` for an approval carried out while no worker runs the
task's next leg.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy import text

from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from sqlalchemy import Connection, Engine

__all__ = [
    "APPROVAL_DONE_NO_LIVE_WORKER_NOTE",
    "DECLINE_KEPT_NO_LIVE_WORKER_NOTE",
    "NO_LIVE_WORKER_NOTE",
    "PRESENCE_FRESHNESS_SECONDS",
    "PRESENCE_REFRESH_SECONDS",
    "PUBLISH_SQL",
    "SEEN_RECENTLY_SQL",
    "SQLITE_NO_WORKER_NOTE",
    "TASK_NOT_SET_UP_SPOKEN_INSTRUCTION",
    "WORKER_JOB_TYPES_TABLE",
    "WorkerReadiness",
    "publish_job_types",
    "worker_readiness",
    "worker_seen_recently",
]

_logger = get_logger("jobs.worker_presence")

#: The api-owned table (``persona_api.db.models.worker_job_types``, migration 073).
WORKER_JOB_TYPES_TABLE = "worker_job_types"

#: How often a running worker refreshes its rows, at most (seconds).
PRESENCE_REFRESH_SECONDS = 60

#: How recently a row must have been refreshed for its job type to count as runnable
#: (seconds). Five refreshes, so a slow sweep or a short database blip never reads as dead.
PRESENCE_FRESHNESS_SECONDS = 300

#: One row per job type; a second worker carrying the same type refreshes the same row.
PUBLISH_SQL = text(
    f"INSERT INTO {WORKER_JOB_TYPES_TABLE} (job_type, last_seen_at) "  # noqa: S608 - a constant
    "VALUES (:job_type, now()) "
    "ON CONFLICT (job_type) DO UPDATE SET last_seen_at = now()"
)

#: Whether a worker carrying ``:job_type`` was seen within ``:window_seconds``.
SEEN_RECENTLY_SQL = text(
    "SELECT EXISTS (SELECT 1 "
    f"FROM {WORKER_JOB_TYPES_TABLE} "  # noqa: S608 - a constant
    "WHERE job_type = :job_type "
    "AND last_seen_at >= now() - CAST(:window_seconds AS integer) * interval '1 second')"
)

#: What a chat persona tells the user when a turn would hand work to a worker that is not
#: there (R9-353): a fixed reply on the confirm paths, a tool result the model reports as given.
NO_LIVE_WORKER_NOTE = (
    "Background work can't run right now, so I couldn't start that. "
    "Please try again a little later."
)

#: The same on SQLite, the database a self-hosted install starts with (R9-469). The worker runs
#: on Postgres only, so trying again later never helps there: this says what does.
SQLITE_NO_WORKER_NOTE = (
    "Background work needs a Postgres database, so I couldn't start that on SQLite. "
    "The app can bring its own: set PERSONA_COMMUNITY_DB_MODE=auto and restart it. "
    "Your data is moved for you."
)

#: What the user is told when they approved an action while no worker runs task legs (R9-358).
#: The approval is never refused: the action has run and the next leg is queued, and a worker
#: that comes back picks it up. The web renders the resolver's note code from its own
#: catalogue (``approvals.held.heldNoWorker``), whose copy is this sentence word for word.
APPROVAL_DONE_NO_LIVE_WORKER_NOTE = (
    "The action is done, and the task will carry on once background work is running again."
)

#: The same for an action the user declined (R9-363): nothing was done, and the leg that adapts
#: to the answer waits for a worker (``approvals.held.declinedNoWorker``, word for word).
DECLINE_KEPT_NO_LIVE_WORKER_NOTE = (
    "Your answer is saved, and the task will carry on once background work is running again."
)

#: What voice's fail-soft narration asks the persona to say when a delegated task could not be
#: set up: no live worker (R9-347) or a failed enqueue (Spec A9, T10). Kept beside the chat
#: wording so the two answers to the same outage are read and changed in one place.
TASK_NOT_SET_UP_SPOKEN_INSTRUCTION = (
    "A task the user just asked for by voice could not be set up. In one "
    "short, kind sentence, let them know you weren't able to set it up."
)


class WorkerReadiness(Enum):
    """What the presence check found."""

    SEEN = "seen"
    NOT_SEEN = "not_seen"
    UNKNOWN = "unknown"


def publish_job_types(conn: Connection, job_types: Iterable[str]) -> None:
    """Upsert one row per job type with the database's ``now()`` (the worker's side).

    Args:
        conn: A connection inside the caller's transaction.
        job_types: The job types the worker's registry carries. None: nothing is written.
    """
    rows = [{"job_type": job_type} for job_type in sorted(set(job_types))]
    if rows:
        conn.execute(PUBLISH_SQL, rows)


def worker_seen_recently(
    conn: Connection, job_type: str, *, window_seconds: int = PRESENCE_FRESHNESS_SECONDS
) -> bool:
    """Whether a worker carrying ``job_type`` refreshed its row within ``window_seconds``.

    Raises whatever the database raises (the table missing included): the caller decides
    what a failed check means.
    """
    seen = conn.execute(
        SEEN_RECENTLY_SQL, {"job_type": job_type, "window_seconds": window_seconds}
    ).scalar()
    return bool(seen)


def worker_readiness(engine: Engine, job_types: Sequence[str]) -> WorkerReadiness:
    """Whether a live worker carries every job type the work about to be queued needs.

    Asked by a producer right before it queues work, never on every turn. One short
    transaction of its own, so a failure rolls back there and the enqueue that follows starts
    a fresh one on a clean pooled connection. Blocking: an async caller runs it off its loop.

    Three answers:

    * :attr:`WorkerReadiness.SEEN`: every type was seen within the freshness window; queue.
    * :attr:`WorkerReadiness.NOT_SEEN`: the check worked and at least one type has no live
      worker; the producer does not queue and says so (it logs its own refusal).
    * :attr:`WorkerReadiness.UNKNOWN`: the check itself failed (a database error, the table
      missing because the api has not migrated, or an edition without it). Logged once as a
      warning; the producer queues as before. The check exists to answer the user honestly
      sooner, never to make background work less available.

    Raises:
        ValueError: ``job_types`` is empty (a mis-wired caller, never a vacuous yes).
    """
    if not job_types:
        msg = "worker_readiness needs at least one job type to ask about"
        raise ValueError(msg)
    try:
        with engine.begin() as conn:
            for job_type in job_types:
                if not worker_seen_recently(
                    conn, job_type, window_seconds=PRESENCE_FRESHNESS_SECONDS
                ):
                    return WorkerReadiness.NOT_SEEN
    except Exception as exc:  # noqa: BLE001 - a failed check fails open, never blocks the work
        _logger.warning(
            "worker readiness check for {job_types} failed ({error}); queueing as before",
            job_types=",".join(job_types),
            error=type(exc).__name__,
        )
        return WorkerReadiness.UNKNOWN
    return WorkerReadiness.SEEN
