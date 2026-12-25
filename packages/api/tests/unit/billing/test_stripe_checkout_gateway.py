"""StripeGateway checkout / portal / customer param wiring (Spec M4, T2b).

No network: the underlying ``StripeClient`` is replaced with a mock so we can assert
the EXACT params the gateway sends — Stripe Tax on, subscription mode, the price/customer,
and the customer-create idempotency key. (The route-level behaviour is covered by the
integration test with a fake gateway.)
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from persona_api.billing import StripeGateway
from persona_api.billing.consent import ImmediateStartConsent

#: The buyer's request for an immediate start (ruling 7); its own file pins the metadata.
_CONSENT = ImmediateStartConsent(given_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC))
_CONSENT_META = _CONSENT.as_metadata()


def _gateway_with_mock_client() -> StripeGateway:
    gateway = StripeGateway(
        secret_key="sk_test_x", publishable_key="pk_test_x", webhook_secret="wh"
    )
    gateway._client = MagicMock()  # noqa: SLF001 — inject a mock so no network fires
    return gateway


def test_subscription_checkout_enables_stripe_tax_in_subscription_mode() -> None:
    gateway = _gateway_with_mock_client()
    session = MagicMock()
    session.url = "https://checkout.stripe/session_1"
    gateway._client.checkout.sessions.create.return_value = session  # noqa: SLF001

    url = gateway.create_subscription_checkout(
        customer_id="cus_1",
        price_id="price_plus",
        success_url="s_url",
        cancel_url="c_url",
        user_id="u1",
        consent=_CONSENT,
    )

    assert url == "https://checkout.stripe/session_1"
    params = gateway._client.checkout.sessions.create.call_args.kwargs["params"]  # noqa: SLF001
    assert params["mode"] == "subscription"
    assert params["automatic_tax"] == {"enabled": True}  # Stripe Tax on (D-M4-3)
    # R9-139: tax needs an address; Checkout must collect it and save it back.
    assert params["billing_address_collection"] == "required"
    assert params["customer_update"] == {"address": "auto", "name": "auto"}
    assert params["customer"] == "cus_1"
    assert params["line_items"] == [{"price": "price_plus", "quantity": 1}]
    assert params["success_url"] == "s_url"
    assert params["cancel_url"] == "c_url"
    # T3b tripwire: user_id stamped on the session AND the subscription metadata.
    assert params["metadata"] == {"user_id": "u1", **_CONSENT_META}
    assert params["subscription_data"]["metadata"] == {"user_id": "u1", **_CONSENT_META}


def test_create_customer_is_idempotent_on_the_user() -> None:
    gateway = _gateway_with_mock_client()
    customer = MagicMock()
    customer.id = "cus_9"
    gateway._client.customers.create.return_value = customer  # noqa: SLF001

    customer_id = gateway.create_customer(user_id="u9", email="u9@x.test")

    assert customer_id == "cus_9"
    call = gateway._client.customers.create.call_args.kwargs  # noqa: SLF001
    assert call["options"]["idempotency_key"] == "customer:u9"  # no duplicate customers
    assert call["params"]["metadata"] == {"user_id": "u9"}
    assert call["params"]["email"] == "u9@x.test"


def test_payg_checkout_is_payment_mode_with_saved_card_and_stamped_credits() -> None:
    gateway = _gateway_with_mock_client()
    session = MagicMock()
    session.url = "https://checkout.stripe/payg_1"
    gateway._client.checkout.sessions.create.return_value = session  # noqa: SLF001

    url = gateway.create_payg_checkout(
        customer_id="cus_1",
        price_id="price_pack_5",
        credit_amount=500,
        user_id="u1",
        success_url="s_url",
        cancel_url="c_url",
        consent=_CONSENT,
    )

    assert url == "https://checkout.stripe/payg_1"
    params = gateway._client.checkout.sessions.create.call_args.kwargs["params"]  # noqa: SLF001
    assert params["mode"] == "payment"  # one-time (not subscription)
    assert params["automatic_tax"] == {"enabled": True}
    assert params["line_items"] == [{"price": "price_pack_5", "quantity": 1}]
    # setup_future_usage is VALID in payment mode → the card is saved (Pro auto-top-up).
    assert params["payment_intent_data"]["setup_future_usage"] == "off_session"
    # The exact (tax-free) credits + user are stamped on session AND payment_intent.
    meta = {"user_id": "u1", "payg_credits": "500", **_CONSENT_META}
    assert params["metadata"] == meta
    assert params["payment_intent_data"]["metadata"] == meta


def test_portal_session_returns_url_with_customer_and_return_url() -> None:
    gateway = _gateway_with_mock_client()
    session = MagicMock()
    session.url = "https://portal.stripe/session_1"
    gateway._client.billing_portal.sessions.create.return_value = session  # noqa: SLF001

    url = gateway.create_portal_session(customer_id="cus_1", return_url="r_url")

    assert url == "https://portal.stripe/session_1"
    params = gateway._client.billing_portal.sessions.create.call_args.kwargs["params"]  # noqa: SLF001
    assert params == {"customer": "cus_1", "return_url": "r_url"}


def test_payg_checkout_collects_the_address_stripe_tax_needs() -> None:
    """The pack purchase is a first purchase for most customers, so the Customer has no
    address yet, and Stripe refuses automatic tax without one (R9-139). The same two
    parameters must ride on the payment-mode session as on the subscription one."""
    gateway = _gateway_with_mock_client()
    session = MagicMock()
    session.url = "https://checkout.stripe/session_2"
    gateway._client.checkout.sessions.create.return_value = session  # noqa: SLF001

    gateway.create_payg_checkout(
        customer_id="cus_1",
        price_id="price_pack",
        user_id="u1",
        credit_amount=1000,
        success_url="s_url",
        cancel_url="c_url",
        consent=_CONSENT,
    )

    params = gateway._client.checkout.sessions.create.call_args.kwargs["params"]  # noqa: SLF001
    assert params["mode"] == "payment"
    assert params["automatic_tax"] == {"enabled": True}
    assert params["billing_address_collection"] == "required"
    assert params["customer_update"] == {"address": "auto", "name": "auto"}


def test_payg_checkout_turns_adaptive_pricing_off() -> None:
    """A pack is always paid in USD: the webhook grants only a USD payment, so a buyer
    shown a localized price in NOK or EUR would pay and be refused. Adaptive Pricing can
    be on in the dashboard, so the session opts out explicitly."""
    gateway = _gateway_with_mock_client()
    gateway._client.checkout.sessions.create.return_value = MagicMock(url="u")  # noqa: SLF001

    gateway.create_payg_checkout(
        customer_id="cus_1",
        price_id="price_pack",
        user_id="u1",
        credit_amount=1000,
        success_url="s_url",
        cancel_url="c_url",
        consent=_CONSENT,
    )

    params = gateway._client.checkout.sessions.create.call_args.kwargs["params"]  # noqa: SLF001
    assert params["adaptive_pricing"] == {"enabled": False}


def test_live_subscriptions_are_every_status_but_the_ended_ones() -> None:
    """R9-349: Stripe decides whether a second subscribe checkout would double-bill."""
    from types import SimpleNamespace

    gateway = _gateway_with_mock_client()
    listed = MagicMock()
    listed.auto_paging_iter.return_value = [
        SimpleNamespace(id=f"sub_{status}", status=status)
        for status in (
            "active",
            "trialing",
            "past_due",
            "unpaid",
            "paused",
            "incomplete",
            "canceled",
            "incomplete_expired",
        )
    ]
    gateway._client.subscriptions.list.return_value = listed  # noqa: SLF001

    live = gateway.list_live_subscription_ids(customer_id="cus_1")

    assert live == [
        "sub_active",
        "sub_trialing",
        "sub_past_due",
        "sub_unpaid",
        "sub_paused",
        "sub_incomplete",
    ]
    params = gateway._client.subscriptions.list.call_args.kwargs["params"]  # noqa: SLF001
    assert params["customer"] == "cus_1"
    assert params["status"] == "all"
