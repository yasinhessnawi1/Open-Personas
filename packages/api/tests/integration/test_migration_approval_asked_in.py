"""The column for where an approval was asked, added to a database that lacks it (R9-406).

A fresh database gets it from ``001_initial``, where the migration has nothing to do. So this
takes the column away first, as on a server from before it. Postgres only (CI).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_REVISION = "074_approval_asked_in"


@pytest.fixture
def clean_url(database_url: str) -> Iterator[str]:
    def _reset() -> None:
        engine = create_engine(database_url, connect_args={"connect_timeout": 5})
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        engine.dispose()

    _reset()
    yield database_url
    _reset()


def test_the_columns_are_added(clean_url: str) -> None:
    config = Config(str(_API_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(_API_DIR / "alembic"))
    config.set_main_option("sqlalchemy.url", clean_url)
    command.upgrade(config, _REVISION)

    command.downgrade(config, "-1")
    assert _delete_rule(clean_url) is None
    assert not _new_columns(clean_url)
    command.upgrade(config, _REVISION)

    assert _delete_rule(clean_url) == "n"  # ON DELETE SET NULL
    assert _new_columns(clean_url) == _NEW


_NEW = {"asked_in_message_id", "asked_in_delivered_at", "payload_version"}


def _new_columns(url: str) -> set[str]:
    engine = create_engine(url, connect_args={"connect_timeout": 5})
    try:
        columns = inspect(engine).get_columns("approval_proposals")
    finally:
        engine.dispose()
    return _NEW & {column["name"] for column in columns}


def _delete_rule(url: str) -> str | None:
    engine = create_engine(url, connect_args={"connect_timeout": 5})
    try:
        with engine.begin() as conn:
            return conn.execute(
                text(
                    "SELECT c.confdeltype::text FROM pg_constraint c JOIN pg_attribute a "
                    "ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
                    "WHERE c.conrelid = 'approval_proposals'::regclass AND c.contype = 'f' "
                    "AND a.attname = 'asked_in_conversation_id'"
                )
            ).scalar()
    finally:
        engine.dispose()
