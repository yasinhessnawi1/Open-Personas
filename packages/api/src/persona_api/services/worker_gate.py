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

Each asks only when it is about to queue work, never on every turn. A check that fails (a
database error, the table missing on an old deployment, the community edition without it)
lets the work queue as before and logs one warning: the check must never be the reason a
working system refuses work.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from persona.jobs.worker_presence import (
    NO_LIVE_WORKER_NOTE,
    PRESENCE_FRESHNESS_SECONDS,
    WorkerReadiness,
    worker_readiness,
)
from persona.logging import get_logger

from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
from persona_api.tasks.scheduled_fire import TASK_SCHEDULED_FIRE_JOB_TYPE

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Engine

__all__ = [
    "SCHEDULED_TASK_WORK",
    "TASK_LEG_WORK",
    "WorkerGate",
    "no_live_worker_refusal",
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


def no_live_worker_refusal(engine: Engine, job_types: Sequence[str]) -> str | None:
    """:data:`NO_LIVE_WORKER_NOTE` when no live worker carries ``job_types``, else ``None``.

    ``None`` also when the check itself failed (``worker_readiness`` logged it): the work
    queues as before. A refusal is logged once here, with no user content in it.
    """
    if worker_readiness(engine, job_types) is not WorkerReadiness.NOT_SEEN:
        return None
    _log.warning(
        "no worker that runs {job_types} was seen in the last {window}s; "
        "the chat queues nothing and tells the user",
        job_types=",".join(job_types),
        window=PRESENCE_FRESHNESS_SECONDS,
    )
    return NO_LIVE_WORKER_NOTE


def worker_gate(engine: Engine, job_types: Sequence[str]) -> WorkerGate:
    """A gate bound to ``engine`` and ``job_types``; it queries only when called."""
    return partial(no_live_worker_refusal, engine, tuple(job_types))
