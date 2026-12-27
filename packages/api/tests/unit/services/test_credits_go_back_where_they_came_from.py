"""Credits that were held and not used go back to where they were taken from (R9-487).

The real ledger code on a SQLite file: which part goes to the monthly amount, which to the
bought credits, and what happens to the daily limit. SQLite has no row locks, so what two
requests do at the same time is in ``tests/integration/test_credits_service_refund.py``.
"""

# ruff: noqa: A004, ANN401 (the table is called credits; the hook gets what the driver has)
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from persona.credits import capture_up_to_idempotent, deduct_idempotent, refund
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import credit_transactions, credits, day_spend, payg_grants
from persona_api.editions.credits_policy import MeteredCreditsPolicy
from sqlalchemy import event, insert, select, update

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_USER = "u_back"
_CAP = 1_000
_HOLD = "picture:1:pre"


class _Wallet:
    """One person's credits in a real database, on a day the test chooses."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.day = "2026-12-27"
        event.listen(engine, "before_cursor_execute", self._as_sqlite, retval=True)

    def _as_sqlite(self, _c: Any, _cur: Any, sql: str, params: Any, *_: Any) -> tuple[str, Any]:
        """The three Postgres clock expressions of the ledger, as SQLite says them."""
        sql = sql.replace("(now() AT TIME ZONE 'UTC')::date", f"'{self.day}'")
        sql = sql.replace("to_char((now() AT TIME ZONE 'UTC'), 'YYYY-MM')", f"'{self.day[:7]}'")
        return sql.replace("now()", "CURRENT_TIMESTAMP"), params

    def has(self, *, monthly: int, lots: dict[str, int] | None = None) -> None:
        """``lots``: bought credits by name, the first one expiring first."""
        now = datetime.now(UTC)
        with self.engine.begin() as conn:
            conn.execute(
                insert(credits).values(
                    user_id=_USER, balance=monthly, allowance_period=self.day[:7]
                )
            )
            for n, (name, amount) in enumerate((lots or {}).items(), start=1):
                conn.execute(
                    insert(payg_grants).values(
                        id=name,
                        user_id=_USER,
                        credits_total=amount,
                        credits_remaining=amount,
                        expires_at=now + timedelta(days=30 * n),
                        source_billing_key=f"pi_{name}",
                    )
                )

    def hold(self, amount: int, *, key: str = _HOLD, cap: int = _CAP) -> None:
        deduct_idempotent(
            rls_engine=self.engine,
            user_id=_USER,
            amount=amount,
            reason="picture_pre",
            billing_key=key,
            daily_cap=cap,
        )

    def give_back(self, amount: int, *, hold: str = _HOLD, key: str = "picture:1:close") -> int:
        return refund(
            rls_engine=self.engine,
            user_id=_USER,
            amount=amount,
            reason="picture_refund",
            hold_key=hold,
            billing_key=key,
        )

    def lot(self, name: str, **values: Any) -> None:
        with self.engine.begin() as conn:
            conn.execute(update(payg_grants).where(payg_grants.c.id == name).values(**values))

    @property
    def now(self) -> tuple[int, dict[str, int]]:
        """The monthly amount, and what is left of each lot."""
        with self.engine.begin() as conn:
            monthly = conn.execute(select(credits.c.balance)).scalar_one()
            lots = conn.execute(
                select(payg_grants.c.id, payg_grants.c.credits_remaining).order_by(
                    payg_grants.c.expires_at
                )
            )
            return monthly, {row[0]: row[1] for row in lots}

    @property
    def counted(self) -> dict[str, int]:
        """What counts toward the daily limit, by day."""
        with self.engine.begin() as conn:
            rows = conn.execute(select(day_spend.c.utc_day, day_spend.c.spent)).all()
            return {str(day): spent for day, spent in rows}

    @property
    def deltas(self) -> list[int]:
        with self.engine.begin() as conn:
            return sorted(conn.execute(select(credit_transactions.c.delta)).scalars())


@pytest.fixture
def wallet(tmp_path: Path) -> Iterator[_Wallet]:
    engine = make_community_engine(tmp_path / "wallet.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_USER, email="back@x.test")
    yield _Wallet(engine)
    engine.dispose()


# --- to where they came from ------------------------------------------------------------------


@pytest.mark.parametrize("monthly", [0, 4, 100])
def test_all_of_a_failed_picture_goes_back_to_where_it_came_from(
    wallet: _Wallet, monthly: int
) -> None:
    wallet.has(monthly=monthly, lots={"first": 5, "second": 50})
    before = wallet.now
    wallet.hold(11)
    assert wallet.now != before

    assert wallet.give_back(11) == monthly + 55
    assert wallet.now == before
    assert wallet.deltas == [-11, 11]


def test_bought_credits_keep_the_day_they_run_out(wallet: _Wallet) -> None:
    wallet.has(monthly=0, lots={"pack": 50})
    with wallet.engine.begin() as conn:
        before = conn.execute(select(payg_grants)).mappings().all()
    wallet.hold(11)
    wallet.give_back(11)
    with wallet.engine.begin() as conn:
        assert conn.execute(select(payg_grants)).mappings().all() == before


def test_a_part_leaves_the_same_as_paying_the_real_price_at_once(wallet: _Wallet) -> None:
    """Monthly credits are spent first, so what comes back first is bought."""
    wallet.has(monthly=4, lots={"first": 5, "second": 50})
    wallet.hold(11)
    wallet.give_back(8)  # the picture cost 3
    assert wallet.now == (1, {"first": 5, "second": 50})


# --- once, and never more than was taken ----------------------------------------------------------


def test_a_repeat_moves_nothing(wallet: _Wallet) -> None:
    wallet.has(monthly=4, lots={"pack": 50})
    before = wallet.now
    wallet.hold(11)
    for _ in range(3):
        assert wallet.give_back(11) == 54
    assert (wallet.now, wallet.deltas) == (before, [-11, 11])
    assert wallet.counted == {"2026-12-27": 0}


def test_two_returns_under_other_keys_never_give_more_than_was_taken(wallet: _Wallet) -> None:
    wallet.has(monthly=4, lots={"pack": 50})
    before = wallet.now
    wallet.hold(11)
    wallet.give_back(8, key="settle")
    wallet.give_back(11, key="release")
    wallet.give_back(11, key="again")
    assert wallet.now == before
    assert wallet.deltas == [-11, 0, 3, 8], "the ledger says what really moved"
    assert wallet.counted == {"2026-12-27": 0}


def test_a_hold_that_was_never_taken_gives_nothing(wallet: _Wallet) -> None:
    wallet.has(monthly=4, lots={"pack": 50})
    assert wallet.give_back(11, hold="picture:unknown:pre") == 54
    assert (wallet.now, wallet.deltas) == ((4, {"pack": 50}), [])


def test_a_hold_that_was_settled_under_the_same_key_stays_paid(wallet: _Wallet) -> None:
    wallet.has(monthly=100)
    wallet.hold(11)
    capture_up_to_idempotent(
        rls_engine=wallet.engine,
        user_id=_USER,
        amount=0,
        reason="picture",
        billing_key="picture:1:close",
    )
    wallet.give_back(11)
    assert wallet.now[0] == 89


# --- the daily limit ------------------------------------------------------------------------------


def test_the_daily_limit_gets_back_what_was_counted(wallet: _Wallet) -> None:
    wallet.has(monthly=100)
    wallet.hold(20, key="other")
    wallet.hold(11)
    wallet.give_back(8)
    assert wallet.counted == {"2026-12-27": 23}


def test_after_midnight_the_new_day_is_left_alone(wallet: _Wallet) -> None:
    wallet.has(monthly=100)
    wallet.hold(11)
    wallet.day = "2026-12-28"
    wallet.hold(20, key="other")
    wallet.give_back(11)
    assert wallet.counted == {"2026-12-27": 0, "2026-12-28": 20}


def test_what_was_not_counted_is_not_given_back(wallet: _Wallet) -> None:
    wallet.has(monthly=100)
    wallet.hold(20, key="counted")
    wallet.hold(11, cap=0)
    wallet.give_back(11)
    assert wallet.counted == {"2026-12-27": 20}


# --- when something changed in between ------------------------------------------------------------


@pytest.mark.parametrize("gone", ["expired", "emptied by hand", "deleted"])
def test_bought_credits_that_cannot_go_back_become_monthly(wallet: _Wallet, gone: str) -> None:
    """They were good when they were taken, so they can still be used until the next reset."""
    wallet.has(monthly=4, lots={"pack": 50})
    wallet.hold(11)
    if gone == "expired":
        wallet.lot("pack", expires_at=datetime.now(UTC) - timedelta(days=1))
    elif gone == "emptied by hand":
        wallet.lot("pack", credits_total=43)
    else:
        with wallet.engine.begin() as conn:
            conn.execute(payg_grants.delete())
    wallet.give_back(11)
    assert wallet.now[0] == 11
    assert wallet.now[1].get("pack", 43) == 43


@pytest.mark.parametrize("day", ["2026-12-27", "2027-01-01"])
def test_monthly_credits_that_come_back_in_a_new_month_come_on_top(
    wallet: _Wallet, day: str
) -> None:
    """The free month is renewed first: the other way round the reset would swallow them."""
    policy = MeteredCreditsPolicy(daily_cap=_CAP)
    wallet.has(monthly=100, lots={"pack": 50})
    wallet.hold(120)
    wallet.day = day
    policy.refund(
        rls_engine=wallet.engine,
        user_id=_USER,
        amount=120,
        reason="picture_refund",
        hold_key=_HOLD,
        billing_key="picture:1:close",
    )
    monthly = 100 if day == "2026-12-27" else 300 + 100
    assert wallet.now == (monthly, {"pack": 50})
    assert policy.get_balance(rls_engine=wallet.engine, user_id=_USER) == monthly + 50


def test_a_hold_from_before_this_change_goes_back_to_the_monthly_amount(wallet: _Wallet) -> None:
    """Nothing says where it came from, so it goes where it always went, and only once."""
    wallet.has(monthly=0, lots={"pack": 50})
    wallet.hold(11)
    with wallet.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE credit_transactions SET taken_from = NULL")
    wallet.give_back(8, key="settle")
    wallet.give_back(11, key="release")
    assert wallet.now == (11, {"pack": 39})
    assert wallet.counted == {"2026-12-27": 11}
