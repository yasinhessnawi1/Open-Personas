"""Before a chat turn hands work to the worker, is a live worker there to run it? (R9-353)

Voice asks ``worker_job_types`` before it queues a delegated turn (R9-347). The web chat and
the chat connectors queue the same kinds of work, and without the same question a user is
told the work is set up and then hears nothing while no worker runs. This module is the api's
one reading of the shared, fail-open check (``persona.jobs.worker_presence.worker_readiness``):
the job types each kind of chat work needs, and the sentence a door hands back when no live
worker carries them.

The doors that ask (all built by ``RuntimeFactory`` when ``check_worker_presence`` is on, so
the web chat and the connectors ask alike):

* the A4 contract confirm and the A5 initiative proposal confirm in the loop
  (:data:`SCHEDULED_TASK_WORK`: the scheduled-fire bridge and the leg);
* the ``schedule_book_once`` tool (:data:`SCHEDULED_TASK_WORK`);
* the ``task_pickup`` tool and the steering verb's resume (:data:`TASK_LEG_WORK`).

The task page's own actions ask too (R9-363): a new task, and pickup, reply, resume and retry
(:data:`TASK_LEG_WORK`, one gate built in ``app.py``).

Each asks only when it is about to queue work, never on every turn. A check that fails (a
database error, the table missing on an old deployment)
lets the work queue as before and logs one warning: the check must never be the reason a
working system refuses work.

R9-469: on SQLite there is nothing to check. No worker can run there, so the answer is always
"no worker", and the sentence says which database to use instead of "try again later". Three
routes ask only that, before they store anything (:func:`require_worker_database`): handing a
task to a persona, turning an answer into a file and making a schedule (R9-476).

R9-358: one more door reads the same check, the other way round. An approval answered in the
web chat or on the inbox card runs the approved action and queues the task's next leg; that
is never refused or delayed. Only afterwards does the resolver ask :func:`queued_leg_note`,
and when no live worker runs ``task_leg`` its note (:data:`APPROVAL_DONE_NO_LIVE_WORKER`) tells
the user the task carries on once background work is running again. R9-363: a declined approval
is recorded and queues a leg the same way, so it asks too and gets its own note
(:data:`DECLINE_KEPT_NO_LIVE_WORKER`): no action ran, so "the action is done" would be false.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from persona.errors import BackgroundWorkUnavailableError
from persona.jobs.worker_presence import (
    NO_LIVE_WORKER_NOTE,
    PRESENCE_FRESHNESS_SECONDS,
    SQLITE_NO_WORKER_NOTE,
    WorkerReadiness,
    worker_readiness,
)
from persona.logging import get_logger

from persona_api.jobs.queue import worker_can_take_jobs
from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
from persona_api.tasks.scheduled_fire import TASK_SCHEDULED_FIRE_JOB_TYPE

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Engine

__all__ = [
    "APPROVAL_DONE_NO_LIVE_WORKER",
    "DECLINE_KEPT_NO_LIVE_WORKER",
    "SCHEDULED_TASK_WORK",
    "TASK_LEG_WORK",
    "WorkerGate",
    "no_live_worker_refusal",
    "queued_leg_gate",
    "queued_leg_note",
    "require_worker_database",
    "worker_gate",
]

_log = get_logger("api.services.worker_gate")

#: A door's gate: the sentence to hand back instead of queueing, or ``None`` to queue.
WorkerGate = Callable[[], "str | None"]

#: A leg put back on the worker (a pickup, a resume).
TASK_LEG_WORK: tuple[str, ...] = (TASK_LEG_JOB_TYPE,)

#: A task the worker fires later and then runs (a booked one-off, a confirmed contract, an
#: accepted initiative proposal): the scheduler's fire bridge and the leg it starts.
SCHEDULED_TASK_WORK: tuple[str, ...] = (TASK_SCHEDULED_FIRE_JOB_TYPE, TASK_LEG_JOB_TYPE)

#: The resolver's note for an approval carried out, and its next leg queued, while no live
#: worker runs legs (R9-358). A code like the resolver's other notes (``held_paused``,
#: ``hold_failed``): the web renders it on the inbox card and in chat from its own catalogue,
#: whose copy is :data:`~persona.jobs.worker_presence.APPROVAL_DONE_NO_LIVE_WORKER_NOTE`.
APPROVAL_DONE_NO_LIVE_WORKER = "held_no_worker"

#: The same note for a declined approval (R9-363). Its copy in the web catalogue is
#: :data:`~persona.jobs.worker_presence.DECLINE_KEPT_NO_LIVE_WORKER_NOTE`.
DECLINE_KEPT_NO_LIVE_WORKER = "declined_no_worker"


def _no_live_worker(engine: Engine, job_types: Sequence[str]) -> bool:
    """Whether no live worker runs ``job_types``: always on SQLite, else the check (fails open)."""
    if not worker_can_take_jobs(engine):
        return True
    return worker_readiness(engine, job_types) is WorkerReadiness.NOT_SEEN


def no_live_worker_refusal(engine: Engine, job_types: Sequence[str]) -> str | None:
    """:data:`NO_LIVE_WORKER_NOTE` when no live worker carries ``job_types``, else ``None``.

    ``None`` also when the check itself failed (``worker_readiness`` logged it): the work
    queues as before. A refusal is logged once here, with no user content in it. On SQLite it
    is :data:`SQLITE_NO_WORKER_NOTE`, every time and with no query or log line.
    """
    if not worker_can_take_jobs(engine):
        return SQLITE_NO_WORKER_NOTE
    if not _no_live_worker(engine, job_types):
        return None
    _log.warning(
        "no worker that runs {job_types} was seen in the last {window}s; "
        "nothing is queued and the user is told",
        job_types=",".join(job_types),
        window=PRESENCE_FRESHNESS_SECONDS,
    )
    return NO_LIVE_WORKER_NOTE


def worker_gate(engine: Engine, job_types: Sequence[str]) -> WorkerGate:
    """A gate bound to ``engine`` and ``job_types``; it queries only when called."""
    return partial(no_live_worker_refusal, engine, tuple(job_types))


def queued_leg_note(engine: Engine) -> str | None:
    """:data:`APPROVAL_DONE_NO_LIVE_WORKER` when no live worker runs task legs, else ``None``.

    Asked only after an answered approval's next leg was queued, so the answer adds a note
    and never takes the decision back. ``None`` also when the check itself failed
    (``worker_readiness`` logged it): nothing extra is said. A missing worker is logged once
    here, with no user content in it.
    """
    if not _no_live_worker(engine, TASK_LEG_WORK):
        return None
    _log.warning(
        "an approval was answered and its leg queued, but no worker that runs {job_types} "
        "was seen in the last {window}s; the user is told the task carries on later",
        job_types=",".join(TASK_LEG_WORK),
        window=PRESENCE_FRESHNESS_SECONDS,
    )
    return APPROVAL_DONE_NO_LIVE_WORKER


def queued_leg_gate(engine: Engine) -> Callable[[], str | None]:
    """The resolver's after-approval check bound to ``engine``; it queries only when called."""
    return partial(queued_leg_note, engine)


def require_worker_database(engine: Engine, job_types: Sequence[str]) -> None:
    """Refuse work on a database no worker can ever take it from (R9-469).

    A route asks before it stores anything. Never refuses on Postgres, with or without a worker.

    Raises:
        BackgroundWorkUnavailableError: The database is SQLite. The message is the sentence the
            user reads (503 ``background_work_unavailable``).
    """
    if not worker_can_take_jobs(engine):
        raise BackgroundWorkUnavailableError(
            SQLITE_NO_WORKER_NOTE, context={"job_types": ",".join(job_types)}
        )
