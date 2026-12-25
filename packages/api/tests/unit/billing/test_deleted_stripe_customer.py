"""A customer deleted at Stripe no longer locks its owner out of checkout (R9-453).

The stored customer id outlives a customer someone deletes by hand in the Stripe dashboard.
Stripe then refuses every session for it, and each checkout and the portal answered 502 for
good. Now Stripe is asked whether the customer was deleted; if so, a new one takes its place
and the session is opened for that one. No other refusal does this: "no such object" is also
what a missing Price or a key for the wrong mode gets.

No Stripe and no DB: the Stripe client is a mock and the store calls are recorded. The row
that is written is covered by ``tests/integration/test_billing_checkout_routes.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
import stripe
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.billing import StripeGateway
from persona_api.config import APIConfig, Edition
from persona_api.services import subscription_service

if TYPE_CHECKING:
    from collections.abc import Mapping

_AUTH = {"Authorization": "Bearer u1"}
_YES = {"immediate_start_consent": True}
_ROUTES = [
    pytest.param("/v1/billing/checkout", {"plan_code": "plus", **_YES}, id="plan"),
    pytest.param("/v1/billing/checkout/pack", {"pack": "5", **_YES}, id="pack"),
    pytest.param("/v1/billing/portal", None, id="portal"),
]


def _no_such(what: str) -> stripe.InvalidRequestError:
    return stripe.InvalidRequestError(
        f"No such {what}", param=what, code="resource_missing", http_status=404
    )


class _FakeStripe:
    """The few Stripe resources these routes use; refuses everything for a gone customer."""

    def __init__(self, *, refused: set[str], deleted: set[str]) -> None:
        self.refused = refused
        self.deleted = deleted
        self.sessions: list[str] = []
        self.retrieved: list[str] = []
        self.created: list[dict[str, Any]] = []
        self.customers = SimpleNamespace(retrieve=self._retrieve, create=self._create)
        self.subscriptions = SimpleNamespace(list=self._list)
        opened = SimpleNamespace(create=self._session)
        self.checkout = SimpleNamespace(sessions=opened)
        self.billing_portal = SimpleNamespace(sessions=opened)

    def _retrieve(self, customer_id: str) -> SimpleNamespace:
        self.retrieved.append(customer_id)
        if customer_id in self.deleted:
            return SimpleNamespace(id=customer_id, deleted=True)
        if customer_id in self.refused:
            raise _no_such("customer")
        return SimpleNamespace(id=customer_id)

    def _create(self, *, params: Mapping[str, Any], options: Mapping[str, Any]) -> SimpleNamespace:
        self.created.append({"params": params, "options": options})
        return SimpleNamespace(id="cus_new")

    def _list(self, *, params: Mapping[str, Any]) -> SimpleNamespace:
        if params["customer"] in self.refused:
            raise _no_such("customer")
        return SimpleNamespace(auto_paging_iter=lambda: iter(()))

    def _session(self, *, params: Mapping[str, Any]) -> SimpleNamespace:
        if params["customer"] in self.refused:
            raise _no_such("customer")
        self.sessions.append(params["customer"])
        return SimpleNamespace(url="https://stripe.test/session")


def _gateway(fake: object) -> StripeGateway:
    gateway = StripeGateway(secret_key="sk_test_x", publishable_key="pk", webhook_secret="wh")
    gateway._client = fake  # type: ignore[assignment]  # noqa: SLF001 (no network)
    return gateway


@pytest.fixture
def replaced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The caller's row names ``cus_old``; every replacement of it is recorded."""
    calls: list[str] = []

    def _replace(
        _engine: object,
        *,
        user_id: str,
        email: str | None,
        deleted_customer_id: str,
        gateway: StripeGateway,
    ) -> str:
        calls.append(deleted_customer_id)
        return gateway.create_customer(user_id=user_id, email=email, replaces=deleted_customer_id)

    row = {"user_id": "u1", "stripe_customer_id": "cus_old", "plan_code": "free"}
    monkeypatch.setattr(subscription_service, "get_subscription", lambda _e, *, user_id: row)  # noqa: ARG005
    monkeypatch.setattr(subscription_service, "ensure_subscription", lambda _e, *, user_id: row)  # noqa: ARG005
    monkeypatch.setattr(subscription_service, "set_replacement_customer", _replace)
    return calls


def _client(fake: _FakeStripe) -> TestClient:
    app = create_app(
        APIConfig(
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
            edition=Edition.cloud,
            stripe_price_plus="price_plus_test",
            stripe_price_pack_5="price_pack_5_test",
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email="u1@x.test")

    app.state.verify_token = _verify
    app.state.rls_engine = None
    app.state.stripe_gateway = _gateway(fake)
    return TestClient(app)


@pytest.mark.parametrize(("path", "body"), _ROUTES)
def test_a_deleted_customer_is_replaced_and_the_session_opens(
    replaced: list[str], path: str, body: dict[str, object] | None
) -> None:
    fake = _FakeStripe(refused={"cus_old"}, deleted={"cus_old"})

    resp = _client(fake).post(path, headers=_AUTH, json=body)

    assert resp.status_code == 200
    assert replaced == ["cus_old"]
    assert fake.sessions == ["cus_new"]


@pytest.mark.parametrize(("path", "body"), _ROUTES)
def test_a_customer_stripe_does_not_call_deleted_is_kept(
    replaced: list[str], path: str, body: dict[str, object] | None
) -> None:
    """A key for the wrong mode: every customer is "no such customer", none is deleted."""
    fake = _FakeStripe(refused={"cus_old"}, deleted=set())

    resp = _client(fake).post(path, headers=_AUTH, json=body)

    assert resp.status_code == 502
    assert replaced == []
    assert fake.created == []
    assert fake.sessions == []


@pytest.mark.parametrize(("path", "body"), _ROUTES)
def test_a_normal_session_asks_nothing_about_the_customer(
    replaced: list[str], path: str, body: dict[str, object] | None
) -> None:
    fake = _FakeStripe(refused=set(), deleted=set())

    resp = _client(fake).post(path, headers=_AUTH, json=body)

    assert resp.status_code == 200
    assert fake.sessions == ["cus_old"]
    assert fake.retrieved == []
    assert replaced == []


def test_the_new_customer_is_not_the_replayed_old_one() -> None:
    """Stripe answers a repeated idempotency key with the first answer: the deleted customer."""
    client = MagicMock()
    gateway = _gateway(client)

    gateway.create_customer(user_id="u1", email=None)
    gateway.create_customer(user_id="u1", email=None, replaces="cus_old")

    keys = [
        call.kwargs["options"]["idempotency_key"] for call in client.customers.create.call_args_list
    ]
    assert keys == ["customer:u1", "customer:u1:replaces:cus_old"]


def test_an_outage_does_not_ask_for_the_customer() -> None:
    client = MagicMock()

    assert not _gateway(client).customer_was_deleted(
        customer_id="cus_old", error=RuntimeError("stripe is down")
    )
    client.customers.retrieve.assert_not_called()
