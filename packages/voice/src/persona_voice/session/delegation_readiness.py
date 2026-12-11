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
that follows starts a fresh one on a clean pooled connection.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona.jobs.worker_presence import PRESENCE_FRESHNESS_SECONDS, worker_seen_recently
from persona.logging import get_logger

if TYPE_CHECKING:
    from sqlalchemy import Engine

__all__ = ["WorkerReadiness", "delegated_turn_worker_readiness"]

_logger = get_logger("voice.delegation_readiness")


class WorkerReadiness(Enum):
    """What the presence check found."""

    SEEN = "seen"
    NOT_SEEN = "not_seen"
    UNKNOWN = "unknown"


def delegated_turn_worker_readiness(engine: Engine) -> WorkerReadiness:
    """Whether a worker that runs ``delegated_turn`` was seen within the freshness window.

    Blocking (one short query); the dispatcher calls it off the event loop. Never raises: a
    failed check is :attr:`WorkerReadiness.UNKNOWN`, logged once as a warning.
    """
    try:
        with engine.begin() as conn:
            seen = worker_seen_recently(
                conn, DELEGATED_TURN_JOB_TYPE, window_seconds=PRESENCE_FRESHNESS_SECONDS
            )
    except Exception as exc:  # noqa: BLE001 - a failed check fails open, never blocks delegation
        _logger.warning(
            "delegated-turn worker readiness check failed ({error}); enqueuing as before",
            error=type(exc).__name__,
        )
        return WorkerReadiness.UNKNOWN
    return WorkerReadiness.SEEN if seen else WorkerReadiness.NOT_SEEN
