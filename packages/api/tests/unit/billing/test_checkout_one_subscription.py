"""A paid subscriber cannot start a second subscription through checkout (R9-349).

``POST /v1/billing/checkout`` used to open a new subscribe Checkout Session whatever the
caller already had. A Plus subscriber who picked Pro got a SECOND Stripe subscription on
the same customer; ``bind_subscription`` overwrote the stored id and the first one kept
billing with nothing in the app pointing at it.

The route now refuses a plan checkout with 409 while Stripe shows the caller a
subscription that can still bill, and says to manage or cancel it in Manage
subscription. Stripe decides, not the stored row: the row lags the webhooks (a race) and
can go stale (a lockout). The row-based rule (``has_live_subscription``) stays as the
Billing page's hint. Pack checkout is a one-off payment, never a subscription, so it is
unaffected.

No DB and no Stripe: the row is a dict, the store calls are monkeypatched, and the
gateway is a recording fake that holds what "Stripe" has and shows every session a
refused request would have opened.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from loguru import logger as _loguru_logger
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig, Edition
from persona_api.services import subscription_service

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from persona_api.billing.consent import ImmediateStartConsent

_DB = "postgresql+psycopg://super@localhost/persona_shell"
_APP_DB = "postgresql+psycopg://persona_app@localhost/persona_shell"


def _row(**overrides: object) -> dict[str, object]:
    """A ``subscription`` row as the store returns it; defaults are a never-subscribed user."""
    base: dict[str, object] = {
        "user_id": "u1",
        "plan_code": "free",
        # The table's server default: EVERY row starts 'active', subscriber or not.
        "status": "active",
        "stripe_customer_id": "cus_u1",
        "stripe_subscription_id": None,
        "cancel_at_period_end": False,
    }
    base.update(overrides)
    return base


# --- the predicate, per stored state ------------------------------------------------

_LIVE = [
    pytest.param(_row(plan_code="plus", stripe_subscription_id="sub_1"), id="plus-active-bound"),
    pytest.param(
        _row(plan_code="pro", status="trialing", stripe_subscription_id="sub_1"),
        id="pro-trialing",
    ),
    pytest.param(
        _row(plan_code="plus", status="past_due", stripe_subscription_id="sub_1"),
        id="past-due",
    ),
    pytest.param(
        _row(plan_code="plus", status="unpaid", stripe_subscription_id="sub_1"), id="unpaid"
    ),
    pytest.param(
        _row(plan_code="plus", stripe_subscription_id="sub_1", cancel_at_period_end=True),
        id="cancelling-at-period-end-but-still-active",
    ),
    # checkout.session.completed bound the id before customer.subscription.updated set
    # the plan: the row still says free, yet a subscription exists and bills.
    pytest.param(_row(stripe_subscription_id="sub_1"), id="bound-before-plan-lands"),
    # A status Stripe adds later, or an empty one, fails closed: never a second charge.
    pytest.param(
        _row(plan_code="plus", status="", stripe_subscription_id="sub_1"), id="empty-status"
    ),
]

#: A paid plan with no subscription id: a late ``customer.subscription.updated`` after
#: ``mark_canceled``, or the plan landing before the id. Not live for the page (the portal
#: has nothing to manage); Stripe still refuses a checkout if a subscription is there.
_STALE_PAID_PLAN = pytest.param(_row(plan_code="plus"), id="paid-plan-without-id")

_NOT_LIVE = [
    pytest.param(_row(), id="never-subscribed"),
    pytest.param(_row(stripe_customer_id=None), id="no-customer-yet"),
    # customer.subscription.deleted (mark_canceled): back to free, id cleared.
    pytest.param(_row(status="canceled"), id="cancelled-and-ended"),
    pytest.param(
        _row(plan_code="plus", status="canceled", stripe_subscription_id="sub_1"),
        id="canceled-status-with-stale-id",
    ),
    pytest.param(
        _row(plan_code="plus", status="incomplete_expired", stripe_subscription_id="sub_1"),
        id="incomplete-expired",
    ),
    _STALE_PAID_PLAN,
]


@pytest.mark.parametrize("row", _LIVE)
def test_a_live_paid_subscription_is_live(row: Mapping[str, object]) -> None:
    assert subscription_service.has_live_subscription(row) is True


@pytest.mark.parametrize("row", _NOT_LIVE)
def test_free_or_ended_is_not_live(row: Mapping[str, object]) -> None:
    assert subscription_service.has_live_subscription(row) is False


def test_no_row_is_not_live() -> None:
    assert subscription_service.has_live_subscription(None) is False


# --- the route ------------------------------------------------------------------------


class _RecordingGateway:
    """Records every session it is asked for; never reaches Stripe."""

    publishable_key = "pk_test"

    def __init__(self, stripe_live: list[str] | Exception) -> None:
        self.checkout_calls: list[dict[str, str]] = []
        self.payg_calls: list[dict[str, object]] = []
        self.list_calls: list[str] = []
        self._stripe_live = stripe_live

    def list_live_subscription_ids(self, *, customer_id: str) -> list[str]:
        self.list_calls.append(customer_id)
        if isinstance(self._stripe_live, Exception):
            raise self._stripe_live
        return list(self._stripe_live)

    def create_customer(self, *, user_id: str, email: str | None) -> str:  # noqa: ARG002
        return f"cus_{user_id}"

    def create_subscription_checkout(
        self,
        *,
        customer_id: str,
        price_id: str,
        success_url: str,
        cancel_url: str,
        user_id: str,
        consent: ImmediateStartConsent,
    ) -> str:
        self.checkout_calls.append(
            {
                "customer_id": customer_id,
                "price_id": price_id,
                "success_url": success_url,
                "cancel_url": cancel_url,
                "user_id": user_id,
                "consent_version": consent.version,
            }
        )
        return "https://checkout.stripe.test/session_abc"

    def create_payg_checkout(
        self,
        *,
        customer_id: str,
        price_id: str,
        credit_amount: int,
        user_id: str,
        success_url: str,
        cancel_url: str,
        consent: ImmediateStartConsent,
    ) -> str:
        self.payg_calls.append(
            {
                "consent_version": consent.version,
                "customer_id": customer_id,
                "price_id": price_id,
                "credit_amount": credit_amount,
                "user_id": user_id,
                "success_url": success_url,
                "cancel_url": cancel_url,
            }
        )
        return "https://checkout.stripe.test/payg_abc"


async def _verify(token: str) -> AuthenticatedUser:
    return AuthenticatedUser(id=token, email=None)


def _client(
    monkeypatch: pytest.MonkeyPatch,
    row: Mapping[str, object] | None,
    *,
    stripe_live: list[str] | Exception,
) -> tuple[TestClient, _RecordingGateway]:
    """Billing on, the caller's stored row fixed to ``row``, Stripe holding ``stripe_live``."""
    cfg = APIConfig(
        database_url=_DB,
        app_database_url=_APP_DB,
        edition=Edition.cloud,
        stripe_price_plus="price_plus_test",
        stripe_price_pro="price_pro_test",
        stripe_price_pack_5="price_pack_5_test",
        stripe_checkout_success_url="https://web/success",
        stripe_checkout_cancel_url="https://web/cancel",
    )

    def _stored_row(_engine: object, *, user_id: str) -> Mapping[str, object] | None:
        assert user_id == "u1"  # the caller's own row, never another tenant's
        return row

    monkeypatch.setattr(subscription_service, "get_subscription", _stored_row)
    monkeypatch.setattr(
        subscription_service,
        "resolve_stripe_customer",
        lambda _engine, *, user_id, email, gateway: f"cus_{user_id}",  # noqa: ARG005
    )
    gateway = _RecordingGateway(stripe_live)
    app = create_app(cfg)
    app.state.verify_token = _verify  # type: ignore[attr-defined]
    app.state.rls_engine = None
    app.state.stripe_gateway = gateway
    return TestClient(app), gateway


_AUTH = {"Authorization": "Bearer u1"}
_YES = {"immediate_start_consent": True}


@pytest.fixture
def route_warnings() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Every WARNING the billing routes log, as ``(message, extra)``."""
    captured: list[tuple[str, dict[str, Any]]] = []
    sink_id = _loguru_logger.add(
        lambda m: captured.append((m.record["message"], dict(m.record["extra"]))),
        level="WARNING",
        filter=lambda record: record["extra"].get("component") == "api.billing.routes",
    )
    yield captured
    _loguru_logger.remove(sink_id)


#: Every stored state that has a Stripe customer, so Stripe gets asked.
_WITH_CUSTOMER = [p for p in [*_LIVE, *_NOT_LIVE] if p.values[0]["stripe_customer_id"]]


@pytest.mark.parametrize("row", _WITH_CUSTOMER)
@pytest.mark.parametrize("plan", ["plus", "pro"])
def test_plan_checkout_is_refused_while_stripe_shows_a_live_subscription(
    monkeypatch: pytest.MonkeyPatch, row: Mapping[str, object], plan: str
) -> None:
    """Whatever the row says, including a free row the webhooks have not reached yet."""
    client, gateway = _client(monkeypatch, row, stripe_live=["sub_live"])

    resp = client.post("/v1/billing/checkout", headers=_AUTH, json={"plan_code": plan, **_YES})

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "manage or cancel it in Manage subscription" in detail
    assert gateway.list_calls == ["cus_u1"]
    # Refused BEFORE any session: no second subscription was opened.
    assert gateway.checkout_calls == []


@pytest.mark.parametrize("row", [p for p in _NOT_LIVE if p is not _STALE_PAID_PLAN])
def test_plan_checkout_proceeds_when_stripe_and_the_row_show_nothing_live(
    monkeypatch: pytest.MonkeyPatch,
    row: Mapping[str, object],
    route_warnings: list[tuple[str, dict[str, Any]]],
) -> None:
    client, gateway = _client(monkeypatch, row, stripe_live=[])

    resp = client.post("/v1/billing/checkout", headers=_AUTH, json={"plan_code": "plus", **_YES})

    assert resp.status_code == 200
    assert resp.json()["url"] == "https://checkout.stripe.test/session_abc"
    assert gateway.checkout_calls[0]["price_id"] == "price_plus_test"
    assert route_warnings == []


@pytest.mark.parametrize("row", [*_LIVE, _STALE_PAID_PLAN])
def test_a_stale_row_does_not_lock_the_user_out(
    monkeypatch: pytest.MonkeyPatch,
    row: Mapping[str, object],
    route_warnings: list[tuple[str, dict[str, Any]]],
) -> None:
    """The row claims a live subscription Stripe does not have: proceed, and say so."""
    client, gateway = _client(monkeypatch, row, stripe_live=[])

    resp = client.post("/v1/billing/checkout", headers=_AUTH, json={"plan_code": "pro", **_YES})

    assert resp.status_code == 200
    assert len(gateway.checkout_calls) == 1
    ((message, extra),) = route_warnings
    assert "stored row claims a live subscription" in message
    # Only the user id and the stored subscription id, nothing else about the customer.
    assert extra["user_id"] == "u1"
    assert extra["stored"] == (row.get("stripe_subscription_id") or "none")


@pytest.mark.parametrize(
    "row",
    [pytest.param(None, id="no-row-yet"), pytest.param(_row(stripe_customer_id=None), id="no-cus")],
)
def test_a_caller_without_a_customer_is_not_listed(
    monkeypatch: pytest.MonkeyPatch, row: Mapping[str, object] | None
) -> None:
    """No Stripe customer yet: nothing at Stripe can bill, so nothing is listed."""
    client, gateway = _client(monkeypatch, row, stripe_live=RuntimeError("must not be called"))

    resp = client.post("/v1/billing/checkout", headers=_AUTH, json={"plan_code": "plus", **_YES})

    assert resp.status_code == 200
    assert gateway.list_calls == []


def test_a_stripe_error_on_the_list_opens_no_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    client, gateway = _client(monkeypatch, _row(), stripe_live=RuntimeError("stripe is down"))

    resp = client.post("/v1/billing/checkout", headers=_AUTH, json={"plan_code": "plus", **_YES})

    assert resp.status_code == 502
    assert resp.json()["detail"] == "the payment provider is unavailable; nothing was charged"
    assert gateway.checkout_calls == []


def test_pack_checkout_is_unaffected_for_a_live_subscriber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pack is a one-off top-up, bought by subscribers too; it opens no subscription."""
    client, gateway = _client(
        monkeypatch,
        _row(plan_code="pro", stripe_subscription_id="sub_1"),
        stripe_live=["sub_1"],
    )

    resp = client.post("/v1/billing/checkout/pack", headers=_AUTH, json={"pack": "5", **_YES})

    assert resp.status_code == 200
    assert gateway.payg_calls[0]["price_id"] == "price_pack_5_test"
    assert gateway.list_calls == []


def test_the_consent_check_still_comes_first_for_a_live_subscriber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the immediate-start request the schema answers 422 before the 409 guard."""
    client, gateway = _client(
        monkeypatch,
        _row(plan_code="plus", stripe_subscription_id="sub_1"),
        stripe_live=["sub_1"],
    )

    resp = client.post("/v1/billing/checkout", headers=_AUTH, json={"plan_code": "pro"})

    assert resp.status_code == 422
    assert gateway.list_calls == []
    assert gateway.checkout_calls == []
