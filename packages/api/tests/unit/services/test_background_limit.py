"""What a month cost, and how much of it was background work (R9-094).

The sums run on real ledger rows on the community engine. ``tests/integration/
test_month_usage.py`` has the same on Postgres, through the route and the real charges.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import subscription as subscription_t
from persona_api.services.account_erasure import PAID_REASONS
from persona_api.services.background_limit import (
    LEDGER_GROUPS,
    LedgerGroup,
    MonthUsage,
    month_usage,
    month_window,
)
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_OWNER = "user_month"
_OTHER = "user_other"
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
#: A paid period of a plan bought on 31 January, as Stripe reports it.
_FEB_28 = datetime(2027, 2, 28, tzinfo=UTC)
_MAR_31 = datetime(2027, 3, 31, tzinfo=UTC)
_FIRST = datetime(2026, 12, 1, tzinfo=UTC)


# --- when the month begins ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("period_start", "now", "start", "end"),
    [
        # Free: the calendar month in UTC, from its first moment to its last.
        (None, _NOW, _FIRST, datetime(2027, 1, 1, tzinfo=UTC)),
        (None, _FIRST, _FIRST, datetime(2027, 1, 1, tzinfo=UTC)),
        (
            None,
            _FIRST - timedelta(microseconds=1),
            datetime(2026, 11, 1, tzinfo=UTC),
            _FIRST,
        ),
        # Paid: the day and the hour the period began.
        (
            datetime(2026, 12, 10, 9, 30, tzinfo=UTC),
            _NOW,
            datetime(2026, 12, 10, 9, 30, tzinfo=UTC),
            datetime(2027, 1, 10, 9, 30, tzinfo=UTC),
        ),
        # The renewal event never came: the month still turns.
        (
            datetime(2026, 9, 10, 9, 30, tzinfo=UTC),
            _NOW,
            datetime(2026, 12, 10, 9, 30, tzinfo=UTC),
            datetime(2027, 1, 10, 9, 30, tzinfo=UTC),
        ),
        # The moment it turns, and the moment before.
        (
            datetime(2026, 9, 25, 12, 0, tzinfo=UTC),
            _NOW,
            _NOW,
            datetime(2027, 1, 25, 12, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 9, 25, 12, 0, tzinfo=UTC),
            _NOW - timedelta(microseconds=1),
            datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
            _NOW,
        ),
        # Bought on the 31st: a short month ends early, and the 31st comes back after it.
        (
            datetime(2027, 1, 31, tzinfo=UTC),
            datetime(2027, 3, 5, tzinfo=UTC),
            datetime(2027, 2, 28, tzinfo=UTC),
            datetime(2027, 3, 31, tzinfo=UTC),
        ),
        (
            datetime(2027, 1, 31, tzinfo=UTC),
            datetime(2027, 4, 2, tzinfo=UTC),
            datetime(2027, 3, 31, tzinfo=UTC),
            datetime(2027, 4, 30, tzinfo=UTC),
        ),
    ],
)
def test_the_month_begins_on_the_first_or_on_the_day_the_paid_period_began(
    period_start: datetime | None, now: datetime, start: datetime, end: datetime
) -> None:
    month = month_window(period_start, now=now)
    assert (month.start, month.end) == (start, end)


@pytest.mark.parametrize(
    ("now", "start", "end"),
    [
        # Bought on 31 January: the second paid period is 28 February to 31 March. One month
        # after its start is the 28th, and the month must not turn over there.
        (datetime(2027, 3, 29, tzinfo=UTC), _FEB_28, _MAR_31),
        (_MAR_31 - timedelta(microseconds=1), _FEB_28, _MAR_31),
        # The renewal event is late: the month turns on the day the period ended.
        (_MAR_31, _MAR_31, datetime(2027, 4, 30, tzinfo=UTC)),
        (
            datetime(2027, 5, 2, tzinfo=UTC),
            datetime(2027, 4, 30, tzinfo=UTC),
            datetime(2027, 5, 31, tzinfo=UTC),
        ),
    ],
)
def test_a_paid_month_ends_when_the_stored_period_ends(
    now: datetime, start: datetime, end: datetime
) -> None:
    month = month_window(_FEB_28, now=now, period_end=_MAR_31)
    assert (month.start, month.end) == (start, end)


def test_the_stored_period_is_the_month_that_is_added_up(ledger: _Ledger) -> None:
    ledger.subscribe("plus", _FEB_28, period_end=_MAR_31)
    ledger.book("synthesis:estimate_static", -7, at=datetime(2027, 3, 2, tzinfo=UTC))
    usage = ledger.month(datetime(2027, 3, 29, tzinfo=UTC))
    assert (usage.month.start, usage.month.end) == (_FEB_28, _MAR_31)
    assert usage.background_used == 7


def test_a_period_longer_than_a_month_still_has_months() -> None:
    month = month_window(
        datetime(2026, 9, 10, tzinfo=UTC),
        now=_NOW,
        period_end=datetime(2027, 9, 10, tzinfo=UTC),
    )
    assert month.start == datetime(2026, 12, 10, tzinfo=UTC)
    assert month.end == datetime(2027, 1, 10, tzinfo=UTC)


# --- what was spent in it -----------------------------------------------------------------


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "month.db")
    create_community_schema(eng)
    for owner in (_OWNER, _OTHER):
        ensure_owner(eng, owner_id=owner, email=f"{owner}@example.com")
    yield eng
    eng.dispose()


class _Ledger:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._rows = 0

    def book(
        self,
        reason: str,
        delta: int,
        *,
        at: datetime = _NOW - timedelta(hours=1),
        owner: str = _OWNER,
        cost_cents: float | None = None,
        cost_basis: str | None = None,
    ) -> None:
        self._rows += 1
        with self._engine.begin() as conn:
            conn.execute(
                insert(credit_transactions_t).values(
                    id=f"tx{self._rows}",
                    user_id=owner,
                    delta=delta,
                    reason=reason,
                    created_at=at,
                    cost_cents=cost_cents,
                    cost_basis=cost_basis,
                )
            )

    def subscribe(
        self,
        plan_code: str,
        period_start: datetime | None,
        *,
        status: str = "active",
        period_end: datetime | None = None,
    ) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                insert(subscription_t).values(
                    user_id=_OWNER,
                    plan_code=plan_code,
                    status=status,
                    current_period_start=period_start,
                    current_period_end=period_end,
                )
            )

    def month(self, now: datetime = _NOW) -> MonthUsage:
        return month_usage(self._engine, user_id=_OWNER, now=now)


@pytest.fixture
def ledger(engine: Engine) -> _Ledger:
    return _Ledger(engine)


def _credits(usage: MonthUsage) -> dict[str, int]:
    return {s.source: s.credits for s in usage.spent}


def test_every_charge_of_the_month_counts_and_background_work_apart(ledger: _Ledger) -> None:
    """More than the fifty rows the page used to add up, and each source under its own name."""
    for _ in range(60):
        ledger.book("synthesis:estimate_static", -1)
    ledger.book("task_leg_background:actual_openrouter", -7)
    ledger.book("task_leg:actual_openrouter", -5)
    ledger.book("chat_turn", -3)

    usage = ledger.month()

    assert _credits(usage) == {
        "chat_turn": 3,
        "synthesis": 60,
        "task_leg": 5,
        "task_leg_background": 7,
    }
    assert usage.background_used == 67
    assert {s.source: s.events for s in usage.spent}["synthesis"] == 60


def test_a_charge_the_balance_could_not_cover_counts_for_what_it_took(ledger: _Ledger) -> None:
    ledger.book("synthesis:estimate_static", -2)
    ledger.book("synthesis:estimate_static:shortfall", -1)

    usage = ledger.month()

    assert _credits(usage) == {"synthesis": 3}
    assert usage.background_used == 3


def test_bought_credits_and_a_renewal_are_not_spending(ledger: _Ledger) -> None:
    ledger.book("chat_turn", -3)
    for reason in ("payg_topup", "auto_topup", "subscription_renewal"):
        ledger.book(reason, 1000)

    usage = ledger.month()

    assert _credits(usage) == {"chat_turn": 3}
    assert usage.background_used == 0
    assert usage.month_credits == 300


def test_a_refund_is_taken_off(ledger: _Ledger) -> None:
    ledger.book("image_gen_pre", -9)
    ledger.book("image_gen_refund:backend_failure", 9)

    assert sum(_credits(ledger.month()).values()) == 0


def test_an_unknown_charge_is_shown_and_unknown_credits_are_not(ledger: _Ledger) -> None:
    ledger.book("something_new:estimate_static", -4)
    ledger.book("a_gift", 500)

    usage = ledger.month()

    assert _credits(usage) == {"something_new": 4}
    assert usage.background_used == 0


def test_the_provider_cost_and_how_it_was_priced_are_kept(ledger: _Ledger) -> None:
    ledger.book("voice:provider_meter", -2, cost_cents=1.5, cost_basis="provider_meter")
    ledger.book("voice:infra_flat", -1, cost_cents=0.0, cost_basis="infra_flat")
    ledger.book("synthesis", -1, cost_cents=0.25, cost_basis="estimate_static")
    ledger.book("synthesis", -1, cost_cents=0.25, cost_basis="estimate_static")
    ledger.book("chat_turn", -1)

    by_source = {s.source: s for s in ledger.month().spent}

    assert (by_source["voice"].cost_cents, by_source["voice"].cost_basis) == (1.5, "mixed")
    assert by_source["synthesis"].cost_cents == 0.5
    assert by_source["synthesis"].cost_basis == "estimate_static"
    assert (by_source["chat_turn"].cost_cents, by_source["chat_turn"].cost_basis) == (None, None)


def test_somebody_elses_charges_are_not_mine(ledger: _Ledger) -> None:
    ledger.book("synthesis", -5, owner=_OTHER)

    assert ledger.month().spent == ()


def test_a_free_month_starts_on_the_first(ledger: _Ledger) -> None:
    ledger.book("synthesis", -5, at=_FIRST - timedelta(seconds=1))
    ledger.book("synthesis", -1, at=_FIRST)

    usage = ledger.month()

    assert usage.background_used == 1
    assert usage.month.start == _FIRST


def test_a_paid_month_starts_on_its_own_day_also_when_the_renewal_never_arrived(
    ledger: _Ledger,
) -> None:
    ledger.subscribe("plus", datetime(2026, 10, 10, 9, 30, tzinfo=UTC))
    turned = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
    ledger.book("synthesis", -5, at=turned - timedelta(seconds=1))
    ledger.book("synthesis", -1, at=turned)

    usage = ledger.month()

    assert usage.month.start == turned
    assert usage.background_used == 1
    assert usage.month_credits == 2000


@pytest.mark.parametrize("status", ["past_due", "canceled", "unpaid"])
def test_a_plan_that_is_not_paid_for_has_the_free_month(ledger: _Ledger, status: str) -> None:
    ledger.subscribe("pro", datetime(2026, 12, 10, tzinfo=UTC), status=status)

    usage = ledger.month()

    assert usage.month_credits == 300
    assert usage.month.start == _FIRST


def test_a_paid_plan_without_a_period_date_has_the_calendar_month(ledger: _Ledger) -> None:
    ledger.subscribe("pro", None)

    usage = ledger.month()

    assert usage.month_credits == 6000
    assert usage.month.start == _FIRST


def test_the_money_that_came_in_is_the_same_list_the_account_deletion_keeps() -> None:
    came_in = {r for r, group in LEDGER_GROUPS.items() if group is LedgerGroup.NOT_SPENDING}
    assert came_in == PAID_REASONS
