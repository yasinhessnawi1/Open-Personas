"""The worker publishes the job types it can run, from the loop it already has (R9-347).

Voice reads ``worker_job_types`` before it enqueues a delegated turn. These pin the writer:
the first loop turn publishes every registered type, later turns refresh at most once per
:data:`PRESENCE_REFRESH_SECONDS`, and a failed publish never stops the worker. No database:
the dispatch engine is a mock and the statement is checked by identity.
"""

# ruff: noqa: SLF001 - exercising the loop's private cadence directly.
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona.jobs.worker_presence import PRESENCE_REFRESH_SECONDS, PUBLISH_SQL
from persona_api.jobs import Worker
from sqlalchemy.exc import OperationalError

_TYPES = ["title_refresh", DELEGATED_TURN_JOB_TYPE]


def _worker(dispatch_engine: MagicMock, **kw: object) -> Worker:
    registry = MagicMock()
    registry.types.return_value = sorted(_TYPES)
    return Worker(
        dispatch_engine=dispatch_engine,
        rls_engine=MagicMock(),
        registry=registry,
        worker_id="w-presence",
        **kw,  # type: ignore[arg-type]
    )


def _idle_queue() -> MagicMock:
    queue = MagicMock()
    queue.claim.return_value = []
    queue.reclaim_expired.return_value = 0
    queue.archive_terminal.return_value = 0
    queue.purge_archive.return_value = 0
    return queue


def _publishes(engine: MagicMock) -> list[object]:
    conn = engine.begin.return_value.__enter__.return_value
    return [c.args for c in conn.execute.call_args_list if c.args and c.args[0] is PUBLISH_SQL]


def test_publish_job_types_upserts_every_registered_type_on_the_dispatch_engine() -> None:
    engine = MagicMock()
    worker = _worker(engine)

    worker.publish_job_types()

    assert _publishes(engine) == [
        (PUBLISH_SQL, [{"job_type": DELEGATED_TURN_JOB_TYPE}, {"job_type": "title_refresh"}])
    ]


def test_the_first_loop_turn_publishes_and_the_next_waits_for_the_refresh_interval() -> None:
    engine = MagicMock()
    worker = _worker(engine)

    worker._maybe_publish_job_types()
    worker._maybe_publish_job_types()
    assert len(_publishes(engine)) == 1, "published once at startup, not on every poll"

    assert worker._last_job_types_publish is not None
    worker._last_job_types_publish -= PRESENCE_REFRESH_SECONDS
    worker._maybe_publish_job_types()
    assert len(_publishes(engine)) == 2, "refreshed once the interval has passed"


def test_the_real_loop_publishes_before_it_first_claims() -> None:
    engine = MagicMock()
    worker = _worker(engine, poll_interval_seconds=0.01, poll_jitter_seconds=0.0)
    queue = _idle_queue()
    published_at_first_claim: list[int] = []

    def _claim_then_drain(**_kw: object) -> list[object]:
        published_at_first_claim.append(len(_publishes(engine)))
        worker.request_drain()
        return []

    queue.claim.side_effect = _claim_then_drain
    worker._queue = queue

    asyncio.run(worker.run(install_signal_handlers=False))

    assert published_at_first_claim == [1], "the job types are on record before the first claim"


def test_a_failed_publish_is_logged_and_the_loop_carries_on() -> None:
    engine = MagicMock()
    engine.begin.side_effect = OperationalError("publish", {}, Exception("conn dropped"))
    worker = _worker(engine, poll_interval_seconds=0.01, poll_jitter_seconds=0.0)
    queue = _idle_queue()

    def _claim_then_drain(**_kw: object) -> list[object]:
        worker.request_drain()
        return []

    queue.claim.side_effect = _claim_then_drain
    worker._queue = queue

    asyncio.run(worker.run(install_signal_handlers=False))  # must not raise

    assert queue.claim.called, "the loop went on to claim after the failed publish"
    assert worker._last_job_types_publish is not None, "no hot retry on every poll"
