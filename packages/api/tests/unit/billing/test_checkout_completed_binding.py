"""What ``checkout.session.completed`` may write to the subscription row (R9-349 review).

Two faults on the bind path:

* A pack checkout (``mode=payment``) completes here too and carries no subscription. It
  used to bind ``""`` and ``active``, erasing a subscriber's id and turning ``past_due``
  into ``active``. It now returns before any write; its credits ride
  ``payment_intent.succeeded``, never this path.
* A subscribe checkout that binds over a DIFFERENT subscription id that is still live
  means a second subscription got through, and the first may still bill. The handler
  logs an ERROR with both ids for alerting, then binds as before. It cancels nothing.

No DB and no Stripe: the store calls are monkeypatched and the event is built locally.
"""

# ruff: noqa: ANN401
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
import stripe
from loguru import logger as _loguru_logger
from persona_api.billing import WebhookContext, handlers
from persona_api.config import APIConfig, Edition

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Store:
    """The caller's stored row, and every bind the handler asked for."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.reads = 0
        self.binds: list[dict[str, Any]] = []

    def get_subscription(self, _engine: object, *, user_id: str) -> dict[str, Any] | None:
        assert user_id == "u1"
        self.reads += 1
        return self.row

    def bind_subscription(self, _engine: object, **kwargs: Any) -> None:
        self.binds.append(kwargs)


@pytest.fixture
def errors() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Every ERROR the webhook handlers log, as ``(message, extra)``."""
    captured: list[tuple[str, dict[str, Any]]] = []
    sink_id = _loguru_logger.add(
        lambda m: captured.append((m.record["message"], dict(m.record["extra"]))),
        level="ERROR",
        filter=lambda record: record["extra"].get("component") == "api.billing.handlers",
    )
    yield captured
    _loguru_logger.remove(sink_id)


def _deliver(
    monkeypatch: pytest.MonkeyPatch, session: dict[str, Any], row: dict[str, Any] | None
) -> _Store:
    store = _Store(row)
    service = handlers.subscription_service
    monkeypatch.setattr(
        service,
        "resolve_user_by_customer",
        lambda _engine, *, stripe_customer_id: "u1" if stripe_customer_id == "cus_1" else None,
    )
    monkeypatch.setattr(service, "get_subscription", store.get_subscription)
    monkeypatch.setattr(service, "bind_subscription", store.bind_subscription)
    context = WebhookContext(
        rls_engine=MagicMock(),
        admin_engine=MagicMock(),
        credits_policy=MagicMock(),
        config=APIConfig(
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
            edition=Edition.cloud,
            billing_stripe_enabled=True,
            stripe_secret_key="sk_test_x",
            stripe_webhook_secret="whsec_x",
        ),
    )
    event = stripe.Event.construct_from(
        {
            "id": "evt_1",
            "object": "event",
            "type": "checkout.session.completed",
            "data": {"object": session},
        },
        "sk_test_x",
    )
    handlers.handle_checkout_completed(event, context)
    return store


def _row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "user_id": "u1",
        "plan_code": "plus",
        "status": "past_due",
        "stripe_customer_id": "cus_1",
        "stripe_subscription_id": "sub_old",
    }
    base.update(overrides)
    return base


_PACK_SESSION = {
    "object": "checkout.session",
    "mode": "payment",
    "customer": "cus_1",
    "subscription": None,
    "payment_intent": "pi_pack_1",
    "metadata": {"user_id": "u1", "payg_credits": "500"},
}


def _sub_session(subscription_id: str) -> dict[str, Any]:
    return {
        "object": "checkout.session",
        "mode": "subscription",
        "customer": "cus_1",
        "subscription": subscription_id,
        "metadata": {"user_id": "u1"},
    }


def test_a_pack_session_writes_nothing_to_the_subscription_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subscriber's id and past_due status survive a pack purchase."""
    store = _deliver(monkeypatch, _PACK_SESSION, _row())

    assert store.binds == []
    assert store.reads == 0


def test_a_subscribe_session_still_binds(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _deliver(monkeypatch, _sub_session("sub_new"), _row(stripe_subscription_id=None))

    assert store.binds == [
        {"user_id": "u1", "stripe_subscription_id": "sub_new", "status": "active"}
    ]


def test_binding_over_a_different_live_subscription_logs_an_error(
    monkeypatch: pytest.MonkeyPatch, errors: list[tuple[str, dict[str, Any]]]
) -> None:
    store = _deliver(monkeypatch, _sub_session("sub_new"), _row(status="active"))

    ((message, extra),) = errors
    assert "second subscription" in message
    assert extra["user_id"] == "u1"
    assert extra["stored_subscription_id"] == "sub_old"
    assert extra["new_subscription_id"] == "sub_new"
    # Flagged, not acted on: the bind goes ahead and nothing is cancelled.
    assert store.binds[0]["stripe_subscription_id"] == "sub_new"


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(_row(stripe_subscription_id="sub_new", status="active"), id="redelivery"),
        pytest.param(_row(stripe_subscription_id=None, plan_code="free"), id="first-bind"),
        pytest.param(_row(status="canceled"), id="stored-one-ended"),
        pytest.param(None, id="no-row"),
    ],
)
def test_an_ordinary_bind_logs_no_error(
    monkeypatch: pytest.MonkeyPatch,
    errors: list[tuple[str, dict[str, Any]]],
    row: dict[str, Any] | None,
) -> None:
    store = _deliver(monkeypatch, _sub_session("sub_new"), row)

    assert errors == []
    assert len(store.binds) == 1
