"""Credits paid for by a customer that was replaced meanwhile reach their buyer (R9-453).

A customer deleted at Stripe is replaced on the user's row. A pack or top-up payment made
before that can be delivered after it, naming a customer no row holds: it was answered 200 and
the paid credits were never granted. The payment's stamp alone does not decide who gets them:
the user's customer of today must carry our own record that it replaced this very customer.
Without that nothing is granted and an ERROR names the event.

No Stripe and no DB. Exactly once is the ledger's (keyed on the payment, as before) and is
proven in ``tests/integration/test_stripe_webhook_handlers.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
import stripe
from loguru import logger as _loguru_logger
from persona_api.billing import StripeGateway, WebhookContext, handlers
from persona_api.billing.events import build_event_dispatcher
from persona_api.config import APIConfig, Edition

if TYPE_CHECKING:
    from collections.abc import Iterator

_OURS = {"user_id": "u1", "replaces": "cus_old"}
_PACK: dict[str, Any] = {
    "id": "pi_1",
    "object": "payment_intent",
    "customer": "cus_old",
    "currency": "usd",
    "amount_received": 1000,
    "metadata": {"user_id": "u1", "payg_credits": "1000"},
}
_TOPUP: dict[str, Any] = {
    "id": "in_1",
    "object": "invoice",
    "customer": "cus_old",
    "currency": "usd",
    "status": "paid",
    "subtotal": 1000,
    "amount_remaining": 0,
    "metadata": {"user_id": "u1", "payg_credits": "1000", "source": "auto_topup"},
}
_PAID = [
    pytest.param("payment_intent.succeeded", _PACK, id="pack"),
    pytest.param("invoice.paid", _TOPUP, id="top-up"),
]


@pytest.fixture(autouse=True)
def _rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``u1`` holds ``cus_new``; no row names ``cus_old`` any more."""
    monkeypatch.setattr(
        handlers.subscription_service,
        "resolve_user_by_customer",
        lambda _engine, *, stripe_customer_id: "u1" if stripe_customer_id == "cus_new" else None,
    )
    monkeypatch.setattr(
        handlers.subscription_service,
        "get_subscription",
        lambda _engine, *, user_id: {"stripe_customer_id": "cus_new"} if user_id == "u1" else None,
    )


@pytest.fixture
def errors() -> Iterator[list[dict[str, Any]]]:
    captured: list[dict[str, Any]] = []
    sink_id = _loguru_logger.add(
        lambda m: captured.append(dict(m.record["extra"])),
        level="ERROR",
        filter=lambda record: record["extra"].get("component") == "api.billing.handlers",
    )
    yield captured
    _loguru_logger.remove(sink_id)


def _deliver(
    event_type: str, obj: dict[str, Any], *, retrieve: object, stripe_client: bool = True
) -> list[dict[str, Any]]:
    """The lots granted when ``obj`` arrives and Stripe answers customers with ``retrieve``."""
    lots: list[dict[str, Any]] = []
    context = WebhookContext(
        rls_engine=MagicMock(),
        admin_engine=MagicMock(),
        credits_policy=SimpleNamespace(grant_payg_lot_idempotent=lambda **kw: lots.append(kw)),  # type: ignore[arg-type]
        config=APIConfig(
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
            edition=Edition.cloud,
        ),
        stripe_client=SimpleNamespace(customers=SimpleNamespace(retrieve=retrieve))
        if stripe_client
        else None,
    )
    event = stripe.Event.construct_from(
        {"id": "evt_1", "object": "event", "type": event_type, "data": {"object": obj}}, "sk_test_x"
    )
    assert build_event_dispatcher().dispatch(event, context)
    return lots


def _customer(metadata: dict[str, str]) -> object:
    """Stripe's own Customer object, as the SDK returns it."""
    return lambda customer_id: stripe.Customer.construct_from(
        {"id": customer_id, "object": "customer", "metadata": metadata}, "sk_test_x"
    )


@pytest.mark.parametrize(("event_type", "obj"), _PAID)
def test_the_buyer_gets_the_credits(
    errors: list[dict[str, Any]], event_type: str, obj: dict[str, Any]
) -> None:
    (lot,) = _deliver(event_type, obj, retrieve=_customer(_OURS))

    assert lot["user_id"] == "u1"
    assert lot["credit_amount"] == 1000
    assert lot["source_billing_key"] == obj["id"]
    assert errors == []


@pytest.mark.parametrize(("event_type", "obj"), _PAID)
@pytest.mark.parametrize(
    "metadata",
    [
        pytest.param({"user_id": "u1"}, id="replaced-nobody"),
        pytest.param({"user_id": "u1", "replaces": "cus_other"}, id="replaced-another"),
        pytest.param({"user_id": "u2", "replaces": "cus_old"}, id="another-users"),
    ],
)
def test_without_our_record_nothing_is_granted_and_an_error_names_the_event(
    errors: list[dict[str, Any]], event_type: str, obj: dict[str, Any], metadata: dict[str, str]
) -> None:
    assert _deliver(event_type, obj, retrieve=_customer(metadata)) == []

    (extra,) = errors
    # The event only: no user, customer or amount in the record.
    shown = {k: v for k, v in extra.items() if k != "component" and not k.startswith("_")}
    assert shown == {"event_id": "evt_1"}


@pytest.mark.parametrize(
    "stamp",
    [{"payg_credits": "1000"}, {"payg_credits": "1000", "user_id": "u_gone"}],
    ids=["no-user-stamped", "user-without-a-row"],
)
def test_a_payment_without_a_known_user_grants_nothing(
    errors: list[dict[str, Any]], stamp: dict[str, str]
) -> None:
    retrieve = MagicMock()

    assert (
        _deliver("payment_intent.succeeded", {**_PACK, "metadata": stamp}, retrieve=retrieve) == []
    )

    retrieve.assert_not_called()
    assert len(errors) == 1


def test_without_a_stripe_client_nothing_is_granted(errors: list[dict[str, Any]]) -> None:
    lots = _deliver("payment_intent.succeeded", _PACK, retrieve=None, stripe_client=False)

    assert lots == []
    assert len(errors) == 1


@pytest.mark.parametrize(("event_type", "obj"), _PAID)
def test_a_payment_stamped_for_another_user_is_refused_with_an_error(
    errors: list[dict[str, Any]], event_type: str, obj: dict[str, Any]
) -> None:
    """The customer is u1's and the stamp says u2: refused as before, and never in silence."""
    stamped = {**obj, "customer": "cus_new", "metadata": {**obj["metadata"], "user_id": "u2"}}

    assert _deliver(event_type, stamped, retrieve=None) == []

    (extra,) = errors
    shown = {k: v for k, v in extra.items() if k != "component" and not k.startswith("_")}
    assert shown == {"event_id": "evt_1"}


@pytest.mark.parametrize(("event_type", "obj"), _PAID)
def test_a_customer_replaced_during_the_grant_still_gets_the_credits(
    monkeypatch: pytest.MonkeyPatch, event_type: str, obj: dict[str, Any]
) -> None:
    """The first look finds the user; a second one, after the replacement, would not."""
    answers = iter(["u1"])
    monkeypatch.setattr(
        handlers.subscription_service,
        "resolve_user_by_customer",
        lambda _engine, *, stripe_customer_id: next(answers, None),  # noqa: ARG005
    )

    (lot,) = _deliver(event_type, obj, retrieve=None)

    assert lot["user_id"] == "u1"


def test_a_stripe_failure_raises_so_the_event_comes_again() -> None:
    with pytest.raises(RuntimeError):
        _deliver(
            "payment_intent.succeeded",
            _PACK,
            retrieve=MagicMock(side_effect=RuntimeError("stripe is down")),
        )


def test_the_known_customer_path_asks_stripe_nothing() -> None:
    retrieve = MagicMock()

    (lot,) = _deliver(
        "payment_intent.succeeded", {**_PACK, "customer": "cus_new"}, retrieve=retrieve
    )

    assert lot["user_id"] == "u1"
    retrieve.assert_not_called()


def test_a_replacement_carries_the_record_the_grant_looks_for() -> None:
    client = MagicMock()
    gateway = StripeGateway(secret_key="sk_test_x", publishable_key="pk", webhook_secret="wh")
    gateway._client = client  # noqa: SLF001 (no network)

    gateway.create_customer(user_id="u1", email=None, replaces="cus_old")

    assert client.customers.create.call_args.kwargs["params"]["metadata"] == _OURS
