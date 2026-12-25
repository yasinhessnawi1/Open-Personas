"""Migration ``074_background_limit``: a booking for one time is work the person asked for.

Runs as the migration superuser, which sees through the forced row level security of ``tasks``
and ``schedules`` (a role that does not is refused; the unit contract covers that).

Postgres only (CI). Every engine here has a short connect timeout and a lock timeout, so a
missing or wedged database fails the test quickly instead of hanging the job.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _erase_seed import row
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_PRED = "073_worker_job_types"
_HEAD = "074_background_limit"
_FAST = {"connect_timeout": 5, "options": "-c lock_timeout=5000 -c statement_timeout=30000"}
_AT = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
_BELL = (
    "INSERT INTO notifications (owner_id, kind, ref_id, level, message_key) "
    "VALUES ('u', :kind, :kind, 'warning', 'k')"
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
def at_pred(database_url: str) -> Iterator[Engine]:
    """A database migrated to the revision before this one, with one person in it."""
    engine = create_engine(database_url, connect_args=_FAST)
    _reset_schema(engine)
    command.upgrade(_alembic_config(database_url), _PRED)
    with engine.begin() as conn:
        row(conn, "users", id="u", email="u@example.test")
        row(conn, "personas", id="p", owner_id="u", yaml="x: 1")
    yield engine
    _reset_schema(engine)
    engine.dispose()


def _task(engine: Engine, task_id: str, *, repeats: bool = False, **values: object) -> None:
    schedule = f"s_{task_id}"
    with engine.begin() as conn:
        row(
            conn,
            "schedules",
            id=schedule,
            owner_id="u",
            timezone="UTC",
            target_job_type="task_scheduled_fire",
            recurrence="FREQ=DAILY" if repeats else None,
            one_time_at=None if repeats else _AT,
        )
        row(
            conn,
            "tasks",
            **{
                "id": task_id,
                "owner_id": "u",
                "persona_id": "p",
                "schedule_id": schedule,
                "state": "waiting",
                "wait_kind": "until_time",
                "updated_at": _AT,
                **values,
            },
        )


def _kinds(engine: Engine) -> dict[str, str]:
    with engine.connect() as conn:
        return {r.id: r.kind for r in conn.execute(text("SELECT id, kind FROM tasks"))}


def test_an_unfinished_booking_for_one_time_becomes_work_the_person_asked_for(
    at_pred: Engine, database_url: str
) -> None:
    _task(at_pred, "task_booked")
    _task(at_pred, "task_fired_and_running", state="active", wait_kind=None)
    _task(at_pred, "task_routine", repeats=True)
    _task(at_pred, "itask_by_the_persona")
    _task(at_pred, "itaskx_not_its_prefix")
    _task(at_pred, "task_done", state="completed", wait_kind=None)
    with at_pred.begin() as conn:
        row(conn, "tasks", id="task_watch", owner_id="u", persona_id="p", state="defined")

    command.upgrade(_alembic_config(database_url), _HEAD)

    assert _kinds(at_pred) == {
        "task_booked": "ad_hoc",
        "task_fired_and_running": "ad_hoc",
        "itaskx_not_its_prefix": "ad_hoc",
        "task_routine": "standing",
        "itask_by_the_persona": "standing",
        "task_done": "standing",
        "task_watch": "standing",
    }
    with at_pred.connect() as conn:
        moved = conn.execute(
            text("SELECT count(*) FROM tasks WHERE updated_at <> :at"), {"at": _AT}
        )
        # Only the watch, which was made without a time: a corrected task keeps its place.
        assert moved.scalar_one() == 1


def test_the_columns_the_index_and_the_kind_come_and_go(at_pred: Engine, database_url: str) -> None:
    cfg = _alembic_config(database_url)
    columns = {"background_limit_off_at", "background_continue_month"}

    def _here() -> tuple[bool, bool]:
        found = inspect(at_pred)
        return (
            columns <= {c["name"] for c in found.get_columns("subscription")},
            "idx_credit_tx_user_created"
            in {ix["name"] for ix in found.get_indexes("credit_transactions")},
        )

    with pytest.raises(IntegrityError), at_pred.begin() as conn:
        conn.execute(text(_BELL), {"kind": "background_limit"})

    command.upgrade(cfg, _HEAD)
    assert _here() == (True, True)
    with at_pred.begin() as conn:
        conn.execute(text(_BELL), {"kind": "background_limit"})
        # What the version before this one writes still goes in: a row without the columns.
        conn.execute(text("INSERT INTO subscription (user_id, plan_code) VALUES ('u', 'plus')"))
        conn.execute(text(_BELL), {"kind": "auto_topup"})
        conn.execute(text("DELETE FROM notifications WHERE kind = 'background_limit'"))

    command.downgrade(cfg, _PRED)
    assert _here() == (False, False)
    command.upgrade(cfg, _HEAD)
    assert _here() == (True, True)
