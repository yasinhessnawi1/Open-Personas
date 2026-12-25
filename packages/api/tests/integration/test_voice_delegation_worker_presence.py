"""R9-347: voice enqueues a delegated turn only when a live worker can run it, on real Postgres.

The worker publishes its job types to ``worker_job_types``; voice's ``DelegationDispatcher``
reads it through the session engine voice really uses (``make_session_rls_engine``, one pooled
connection, as ``persona_app``) before it enqueues:

* no row, or a row older than the freshness window: nothing is enqueued and the caller hears
  the fail-soft line;
* a fresh row: the job is enqueued and tracked, as before;
* the table missing (the api not migrated yet): the check fails, and the enqueue still lands on
  the same single pooled connection, so a failed check poisons nothing.

Postgres only (CI): the ``migrated_engine`` and ``APP_DATABASE_URL`` fixtures skip otherwise.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona.jobs.worker_presence import PRESENCE_FRESHNESS_SECONDS, publish_job_types
from persona_voice.model.origination_gate import DelegatedTurnIntent
from persona_voice.session.delegation_dispatch import DelegationDispatcher
from persona_voice.session.state_machine import make_session_rls_engine
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_OWNER = "user_presence_owner"
_PERSONA = "persona_presence"
_CONVO = "conv_presence"


@dataclass
class _Poller:
    tracked: list[str] = field(default_factory=list)

    def track(self, delegation_key: str) -> None:
        self.tracked.append(delegation_key)


@pytest.fixture
def voice_engine(migrated_engine: Engine) -> Iterator[Engine]:
    """Voice's own session engine for the owner, as ``persona_app`` (``persona_voice``'s grants)."""
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set")
    with migrated_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:i, :e)"),
            {"i": _OWNER, "e": "presence@example.test"},
        )
    engine = make_session_rls_engine(app_url.replace("+asyncpg", "+psycopg"), user_id=_OWNER)
    yield engine
    engine.dispose()


def _dispatch(engine: Engine) -> tuple[_Poller, list[bool]]:
    failed: list[bool] = []

    async def _on_failed() -> None:
        failed.append(True)

    poller = _Poller()

    async def _run() -> None:
        dispatcher = DelegationDispatcher(
            engine=engine,
            owner_id=_OWNER,
            poller=poller,  # type: ignore[arg-type]
            on_failed=_on_failed,
        )
        dispatcher.dispatch(
            DelegatedTurnIntent(
                conversation_id=_CONVO, verbatim_ask="check the fares daily", persona_id=_PERSONA
            )
        )
        await dispatcher.join()

    asyncio.run(_run())
    return poller, failed


def _delegated_jobs(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM jobs WHERE type = :t AND owner_id = :o"),
                {"t": DELEGATED_TURN_JOB_TYPE, "o": _OWNER},
            ).scalar_one()
        )


def _publish(engine: Engine, *job_types: str) -> None:
    with engine.begin() as conn:
        publish_job_types(conn, job_types)


def test_with_no_worker_on_record_nothing_is_enqueued_and_the_caller_is_told(
    migrated_engine: Engine, voice_engine: Engine
) -> None:
    poller, failed = _dispatch(voice_engine)
    assert failed == [True]
    assert poller.tracked == []
    assert _delegated_jobs(migrated_engine) == 0


def test_a_worker_without_the_handler_does_not_count(
    migrated_engine: Engine, voice_engine: Engine
) -> None:
    _publish(migrated_engine, "title_refresh", "conversation_synthesis")
    _poller, failed = _dispatch(voice_engine)
    assert failed == [True]
    assert _delegated_jobs(migrated_engine) == 0


def test_a_worker_last_seen_outside_the_window_does_not_count(
    migrated_engine: Engine, voice_engine: Engine
) -> None:
    _publish(migrated_engine, DELEGATED_TURN_JOB_TYPE)
    with migrated_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE worker_job_types SET last_seen_at = now() - :s * interval '1 second' "
                "WHERE job_type = :t"
            ),
            {"s": PRESENCE_FRESHNESS_SECONDS + 60, "t": DELEGATED_TURN_JOB_TYPE},
        )
    _poller, failed = _dispatch(voice_engine)
    assert failed == [True]
    assert _delegated_jobs(migrated_engine) == 0


def test_a_live_worker_with_the_handler_gets_the_job(
    migrated_engine: Engine, voice_engine: Engine
) -> None:
    _publish(migrated_engine, DELEGATED_TURN_JOB_TYPE, "title_refresh")
    poller, failed = _dispatch(voice_engine)
    assert failed == []
    assert len(poller.tracked) == 1
    assert _delegated_jobs(migrated_engine) == 1


def test_a_second_publish_refreshes_the_same_row(migrated_engine: Engine) -> None:
    _publish(migrated_engine, DELEGATED_TURN_JOB_TYPE)
    with migrated_engine.begin() as conn:
        conn.execute(text("UPDATE worker_job_types SET last_seen_at = now() - interval '1 hour'"))
    _publish(migrated_engine, DELEGATED_TURN_JOB_TYPE)
    with migrated_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT now() - last_seen_at < interval '1 minute' FROM worker_job_types")
        ).all()
    assert [bool(r[0]) for r in rows] == [True]


def test_a_missing_table_fails_open_on_the_same_pooled_connection(
    migrated_engine: Engine, voice_engine: Engine
) -> None:
    """The api not yet migrated: the check errors, and the enqueue that follows on the session
    engine's single pooled connection still lands (the failed check was rolled back)."""
    with migrated_engine.begin() as conn:
        conn.execute(text("ALTER TABLE worker_job_types RENAME TO worker_job_types_hidden"))
    try:
        poller, failed = _dispatch(voice_engine)
    finally:
        with migrated_engine.begin() as conn:
            conn.execute(text("ALTER TABLE worker_job_types_hidden RENAME TO worker_job_types"))
    assert failed == []
    assert len(poller.tracked) == 1
    assert _delegated_jobs(migrated_engine) == 1
