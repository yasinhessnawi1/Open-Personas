"""Withdrawing from a purchase within 14 days (R9-456).

The real app over the community engine, with the rows a real purchase writes. Nothing here can
reach Stripe: the gateway on the app has no method at all, so a call to it would fail.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from loguru import logger
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.billing.withdrawal import Purchase, purchases, withdraw
from persona_api.billing.withdrawal_email import confirmation_text
from persona_api.config import APIConfig, Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import (
    audit_log,
    credit_transactions,
    credits,  # noqa: A004 - the table's name
    payg_grants,
    purchase_withdrawals,
    subscription,
)
from persona_api.services.background_limit import month_usage
from sqlalchemy import insert, select, update

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from fastapi import FastAPI
    from sqlalchemy import Engine

_ME = "user_me"
_OTHER = "user_other"
_NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
_LIST = "/v1/billing/purchases"


class _NoStripe:
    """Billing is on, and any call to Stripe fails the test."""

    publishable_key = "pk_test_x"


class _Mail:
    def __init__(self, *, fails: bool = False) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self._fails = fails

    async def send_system_email(self, *, to: str, subject: str, text: str) -> bool:
        if self._fails:
            raise RuntimeError("refused")
        self.sent.append((to, subject, text))
        return True


async def _verify(token: str) -> AuthenticatedUser:
    return AuthenticatedUser(id=token, email=None)


@cache
def _app(*, on: bool) -> FastAPI:
    app = create_app(
        APIConfig(
            edition=Edition.cloud,
            withdrawals_enabled=on,
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
        )
    )
    app.state.verify_token = _verify
    return app


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    made = make_community_engine(tmp_path / "c.db")
    create_community_schema(made)
    for user in (_ME, _OTHER):
        ensure_owner(made, owner_id=user, email=f"{user}@example.test")
    yield made
    made.dispose()


def _browser(
    engine: Engine, *, on: bool = True, user: str = _ME, mail: _Mail | None = None
) -> TestClient:
    app = _app(on=on)
    app.state.rls_engine = engine  # no lifespan
    app.state.stripe_gateway = _NoStripe()
    app.state.embedded_connectors = mail
    return TestClient(app, headers={"Authorization": f"Bearer {user}"})


def _write(engine: Engine, stmt: Any) -> None:  # noqa: ANN401 - a statement
    with engine.begin() as conn:
        conn.execute(stmt)


def _rows(engine: Engine, table: Any) -> list[dict[str, Any]]:  # noqa: ANN401 - a Table
    with engine.begin() as conn:
        return [dict(r) for r in conn.execute(select(table)).mappings()]


def _pack(
    engine: Engine,
    pack_id: str = "lot",
    *,
    left: int = 700,
    total: int = 1000,
    at: datetime = _NOW,
    user: str = _ME,
) -> None:
    _write(
        engine,
        insert(payg_grants).values(
            id=pack_id,
            user_id=user,
            credits_total=total,
            credits_remaining=left,
            granted_at=at,
            expires_at=at + timedelta(days=365),
            source_billing_key=f"pi_{pack_id}",
        ),
    )


def _balance(engine: Engine, amount: int, *, user: str = _ME) -> None:
    _write(engine, credits.delete().where(credits.c.user_id == user))
    _write(engine, insert(credits).values(user_id=user, balance=amount))


def _plan(
    engine: Engine,
    *,
    code: str = "plus",
    left: int = 2000,
    paid: datetime = _NOW,
    period: tuple[datetime, datetime] | None = (_NOW, _NOW + timedelta(days=30)),
) -> None:
    """A paid plan as the webhooks leave it, with ``left`` of its credits unused."""
    _balance(engine, left)
    start, end = period or (None, None)
    _write(engine, subscription.delete().where(subscription.c.user_id == _ME))
    _write(
        engine,
        insert(subscription).values(
            user_id=_ME,
            plan_code=code,
            status="active",
            stripe_subscription_id="sub_1",
            current_period_start=start,
            current_period_end=end,
            auto_topup_enabled=True,
        ),
    )
    _write(
        engine,
        insert(credit_transactions).values(
            id=f"tx_{paid:%d%H}",
            user_id=_ME,
            delta=2000,
            reason="subscription_renewal",
            billing_key=f"in_{paid:%d%H}",
            created_at=paid,
        ),
    )


def _only(engine: Engine, *, now: datetime = _NOW) -> Purchase:
    (purchase,) = purchases(engine, user_id=_ME, now=now)
    return purchase


# --- what is listed and what it gives back --------------------------------------


def test_a_pack_gives_back_its_unused_credits(engine: Engine) -> None:
    _pack(engine, left=700, total=1000)

    pack = _only(engine)

    assert (pack.kind, pack.product, pack.price_credits, pack.refund_cents) == (
        "pack",
        "10",
        1000,
        700,
    )


@pytest.mark.parametrize(
    ("days", "left", "cents"),
    [
        (3, 1000, 750),  # the example in the terms: half the credits are used, half is paid back
        (3, 2000, 1350),  # 27 of the 30 days are left, less than all of the credits
        (0, 2000, 1500),
        (0, 1999, 1500),  # 1499.25 cents: rounded up for the person
        (13, 0, 0),
        (2, 2600, 1400),  # more credits than the plan gives never raise the refund
    ],
)
def test_a_plan_gives_back_the_smaller_unused_part(
    engine: Engine, days: int, left: int, cents: int
) -> None:
    _plan(engine, left=left)
    # Almost a day further: that day is not over, so it is not used yet.
    now = _NOW + timedelta(days=days, hours=23)

    plan = _only(engine, now=now)

    assert (plan.kind, plan.product, plan.price_credits) == ("plan", "plus", 1500)
    assert plan.refund_cents == cents


@pytest.mark.parametrize(
    "period",
    [None, (_NOW - timedelta(days=30), _NOW)],
    ids=["not stored yet", "of the payment before"],
)
def test_a_period_that_is_not_known_costs_the_person_nothing(
    engine: Engine, period: tuple[datetime, datetime] | None
) -> None:
    _plan(engine, left=1000, period=period)

    assert _only(engine, now=_NOW + timedelta(hours=1)).refund_cents == 750


def test_the_time_to_withdraw_ends_with_the_14th_day_anywhere(engine: Engine) -> None:
    _pack(engine, at=datetime(2026, 12, 1, 18, 0, tzinfo=UTC))
    # In UTC the 14th day is the 15th; bought on the 2nd somewhere else, it is the 16th.
    last = datetime(2026, 12, 16, 23, 59, 59, tzinfo=UTC)

    assert _only(engine, now=last).withdraw_until == datetime(2026, 12, 17, tzinfo=UTC)
    assert purchases(engine, user_id=_ME, now=last + timedelta(seconds=1)) == []
    assert withdraw(engine, user_id=_ME, purchase_id="lot", now=last + timedelta(seconds=1)) is None
    assert _rows(engine, purchase_withdrawals) == []


def test_of_two_plan_payments_only_the_newest_is_listed(engine: Engine) -> None:
    _plan(engine, paid=_NOW - timedelta(days=5))
    _plan(engine, code="pro", left=6000)

    assert (_only(engine).product, _only(engine).billing_key) == ("pro", "in_2012")


def test_a_plan_that_has_ended_is_not_listed(engine: Engine) -> None:
    _plan(engine)
    _write(engine, update(subscription).values(plan_code="free"))

    assert purchases(engine, user_id=_ME, now=_NOW) == []


# --- what a withdrawal does -------------------------------------------------------


def test_a_withdrawal_from_a_pack_is_stored_once_and_takes_its_credits(engine: Engine) -> None:
    _pack(engine, left=700)
    _pack(engine, "kept", left=500, total=500)
    _balance(engine, 40)

    first = withdraw(engine, user_id=_ME, purchase_id="lot", now=_NOW)
    again = withdraw(engine, user_id=_ME, purchase_id="lot", now=_NOW + timedelta(days=60))

    assert first is not None
    assert again == (first[0], False), "a second request changes nothing, also much later"
    assert first[1] is True
    (row,) = _rows(engine, purchase_withdrawals)
    assert (row["purchase_id"], row["user_id"], row["billing_key"], row["refund_cents"]) == (
        "lot",
        _ME,
        "pi_lot",
        700,
    )
    assert row["refunded_at"] is None
    lots = {r["id"]: r["credits_remaining"] for r in _rows(engine, payg_grants)}
    assert lots == {"lot": 0, "kept": 500}
    assert [r["balance"] for r in _rows(engine, credits)] == [40]
    assert [(r["delta"], r["reason"]) for r in _rows(engine, credit_transactions)] == [
        (-700, "purchase_withdrawal")
    ]
    assert [r["action"] for r in _rows(engine, audit_log)] == ["billing.withdraw"]


def test_a_withdrawal_from_a_plan_leaves_what_free_gives_and_stops_top_ups(engine: Engine) -> None:
    _plan(engine, left=1000)

    done = withdraw(engine, user_id=_ME, purchase_id="tx_2012", now=_NOW)

    assert done is not None
    assert done[0].refund_cents == 750
    assert [r["balance"] for r in _rows(engine, credits)] == [300]
    assert [r["delta"] for r in _rows(engine, credit_transactions)] == [2000, -700]
    (sub,) = _rows(engine, subscription)
    assert not sub["auto_topup_enabled"]
    assert sub["plan_code"] == "plus", "the plan itself ends at Stripe"
    assert _only(engine).requested_at == _NOW


def test_a_used_up_pack_can_be_withdrawn_from_without_a_ledger_row(engine: Engine) -> None:
    _pack(engine, left=0)

    done = withdraw(engine, user_id=_ME, purchase_id="lot", now=_NOW)

    assert done is not None
    assert done[0].refund_cents == 0
    assert _rows(engine, credit_transactions) == []


def test_the_credits_of_a_withdrawal_are_not_spending(engine: Engine) -> None:
    now = datetime.now(UTC)
    _pack(engine, left=700, at=now)
    assert withdraw(engine, user_id=_ME, purchase_id="lot", now=now) is not None

    assert _rows(engine, credit_transactions)
    assert month_usage(engine, user_id=_ME, now=datetime.now(UTC)).spent == ()


def test_the_log_names_the_payment_to_refund(engine: Engine) -> None:
    _pack(engine)
    seen: list[Any] = []
    sink = logger.add(lambda m: seen.append(m.record), level="WARNING")
    try:
        withdraw(engine, user_id=_ME, purchase_id="lot", now=_NOW)
        withdraw(engine, user_id=_ME, purchase_id="lot", now=_NOW)
    finally:
        logger.remove(sink)

    (record,) = [r for r in seen if "withdrew" in r["message"]]
    assert record["extra"]["billing_key"] == "pi_lot"
    assert record["extra"]["refund_cents"] == 700


# --- the routes ---------------------------------------------------------------------


def test_switched_off_there_is_nothing_to_see_or_to_do(engine: Engine) -> None:
    _pack(engine, at=datetime.now(UTC))
    off = _browser(engine, on=False)

    assert APIConfig().withdrawals_enabled is False
    assert off.get("/v1/billing/config").json()["withdrawals_enabled"] is False
    assert off.get(_LIST).status_code == 404
    assert off.post(f"{_LIST}/lot/withdraw").status_code == 404
    assert _rows(engine, purchase_withdrawals) == []


def test_without_billing_there_is_nothing_either(engine: Engine) -> None:
    browser = _browser(engine)
    browser.app.state.stripe_gateway = None  # type: ignore[attr-defined]

    assert browser.get(_LIST).status_code == 404


def test_a_person_withdraws_and_gets_an_email_once(engine: Engine) -> None:
    _pack(engine, at=datetime.now(UTC))
    mail = _Mail()
    browser = _browser(engine, mail=mail)
    assert browser.get("/v1/billing/config").json()["withdrawals_enabled"] is True
    (listed,) = browser.get(_LIST).json()["purchases"]
    assert (listed["id"], listed["refund_cents"], listed["requested_at"]) == ("lot", 700, None)

    first = browser.post(f"{_LIST}/lot/withdraw").json()
    second = browser.post(f"{_LIST}/lot/withdraw").json()

    assert first["emailed"] is True
    assert second["emailed"] is None  # only the first request knows
    assert first["purchase"] == second["purchase"]
    assert first["purchase"]["requested_at"] is not None
    ((to, _subject, text),) = mail.sent
    assert to == f"{_ME}@example.test"
    assert "$7.00" in text
    assert browser.get(_LIST).json()["purchases"] == [first["purchase"]]


@pytest.mark.parametrize("mail", [None, _Mail(fails=True)], ids=["no channel", "refused"])
def test_without_an_email_the_withdrawal_still_stands(engine: Engine, mail: _Mail | None) -> None:
    _pack(engine, at=datetime.now(UTC))

    answer = _browser(engine, mail=mail).post(f"{_LIST}/lot/withdraw")

    assert answer.status_code == 200
    assert answer.json()["emailed"] is False
    assert len(_rows(engine, purchase_withdrawals)) == 1


def test_no_email_goes_to_an_address_that_is_not_real(engine: Engine) -> None:
    from persona_api.db.models import users

    _write(engine, update(users).where(users.c.id == _ME).values(email=f"{_ME}@users.noreply"))
    _pack(engine, at=datetime.now(UTC))
    mail = _Mail()

    assert _browser(engine, mail=mail).post(f"{_LIST}/lot/withdraw").json()["emailed"] is False
    assert mail.sent == []


def test_nobody_sees_or_touches_the_purchase_of_somebody_else(engine: Engine) -> None:
    _pack(engine, "theirs", at=datetime.now(UTC), user=_OTHER)
    mine = _browser(engine)

    assert mine.get(_LIST).json() == {"purchases": []}
    assert mine.post(f"{_LIST}/theirs/withdraw").status_code == 404
    assert mine.post(f"{_LIST}/nothing/withdraw").status_code == 404
    assert _rows(engine, purchase_withdrawals) == []
    assert [r["credits_remaining"] for r in _rows(engine, payg_grants)] == [700]


def test_the_confirmation_says_what_when_and_how_much() -> None:
    plan = Purchase(
        id="tx_1",
        kind="plan",
        product="plus",
        billing_key="in_1",
        purchased_at=_NOW - timedelta(days=3),
        price_credits=1500,
        unused_credits=1000,
        refund_cents=750,
        requested_at=_NOW,
    )

    text = confirmation_text(plan)

    for part in ("the Plus plan", "17 December 2026", "20 December 2026 at 12:00 UTC", "$7.50"):
        assert part in text
    assert "in_1" not in text, "the number at Stripe is for the operator"

    nothing = confirmation_text(replace(plan, unused_credits=0, refund_cents=0))
    assert "nothing to refund" in nothing
    assert "within 14 days" not in nothing
