"""When background work may still start this month, and what its owner is told (R9-094).

Real ledger rows that cross the real limit of each plan, on the community engine.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from _community_ids import ids_by_default
from loguru import logger
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import notifications as notifications_t
from persona_api.db.models import subscription as subscription_t
from persona_api.services.background_limit import (
    CATCH_UP_WITHIN,
    BackgroundGate,
    catch_up_at,
    month_window,
    paused_or_at_limit,
)
from sqlalchemy import delete, insert, select

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_OWNER = "user_gate"
_OTHER = "user_other"
_WARNING = "notifications.backgroundLimit.warning"
_PAUSED = "notifications.backgroundLimit.paused"


class _Channel:
    """Counts the pings an open tab would get."""

    def __init__(self) -> None:
        self.pings: list[str] = []

    def publish(self, owner_id: str, _event: object) -> None:
        self.pings.append(owner_id)


class _Account:
    """One person: what they pay for, what was charged, and what the bell says."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.channel = _Channel()
        self.gate = BackgroundGate(engine, event_channel=self.channel)  # type: ignore[arg-type]

    def spend(
        self, amount: int, reason: str = "synthesis:estimate_static", *, owner: str = _OWNER
    ) -> None:
        self.book(-amount, reason, owner=owner)

    def book(self, delta: int, reason: str, *, owner: str = _OWNER) -> None:
        with self.engine.begin() as conn:
            rows = len(conn.execute(select(credit_transactions_t.c.id)).all())
            conn.execute(
                insert(credit_transactions_t).values(
                    id=f"tx{rows}",
                    user_id=owner,
                    delta=delta,
                    reason=reason,
                    created_at=datetime.now(UTC),
                )
            )

    def subscribe(
        self,
        plan_code: str,
        *,
        status: str = "active",
        period_start: datetime | None = None,
        **lifted: datetime,
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(subscription_t).where(subscription_t.c.user_id == _OWNER))
            conn.execute(
                insert(subscription_t).values(
                    user_id=_OWNER,
                    plan_code=plan_code,
                    status=status,
                    current_period_start=period_start or datetime.now(UTC) - timedelta(hours=3),
                    **lifted,
                )
            )

    def may_start(self) -> bool:
        return self.gate.may_start(_OWNER)

    def bell(self) -> list[str]:
        with self.engine.begin() as conn:
            return sorted(conn.execute(select(notifications_t.c.message_key)).scalars())


@pytest.fixture
def account(tmp_path: Path) -> Iterator[_Account]:
    engine = make_community_engine(tmp_path / "gate.db")
    create_community_schema(engine)
    ids_by_default(engine, "notifications")
    for owner in (_OWNER, _OTHER):
        ensure_owner(engine, owner_id=owner, email=f"{owner}@example.com")
    yield _Account(engine)
    engine.dispose()


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    said: list[str] = []
    sink = logger.add(lambda message: said.append(str(message)), level="WARNING")
    yield said
    logger.remove(sink)


@pytest.mark.parametrize(("plan", "limit"), [("free", 150), ("plus", 1000), ("pro", 3000)])
def test_work_starts_one_credit_below_half_of_the_month_and_not_at_it(
    account: _Account, plan: str, limit: int
) -> None:
    account.subscribe(plan)
    account.spend(limit - 1)
    assert account.may_start() is True

    account.spend(1)
    assert account.may_start() is False


def test_work_that_has_to_wait_goes_on_after_the_month_turned(account: _Account) -> None:
    """Not at once: the credits of a paid month come with the invoice. And always the same time,
    or a retry would move it."""
    start = datetime.now(UTC) - timedelta(days=3)
    account.subscribe("plus", period_start=start)
    assert account.gate.held_until(_OWNER, "c1") is None

    account.spend(1000)
    ends = month_window(start, now=datetime.now(UTC)).end
    times = [account.gate.held_until(_OWNER, f"c{n}") for n in range(50)]
    assert times == [account.gate.held_until(_OWNER, f"c{n}") for n in range(50)]
    due = [time for time in times if time is not None]
    assert timedelta(0) < max(due) - min(due) < timedelta(hours=1)
    people = [catch_up_at(ends, f"user{n}", "c1") for n in range(200)]
    assert ends + timedelta(hours=2) <= min(people) < max(people) <= ends + CATCH_UP_WITHIN
    assert max(people) - min(people) > timedelta(hours=5)


def test_somebody_without_a_subscription_row_is_free(account: _Account) -> None:
    account.spend(149)
    assert account.may_start() is True
    account.spend(1)
    assert account.may_start() is False


def test_three_starts_just_below_the_limit_all_go(account: _Account) -> None:
    """Nothing is reserved: the check is before the work, and the last ones may end above it."""
    account.spend(149)
    assert [account.may_start() for _ in range(3)] == [True, True, True]


def test_only_background_charges_count_and_bought_credits_raise_nothing(account: _Account) -> None:
    account.spend(149)
    account.spend(2000, "chat_turn")
    account.spend(400, "task_leg:actual_openrouter")
    account.book(5000, "payg_topup")
    account.book(300, "subscription_renewal")
    account.spend(500, owner=_OTHER)
    assert account.may_start() is True

    account.spend(1, "task_leg_background:actual_openrouter:shortfall")
    assert account.may_start() is False


def test_an_upgrade_raises_the_limit_at_once(account: _Account) -> None:
    account.spend(150)
    assert account.may_start() is False
    account.subscribe("plus")
    assert account.may_start() is True


@pytest.mark.parametrize("status", ["past_due", "canceled", "unpaid"])
def test_a_plan_that_is_not_paid_for_has_the_free_limit(account: _Account, status: str) -> None:
    account.subscribe("pro", status=status)
    account.spend(149)
    assert account.may_start() is True
    account.spend(1)
    assert account.may_start() is False


def test_somebody_who_switched_the_limit_off_is_neither_paused_nor_told(account: _Account) -> None:
    account.subscribe("free", background_limit_off_at=datetime.now(UTC) - timedelta(days=90))
    account.spend(900)
    assert account.may_start() is True
    assert account.bell() == []


def test_going_on_this_month_ends_with_the_month(account: _Account) -> None:
    this_month = month_window(None, now=datetime.now(UTC)).start
    last_month = month_window(None, now=this_month - timedelta(days=1)).start
    account.spend(900)

    account.subscribe("free", background_continue_month=this_month)
    assert account.may_start() is True
    assert account.bell() == []

    account.subscribe("free", background_continue_month=last_month)
    assert account.may_start() is False


def test_the_warning_comes_at_eighty_percent_and_once(account: _Account) -> None:
    account.spend(119)
    account.may_start()
    assert account.bell() == []

    account.spend(1)
    for _ in range(3):
        assert account.may_start() is True
    assert account.bell() == [_WARNING]
    assert account.channel.pings == [_OWNER]


def test_the_note_comes_once_and_says_how_much_and_until_when(account: _Account) -> None:
    account.spend(120)
    account.may_start()
    account.spend(35)
    for _ in range(3):
        assert account.may_start() is False

    assert account.bell() == [_PAUSED, _WARNING]
    assert len(account.channel.pings) == 2
    with account.engine.begin() as conn:
        note = conn.execute(
            select(notifications_t).where(notifications_t.c.message_key == _PAUSED)
        ).one()
    month = month_window(None, now=datetime.now(UTC))
    assert note.kind == "background_limit"
    assert month.start.isoformat() in note.ref_id
    assert note.params == {"used": "155", "limit": "150", "until": month.end.isoformat()}


def test_each_limit_is_told_once_so_a_pause_after_an_upgrade_is_told_too(
    account: _Account,
) -> None:
    began = datetime.now(UTC) - timedelta(hours=3)
    account.subscribe("plus", period_start=began)
    account.spend(1000)
    for _ in range(2):
        assert account.may_start() is False
    account.subscribe("pro", period_start=began)
    account.spend(2000)
    for _ in range(2):
        assert account.may_start() is False

    assert account.bell() == [_PAUSED, _PAUSED]


def test_a_step_that_crosses_both_gets_only_the_note(account: _Account) -> None:
    account.spend(100)
    account.may_start()
    account.spend(100)
    account.may_start()
    assert account.bell() == [_PAUSED]


def test_when_the_month_cannot_be_read_the_work_runs_and_the_log_says_so(
    account: _Account, warnings: list[str]
) -> None:
    account.spend(900)
    with account.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE credit_transactions")
    assert account.may_start() is True
    assert any("background limit not checked" in line for line in warnings)


def test_a_bell_that_cannot_be_written_does_not_open_the_gate(
    account: _Account, warnings: list[str]
) -> None:
    account.spend(150)
    with account.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE notifications")
    assert account.may_start() is False
    assert any("could not tell the owner" in line for line in warnings)


def test_a_persona_that_speaks_first_stops_for_its_owner_and_for_the_limit() -> None:
    asked: list[str] = []

    def may_start(owner_id: str) -> bool:
        asked.append(owner_id)
        return owner_id != "at_limit"

    stops = paused_or_at_limit(lambda owner_id: owner_id == "paused", may_start)

    assert [stops(owner) for owner in ("paused", "at_limit", "neither")] == [True, True, False]
    assert asked == ["at_limit", "neither"], "a paused owner is not told about a limit"
