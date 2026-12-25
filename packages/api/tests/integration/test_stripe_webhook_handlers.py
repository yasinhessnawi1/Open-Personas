"""Subscription lifecycle handlers — the adversarial gate (Spec M4, T3b).

Real DB + real signed events + real handlers. Proves the money-correctness + security
invariants: ``invoice.paid`` resets the allowance EXACTLY once (a re-delivery after the
user spends does NOT re-inflate — the billing_key gate); cancel/past_due/subscribe apply
correctly; an unknown customer is a safe no-op; a metadata.user_id tripwire mismatch
refuses; writes are RLS-scoped to the resolved user (the admin engine does ONLY reads).

Wiring: ``rls_engine`` = a ``make_rls_engine`` persona_app engine (ContextVar-scoped, the
handler writes here); ``admin_engine`` = a separate superuser engine (the read-only
customer→user resolve); ``migrated_engine`` (superuser) seeds + asserts. What Stripe holds
is :class:`_FakeStripe`: the handlers store its answer, never the event's payload.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
import stripe
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.config import APIConfig, Edition
from persona_api.middleware.rls_context import make_rls_engine
from persona_api.services import subscription_service
from sqlalchemy import create_engine, event, text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_DB = "postgresql+psycopg://super@localhost/persona_shell"
_SECRET = "whsec_test_secret"
_CUS_A = "cus_A"
_PERIOD_START = 1_700_000_000
_PERIOD_END = 1_702_592_000


def _sign(payload: bytes) -> str:
    ts = int(time.time())
    digest = hmac.new(_SECRET.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def _event(event_type: str, obj: dict[str, Any], *, event_id: str = "evt_1") -> bytes:
    return json.dumps(
        {"id": event_id, "object": "event", "type": event_type, "data": {"object": obj}}
    ).encode()


def _invoice(
    *,
    invoice_id: str = "in_1",
    customer: str = _CUS_A,
    price: str = "price_plus_test",
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "id": invoice_id,
        "object": "invoice",
        "customer": customer,
        "lines": {"data": [{"price": {"id": price}}]},
    }
    if metadata is not None:
        obj["subscription_details"] = {"metadata": metadata}
    return obj


def _subscription(
    *,
    price: str = "price_plus_test",
    status: str = "active",
) -> dict[str, Any]:
    """A subscription in the shape of Stripe API 2025-03-31 and later (period on the item)."""
    return {
        "id": "sub_1",
        "object": "subscription",
        "customer": _CUS_A,
        "status": status,
        "created": 1,
        "cancel_at_period_end": False,
        "items": {
            "object": "list",
            "data": [
                {
                    "object": "subscription_item",
                    "price": {"id": price},
                    "current_period_start": _PERIOD_START,
                    "current_period_end": _PERIOD_END,
                }
            ],
        },
    }


class _FakeStripe:
    """The subscriptions Stripe holds for a customer; stands in for the SDK client."""

    def __init__(self, *held: dict[str, Any]) -> None:
        self._held = held
        self.subscriptions = SimpleNamespace(list=self._list)

    def _list(self, *, params: dict[str, Any]) -> Any:  # noqa: ANN401
        data = [s for s in self._held if s["customer"] == params["customer"]]
        return stripe.ListObject.construct_from(
            {"object": "list", "has_more": False, "data": data}, "sk_test_x"
        )


def _stripe_holds(client: TestClient, *subscriptions: dict[str, Any]) -> None:
    client.app.state.stripe_gateway._client = _FakeStripe(*subscriptions)  # type: ignore[attr-defined]  # noqa: SLF001


@pytest.fixture
def webhook(migrated_engine: Engine) -> Iterator[tuple[TestClient, Engine, list[str]]]:
    """A billing app wired for the webhook: (client, seed/assert engine, admin-SQL log)."""
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    rls_engine = make_rls_engine(app_url.replace("+asyncpg", "+psycopg"))
    admin_engine = create_engine(_admin_url())
    admin_sql: list[str] = []

    @event.listens_for(admin_engine, "before_cursor_execute")
    def _record(_conn: Any, _cursor: Any, statement: str, *_a: Any, **_k: Any) -> None:  # noqa: ANN401, ARG001
        admin_sql.append(statement)

    cfg = APIConfig(
        database_url=_DB,
        app_database_url=app_url,
        edition=Edition.cloud,
        billing_stripe_enabled=True,
        stripe_secret_key="sk_test_x",
        stripe_webhook_secret=_SECRET,
        stripe_price_plus="price_plus_test",
        stripe_price_pro="price_pro_test",
    )
    app = create_app(cfg)
    app.state.rls_engine = rls_engine
    app.state.admin_engine = admin_engine
    client = TestClient(app)
    _stripe_holds(client)  # nothing, until a test says otherwise; never the network
    yield client, migrated_engine, admin_sql
    rls_engine.dispose()
    admin_engine.dispose()


def _admin_url() -> str:
    url = os.environ["DATABASE_URL"]
    return url.replace("+asyncpg", "+psycopg")


def _seed(engine: Engine, uid: str, customer_id: str, *, balance: int = 300) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, :e) ON CONFLICT DO NOTHING"),
            {"u": uid, "e": f"{uid}@x.test"},
        )
        conn.execute(
            text(
                "INSERT INTO subscription (user_id, stripe_customer_id) VALUES (:u, :c) "
                "ON CONFLICT (user_id) DO UPDATE SET stripe_customer_id = :c"
            ),
            {"u": uid, "c": customer_id},
        )
        conn.execute(
            text(
                "INSERT INTO credits (user_id, balance) VALUES (:u, :b) "
                "ON CONFLICT (user_id) DO UPDATE SET balance = :b"
            ),
            {"u": uid, "b": balance},
        )


def _balance(engine: Engine, uid: str) -> int:
    with engine.begin() as conn:
        return int(
            conn.execute(
                text("SELECT balance FROM credits WHERE user_id = :u"), {"u": uid}
            ).scalar_one()
        )


def _sub_row(engine: Engine, uid: str) -> dict[str, Any]:
    with engine.begin() as conn:
        return dict(
            conn.execute(text("SELECT * FROM subscription WHERE user_id = :u"), {"u": uid})
            .mappings()
            .one()
        )


def _post(client: TestClient, payload: bytes) -> object:
    return client.post(
        "/v1/billing/webhook", content=payload, headers={"Stripe-Signature": _sign(payload)}
    )


# --- the load-bearing money tests --------------------------------------------


def test_invoice_paid_resets_allowance_exactly_once_on_5x_redelivery(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)
    payload = _event("invoice.paid", _invoice(invoice_id="in_1"), event_id="evt_1")

    for _ in range(5):
        assert _post(client, payload).status_code == 200  # type: ignore[attr-defined]

    assert _balance(engine, "user_a") == 2000  # reset to the Plus allowance, not 5× re-inflated
    with engine.begin() as conn:
        reset_rows = conn.execute(
            text("SELECT count(*) FROM credit_transactions WHERE billing_key = 'in_1'")
        ).scalar_one()
    assert reset_rows == 1  # the billing_key gate fired exactly once


def test_invoice_paid_gate_holds_after_the_user_spends(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    """The specific double-grant the gate prevents: reset → spend → SAME invoice
    re-delivered → NOT re-inflated (the user's spend is preserved)."""
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)
    payload = _event("invoice.paid", _invoice(invoice_id="in_1"))

    assert _post(client, payload).status_code == 200  # type: ignore[attr-defined]
    assert _balance(engine, "user_a") == 2000  # reset

    # The user spends 500 of the allowance.
    with engine.begin() as conn:
        conn.execute(text("UPDATE credits SET balance = balance - 500 WHERE user_id = 'user_a'"))
    assert _balance(engine, "user_a") == 1500

    # Stripe re-delivers the SAME invoice.paid → the gate blocks → NO re-inflation.
    assert _post(client, payload).status_code == 200  # type: ignore[attr-defined]
    assert _balance(engine, "user_a") == 1500  # preserved (NOT re-inflated to 2000)


def test_invoice_paid_only_touches_the_resolved_user(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)
    _seed(engine, "user_b", "cus_B", balance=300)

    _post(client, _event("invoice.paid", _invoice(customer=_CUS_A)))

    assert _balance(engine, "user_a") == 2000  # the resolved user reset
    assert _balance(engine, "user_b") == 300  # the other tenant untouched


# --- the other lifecycle transitions -----------------------------------------


def test_checkout_completed_binds_ids(webhook: tuple[TestClient, Engine, list[str]]) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A)
    _stripe_holds(client, _subscription())
    obj = {"object": "checkout.session", "customer": _CUS_A, "subscription": "sub_1"}

    assert _post(client, _event("checkout.session.completed", obj)).status_code == 200  # type: ignore[attr-defined]

    row = _sub_row(engine, "user_a")
    assert row["stripe_subscription_id"] == "sub_1"
    assert row["status"] == "active"
    assert row["plan_code"] == "plus"


def test_a_pack_session_leaves_a_subscribers_row_alone(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    """A pack checkout (mode=payment) completes with no subscription (R9-349 review).

    It used to bind ``""`` and ``active``: the subscriber's id vanished and a past-due
    subscription read as paid. Its credits ride ``payment_intent.succeeded`` instead.
    """
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE subscription SET stripe_subscription_id = 'sub_1', "
                "status = 'past_due', plan_code = 'plus' WHERE user_id = 'user_a'"
            )
        )
    obj = {
        "object": "checkout.session",
        "mode": "payment",
        "customer": _CUS_A,
        "subscription": None,
        "payment_intent": "pi_pack_1",
    }

    assert _post(client, _event("checkout.session.completed", obj)).status_code == 200  # type: ignore[attr-defined]

    row = _sub_row(engine, "user_a")
    assert row["stripe_subscription_id"] == "sub_1"
    assert row["status"] == "past_due"
    assert row["plan_code"] == "plus"


def test_subscription_updated_sets_plan_and_period(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A)
    sub = _subscription(price="price_pro_test")
    _stripe_holds(client, sub)

    resp = _post(client, _event("customer.subscription.updated", sub))

    assert resp.status_code == 200  # type: ignore[attr-defined]
    row = _sub_row(engine, "user_a")
    assert row["plan_code"] == "pro"
    assert row["status"] == "active"
    assert row["stripe_subscription_id"] == "sub_1"
    assert row["current_period_start"] == datetime.fromtimestamp(_PERIOD_START, tz=UTC)
    assert row["current_period_end"] == datetime.fromtimestamp(_PERIOD_END, tz=UTC)


def test_a_late_updated_after_deleted_does_not_give_the_plan_back(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A)
    _stripe_holds(client, _subscription())
    _post(client, _event("customer.subscription.updated", _subscription()))
    assert _sub_row(engine, "user_a")["plan_code"] == "plus"
    _stripe_holds(client, _subscription(status="canceled"))

    _post(client, _event("customer.subscription.deleted", _subscription(status="canceled")))
    _post(client, _event("customer.subscription.updated", _subscription(status="active")))

    row = _sub_row(engine, "user_a")
    assert (row["plan_code"], row["status"]) == ("free", "canceled")
    assert row["stripe_subscription_id"] is None


def test_an_older_read_never_overwrites_a_newer_write(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    """Two webhooks at once: the write whose read came before the other's write is refused."""
    _, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A)
    version = _sub_row(engine, "user_a")["updated_at"]

    def _store(plan_code: str) -> bool:
        return subscription_service.store_subscription_state(
            engine,
            user_id="user_a",
            expected_updated_at=version,
            plan_code=plan_code,
            status="active",
            stripe_subscription_id="sub_1",
            current_period_start=None,
            current_period_end=None,
            cancel_at_period_end=False,
        )

    assert _store("pro") is True
    assert _store("plus") is False
    assert _sub_row(engine, "user_a")["plan_code"] == "pro"


def test_invoice_paid_in_the_new_event_shape_resets_the_allowance(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)
    invoice = {
        "id": "in_new",
        "object": "invoice",
        "customer": _CUS_A,
        "parent": {
            "type": "subscription_details",
            "subscription_details": {
                "subscription": "sub_1",
                "metadata": {"user_id": "user_a"},
            },
        },
        "lines": {
            "data": [
                {
                    "pricing": {
                        "type": "price_details",
                        "price_details": {"price": "price_plus_test", "product": "prod_1"},
                    }
                }
            ]
        },
    }

    assert _post(client, _event("invoice.paid", invoice)).status_code == 200  # type: ignore[attr-defined]

    assert _balance(engine, "user_a") == 2000


def test_subscription_deleted_drops_to_free_no_grant(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=2000)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE subscription SET plan_code='pro', stripe_subscription_id='sub_1' "
                "WHERE user_id='user_a'"
            )
        )

    assert (
        _post(client, _event("customer.subscription.deleted", _subscription())).status_code == 200
    )  # type: ignore[attr-defined]

    row = _sub_row(engine, "user_a")
    assert row["plan_code"] == "free"
    assert row["status"] == "canceled"
    assert row["stripe_subscription_id"] is None
    assert _balance(engine, "user_a") == 2000  # NO grant/change on cancel


def test_payment_failed_marks_past_due(webhook: tuple[TestClient, Engine, list[str]]) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=2000)
    _stripe_holds(client, _subscription(status="past_due"))

    assert _post(client, _event("invoice.payment_failed", _invoice())).status_code == 200  # type: ignore[attr-defined]

    assert _sub_row(engine, "user_a")["status"] == "past_due"
    assert _balance(engine, "user_a") == 2000  # no grant


# --- security: unknown customer, tripwire, no admin write --------------------


def test_unknown_customer_is_a_safe_noop(webhook: tuple[TestClient, Engine, list[str]]) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)

    resp = _post(client, _event("invoice.paid", _invoice(customer="cus_UNKNOWN")))

    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert _balance(engine, "user_a") == 300  # zero write


def test_metadata_tripwire_mismatch_refuses(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    """An invoice for cus_A (→ user_a) whose stamped metadata.user_id says user_b → refuse."""
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)

    resp = _post(
        client, _event("invoice.paid", _invoice(customer=_CUS_A, metadata={"user_id": "user_b"}))
    )

    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert _balance(engine, "user_a") == 300  # refused → NO reset, zero write


def test_no_write_goes_through_the_admin_engine(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    """The admin engine does ONLY the read-only customer→user resolve — never a write."""
    client, engine, admin_sql = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)
    _stripe_holds(client, _subscription())
    admin_sql.clear()  # ignore any connection-setup statements before the request

    _post(client, _event("invoice.paid", _invoice()))
    _post(client, _event("customer.subscription.updated", _subscription()))

    assert _balance(engine, "user_a") == 2000  # both were applied, by the other engine
    assert _sub_row(engine, "user_a")["plan_code"] == "plus"

    writes = [s for s in admin_sql if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert writes == [], f"admin_engine must be read-only in the webhook path, saw: {writes}"
    assert any("SELECT" in s.upper() for s in admin_sql)  # it DID resolve (a read happened)


# --- PAYG lot grant on payment_intent.succeeded (T4a) -------------------------


def _payment_intent(
    *,
    pi_id: str = "pi_1",
    customer: str = _CUS_A,
    payg_credits: str | None = "500",
    meta_user: str = "user_a",
) -> dict[str, Any]:
    metadata: dict[str, str] = {"user_id": meta_user}
    if payg_credits is not None:
        metadata["payg_credits"] = payg_credits
    return {
        "id": pi_id,
        "object": "payment_intent",
        "customer": customer,
        # A paid pack: the grant checks the amount received (review follow-up).
        "currency": "usd",
        "amount_received": int(payg_credits) if payg_credits else 0,
        "metadata": metadata,
    }


def _payg(engine: Engine, uid: str) -> tuple[int, int]:
    """(number of lots, Σ credits_remaining) for a user."""
    with engine.begin() as conn:
        rows = (
            conn.execute(
                text("SELECT credits_remaining FROM payg_grants WHERE user_id = :u"), {"u": uid}
            )
            .scalars()
            .all()
        )
    return len(rows), sum(int(r) for r in rows)


def test_payment_intent_grants_a_payg_lot_leaving_allowance_untouched(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)

    resp = _post(client, _event("payment_intent.succeeded", _payment_intent(payg_credits="500")))

    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert _balance(engine, "user_a") == 300  # allowance untouched (PAYG is a separate bucket)
    lots, total = _payg(engine, "user_a")
    assert (lots, total) == (1, 500)  # one lot of 500 credits


def test_payment_intent_redelivered_5x_grants_one_lot(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)
    payload = _event(
        "payment_intent.succeeded", _payment_intent(pi_id="pi_dup", payg_credits="1000")
    )

    for _ in range(5):
        assert _post(client, payload).status_code == 200  # type: ignore[attr-defined]

    lots, total = _payg(engine, "user_a")
    assert (lots, total) == (1, 1000)  # exactly ONE lot despite 5 deliveries


def test_payment_intent_unknown_customer_is_a_noop(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)
    _stripe_customers_carry(client, {"user_id": "user_a"})  # user_a's own customer replaced nobody

    resp = _post(client, _event("payment_intent.succeeded", _payment_intent(customer="cus_X")))

    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert _payg(engine, "user_a") == (0, 0)  # no lot granted


def _stripe_customers_carry(client: TestClient, metadata: dict[str, str]) -> None:
    """A fake Stripe whose every customer carries ``metadata`` (never the network)."""
    stripe_client = MagicMock()
    stripe_client.customers.retrieve.return_value = {"metadata": metadata}
    client.app.state.stripe_gateway._client = stripe_client  # type: ignore[attr-defined]  # noqa: SLF001


def test_a_payment_naming_the_replaced_customer_grants_one_lot_to_its_buyer(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    """R9-453: paid before the customer was replaced, delivered after, and delivered again."""
    client, engine, admin_sql = webhook
    _seed(engine, "user_a", "cus_new", balance=300)
    _stripe_customers_carry(client, {"user_id": "user_a", "replaces": "cus_old"})
    payload = _event("payment_intent.succeeded", _payment_intent(customer="cus_old"))

    for _ in range(3):
        assert _post(client, payload).status_code == 200  # type: ignore[attr-defined]

    assert _payg(engine, "user_a") == (1, 500)
    writes = [s for s in admin_sql if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert writes == []


def test_payment_intent_without_payg_metadata_is_a_noop(
    webhook: tuple[TestClient, Engine, list[str]],
) -> None:
    """A subscription's own PI (no ``payg_credits`` metadata) does not grant a lot."""
    client, engine, _ = webhook
    _seed(engine, "user_a", _CUS_A, balance=300)

    resp = _post(client, _event("payment_intent.succeeded", _payment_intent(payg_credits=None)))

    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert _payg(engine, "user_a") == (0, 0)
