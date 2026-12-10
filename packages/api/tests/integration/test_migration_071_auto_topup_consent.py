"""Migration ``071_auto_topup_consent``: an auto top-up armed without a request is disarmed.

D-OWNER-12-10-b ruling 7. A row armed before 071 has no recorded request for an immediate
start, so the upgrade switches it off; the user arms it again with the box ticked. A row that
was not armed is left alone. Runs as the migration superuser, which sees through the
``subscription`` table's forced row level security (a role that does not is refused; the
unit contract covers that).

Postgres only (CI). Every engine here has a short connect timeout and a lock timeout, so a
missing or wedged database fails the test quickly instead of hanging the job.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _erase_seed import row
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_PRED = "070_inflight_op_boot"
_HEAD = "071_auto_topup_consent"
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


def _armed(url: str) -> dict[str, bool]:
    engine = _engine(url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT user_id, auto_topup_enabled FROM subscription")).all()
    finally:
        engine.dispose()
    return {str(r[0]): bool(r[1]) for r in rows}


def test_an_auto_top_up_armed_before_071_is_disarmed_and_others_are_left(at_pred: str) -> None:
    engine = _engine(at_pred)
    try:
        with engine.begin() as conn:
            for user, armed in (("armed", True), ("idle", False)):
                row(conn, "users", id=user, email=f"{user}@example.test")
                conn.execute(
                    text(
                        "INSERT INTO subscription (user_id, plan_code, status, auto_topup_enabled) "
                        "VALUES (:u, 'pro', 'active', :a)"
                    ),
                    {"u": user, "a": armed},
                )
    finally:
        engine.dispose()
    assert _armed(at_pred) == {"armed": True, "idle": False}

    command.upgrade(_alembic_config(at_pred), _HEAD)

    assert _armed(at_pred) == {"armed": False, "idle": False}
