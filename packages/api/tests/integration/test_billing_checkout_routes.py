"""Billing checkout + portal routes (Spec M4, T2b).

Integration: a real ``subscription`` table (the customer is created-or-reused + stored
per-user, RLS-scoped) + a FAKE gateway (no Stripe network — the gateway params are
covered by ``test_stripe_checkout_gateway``). Acceptance: checkout returns a session
url; portal returns a link; unauthenticated → 401; an unpurchasable plan → 400/422;
community / flag-off → 404; the customer is stored on the CALLER's row only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.billing.consent import WITHDRAWAL_CONSENT_VERSION
from persona_api.config import APIConfig, Edition
from persona_api.services import subscription_service
from sqlalchemy import text

if TYPE_CHECKING:
    from persona_api.billing.consent import ImmediateStartConsent
    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_DB = "postgresql+psycopg://super@localhost/persona_shell"
_APP_DB = "postgresql+psycopg://persona_app@localhost/persona_shell"
#: The ticked box: the buyer asks for an immediate start (D-OWNER-12-10-b, ruling 7).
_YES = {"immediate_start_consent": True}


class _FakeGateway:
    """Records calls + returns fixed urls (no Stripe network)."""

    publishable_key = "pk_test"

    def __init__(self) -> None:
        self.created_customers: list[tuple[str, str | None]] = []
        self.checkout_calls: list[dict[str, str]] = []
        self.payg_calls: list[dict[str, object]] = []
        self.portal_calls: list[dict[str, str]] = []
        #: What this fake Stripe holds: the live subscription ids per customer (R9-349).
        self.live: dict[str, list[str]] = {}
        self.list_calls: list[str] = []

    def list_live_subscription_ids(self, *, customer_id: str) -> list[str]:
        self.list_calls.append(customer_id)
        return list(self.live.get(customer_id, []))

    def create_customer(self, *, user_id: str, email: str | None) -> str:
        self.created_customers.append((user_id, email))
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

    def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        self.portal_calls.append({"customer_id": customer_id, "return_url": return_url})
        return "https://portal.stripe.test/session_xyz"


async def _verify(token: str) -> AuthenticatedUser:
    return AuthenticatedUser(id=token, email=None)


def _seed_user(engine: Engine, uid: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, :e) ON CONFLICT DO NOTHING"),
            {"u": uid, "e": f"{uid}@x.test"},
        )


def _make_client(
    engine: Engine,
    *,
    gateway: _FakeGateway | None,
    price_pro: str = "price_pro_test",
    price_pack_5: str = "price_pack_5_test",
) -> TestClient:
    cfg = APIConfig(
        database_url=_DB,
        app_database_url=_APP_DB,
        edition=Edition.cloud,
        stripe_price_plus="price_plus_test",
        stripe_price_pro=price_pro,
        stripe_price_pack_5=price_pack_5,
        stripe_price_pack_10="price_pack_10_test",
        stripe_checkout_success_url="https://web/success",
        stripe_checkout_cancel_url="https://web/cancel",
        stripe_portal_return_url="https://web/account",
    )
    app = create_app(cfg)
    app.state.verify_token = _verify  # type: ignore[attr-defined]
    app.state.rls_engine = engine
    app.state.stripe_gateway = gateway  # None → billing disabled (404)
    return TestClient(app)


def _auth(uid: str = "u1") -> dict[str, str]:
    return {"Authorization": f"Bearer {uid}"}


def test_checkout_returns_session_url_and_stores_the_customer(migrated_engine: Engine) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")

    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "plus", **_YES}
    )

    assert resp.status_code == 200
    assert resp.json()["url"] == "https://checkout.stripe.test/session_abc"
    assert gateway.checkout_calls[0]["price_id"] == "price_plus_test"
    assert gateway.checkout_calls[0]["success_url"] == "https://web/success"
    assert gateway.checkout_calls[0]["consent_version"] == WITHDRAWAL_CONSENT_VERSION
    # The caller's ONE customer is created + stored on their own subscription row.
    with migrated_engine.begin() as conn:
        cid = conn.execute(
            text("SELECT stripe_customer_id FROM subscription WHERE user_id = 'u1'")
        ).scalar_one()
    assert cid == "cus_u1"


def test_checkout_reuses_the_existing_customer(migrated_engine: Engine) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")

    client.post("/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "plus", **_YES})
    client.post("/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "pro", **_YES})

    # Two checkouts, but the customer is created exactly ONCE (reused thereafter).
    assert gateway.created_customers == [("u1", None)]
    assert gateway.checkout_calls[1]["customer_id"] == "cus_u1"


def test_portal_returns_a_link(migrated_engine: Engine) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")

    resp = client.post("/v1/billing/portal", headers=_auth("u1"))

    assert resp.status_code == 200
    assert resp.json()["url"] == "https://portal.stripe.test/session_xyz"
    assert gateway.portal_calls[0]["return_url"] == "https://web/account"


def test_checkout_unpurchasable_plan_when_price_unconfigured_is_400(
    migrated_engine: Engine,
) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway, price_pro="")  # pro price not set
    _seed_user(migrated_engine, "u1")

    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "pro", **_YES}
    )

    assert resp.status_code == 400
    assert gateway.checkout_calls == []  # nothing created at Stripe


def test_checkout_rejects_a_nonpurchasable_plan_code_at_the_schema(migrated_engine: Engine) -> None:
    """``free`` is not a Stripe subscription — the request schema rejects it (422)."""
    client = _make_client(migrated_engine, gateway=_FakeGateway())
    _seed_user(migrated_engine, "u1")
    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "free", **_YES}
    )
    assert resp.status_code == 422


def test_checkout_unauthenticated_is_401(migrated_engine: Engine) -> None:
    client = _make_client(migrated_engine, gateway=_FakeGateway())
    resp = client.post("/v1/billing/checkout", json={"plan_code": "plus", **_YES})  # no auth header
    assert resp.status_code == 401


def test_checkout_404_when_billing_disabled(migrated_engine: Engine) -> None:
    """Community / flag-off → no gateway → the whole surface 404s."""
    client = _make_client(migrated_engine, gateway=None)
    _seed_user(migrated_engine, "u1")
    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "plus", **_YES}
    )
    assert resp.status_code == 404


class _GoneCustomerError(Exception):
    """What Stripe answers for a customer that was deleted."""


class _ForgettingGateway(_FakeGateway):
    """A fake Stripe where ``deleted`` customers were deleted by hand (R9-453)."""

    def __init__(self, *, deleted: set[str]) -> None:
        super().__init__()
        self.deleted = deleted
        self.replaced: list[str | None] = []

    def create_customer(
        self, *, user_id: str, email: str | None, replaces: str | None = None
    ) -> str:
        self.replaced.append(replaces)
        first = super().create_customer(user_id=user_id, email=email)
        return first if replaces is None else f"{first}_after_{replaces}"

    def customer_was_deleted(self, *, customer_id: str, error: Exception) -> bool:
        return isinstance(error, _GoneCustomerError) and customer_id in self.deleted

    def create_subscription_checkout(self, **kwargs: Any) -> str:  # noqa: ANN401
        if kwargs["customer_id"] in self.deleted:
            raise _GoneCustomerError
        return super().create_subscription_checkout(**kwargs)


def test_a_customer_deleted_at_stripe_is_replaced_at_the_next_checkout(
    migrated_engine: Engine,
) -> None:
    """R9-453: the row forgets the deleted customer and the plan that ended with it."""
    gateway = _ForgettingGateway(deleted={"cus_old"})
    client = _make_client(migrated_engine, gateway=gateway)
    for uid in ("u1", "u2"):
        _seed_user(migrated_engine, uid)
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO subscription (user_id, plan_code, status, stripe_customer_id, "
                    "stripe_subscription_id, current_period_start, current_period_end) "
                    "VALUES (:u, 'plus', 'active', :c, :s, now(), now())"
                ),
                {"u": uid, "c": "cus_old" if uid == "u1" else "cus_u2", "s": f"sub_{uid}"},
            )

    answers = [
        client.post("/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "plus", **_YES})
        for _ in range(2)
    ]

    assert [a.status_code for a in answers] == [200, 200]
    assert gateway.replaced == ["cus_old"]  # one new customer, reused by the second checkout
    assert [c["customer_id"] for c in gateway.checkout_calls] == ["cus_u1_after_cus_old"] * 2
    with migrated_engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT stripe_customer_id, plan_code, status, stripe_subscription_id, "
                "current_period_end IS NULL FROM subscription ORDER BY user_id"
            )
        ).all()
    assert [tuple(r) for r in rows] == [
        ("cus_u1_after_cus_old", "free", "canceled", None, True),
        ("cus_u2", "plus", "active", "sub_u2", False),
    ]


def test_a_customer_already_replaced_by_another_request_is_kept(migrated_engine: Engine) -> None:
    gateway = _ForgettingGateway(deleted={"cus_old"})
    _seed_user(migrated_engine, "u1")
    subscription_service.ensure_subscription(migrated_engine, user_id="u1")
    subscription_service.set_stripe_customer(migrated_engine, user_id="u1", customer_id="cus_newer")

    kept = subscription_service.set_replacement_customer(
        migrated_engine,
        user_id="u1",
        email=None,
        deleted_customer_id="cus_old",
        gateway=gateway,  # type: ignore[arg-type]
    )

    assert kept == "cus_newer"


def test_checkout_is_scoped_to_the_caller(migrated_engine: Engine) -> None:
    """A user's checkout provisions only THEIR own subscription — never another tenant's."""
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")
    _seed_user(migrated_engine, "u2")

    client.post("/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "plus", **_YES})

    with migrated_engine.begin() as conn:
        u2_row = conn.execute(text("SELECT 1 FROM subscription WHERE user_id = 'u2'")).first()
    assert u2_row is None  # u1's checkout never touched u2


# --- one subscription per user (R9-349) ----------------------------------------
#
# A subscribe Checkout Session always creates a NEW Stripe subscription. Stripe (the fake
# gateway's ``live`` map) decides whether one already exists; the rows are written by the
# same store calls the webhook handlers use, so a stale or lagging row is a real state.


def _subscribe(engine: Engine, client: TestClient, gateway: _FakeGateway, uid: str = "u1") -> None:
    """Checkout once; Stripe now holds the subscription and the webhook binds it."""
    assert (
        client.post(
            "/v1/billing/checkout", headers=_auth(uid), json={"plan_code": "plus", **_YES}
        ).status_code
        == 200
    )
    gateway.live[f"cus_{uid}"] = [f"sub_{uid}"]
    _store(engine, uid=uid, plan_code="plus", status="active", subscription_id=f"sub_{uid}")


def _store(
    engine: Engine, *, uid: str = "u1", plan_code: str, status: str, subscription_id: str | None
) -> None:
    """What the webhook writes to the row once it has asked Stripe."""
    row = subscription_service.get_subscription(engine, user_id=uid)
    assert row is not None
    start = datetime(2026, 12, 1, tzinfo=UTC) if subscription_id else None
    assert subscription_service.store_subscription_state(
        engine,
        user_id=uid,
        expected_updated_at=row["updated_at"],
        plan_code=plan_code,
        status=status,
        stripe_subscription_id=subscription_id,
        current_period_start=start,
        current_period_end=start + timedelta(days=31) if start else None,
        cancel_at_period_end=False,
    )


def _bound(engine: Engine) -> str | None:
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT stripe_subscription_id FROM subscription WHERE user_id = 'u1'")
        ).scalar_one()


def test_a_subscriber_cannot_check_out_a_second_plan(migrated_engine: Engine) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")
    _subscribe(migrated_engine, client, gateway)

    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "pro", **_YES}
    )

    assert resp.status_code == 409
    assert "Manage subscription" in resp.json()["detail"]
    assert gateway.list_calls[-1] == "cus_u1"
    assert len(gateway.checkout_calls) == 1  # only the first subscription's session
    assert _bound(migrated_engine) == "sub_u1"  # the stored subscription was not touched


def test_a_second_checkout_is_refused_before_any_webhook_lands(
    migrated_engine: Engine,
) -> None:
    """The race: Stripe holds the subscription, the row still says free with no id."""
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")
    client.post("/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "plus", **_YES})
    gateway.live["cus_u1"] = ["sub_u1"]  # paid; no webhook delivered yet

    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "pro", **_YES}
    )

    assert resp.status_code == 409
    assert len(gateway.checkout_calls) == 1


def test_a_stale_row_does_not_lock_the_user_out(migrated_engine: Engine) -> None:
    """The row claims a live subscription that Stripe no longer has: checkout proceeds."""
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")
    _subscribe(migrated_engine, client, gateway)
    gateway.live["cus_u1"] = []  # ended at Stripe; the .deleted webhook never arrived

    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "pro", **_YES}
    )

    assert resp.status_code == 200
    assert gateway.checkout_calls[1]["price_id"] == "price_pro_test"


def test_checkout_opens_again_once_the_subscription_has_ended(migrated_engine: Engine) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")
    _subscribe(migrated_engine, client, gateway)
    gateway.live["cus_u1"] = []
    _store(migrated_engine, plan_code="free", status="canceled", subscription_id=None)  # .deleted

    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "pro", **_YES}
    )

    assert resp.status_code == 200
    assert gateway.checkout_calls[1]["price_id"] == "price_pro_test"


def test_a_first_checkout_asks_stripe_nothing(migrated_engine: Engine) -> None:
    """No customer yet: nothing at Stripe can bill, so there is nothing to list."""
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")

    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u1"), json={"plan_code": "plus", **_YES}
    )

    assert resp.status_code == 200
    assert gateway.list_calls == []


def test_one_users_subscription_does_not_block_another(migrated_engine: Engine) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")
    _seed_user(migrated_engine, "u2")
    _subscribe(migrated_engine, client, gateway, "u1")

    resp = client.post(
        "/v1/billing/checkout", headers=_auth("u2"), json={"plan_code": "plus", **_YES}
    )

    assert resp.status_code == 200


def test_a_subscriber_can_still_buy_a_pack(migrated_engine: Engine) -> None:
    """A pack is a one-off top-up for subscribers too; it opens no subscription."""
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")
    _subscribe(migrated_engine, client, gateway)

    resp = client.post("/v1/billing/checkout/pack", headers=_auth("u1"), json={"pack": "5", **_YES})

    assert resp.status_code == 200
    assert gateway.payg_calls[0]["price_id"] == "price_pack_5_test"


# --- PAYG pack checkout (T4a) --------------------------------------------------


def test_pack_checkout_returns_url_with_the_right_credits(migrated_engine: Engine) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")

    resp = client.post("/v1/billing/checkout/pack", headers=_auth("u1"), json={"pack": "5", **_YES})

    assert resp.status_code == 200
    assert resp.json()["url"] == "https://checkout.stripe.test/payg_abc"
    assert gateway.payg_calls[0]["price_id"] == "price_pack_5_test"
    assert gateway.payg_calls[0]["credit_amount"] == 500  # $5 → 500 credits (1:1)
    assert gateway.payg_calls[0]["consent_version"] == WITHDRAWAL_CONSENT_VERSION


@pytest.mark.parametrize(
    ("path", "body"),
    [("/v1/billing/checkout", {"plan_code": "plus"}), ("/v1/billing/checkout/pack", {"pack": "5"})],
)
def test_a_purchase_without_the_immediate_start_request_is_422(
    migrated_engine: Engine, path: str, body: dict[str, str]
) -> None:
    """Ruling 7: no box ticked, no session, and no customer minted either."""
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway)
    _seed_user(migrated_engine, "u1")

    resp = client.post(path, headers=_auth("u1"), json=body)

    assert resp.status_code == 422
    assert gateway.checkout_calls == []
    assert gateway.payg_calls == []
    assert gateway.created_customers == []


def test_pack_checkout_unconfigured_price_is_400(migrated_engine: Engine) -> None:
    gateway = _FakeGateway()
    client = _make_client(migrated_engine, gateway=gateway, price_pack_5="")  # $5 price not set
    _seed_user(migrated_engine, "u1")

    resp = client.post("/v1/billing/checkout/pack", headers=_auth("u1"), json={"pack": "5", **_YES})

    assert resp.status_code == 400
    assert gateway.payg_calls == []


def test_pack_checkout_rejects_an_unknown_pack_at_the_schema(migrated_engine: Engine) -> None:
    client = _make_client(migrated_engine, gateway=_FakeGateway())
    _seed_user(migrated_engine, "u1")
    resp = client.post(
        "/v1/billing/checkout/pack", headers=_auth("u1"), json={"pack": "999", **_YES}
    )
    assert resp.status_code == 422


def test_pack_checkout_unauthenticated_is_401(migrated_engine: Engine) -> None:
    client = _make_client(migrated_engine, gateway=_FakeGateway())
    resp = client.post("/v1/billing/checkout/pack", json={"pack": "5", **_YES})
    assert resp.status_code == 401


def test_pack_checkout_404_when_billing_disabled(migrated_engine: Engine) -> None:
    client = _make_client(migrated_engine, gateway=None)
    _seed_user(migrated_engine, "u1")
    resp = client.post("/v1/billing/checkout/pack", headers=_auth("u1"), json={"pack": "5", **_YES})
    assert resp.status_code == 404
