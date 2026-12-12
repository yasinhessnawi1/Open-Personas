"""Can a worker run a delegated turn right now? Asked before voice enqueues one (R9-347).

Voice enqueues a durable ``delegated_turn`` job from its own process. With no worker carrying
that handler the job stays queued for ever while the caller hears that the work is under way.
The worker publishes its job types to ``worker_job_types`` (``persona.jobs.worker_presence``,
in core: voice cannot import persona_api), so voice asks whether ``delegated_turn`` was seen
within the freshness window, compared on the database's own clock.

Three answers:

* :attr:`WorkerReadiness.SEEN`: enqueue as before.
* :attr:`WorkerReadiness.NOT_SEEN`: the check worked and no live worker carries the handler;
  the dispatcher does not enqueue and speaks its fail-soft line.
* :attr:`WorkerReadiness.UNKNOWN`: the check itself failed (a database error, or the table is
  missing because the api has not migrated yet). The dispatcher enqueues as before: the check
  exists to answer the caller honestly sooner, never to make delegation less available.

The check runs in its own short transaction, so a failure rolls back there and the enqueue
that follows starts a fresh one on a clean pooled connection. Since R9-353 the web chat and the
connectors ask the same question before they queue task work, so the fail-open check itself is
:func:`persona.jobs.worker_presence.worker_readiness`, shared; this module names the job type
voice asks about.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona.jobs.worker_presence import WorkerReadiness, worker_readiness

if TYPE_CHECKING:
    from sqlalchemy import Engine

__all__ = ["WorkerReadiness", "delegated_turn_worker_readiness"]


def delegated_turn_worker_readiness(engine: Engine) -> WorkerReadiness:
    """Whether a worker that runs ``delegated_turn`` was seen within the freshness window.

    Blocking (one short query); the dispatcher calls it off the event loop. Never raises: a
    failed check is :attr:`WorkerReadiness.UNKNOWN`, logged once as a warning.
    """
    return worker_readiness(engine, (DELEGATED_TURN_JOB_TYPE,))
