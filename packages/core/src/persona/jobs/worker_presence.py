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
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy import Connection

__all__ = [
    "PRESENCE_FRESHNESS_SECONDS",
    "PRESENCE_REFRESH_SECONDS",
    "PUBLISH_SQL",
    "SEEN_RECENTLY_SQL",
    "WORKER_JOB_TYPES_TABLE",
    "publish_job_types",
    "worker_seen_recently",
]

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
