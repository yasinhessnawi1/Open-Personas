"""Migration ``072_sensitive_data_consent``: the answer history is owner scoped and append-only.

D-OWNER-12-10-b ruling 8. ``persona_app`` holds blanket DML on every table, so row level
security is what keeps one tenant's answers from another, and what keeps every answer
unchanged: the table has a SELECT and an INSERT policy for the owner and nothing else, so an
UPDATE or DELETE through the app role touches no row, even the owner's own. The latest
answer's CHECK on ``users`` refuses anything but the two answers.

Postgres only (CI). Every engine here has a short connect timeout and a lock timeout, so a
missing or wedged database fails the test quickly instead of hanging the job.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _erase_seed import row
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_PRED = "071_auto_topup_consent"
_HEAD = "072_sensitive_data_consent"
_TABLE = "sensitive_data_consent_history"
_AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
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


@pytest.fixture
def app_role(at_head: str) -> Iterator[tuple[Engine, Engine]]:
    """(the superuser engine, the persona_app engine), with one answer recorded by user_a."""
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    from persona_api.middleware.rls_context import make_rls_engine  # noqa: PLC0415

    admin = _engine(at_head)
    with admin.begin() as conn:
        conn.execute(text("GRANT USAGE ON SCHEMA public TO persona_app"))
        conn.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {_TABLE} TO persona_app"))
        for user in ("user_a", "user_b"):
            row(conn, "users", id=user, email=f"{user}@example.test")
        row(
            conn,
            _TABLE,
            id="h_a",
            owner_id="user_a",
            choice="agreed",
            wording_version="sensitive-data-test",
            answered_at=_AT,
        )
    rls = make_rls_engine(app_url)
    yield admin, rls
    rls.dispose()
    admin.dispose()


def _as(rls: Engine, user: str, sql: str) -> list[Any]:
    from persona_api.middleware.rls_context import current_user_id  # noqa: PLC0415

    token = current_user_id.set(user)
    try:
        with rls.begin() as conn:
            result = conn.execute(text(sql))
            return list(result.all()) if result.returns_rows else [result.rowcount]
    finally:
        current_user_id.reset(token)


def _insert(owner: str, row_id: str) -> str:
    return (
        f"INSERT INTO {_TABLE} (id, owner_id, choice, wording_version, answered_at) "
        f"VALUES ('{row_id}', '{owner}', 'declined', 'sensitive-data-test', now())"
    )


def _all(admin: Engine) -> list[tuple[str, str]]:
    with admin.connect() as conn:
        rows = conn.execute(text(f"SELECT id, choice FROM {_TABLE} ORDER BY id")).all()
    return [(str(r[0]), str(r[1])) for r in rows]


def test_a_tenant_reads_its_own_answers_and_never_anothers(
    app_role: tuple[Engine, Engine],
) -> None:
    _admin, rls = app_role
    select_all = f"SELECT id FROM {_TABLE}"
    assert [str(r[0]) for r in _as(rls, "user_a", select_all)] == ["h_a"]
    assert _as(rls, "user_b", select_all) == []
    assert _as(rls, "", select_all) == [], "an unset owner sees nothing"


def test_a_tenant_appends_its_own_answer_and_never_anothers(
    app_role: tuple[Engine, Engine],
) -> None:
    admin, rls = app_role
    assert _as(rls, "user_b", _insert("user_b", "h_b")) == [1]
    with pytest.raises(DBAPIError):
        _as(rls, "user_b", _insert("user_a", "h_forged"))
    assert _all(admin) == [("h_a", "agreed"), ("h_b", "declined")]


def test_no_answer_is_changed_or_removed_through_the_app_not_even_the_owners(
    app_role: tuple[Engine, Engine],
) -> None:
    """Append-only: what the user agreed to stays provable (Article 7(1))."""
    admin, rls = app_role
    assert _as(rls, "user_a", f"UPDATE {_TABLE} SET choice = 'declined'") == [0]
    assert _as(rls, "user_a", f"DELETE FROM {_TABLE}") == [0]
    assert _as(rls, "user_b", f"DELETE FROM {_TABLE}") == [0]
    assert _all(admin) == [("h_a", "agreed")]


def test_the_history_goes_with_its_users_row(at_head: str) -> None:
    engine = _engine(at_head)
    try:
        with engine.begin() as conn:
            row(conn, "users", id="u", email="u@example.test")
            row(
                conn,
                _TABLE,
                id="h_u",
                owner_id="u",
                choice="agreed",
                wording_version="sensitive-data-test",
                answered_at=_AT,
            )
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id = 'u'"))
        assert _scalar(at_head, f"SELECT count(*) FROM {_TABLE}") == 0
    finally:
        engine.dispose()


def test_downgrade_removes_it_and_upgrade_returns_it(at_head: str) -> None:
    cfg = _alembic_config(at_head)
    command.downgrade(cfg, _PRED)
    assert _scalar(at_head, f"SELECT to_regclass('public.{_TABLE}')") is None
    command.upgrade(cfg, _HEAD)
    assert _scalar(at_head, f"SELECT to_regclass('public.{_TABLE}')::text") == _TABLE
    forced = _scalar(
        at_head, f"SELECT relforcerowsecurity FROM pg_class WHERE relname = '{_TABLE}'"
    )
    assert forced is True
