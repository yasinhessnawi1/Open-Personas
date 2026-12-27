"""Migration ``081_credit_hold_source`` on a ledger that has rows (R9-487). Postgres only (CI)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_HEAD = "081_credit_hold_source"
_FAST = {"connect_timeout": 5, "options": "-c lock_timeout=5000 -c statement_timeout=30000"}
_OLD_INSERT = (
    "INSERT INTO credit_transactions (id, user_id, delta, reason) VALUES (:i, 'u', -5, 'r')"
)


def _alembic_config(database_url: str) -> Config:
    cfg = Config(str(_API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_API_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def _reset_schema(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))


@pytest.fixture
def before(database_url: str) -> Iterator[Engine]:
    """The table without the two columns, with one row in it."""
    engine = create_engine(database_url, connect_args=_FAST)
    _reset_schema(engine)
    command.upgrade(_alembic_config(database_url), _HEAD)
    command.downgrade(_alembic_config(database_url), "-1")
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, email) VALUES ('u', 'u@example.test')"))
        conn.execute(text(_OLD_INSERT), {"i": "old"})
    yield engine
    _reset_schema(engine)
    engine.dispose()


def _columns(engine: Engine) -> set[str]:
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'credit_transactions'"
            )
        )
        return set(rows.scalars())


def test_up_keeps_the_rows_and_down_drops_both_columns(before: Engine, database_url: str) -> None:
    added = {"taken_from", "given_back"}
    assert not added & _columns(before)

    command.upgrade(_alembic_config(database_url), _HEAD)
    with before.begin() as conn:
        conn.execute(text(_OLD_INSERT), {"i": "written by the version before"})
        rows = conn.execute(text("SELECT taken_from, given_back FROM credit_transactions")).all()
    assert [tuple(row) for row in rows] == [(None, 0), (None, 0)]

    command.downgrade(_alembic_config(database_url), "-1")
    assert not added & _columns(before)
