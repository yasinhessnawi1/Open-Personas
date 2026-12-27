"""The Postgres-backed durable job queue — claim / lease / heartbeat (Spec A0, T3).

``SELECT … FOR UPDATE SKIP LOCKED`` claim, a lease + heartbeat crash-detection
model, and the lifecycle UPDATEs the worker drives. The one correctness
invariant, stated loudly (D-A0-X-claim-then-commit):

    **The claim transaction is SHORT — claim-then-commit, never claim-and-hold.**

``claim`` opens its own transaction, marks the rows ``claimed`` with a lease, and
**commits before returning**. The lease (``lease_expires_at`` + ``locked_by``)
is what *owns* the job while the handler runs — we never hold a ``FOR UPDATE``
row lock for the job's duration. Holding the claim transaction open while the
handler ran would pin Postgres's xmin horizon and stall autovacuum cluster-wide
(the canonical Postgres-as-queue death). A dead/draining worker is detected
purely by lease expiry; ``reclaim_expired`` returns its jobs to ``queued`` (the
crash-resume edge — one mechanism for both crash and graceful drain).

**Engine / RLS contract.** ``enqueue`` is a tenant-attributed write (the owner is
known) and runs inside the owner's RLS scope, so the jobs-table ``WITH CHECK``
holds. ``claim``/``heartbeat``/``mark_running``/``complete``/``reclaim_expired``
are platform-DISPATCH operations that span tenants (one worker serves everyone),
so they require an engine with cross-tenant visibility on the jobs table — the
worker injects the admin/system engine for these. Tenant data access *inside* a
handler is a separate concern: the worker re-scopes to ``persona_app`` + the
job's owner GUC at the claim→execute choke point (D-A0-X-rls-chokepoint, T4).
The jobs-table RLS still governs tenant-facing reads (A6) and the enqueue check.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from persona.jobs import JobState
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from persona_api.db.engine import rls_connection
from persona_api.db.models import jobs, jobs_archive

if TYPE_CHECKING:
    from sqlalchemy import Connection, Engine, RowMapping

__all__ = [
    "ASKED_PRIORITY",
    "HELD_PRIORITY",
    "JobQueue",
    "JobRecord",
    "enqueue_on",
    "release_held_on",
    "upkeep_queue",
    "worker_can_take_jobs",
]

#: The place in the queue of background work that waits, or waited, for the next month because
#: this one's share is used up (R9-094). It is behind everything a person asked for. It is also
#: the mark such a job keeps through every retry: a job that has it never waits a second time.
HELD_PRIORITY: Final = -1

#: The place of a queued step whose task a person set going again. The background limit does not
#: stop it (R9-094).
ASKED_PRIORITY: Final = 1

#: How far apart the held jobs of one person start when they are released early.
_RELEASED_APART: Final = timedelta(seconds=20)


def worker_can_take_jobs(engine: Engine) -> bool:
    """Whether a worker could ever take a job from this database (R9-469).

    The worker runs on Postgres only (``worker_root.start_in_process_worker`` refuses the rest),
    so on SQLite, the database a self-hosted install starts with, a queued job waits for ever.
    """
    return engine.dialect.name != "sqlite"


class JobRecord(BaseModel):
    """The raw persistence shape of one ``jobs`` row (payload as JSONB dict).

    Registry-free: the queue reads/writes rows with the payload as a plain dict;
    the worker (T4) reconstructs the concrete typed payload via the
    :class:`~persona.jobs.JobRegistry` before dispatching to a handler. The typed
    domain object (:class:`persona.jobs.Job`) is the enqueue-construction / test
    shape; this is the over-the-wire-from-Postgres shape.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    type: str
    owner_id: str
    payload: dict[str, Any]
    idempotency_key: str
    state: JobState
    priority: int
    attempt: int
    max_attempts: int
    scheduled_at: datetime
    created_at: datetime
    lease_expires_at: datetime | None
    locked_by: str | None
    last_error: str | None


def _record(row: RowMapping) -> JobRecord:
    """Map a ``jobs`` row (by column name) to a :class:`JobRecord`."""
    return JobRecord(
        id=row["id"],
        type=row["type"],
        owner_id=row["owner_id"],
        payload=row["payload"],
        idempotency_key=row["idempotency_key"],
        state=JobState(row["state"]),
        priority=row["priority"],
        attempt=row["attempt"],
        max_attempts=row["max_attempts"],
        scheduled_at=row["scheduled_at"],
        created_at=row["created_at"],
        lease_expires_at=row["lease_expires_at"],
        locked_by=row["locked_by"],
        last_error=row["last_error"],
    )


# The claim is one atomic statement: a SKIP LOCKED select-and-lock CTE feeding an
# UPDATE, so concurrent workers each grab a DISTINCT row in one round trip and
# never double-claim. ``FOR UPDATE SKIP LOCKED`` skips rows another worker has
# locked rather than blocking on them. All values are bound parameters.
#
# Claim-time fairness (T7, D-A0-6): a candidate is skipped when its owner already
# has ``:max_per_user`` jobs in flight (correlated count), or when total in-flight
# reaches ``:max_global`` — so one user's flood cannot starve others. The counts
# read durable ``jobs.state`` (in-flight state, not an in-process semaphore), so
# the gate is multi-worker-correct. ``idx_jobs_inflight_by_owner`` serves both
# counts. NB: claim-then-commit means an xact advisory lock (the imagegen cap-1
# primitive) cannot span a job's out-of-transaction run — the durable count is the
# correct duration-spanning mechanism here. This is an anti-starvation gate; a
# brief over-cap under concurrent batch claims is acceptable (it never starves).
#
# Serial types (D-FV0-31): a job whose type is in ``:serial_types`` is skipped while
# another job of its type is claimed or running, so at most one of that type is in
# flight across every worker (the document index embeds one slice at a time). It reads
# the same durable state, so the same brief overlap under simultaneous claims applies.
# ``idx_jobs_inflight_by_type`` (migration 078) serves the check.
_CLAIM_SQL = text(
    """
    WITH claimed AS (
        SELECT j.id
        FROM   jobs j
        WHERE  j.state = 'queued' AND j.scheduled_at <= :now
          AND  (SELECT count(*) FROM jobs u
                WHERE u.owner_id = j.owner_id
                  AND u.state IN ('claimed', 'running')) < :max_per_user
          AND  (SELECT count(*) FROM jobs g
                WHERE g.state IN ('claimed', 'running')) < :max_global
          AND  NOT (j.type = ANY(CAST(:serial_types AS text[]))
                    AND EXISTS (SELECT 1 FROM jobs s
                                WHERE s.type = j.type
                                  AND s.state IN ('claimed', 'running')))
        ORDER BY j.priority DESC, j.scheduled_at
        FOR UPDATE SKIP LOCKED
        LIMIT  :limit
    )
    UPDATE jobs jj
    SET    state            = 'claimed',
           locked_by        = :worker_id,
           lease_expires_at = :lease_expires_at,
           attempt          = jj.attempt + 1
    FROM   claimed
    WHERE  jj.id = claimed.id
    RETURNING jj.*
    """
)

# Sentinel for an "unlimited" cap — larger than any realistic in-flight count.
_UNLIMITED = 2_147_483_647

# The shared column list for archival (everything but the archive-only archived_at,
# which server-defaults to now()).
_ARCHIVE_COLS = (
    "id, type, owner_id, payload, idempotency_key, state, priority, attempt, "
    "max_attempts, scheduled_at, created_at, lease_expires_at, locked_by, last_error"
)

# Age terminal jobs out of the HOT table into the COLD archive (D-A0-4 hygiene
# against bloat). One atomic statement: a SKIP LOCKED candidate set → DELETE …
# RETURNING (data-modifying CTE) → INSERT, so concurrent maintenance sweeps move
# DISJOINT rows (a row deleted by one worker is invisible to another) — no
# double-archive, no lost row.
_ARCHIVE_TERMINAL_SQL = text(
    f"""
    WITH candidates AS (
        SELECT id
        FROM   jobs
        WHERE  state IN ('succeeded', 'failed', 'dead')
               AND created_at < :older_than AND scheduled_at < :older_than
        ORDER BY created_at
        LIMIT  :limit
        FOR UPDATE SKIP LOCKED
    ),
    moved AS (
        DELETE FROM jobs WHERE id IN (SELECT id FROM candidates)
        RETURNING {_ARCHIVE_COLS}
    )
    INSERT INTO jobs_archive ({_ARCHIVE_COLS})
    SELECT {_ARCHIVE_COLS} FROM moved
    """
)

_PURGE_ARCHIVE_SQL = text(
    """
    DELETE FROM jobs_archive
    WHERE id IN (SELECT id FROM jobs_archive WHERE archived_at < :older_than LIMIT :limit)
    """
)


def _utcnow(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _enqueue_stmt(
    *,
    type: str,  # noqa: A002 - mirrors the durable ``jobs.type`` column name.
    owner_id: str,
    payload: dict[str, Any],
    idempotency_key: str,
    priority: int,
    scheduled_at: datetime | None,
    max_attempts: int,
) -> Any:  # noqa: ANN401 - a SQLAlchemy insert
    """``INSERT ... ON CONFLICT (owner_id, idempotency_key) DO NOTHING RETURNING *``."""
    values: dict[str, Any] = {
        "type": type,
        "owner_id": owner_id,
        "payload": payload,
        "idempotency_key": idempotency_key,
        "priority": priority,
        "max_attempts": max_attempts,
    }
    if scheduled_at is not None:
        values["scheduled_at"] = scheduled_at
    return (
        pg_insert(jobs)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["owner_id", "idempotency_key"])
        .returning(jobs)
    )


def enqueue_on(
    conn: Connection,
    *,
    type: str,  # noqa: A002 - mirrors the durable ``jobs.type`` column name.
    owner_id: str,
    payload: dict[str, Any],
    idempotency_key: str,
    priority: int = 0,
    scheduled_at: datetime | None = None,
    max_attempts: int = 5,
) -> JobRecord | None:
    """:meth:`JobQueue.enqueue` in the caller's transaction, so the job commits with its cause.

    For a job that must exist exactly when another write does (R9-311: a conversation's row
    delete and the job that forgets its memory). ``conn`` must already be in the owner's row
    level security scope (the request's RLS engine is), so the jobs-table ``WITH CHECK`` holds.
    """
    stmt = _enqueue_stmt(
        type=type,
        owner_id=owner_id,
        payload=payload,
        idempotency_key=idempotency_key,
        priority=priority,
        scheduled_at=scheduled_at,
        max_attempts=max_attempts,
    )
    row = conn.execute(stmt).mappings().first()
    return _record(row) if row is not None else None


class JobQueue:
    """Durable queue operations over the ``jobs`` table.

    Construct with an engine appropriate to the operation's RLS scope — see the
    module docstring's engine contract. The queue performs no I/O beyond these
    short transactions and holds no in-process state (multi-worker-correct).
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @property
    def can_be_worked(self) -> bool:
        """Whether a worker could ever take a job from this queue."""
        return worker_can_take_jobs(self._engine)

    def enqueue(
        self,
        *,
        type: str,  # noqa: A002 — mirrors the durable ``jobs.type`` column name.
        owner_id: str,
        payload: dict[str, Any],
        idempotency_key: str,
        priority: int = 0,
        scheduled_at: datetime | None = None,
        max_attempts: int = 5,
    ) -> JobRecord | None:
        """Enqueue a job; a duplicate ``idempotency_key`` is a no-op.

        ``INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING`` — returns
        the inserted :class:`JobRecord`, or ``None`` if the key already exists
        (the duplicate enqueue is silently absorbed). Runs in the owner's RLS
        scope so the jobs-table ``WITH CHECK`` holds.
        """
        stmt = _enqueue_stmt(
            type=type,
            owner_id=owner_id,
            payload=payload,
            idempotency_key=idempotency_key,
            priority=priority,
            scheduled_at=scheduled_at,
            max_attempts=max_attempts,
        )
        with rls_connection(self._engine, owner_id) as conn:
            row = conn.execute(stmt).mappings().first()
        return _record(row) if row is not None else None

    def claim(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
        limit: int = 1,
        max_per_user: int = 0,
        max_global: int = 0,
        serial_types: list[str] | None = None,
        now: datetime | None = None,
    ) -> list[JobRecord]:
        """Claim up to ``limit`` due jobs via SKIP LOCKED; commit; return them.

        Short transaction: the rows are marked ``claimed`` with a lease and the
        transaction COMMITS before this returns. The caller does the work
        afterwards, outside any transaction — the lease, not a row lock, owns the
        job. ``attempt`` is incremented on claim (1-based for backoff).

        Fairness (D-A0-6): ``max_per_user`` skips a candidate whose owner already
        has that many jobs in flight; ``max_global`` caps total in-flight. ``0``
        means unlimited for either. ``serial_types`` are the types of which at most one
        may be in flight at a time.
        """
        now = _utcnow(now)
        lease_expires_at = now + timedelta(seconds=lease_seconds)
        with self._engine.begin() as conn:
            rows = (
                conn.execute(
                    _CLAIM_SQL,
                    {
                        "now": now,
                        "limit": limit,
                        "worker_id": worker_id,
                        "lease_expires_at": lease_expires_at,
                        "max_per_user": max_per_user or _UNLIMITED,
                        "max_global": max_global or _UNLIMITED,
                        "serial_types": list(serial_types or ()),
                    },
                )
                .mappings()
                .all()
            )
        return [_record(r) for r in rows]

    def heartbeat(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int,
        now: datetime | None = None,
    ) -> bool:
        """Extend a job's lease, only if this worker still owns it.

        Returns ``True`` if the lease was renewed, ``False`` if the worker no
        longer holds it (reclaimed / completed / never owned) — the signal to
        stop working on a job another worker has taken over.
        """
        now = _utcnow(now)
        lease_expires_at = now + timedelta(seconds=lease_seconds)
        stmt = (
            update(jobs)
            .where(
                jobs.c.id == job_id,
                jobs.c.locked_by == worker_id,
                jobs.c.state.in_([JobState.CLAIMED.value, JobState.RUNNING.value]),
            )
            .values(lease_expires_at=lease_expires_at)
        )
        with self._engine.begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def mark_running(self, *, job_id: str, worker_id: str) -> bool:
        """Transition a claimed job to ``running`` (handler start). Owner-checked."""
        stmt = (
            update(jobs)
            .where(
                jobs.c.id == job_id,
                jobs.c.locked_by == worker_id,
                jobs.c.state == JobState.CLAIMED.value,
            )
            .values(state=JobState.RUNNING.value)
        )
        with self._engine.begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def complete(self, *, job_id: str, worker_id: str) -> bool:
        """Mark a running job ``succeeded`` and release its lease. Owner-checked."""
        stmt = (
            update(jobs)
            .where(
                jobs.c.id == job_id,
                jobs.c.locked_by == worker_id,
                jobs.c.state == JobState.RUNNING.value,
            )
            .values(state=JobState.SUCCEEDED.value, lease_expires_at=None, locked_by=None)
        )
        with self._engine.begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def reclaim_expired(self, *, now: datetime | None = None) -> int:
        """Return jobs whose lease lapsed to ``queued`` (the crash-resume sweep).

        A ``claimed``/``running`` job whose ``lease_expires_at`` is in the past
        was held by a worker that died or drained without finishing; it becomes
        claimable again. Returns the number reclaimed. This is the SAME mechanism
        for a hard crash and a graceful-drain hand-off (D-A0-X-one-mechanism).
        """
        now = _utcnow(now)
        stmt = (
            update(jobs)
            .where(
                jobs.c.state.in_([JobState.CLAIMED.value, JobState.RUNNING.value]),
                jobs.c.lease_expires_at < now,
            )
            .values(
                state=JobState.QUEUED.value,
                locked_by=None,
                lease_expires_at=None,
            )
        )
        with self._engine.begin() as conn:
            return conn.execute(stmt).rowcount

    def _terminate(self, *, job_id: str, worker_id: str, new_state: JobState, error: str) -> bool:
        """RUNNING → ``new_state`` with ``last_error``, releasing the lease. Owner-checked."""
        stmt = (
            update(jobs)
            .where(
                jobs.c.id == job_id,
                jobs.c.locked_by == worker_id,
                jobs.c.state == JobState.RUNNING.value,
            )
            .values(
                state=new_state.value,
                last_error=error,
                lease_expires_at=None,
                locked_by=None,
            )
        )
        with self._engine.begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def retry(self, *, job_id: str, worker_id: str, error: str, scheduled_at: datetime) -> bool:
        """Return a failed-but-retryable job to ``queued``, due at ``scheduled_at``.

        Records the cause and releases the lease; the job is re-claimable once
        ``scheduled_at`` arrives (the backoff delay). Owner-checked.
        """
        stmt = (
            update(jobs)
            .where(
                jobs.c.id == job_id,
                jobs.c.locked_by == worker_id,
                jobs.c.state == JobState.RUNNING.value,
            )
            .values(
                state=JobState.QUEUED.value,
                last_error=error,
                scheduled_at=scheduled_at,
                lease_expires_at=None,
                locked_by=None,
            )
        )
        with self._engine.begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def postpone(
        self,
        *,
        job_id: str,
        worker_id: str,
        reason: str,
        until: datetime,
        gives_way_to: str | None = None,
        priority: int | None = None,
    ) -> bool:
        """Return a job whose work could not start to ``queued``, due at ``until`` (R9-420).

        Unlike :meth:`retry` nothing was tried, so the attempt this claim counted is given
        back: however often a job waits, its retries and the crash-loop cap stay whole.
        ``reason`` lands in ``last_error``. ``priority`` gives the job a new place in the
        queue; ``None`` keeps it. Owner-checked.

        ``gives_way_to`` names the trigger kind that replaces this job. One queued while the
        worker held this job could not retire it (:meth:`retire_queued` leaves a held job
        alone), so this looks for it, in a transaction of its own: whichever of the two
        commits last then sees the other.
        """
        stmt = (
            update(jobs)
            .where(
                jobs.c.id == job_id,
                jobs.c.locked_by == worker_id,
                jobs.c.state == JobState.RUNNING.value,
            )
            .values(
                state=JobState.QUEUED.value,
                attempt=jobs.c.attempt - 1,
                last_error=reason,
                scheduled_at=until,
                lease_expires_at=None,
                locked_by=None,
                **({} if priority is None else {"priority": priority}),
            )
        )
        with self._engine.begin() as conn:
            postponed = conn.execute(stmt).rowcount == 1
        if postponed and gives_way_to is not None:
            self._retire_beside(job_id, trigger_kind=gives_way_to)
        return postponed

    def hold(
        self,
        *,
        type: str,  # noqa: A002 - mirrors the durable ``jobs.type`` column name.
        owner_id: str,
        payload: dict[str, Any],
        idempotency_key: str,
        until: datetime,
    ) -> JobRecord | None:
        """Queue background work that has to wait until ``until`` (R9-094).

        Two calls with the same key leave one job, like any enqueue. A job that ended under
        this key does not absorb the new one, or the work it stands for would be lost.
        """
        spent = self.count_spent_attempts(owner_id=owner_id, idempotency_key=idempotency_key)
        return self.enqueue(
            type=type,
            owner_id=owner_id,
            payload=payload,
            idempotency_key=f"{idempotency_key}:retry:{spent}" if spent else idempotency_key,
            priority=HELD_PRIORITY,
            scheduled_at=until,
        )

    def release_held(
        self, owner_id: str, *, now: datetime | None = None, due_after: datetime | None = None
    ) -> int:
        """Start this owner's held work now, a few seconds apart; return how many jobs (R9-094).

        ``due_after`` leaves alone what comes due by then anyway. One that a worker takes
        meanwhile is left to it, and none is made to wait longer than it had to.
        """
        with rls_connection(self._engine, owner_id) as conn:
            return release_held_on(conn, owner_id, now=_utcnow(now), due_after=due_after)

    def _retire_beside(self, job_id: str, *, trigger_kind: str) -> None:
        """Retire a queued job when one of ``trigger_kind`` does the work of the same task.

        A queued one always does. One that a worker holds only counts when it started from the
        same place: otherwise this job may be the step that follows it.
        """
        other = jobs.alias("other")
        kind = ("trigger", "kind")
        replaced = (
            select(other.c.id)
            .where(
                other.c.owner_id == jobs.c.owner_id,
                other.c.type == jobs.c.type,
                other.c.payload["task_id"].as_string() == jobs.c.payload["task_id"].as_string(),
                other.c.payload[kind].as_string() == trigger_kind,
                or_(
                    other.c.state == JobState.QUEUED.value,
                    and_(
                        other.c.state.in_((JobState.CLAIMED.value, JobState.RUNNING.value)),
                        other.c.payload["predecessor_seq"]
                        .as_string()
                        .is_not_distinct_from(jobs.c.payload["predecessor_seq"].as_string()),
                    ),
                ),
            )
            .correlate(jobs)
            .exists()
        )
        stmt = (
            update(jobs)
            .where(
                jobs.c.id == job_id,
                jobs.c.state == JobState.QUEUED.value,
                jobs.c.payload[kind].as_string() != trigger_kind,
                replaced,
            )
            .values(
                state=JobState.SUCCEEDED.value,
                last_error=f"retired: a {trigger_kind} job took over",
            )
        )
        with self._engine.begin() as conn:
            conn.execute(stmt)

    def mark_dead(self, *, job_id: str, worker_id: str, error: str) -> bool:
        """Dead-letter a job (retries exhausted) — terminal ``dead`` with cause."""
        return self._terminate(
            job_id=job_id, worker_id=worker_id, new_state=JobState.DEAD, error=error
        )

    def mark_failed(self, *, job_id: str, worker_id: str, error: str) -> bool:
        """Terminally fail a job (permanent, non-retryable) — ``failed`` with cause."""
        return self._terminate(
            job_id=job_id, worker_id=worker_id, new_state=JobState.FAILED, error=error
        )

    def count_spent_attempts(self, *, owner_id: str, idempotency_key: str) -> int:
        """How many jobs at ``idempotency_key`` (or its ``:retry:N`` successors) are SPENT.

        Spec W1 (D-W1-20, amended D-W1-29): the suffix a resume appends. A spent row at the
        CURRENT head is one that ended without advancing the head: dead-lettered, permanently
        failed, or **succeeded without running** (the claim-side skip of a paused task and the
        over-budget park both CONSUME the job). Any of them would absorb a later enqueue at
        that head through the duplicate guard, so all of them count. A genuinely completed leg
        advanced the head, so its succeeded row sits at an older key and never matters.

        Counts the hot table AND the archive (the sweep ages terminal rows out after a day; the
        count must not reset when it does). Owner-scoped (RLS + the explicit predicate).
        Read-only (CQS).
        """
        terminal = ("succeeded", "dead", "failed")
        successors = f"{idempotency_key}:retry:%"
        hot = (
            select(func.count())
            .select_from(jobs)
            .where(
                jobs.c.owner_id == owner_id,
                jobs.c.state.in_(terminal),
                (jobs.c.idempotency_key == idempotency_key)
                | jobs.c.idempotency_key.like(successors),
            )
        )
        cold = (
            select(func.count())
            .select_from(jobs_archive)
            .where(
                jobs_archive.c.owner_id == owner_id,
                jobs_archive.c.state.in_(terminal),
                (jobs_archive.c.idempotency_key == idempotency_key)
                | jobs_archive.c.idempotency_key.like(successors),
            )
        )
        with rls_connection(self._engine, owner_id) as conn:
            return int(conn.execute(hot).scalar_one()) + int(conn.execute(cold).scalar_one())

    def retire_queued(
        self,
        *,
        owner_id: str,
        job_type: str,
        task_id: str,
        keep_trigger_kind: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> int:
        """Retire this task's still-QUEUED jobs, except one trigger kind's; return how many.

        A retired job is ``succeeded`` without running, the state a job the claim consumes
        ends in, so :meth:`count_spent_attempts` counts it and a later enqueue at its key is
        suffixed past it rather than absorbed by it. ``WHERE state = 'queued'`` is the whole
        guard: a job a worker has already claimed is left to its own handler.

        ``idempotency_key`` limits it to the jobs at that key or its ``:retry:N`` successors.
        """
        stmt = (
            update(jobs)
            .where(
                jobs.c.owner_id == owner_id,
                jobs.c.type == job_type,
                jobs.c.state == JobState.QUEUED.value,
                jobs.c.payload["task_id"].as_string() == task_id,
                jobs.c.payload[("trigger", "kind")].as_string() != keep_trigger_kind,
            )
            .values(state=JobState.SUCCEEDED.value, last_error=reason)
        )
        if idempotency_key is not None:
            stmt = stmt.where(
                (jobs.c.idempotency_key == idempotency_key)
                | jobs.c.idempotency_key.like(f"{idempotency_key}:retry:%")
            )
        with rls_connection(self._engine, owner_id) as conn:
            return int(conn.execute(stmt).rowcount or 0)

    def mark_asked_for(self, *, owner_id: str, job_type: str, task_id: str, now: datetime) -> int:
        """Give this task's queued jobs the place of work a person asked for (R9-094).

        For a Resume that finds a step in the queue: the step is as good as the one the Resume
        would add, and it knows what set it going. Its time does not change, except for one held
        for the next month: that is due ``now``.
        """
        of_task = update(jobs).where(
            jobs.c.owner_id == owner_id,
            jobs.c.type == job_type,
            jobs.c.state == JobState.QUEUED.value,
            jobs.c.payload["task_id"].as_string() == task_id,
        )
        held = of_task.where(jobs.c.priority == HELD_PRIORITY).values(
            priority=ASKED_PRIORITY, scheduled_at=now, last_error=None
        )
        other = of_task.where(jobs.c.priority == 0).values(priority=ASKED_PRIORITY)
        with rls_connection(self._engine, owner_id) as conn:
            return sum(int(conn.execute(stmt).rowcount or 0) for stmt in (held, other))

    def bring_forward(
        self,
        *,
        owner_id: str,
        job_type: str,
        task_id: str,
        trigger_kind: str,
        idempotency_key: str,
        due: datetime,
    ) -> bool:
        """Make this task's queued job of one trigger kind due at ``due``; is there one? (R9-420)

        One that a worker holds at ``idempotency_key`` or its successors counts too: it has not
        ended, so it still does its work or goes back to waiting.
        """
        of_kind = (
            jobs.c.owner_id == owner_id,
            jobs.c.type == job_type,
            jobs.c.payload["task_id"].as_string() == task_id,
            jobs.c.payload[("trigger", "kind")].as_string() == trigger_kind,
        )
        moved = (
            update(jobs)
            .where(*of_kind, jobs.c.state == JobState.QUEUED.value)
            .values(scheduled_at=due)
        )
        held = (
            select(jobs.c.id)
            .where(
                *of_kind,
                jobs.c.state.in_((JobState.CLAIMED.value, JobState.RUNNING.value)),
                (jobs.c.idempotency_key == idempotency_key)
                | jobs.c.idempotency_key.like(f"{idempotency_key}:retry:%"),
            )
            .limit(1)
        )
        with rls_connection(self._engine, owner_id) as conn:
            if conn.execute(moved).rowcount:
                return True
            return conn.execute(held).first() is not None

    def count_live_attempts(
        self, *, owner_id: str, idempotency_key: str, except_trigger_kind: str
    ) -> int:
        """Claimed or running jobs at ``idempotency_key`` or its successors, except one kind's.

        The companion of :meth:`retire_queued` for the job a worker claimed a moment ago: it
        cannot be retired, and an enqueue at its key would be absorbed by it.
        """
        stmt = (
            select(func.count())
            .select_from(jobs)
            .where(
                jobs.c.owner_id == owner_id,
                jobs.c.state.in_((JobState.CLAIMED.value, JobState.RUNNING.value)),
                (jobs.c.idempotency_key == idempotency_key)
                | jobs.c.idempotency_key.like(f"{idempotency_key}:retry:%"),
                jobs.c.payload[("trigger", "kind")].as_string() != except_trigger_kind,
            )
        )
        with rls_connection(self._engine, owner_id) as conn:
            return int(conn.execute(stmt).scalar_one())

    def latest(
        self,
        *,
        owner_id: str,
        job_type: str,
        idempotency_key_prefix: str,
        or_archived: bool = False,
    ) -> JobRecord | None:
        """The newest hot job of ``job_type`` for ``owner_id`` under a key prefix, or ``None``.

        The tenant-facing read behind a persona's ``avatar_status``: the create
        and regenerate jobs share the ``avatar:{persona_id}:`` prefix, so the
        newest row is the one the web is waiting on. Hot table only: the archive
        sweep ages terminal rows out after a day, and a failure that old is not
        worth telling anyone about. ``or_archived`` looks there too when the hot table
        has none: work that still has to be done does not age out (R9-094).
        Owner-scoped (RLS + the explicit predicate). Read-only (CQS).
        """
        with rls_connection(self._engine, owner_id) as conn:
            for table in (jobs, jobs_archive) if or_archived else (jobs,):
                stmt = (
                    table.select()
                    .where(
                        table.c.owner_id == owner_id,
                        table.c.type == job_type,
                        table.c.idempotency_key.like(f"{idempotency_key_prefix}%"),
                    )
                    .order_by(table.c.created_at.desc())
                    .limit(1)
                )
                row = conn.execute(stmt).mappings().first()
                if row is not None:
                    return _record(row)
        return None

    def dead_letters(self, *, limit: int = 50, offset: int = 0) -> list[JobRecord]:
        """List dead-lettered jobs (newest first) — the A3/A6 observability seam.

        Read-only (CQS). Cross-tenant on the dispatch engine; tenant-facing
        history reads go through an owner-scoped query elsewhere (RLS).
        """
        stmt = (
            jobs.select()
            .where(jobs.c.state == JobState.DEAD.value)
            .order_by(jobs.c.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        with self._engine.begin() as conn:
            return [_record(r) for r in conn.execute(stmt).mappings().all()]

    def archive_terminal(self, *, older_than: datetime, limit: int = 1000) -> int:
        """Move terminal jobs older than ``older_than`` from hot ``jobs`` to cold.

        The cleaner sweep (D-A0-4): keeps the hot table's working set — and so the
        claim path and its indexes — small while A3/A6 still read history from
        ``jobs_archive``. ``older_than`` (caller computes ``now - archive_after``)
        leaves a window so recently-terminal jobs (incl. dead-letters) stay hot and
        queryable for a while. A job that waited is counted from when it was last due
        (``scheduled_at``, the closest thing to its end that the row keeps), not from when
        it was made: one that waited for days and then died has to stay long enough for the
        dead-leg sweep to see it. Race-safe under concurrent workers. Returns the count
        archived.
        """
        with self._engine.begin() as conn:
            return conn.execute(
                _ARCHIVE_TERMINAL_SQL, {"older_than": older_than, "limit": limit}
            ).rowcount

    def purge_archive(self, *, older_than: datetime, limit: int = 1000) -> int:
        """Delete archived jobs older than ``older_than`` (retention). Returns count."""
        with self._engine.begin() as conn:
            return conn.execute(
                _PURGE_ARCHIVE_SQL, {"older_than": older_than, "limit": limit}
            ).rowcount


def release_held_on(
    conn: Connection, owner_id: str, *, now: datetime, due_after: datetime | None = None
) -> int:
    """:meth:`JobQueue.release_held` inside a transaction of the caller, in the owner's scope.

    For a change that must not be stored without the work it starts.
    """
    held = (
        select(jobs.c.id, jobs.c.scheduled_at)
        .where(
            jobs.c.owner_id == owner_id,
            jobs.c.state == JobState.QUEUED.value,
            jobs.c.priority == HELD_PRIORITY,
            jobs.c.scheduled_at > (due_after or now),
        )
        .order_by(jobs.c.scheduled_at, jobs.c.id)
    )
    released = 0
    for place, row in enumerate(conn.execute(held).all()):
        due = now + place * _RELEASED_APART
        stmt = (
            update(jobs)
            .where(
                jobs.c.id == row.id,
                jobs.c.state == JobState.QUEUED.value,
                jobs.c.scheduled_at > due,
            )
            .values(scheduled_at=due, last_error=None)
        )
        released += conn.execute(stmt).rowcount
    return released


def upkeep_queue(queue: JobQueue | None) -> JobQueue | None:
    """The queue for jobs nobody asked for (memory, chat titles), or ``None`` to queue none.

    Where no worker can ever take them (R9-469) they would only pile up, one or more per chat
    answer. Work a person asks for is refused with a sentence instead
    (``services.worker_gate``).
    """
    return queue if queue is not None and queue.can_be_worked else None
