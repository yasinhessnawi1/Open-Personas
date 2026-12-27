"""Migration ``082_purchase_withdrawals`` and what the routes do on real Postgres (R9-456).

``persona_app`` holds blanket DML on every table, so row level security is what keeps one
person's withdrawals from another, and what keeps a stored one unchanged. The erasure's kept
copy needs the wider CHECK on ``retained_billing_records``. And of two requests at once only
one may take the credits, which SQLite cannot show.

Postgres only (CI). Every engine here has a short connect timeout and a lock timeout, so a
missing or wedged database fails the test quickly instead of hanging the job.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _erase_seed import row
from alembic import command
from alembic.config import Config
from persona_api.billing.withdrawal import Purchase, purchases, withdraw
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_PRED = "077_connector_received_emails"
_HEAD = "082_purchase_withdrawals"
_TABLE = "purchase_withdrawals"
_FAST = {"connect_timeout": 5, "options": "-c lock_timeout=5000 -c statement_timeout=30000"}


def _alembic_config(database_url: str) -> Config:
    cfg = Config(str(_API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_API_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def _reset_schema(admin: Engine) -> None:
    with admin.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))


@pytest.fixture
def admin(database_url: str) -> Iterator[Engine]:
    """The superuser on a database at this migration, with two people who bought a pack each."""
    engine = create_engine(database_url, connect_args=_FAST)
    _reset_schema(engine)
    command.upgrade(_alembic_config(database_url), _HEAD)
    now = datetime.now(UTC)
    with engine.begin() as conn:
        for user in ("user_a", "user_b"):
            row(conn, "users", id=user, email=f"{user}@example.test")
            row(conn, "credits", user_id=user, balance=40)
            row(
                conn,
                "payg_grants",
                id=f"lot_{user}",
                user_id=user,
                credits_total=1000,
                credits_remaining=700,
                granted_at=now,
                expires_at=now + timedelta(days=365),
                source_billing_key=f"pi_{user}",
            )
    yield engine
    _reset_schema(engine)
    engine.dispose()


@pytest.fixture
def app_role(admin: Engine) -> Iterator[Engine]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    with admin.begin() as conn:
        conn.execute(text("GRANT USAGE ON SCHEMA public TO persona_app"))
        conn.execute(
            text(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO persona_app"
            )
        )
    engine = make_rls_engine(app_url)
    yield engine
    engine.dispose()


def _all(admin: Engine, sql: str) -> list[Any]:
    with admin.connect() as conn:
        return [tuple(r) for r in conn.execute(text(sql)).all()]


def _as(engine: Engine, user: str, sql: str) -> int:
    token = current_user_id.set(user)
    try:
        with engine.begin() as conn:
            result = conn.execute(text(sql))
            return len(result.all()) if result.returns_rows else result.rowcount
    finally:
        current_user_id.reset(token)


def _withdraw(engine: Engine, user: str, purchase_id: str) -> tuple[Purchase, bool] | None:
    token = current_user_id.set(user)
    try:
        return withdraw(engine, user_id=user, purchase_id=purchase_id, now=datetime.now(UTC))
    finally:
        current_user_id.reset(token)


def test_a_person_withdraws_through_the_app_role_and_only_from_their_own(
    admin: Engine, app_role: Engine
) -> None:
    assert _withdraw(app_role, "user_b", "lot_user_a") is None

    done = _withdraw(app_role, "user_a", "lot_user_a")

    assert done is not None
    assert (done[0].refund_cents, done[1]) == (700, True)
    assert _all(admin, f"SELECT purchase_id, user_id, refund_cents FROM {_TABLE}") == [
        ("lot_user_a", "user_a", 700)
    ]
    lots = "SELECT id, credits_remaining FROM payg_grants ORDER BY id"
    assert _all(admin, lots) == [("lot_user_a", 0), ("lot_user_b", 700)]


def test_nobody_reads_or_changes_a_stored_withdrawal_that_is_not_theirs_to_change(
    admin: Engine, app_role: Engine
) -> None:
    assert _withdraw(app_role, "user_a", "lot_user_a") is not None
    count = f"SELECT purchase_id FROM {_TABLE}"
    assert [_as(app_role, user, count) for user in ("user_a", "user_b", "")] == [1, 0, 0]
    assert _as(app_role, "user_a", f"UPDATE {_TABLE} SET refund_cents = 1000") == 0
    assert _as(app_role, "user_a", f"DELETE FROM {_TABLE}") == 0
    with pytest.raises(DBAPIError):
        _as(
            app_role,
            "user_b",
            f"INSERT INTO {_TABLE} (purchase_id, user_id, kind, product, billing_key, "
            "purchased_at, requested_at, price_credits, unused_credits, refund_cents) "
            "VALUES ('forged', 'user_a', 'pack', '10', 'pi', now(), now(), 1000, 1, 1)",
        )
    assert _all(admin, f"SELECT refund_cents FROM {_TABLE}") == [(700,)]


def test_of_many_requests_at_once_one_takes_the_credits(admin: Engine, app_role: Engine) -> None:
    with ThreadPoolExecutor(max_workers=6) as pool:
        done = list(pool.map(lambda _: _withdraw(app_role, "user_a", "lot_user_a"), range(6)))

    assert all(d is not None and d[0].refund_cents == 700 for d in done)
    assert sorted(d[1] for d in done if d is not None) == [False] * 5 + [True]
    ledger = "SELECT delta FROM credit_transactions WHERE reason = 'purchase_withdrawal'"
    assert _all(admin, ledger) == [(-700,)]


def test_the_date_the_operator_sets_reaches_the_person(admin: Engine, app_role: Engine) -> None:
    """The statement of the runbook, and what the Billing page then reads."""
    assert _withdraw(app_role, "user_a", "lot_user_a") is not None
    with admin.begin() as conn:
        conn.execute(
            text(f"UPDATE {_TABLE} SET refunded_at = now() WHERE purchase_id = 'lot_user_a'")
        )
    token = current_user_id.set("user_a")
    try:
        (seen,) = purchases(app_role, user_id="user_a", now=datetime.now(UTC))
    finally:
        current_user_id.reset(token)
    assert seen.refunded_at is not None


def test_the_hourly_check_counts_an_open_withdrawal_and_not_a_refunded_one(
    admin: Engine, app_role: Engine
) -> None:
    """The query of ``deploy/server/bin/erasurecheck.sh``, read from the script itself."""
    script = (_API_DIR.parents[1] / "deploy/server/bin/erasurecheck.sh").read_text(encoding="utf-8")
    values = dict(
        line.split("=", 1) for line in script.splitlines() if line.startswith(("DUE=", "WITHDR"))
    )
    due = values["DUE"].strip('"')
    sql = values["WITHDRAWALS_SQL"].strip('"').replace("${DUE}", due)
    assert _all(admin, sql) == [(0,)]
    assert _withdraw(app_role, "user_a", "lot_user_a") is not None
    assert _all(admin, sql) == [(1,)]
    with admin.begin() as conn:
        conn.execute(text(f"UPDATE {_TABLE} SET refunded_at = now()"))
    assert _all(admin, sql) == [(0,)]


def test_downgrade_removes_it_and_upgrade_returns_it(admin: Engine, database_url: str) -> None:
    cfg = _alembic_config(database_url)
    sources = (
        "SELECT pg_get_constraintdef(oid) LIKE '%purchase_withdrawals%' FROM pg_constraint "
        "WHERE conname = 'retained_billing_records_source_check'"
    )
    command.downgrade(cfg, _PRED)
    assert _all(admin, f"SELECT to_regclass('public.{_TABLE}')::text") == [(None,)]
    assert _all(admin, sources) == [(False,)]
    command.upgrade(cfg, _HEAD)
    forced = f"SELECT relforcerowsecurity FROM pg_class WHERE relname = '{_TABLE}'"
    assert _all(admin, forced) == [(True,)]
    assert _all(admin, sources) == [(True,)]
