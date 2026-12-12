"""R9-353: a chat door queues a task leg only when a live worker can run it, on real Postgres.

The worker publishes its job types to ``worker_job_types`` (R9-347). The chat's worker gate
(``persona_api.services.worker_gate``) reads it through the api's own owner-scoped engine
(``persona_app``) right before a door would queue work. Driven here through the persona's
``task_pickup`` door (the control the tool calls, with the gate the factory builds):

* no row, a row for other job types only, or a row older than the freshness window: nothing
  is queued and the outcome's note is the sentence the persona tells the user;
* fresh rows for the job types the work needs: the leg is queued as before;
* the table missing (an api not yet migrated): the check fails open and the leg is queued.

Postgres only (CI): the ``migrated_engine`` and ``APP_DATABASE_URL`` fixtures skip otherwise.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.jobs.worker_presence import (
    NO_LIVE_WORKER_NOTE,
    PRESENCE_FRESHNESS_SECONDS,
    publish_job_types,
)
from persona.tasks import Contract, Task, TaskKind, WaitKind
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from persona_api.services import task_control_service
from persona_api.services.worker_gate import (
    SCHEDULED_TASK_WORK,
    TASK_LEG_WORK,
    no_live_worker_refusal,
    worker_gate,
)
from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
from persona_api.tasks.store import TaskStore
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_UID = "user_r9_353"
_PERSONA = "persona_r9_353"


@pytest.fixture
def app_engine(migrated_engine: Engine) -> Iterator[Engine]:
    """The api's owner-scoped engine, as ``persona_app`` (the role every chat door runs as)."""
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set")
    with migrated_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:i, :e)"),
            {"i": _UID, "e": "r9-353@example.test"},
        )
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:i, :o, :y)"),
            {"i": _PERSONA, "o": _UID, "y": "name: Astrid"},
        )
    engine = make_rls_engine(app_url.replace("+asyncpg", "+psycopg"))
    token = current_user_id.set(_UID)
    yield engine
    current_user_id.reset(token)
    engine.dispose()


def _publish(engine: Engine, *job_types: str) -> None:
    with engine.begin() as conn:
        publish_job_types(conn, job_types)


def _parked_task(app_engine: Engine) -> Task:
    store = TaskStore(app_engine)
    now = datetime.now(UTC)
    store.create(
        Task(
            id="task_r9_353",
            owner_id=_UID,
            persona_id=_PERSONA,
            contract=Contract(goal="research the migration"),
            kind=TaskKind.AD_HOC,
            created_at=now,
            updated_at=now,
        )
    )
    store.start(_UID, "task_r9_353", now=now)
    store.begin_wait(_UID, "task_r9_353", WaitKind.ON_USER, now=now)
    return store.get(_UID, "task_r9_353")


def _pick_up(app_engine: Engine) -> task_control_service.ControlOutcome:
    return task_control_service.pickup_task(
        app_engine,
        _UID,
        _parked_task(app_engine),
        now=datetime.now(UTC),
        via="persona",
        worker_gate=worker_gate(app_engine, TASK_LEG_WORK),
    )


def _legs(migrated_engine: Engine) -> int:
    with migrated_engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM jobs WHERE type = :t AND owner_id = :o"),
                {"t": TASK_LEG_JOB_TYPE, "o": _UID},
            ).scalar_one()
        )


def test_with_no_worker_on_record_nothing_is_queued_and_the_user_is_told(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    outcome = _pick_up(app_engine)
    assert (outcome.changed, outcome.note) == (False, NO_LIVE_WORKER_NOTE)
    assert _legs(migrated_engine) == 0


def test_a_worker_without_the_handler_does_not_count(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _publish(migrated_engine, "title_refresh", "delegated_turn")
    outcome = _pick_up(app_engine)
    assert outcome.note == NO_LIVE_WORKER_NOTE
    assert _legs(migrated_engine) == 0


def test_a_worker_last_seen_outside_the_window_does_not_count(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _publish(migrated_engine, TASK_LEG_JOB_TYPE)
    with migrated_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE worker_job_types SET last_seen_at = now() - :s * interval '1 second' "
                "WHERE job_type = :t"
            ),
            {"s": PRESENCE_FRESHNESS_SECONDS + 60, "t": TASK_LEG_JOB_TYPE},
        )
    outcome = _pick_up(app_engine)
    assert outcome.note == NO_LIVE_WORKER_NOTE
    assert _legs(migrated_engine) == 0


def test_a_live_worker_with_the_handler_gets_the_leg(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _publish(migrated_engine, TASK_LEG_JOB_TYPE, "title_refresh")
    outcome = _pick_up(app_engine)
    assert outcome.changed is True
    assert _legs(migrated_engine) == 1


def test_scheduled_work_needs_the_fire_bridge_too(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    _publish(migrated_engine, TASK_LEG_JOB_TYPE)
    assert no_live_worker_refusal(app_engine, SCHEDULED_TASK_WORK) == NO_LIVE_WORKER_NOTE
    _publish(migrated_engine, *SCHEDULED_TASK_WORK)
    assert no_live_worker_refusal(app_engine, SCHEDULED_TASK_WORK) is None


def test_a_missing_table_fails_open_and_the_leg_is_queued(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The api not yet migrated past 073: the check errors, and the pickup still queues."""
    with migrated_engine.begin() as conn:
        conn.execute(text("ALTER TABLE worker_job_types RENAME TO worker_job_types_hidden"))
    try:
        outcome = _pick_up(app_engine)
    finally:
        with migrated_engine.begin() as conn:
            conn.execute(text("ALTER TABLE worker_job_types_hidden RENAME TO worker_job_types"))
    assert outcome.changed is True
    assert _legs(migrated_engine) == 1
