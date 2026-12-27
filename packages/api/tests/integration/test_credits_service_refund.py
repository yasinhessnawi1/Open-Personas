"""``refund`` on Postgres: held credits go back where they came from, exactly once (R9-487).

What goes where is worked out case by case on SQLite in
``tests/unit/services/test_credits_go_back_where_they_came_from.py``. Here is what only
Postgres shows: its own clock and types, row locks between requests, and row level security.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest
from persona.credits import capture_up_to_idempotent, deduct, deduct_idempotent, refund
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_USER = "u_refund"
_OTHER = "u_refund_other"
_CAP = 1_000
_BEFORE = (4, {"first": 5, "second": 50})
_COUNTED = "SELECT COALESCE(SUM(spent), 0) FROM day_spend WHERE user_id = :u"


@pytest.fixture
def engine(migrated_engine: Engine) -> Engine:
    """4 monthly credits, 5 bought ones that run out first and 50 that run out later."""
    with migrated_engine.begin() as conn:
        for user in (_USER, _OTHER):
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:u, :e)"),
                {"u": user, "e": f"{user}@x.test"},
            )
            conn.execute(text("INSERT INTO credits (user_id, balance) VALUES (:u, 4)"), {"u": user})
        for name, amount, days in (("first", 5, 30), ("second", 50, 60)):
            conn.execute(
                text(
                    "INSERT INTO payg_grants (id, user_id, credits_total, credits_remaining, "
                    "expires_at, source_billing_key) "
                    "VALUES (:i, :u, :n, :n, now() + make_interval(days => :d), :i)"
                ),
                {"i": name, "u": _USER, "n": amount, "d": days},
            )
    return migrated_engine


@pytest.fixture
def app_engine(engine: Engine) -> Iterator[Engine]:  # noqa: ARG001 (the rows first)
    """The role the api runs as, which row level security applies to."""
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set")
    scoped = make_rls_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield scoped
    scoped.dispose()


def _hold(engine: Engine, amount: int = 11, *, user: str = _USER, key: str = "p:pre") -> None:
    deduct_idempotent(
        rls_engine=engine,
        user_id=user,
        amount=amount,
        reason="image_gen_pre",
        billing_key=key,
        daily_cap=_CAP,
    )


def _give_back(
    engine: Engine, amount: int = 11, *, user: str = _USER, hold: str = "p:pre", key: str = "close"
) -> int:
    return refund(
        rls_engine=engine,
        user_id=user,
        amount=amount,
        reason="image_gen_refund:backend_failure",
        hold_key=hold,
        billing_key=key,
        cost_cents=1.5,
        cost_basis="estimate_static",
    )


def _wallet(engine: Engine) -> tuple[int, dict[str, int]]:
    with engine.begin() as conn:
        monthly = conn.execute(
            text("SELECT balance FROM credits WHERE user_id = :u"), {"u": _USER}
        ).scalar_one()
        lots = conn.execute(text("SELECT id, credits_remaining FROM payg_grants")).all()
    return monthly, {row[0]: row[1] for row in lots}


def _counted(engine: Engine) -> int:
    with engine.begin() as conn:
        return int(conn.execute(text(_COUNTED), {"u": _USER}).scalar_one())


def _deltas(engine: Engine) -> list[int]:
    with engine.begin() as conn:
        rows = conn.execute(
            text("SELECT delta FROM credit_transactions WHERE user_id = :u ORDER BY delta"),
            {"u": _USER},
        )
        return list(rows.scalars())


def test_a_hold_says_where_it_came_from_and_goes_back_there(engine: Engine) -> None:
    _hold(engine)
    assert _wallet(engine) == (0, {"first": 0, "second": 48})
    with engine.begin() as conn:
        taken, today = conn.execute(
            text(
                "SELECT taken_from, (now() AT TIME ZONE 'UTC')::date::text "
                "FROM credit_transactions WHERE billing_key = 'p:pre'"
            )
        ).one()
    assert taken == {
        "monthly": 4,
        "lots": [{"lot": "first", "credits": 5}, {"lot": "second", "credits": 2}],
        "day": today,
    }

    assert _give_back(engine) == 59
    assert (_wallet(engine), _counted(engine), _deltas(engine)) == (_BEFORE, 0, [-11, 11])


def test_a_part_goes_back_and_the_real_price_stays_counted(engine: Engine) -> None:
    _hold(engine)
    _give_back(engine, 8)
    assert (_wallet(engine), _counted(engine)) == ((1, {"first": 5, "second": 50}), 3)


def test_a_pack_that_ran_out_in_between_goes_to_the_monthly_amount(engine: Engine) -> None:
    _hold(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE payg_grants SET expires_at = now() WHERE id = 'first'"))
    _give_back(engine)
    assert _wallet(engine) == (9, {"first": 0, "second": 50})


def test_the_day_of_the_hold_gets_it_back_and_not_today(engine: Engine) -> None:
    _hold(engine)
    with engine.begin() as conn:  # as if the hold was taken yesterday
        conn.execute(text("UPDATE day_spend SET utc_day = utc_day - 1"))
        conn.execute(
            text(
                "UPDATE credit_transactions SET taken_from = jsonb_set(taken_from, '{day}', "
                "to_jsonb(((now() AT TIME ZONE 'UTC')::date - 1)::text))"
            )
        )
    _hold(engine, 3, key="today")
    _give_back(engine)
    assert _counted(engine) == 3


def test_a_row_written_by_the_version_before_goes_to_the_monthly_amount(engine: Engine) -> None:
    deduct(rls_engine=engine, user_id=_USER, amount=11, reason="other")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO credit_transactions (id, user_id, delta, reason, billing_key) "
                "VALUES ('old', :u, -11, 'image_gen_pre', 'p:pre')"
            ),
            {"u": _USER},
        )
    _give_back(engine, 8, key="settle")
    _give_back(engine, 11, key="release")
    assert _wallet(engine) == (11, {"first": 0, "second": 48})


def test_the_same_return_from_many_requests_counts_once(engine: Engine) -> None:
    _hold(engine)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: _give_back(engine), range(8)))
    assert (_wallet(engine), _counted(engine), _deltas(engine)) == (_BEFORE, 0, [-11, 11])


def test_returns_under_other_keys_at_the_same_time_never_give_more(engine: Engine) -> None:
    _hold(engine)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda n: _give_back(engine, 5, key=f"close{n}"), range(8)))
    assert (_wallet(engine), _counted(engine)) == (_BEFORE, 0)
    assert sum(_deltas(engine)) == 0


def test_every_kind_of_move_at_once_neither_deadlocks_nor_loses_a_credit(engine: Engine) -> None:
    """Holds, returns and charges of one person take their locks in the same order."""
    with engine.begin() as conn:
        conn.execute(text("UPDATE credits SET balance = 100 WHERE user_id = :u"), {"u": _USER})

    def move(n: int) -> None:
        if n % 3 == 0:
            deduct(rls_engine=engine, user_id=_USER, amount=1, reason="chat_turn", daily_cap=_CAP)
        elif n % 3 == 1:
            capture_up_to_idempotent(
                rls_engine=engine,
                user_id=_USER,
                amount=1,
                reason="chat_turn",
                billing_key=f"c{n}",
                daily_cap=_CAP,
            )
        else:
            _hold(engine, 7, key=f"h{n}")
            _give_back(engine, 7, hold=f"h{n}", key=f"h{n}:close")

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(move, range(48)))

    monthly, lots = _wallet(engine)
    assert monthly + sum(lots.values()) == 155 - 32
    assert _counted(engine) == 32


def test_no_hold_gives_nothing_and_neither_does_zero(engine: Engine) -> None:
    assert _give_back(engine) == 59
    _hold(engine)
    held = _wallet(engine)
    assert _give_back(engine, 0) == 48
    assert (_wallet(engine), _deltas(engine)) == (held, [-11])


def test_a_hold_of_someone_else_is_not_there(engine: Engine) -> None:
    _hold(engine)
    held = _wallet(engine)
    _give_back(engine, user=_OTHER)
    assert _wallet(engine) == held


def test_it_works_as_the_role_of_the_api(engine: Engine, app_engine: Engine) -> None:
    token = current_user_id.set(_USER)
    try:
        _hold(app_engine)
        assert _give_back(app_engine) == 59
    finally:
        current_user_id.reset(token)
    assert (_wallet(engine), _counted(engine)) == (_BEFORE, 0)
