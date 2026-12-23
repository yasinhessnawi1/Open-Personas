"""Migration ``073_worker_job_types``: the worker presence table voice reads (R9-347).

One row per job type, refreshed by the database's clock, no user data and so no row level
security: the app role (and ``persona_voice``, its member) reads every row with no owner set.

Postgres only (CI). Every engine here has a short connect timeout and a lock timeout, so a
missing or wedged database fails the test quickly instead of hanging the job.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from alembic import command
from alembic.config import Config
from persona.jobs.worker_presence import publish_job_types, worker_seen_recently
from sqlalchemy import create_engine, text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_PRED = "072_sensitive_data_consent"
_HEAD = "073_worker_job_types"
_TABLE = "worker_job_types"
_FAST = {"connect_timeout": 5, "options": "-c lock_timeout=5000 -c statement_timeout=30000"}


def _engine(url: str) -> Engine:
    return create_engine(url, connect_args=_FAST)


def _alembic_config(database_url: str) -> Config:
    cfg = Config(str(_API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_API_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def _reset_schema(database_url: str) -> None:
    engine = _engine(database_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
    finally:
        engine.dispose()


@pytest.fixture
def at_pred(database_url: str) -> Iterator[str]:
    """A database migrated to the revision before this one."""
    _reset_schema(database_url)
    command.upgrade(_alembic_config(database_url), _PRED)
    yield database_url
    _reset_schema(database_url)


@pytest.fixture
def at_head(at_pred: str) -> str:
    command.upgrade(_alembic_config(at_pred), _HEAD)
    return at_pred


def _scalar(url: str, sql: str) -> Any:  # noqa: ANN401 - a column value
    engine = _engine(url)
    try:
        with engine.begin() as conn:
            return conn.execute(text(sql)).scalar()
    finally:
        engine.dispose()


def test_073_builds_one_row_per_job_type_with_no_row_level_security(at_head: str) -> None:
    assert _scalar(at_head, f"SELECT to_regclass('public.{_TABLE}')::text") == _TABLE
    assert _scalar(at_head, f"SELECT relrowsecurity FROM pg_class WHERE relname = '{_TABLE}'") is (
        False
    )
    engine = _engine(at_head)
    try:
        with engine.begin() as conn:
            publish_job_types(conn, ["delegated_turn", "title_refresh"])
            publish_job_types(conn, ["delegated_turn"])
            assert worker_seen_recently(conn, "delegated_turn")
            assert not worker_seen_recently(conn, "avatar_generation")
            count = conn.execute(text(f"SELECT count(*) FROM {_TABLE}")).scalar_one()
        assert count == 2
    finally:
        engine.dispose()


def test_the_app_role_reads_every_row_with_no_owner_set(at_head: str) -> None:
    """``persona_voice`` reads through ``persona_app``'s grants (``release.py``)."""
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    admin = _engine(at_head)
    app = _engine(app_url.replace("+asyncpg", "+psycopg"))
    try:
        with admin.begin() as conn:
            conn.execute(text("GRANT USAGE ON SCHEMA public TO persona_app"))
            conn.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {_TABLE} TO persona_app"))
            publish_job_types(conn, ["delegated_turn"])
        with app.connect() as conn:
            assert worker_seen_recently(conn, "delegated_turn")
    finally:
        app.dispose()
        admin.dispose()


def test_downgrade_removes_it_and_upgrade_returns_it(at_head: str) -> None:
    cfg = _alembic_config(at_head)
    command.downgrade(cfg, _PRED)
    assert _scalar(at_head, f"SELECT to_regclass('public.{_TABLE}')") is None
    command.upgrade(cfg, _HEAD)
    assert _scalar(at_head, f"SELECT to_regclass('public.{_TABLE}')::text") == _TABLE
