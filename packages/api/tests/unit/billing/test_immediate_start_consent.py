"""The buyer asks for an immediate start before any purchase (D-OWNER-12-10-b, ruling 7).

A consumer in the EU and Norway has 14 days to withdraw from a digital service. The service
may start inside that window only if the buyer asks for it, and the request has to be on
record. So every purchase path carries the request:

- the two Checkout routes refuse a body without it (422) and stamp it on the Checkout
  Session's metadata: a flag, the ISO time, and the wording version the buyer was shown;
- arming auto top-up asks once, the time and version are stored on the subscription row,
  and every off-session invoice the top-up creates carries that same record;
- a row armed without a recorded request never reaches Stripe.

No network: the Stripe client is a mock and the database reads are monkeypatched.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.billing import StripeGateway
from persona_api.billing import autotopup as autotopup_module
from persona_api.billing.autotopup import AutoTopupOutcome, maybe_auto_topup
from persona_api.billing.consent import (
    AUTO_TOPUP_CONSENT_VERSION,
    WITHDRAWAL_CONSENT_VERSION,
    ImmediateStartConsent,
    ImmediateStartConsentMissingError,
)
from persona_api.config import APIConfig, Edition
from persona_api.routes import billing as billing_routes
from persona_api.routes import me as me_routes
from persona_api.schemas import AutoTopupRequest, CheckoutRequest, PackCheckoutRequest
from persona_api.services import subscription_service
from pydantic import ValidationError

_GIVEN_AT = datetime(2026, 12, 10, 9, 30, 15, tzinfo=UTC)
_CONSENT = ImmediateStartConsent(given_at=_GIVEN_AT)
_CONSENT_META = {
    "immediate_start_consent": "true",
    "immediate_start_consent_at": "2026-12-10T09:30:15+00:00",
    "immediate_start_consent_version": WITHDRAWAL_CONSENT_VERSION,
}


# --- the record itself ---------------------------------------------------------


def test_the_consent_record_is_a_flag_an_iso_time_and_a_wording_version() -> None:
    assert _CONSENT.as_metadata() == _CONSENT_META


def test_the_consent_time_is_written_in_utc_whatever_zone_it_was_taken_in() -> None:
    oslo = _GIVEN_AT.astimezone(ZoneInfo("Europe/Oslo"))
    assert ImmediateStartConsent(given_at=oslo).as_metadata() == _CONSENT_META


def test_a_naive_consent_time_is_refused() -> None:
    """A time without a zone cannot be put on record as a moment."""
    with pytest.raises(ValueError, match="timezone"):
        ImmediateStartConsent(given_at=datetime(2026, 12, 10, 9, 30))  # noqa: DTZ001


def test_the_wording_version_is_short_and_fits_stripe_metadata() -> None:
    """Stripe caps metadata keys at 40 characters and values at 500."""
    assert 0 < len(WITHDRAWAL_CONSENT_VERSION) <= 40
    assert all(len(key) <= 40 for key in _CONSENT_META)


# --- the request bodies ------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "body"),
    [(CheckoutRequest, {"plan_code": "plus"}), (PackCheckoutRequest, {"pack": "10"})],
)
def test_a_checkout_body_without_the_consent_is_refused(
    model: type[CheckoutRequest | PackCheckoutRequest], body: dict[str, object]
) -> None:
    with pytest.raises(ValidationError, match="immediate_start_consent"):
        model.model_validate(body)


@pytest.mark.parametrize(
    ("model", "body"),
    [(CheckoutRequest, {"plan_code": "plus"}), (PackCheckoutRequest, {"pack": "10"})],
)
def test_a_checkout_body_with_the_box_unticked_is_refused(
    model: type[CheckoutRequest | PackCheckoutRequest], body: dict[str, object]
) -> None:
    with pytest.raises(ValidationError, match="immediate start"):
        model.model_validate({**body, "immediate_start_consent": False})


def test_arming_auto_topup_without_the_consent_is_refused() -> None:
    with pytest.raises(ValidationError, match="immediate start"):
        AutoTopupRequest.model_validate({"enabled": True})


def test_turning_auto_topup_off_never_needs_the_consent() -> None:
    """Disarming automatic spending is always one click (the anti-dark-pattern rule)."""
    assert AutoTopupRequest.model_validate({"enabled": False}).enabled is False


# --- the gateway stamps it on what it creates -------------------------------------


def _gateway_with_mock_client() -> StripeGateway:
    gateway = StripeGateway(secret_key="sk_test_x", publishable_key="pk_test_x", webhook_secret="w")
    gateway._client = MagicMock()  # noqa: SLF001 (inject a mock so no network fires)
    gateway._client.checkout.sessions.create.return_value.url = "https://checkout/s"  # noqa: SLF001
    return gateway


def test_a_plan_checkout_session_carries_the_consent_record() -> None:
    gateway = _gateway_with_mock_client()

    gateway.create_subscription_checkout(
        customer_id="cus_1",
        price_id="price_plus",
        success_url="s",
        cancel_url="c",
        user_id="u1",
        consent=_CONSENT,
    )

    params = gateway._client.checkout.sessions.create.call_args.kwargs["params"]  # noqa: SLF001
    assert params["metadata"] == {"user_id": "u1", **_CONSENT_META}
    # The tripwire reads only user_id; the subscription keeps the record for a refund.
    assert params["subscription_data"]["metadata"] == {"user_id": "u1", **_CONSENT_META}


def test_a_pack_checkout_session_carries_the_consent_record() -> None:
    gateway = _gateway_with_mock_client()

    gateway.create_payg_checkout(
        customer_id="cus_1",
        price_id="price_pack_10",
        credit_amount=1000,
        user_id="u1",
        success_url="s",
        cancel_url="c",
        consent=_CONSENT,
    )

    params = gateway._client.checkout.sessions.create.call_args.kwargs["params"]  # noqa: SLF001
    expected = {"user_id": "u1", "payg_credits": "1000", **_CONSENT_META}
    assert params["metadata"] == expected
    assert params["payment_intent_data"]["metadata"] == expected


# --- the routes: 422 without it, and the session gets it with ------------------------

_DB = "postgresql+psycopg://super@localhost/persona_shell"
_APP_DB = "postgresql+psycopg://persona_app@localhost/persona_shell"


async def _verify(token: str) -> AuthenticatedUser:
    return AuthenticatedUser(id=token, email=None)


class _RecordingGateway:
    """Stands in for ``StripeGateway`` on the two Checkout routes; records the consent."""

    publishable_key = "pk_test_x"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def create_subscription_checkout(self, **kwargs: Any) -> str:  # noqa: ANN401
        self.calls.append(("subscription", kwargs))
        return "https://checkout/plan"

    def create_payg_checkout(self, **kwargs: Any) -> str:  # noqa: ANN401
        self.calls.append(("pack", kwargs))
        return "https://checkout/pack"


def _client(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, _RecordingGateway]:
    cfg = APIConfig(
        database_url=_DB,
        app_database_url=_APP_DB,
        edition=Edition.cloud,
        billing_stripe_enabled=True,
        stripe_secret_key="sk_test_x",
        stripe_publishable_key="pk_test_x",
        stripe_webhook_secret="whsec_x",
        stripe_price_plus="price_plus",
        stripe_price_pack_10="price_pack_10",
    )
    app = create_app(cfg)
    gateway = _RecordingGateway()
    app.state.verify_token = _verify  # type: ignore[attr-defined]
    app.state.rls_engine = None  # no lifespan, no DB
    app.state.stripe_gateway = gateway
    monkeypatch.setattr(
        billing_routes.subscription_service,
        "resolve_stripe_customer",
        lambda *_a, **_kw: "cus_1",
    )
    # A caller with no subscription row yet, so the R9-349 one-subscription guard lets
    # the plan checkout through.
    monkeypatch.setattr(
        billing_routes.subscription_service,
        "get_subscription",
        lambda *_a, **_kw: None,
    )
    return TestClient(app), gateway


_AUTH = {"Authorization": "Bearer u1"}


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/billing/checkout", {"plan_code": "plus"}),
        ("/v1/billing/checkout/pack", {"pack": "10"}),
    ],
)
def test_a_checkout_route_without_the_consent_is_a_clear_422(
    monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, object]
) -> None:
    client, gateway = _client(monkeypatch)

    resp = client.post(path, headers=_AUTH, json=body)

    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "immediate_start_consent"]
    assert gateway.calls == []  # nothing reached Stripe


@pytest.mark.parametrize(
    ("path", "body", "kind"),
    [
        ("/v1/billing/checkout", {"plan_code": "plus"}, "subscription"),
        ("/v1/billing/checkout/pack", {"pack": "10"}, "pack"),
    ],
)
def test_a_checkout_route_with_the_consent_records_it_at_the_time_of_the_request(
    monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, object], kind: str
) -> None:
    client, gateway = _client(monkeypatch)
    before = datetime.now(UTC)

    resp = client.post(path, headers=_AUTH, json={**body, "immediate_start_consent": True})

    assert resp.status_code == 200
    ((called, kwargs),) = gateway.calls
    assert called == kind
    consent = kwargs["consent"]
    assert isinstance(consent, ImmediateStartConsent)
    assert consent.version == WITHDRAWAL_CONSENT_VERSION
    assert before <= consent.given_at <= datetime.now(UTC)


def test_the_auto_topup_route_without_the_consent_is_a_clear_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _client(monkeypatch)
    stored: list[object] = []
    monkeypatch.setattr(
        me_routes.subscription_service,
        "set_auto_topup",
        lambda *_a, **kw: stored.append(kw) or True,
    )

    resp = client.patch("/v1/me/billing/auto-topup", headers=_AUTH, json={"enabled": True})

    assert resp.status_code == 422
    assert "immediate start" in str(resp.json()["detail"])
    assert stored == []


def test_the_auto_topup_route_stores_the_consent_when_arming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _client(monkeypatch)
    stored: list[dict[str, Any]] = []
    monkeypatch.setattr(
        me_routes.subscription_service,
        "ensure_subscription",
        lambda *_a, **_kw: {"plan_code": "pro", "status": "active", "auto_topup_enabled": False},
    )
    monkeypatch.setattr(
        me_routes.subscription_service,
        "set_auto_topup",
        lambda *_a, **kw: stored.append(kw) or True,
    )
    before = datetime.now(UTC)

    resp = client.patch(
        "/v1/me/billing/auto-topup",
        headers=_AUTH,
        json={"enabled": True, "immediate_start_consent": True},
    )

    assert resp.status_code == 200
    (kwargs,) = stored
    assert kwargs["enabled"] is True
    consent = kwargs["consent"]
    assert isinstance(consent, ImmediateStartConsent)
    assert consent.version == AUTO_TOPUP_CONSENT_VERSION  # the auto top-up text, not a purchase's
    assert before <= consent.given_at <= datetime.now(UTC)


def test_the_auto_topup_route_disarms_without_any_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _client(monkeypatch)
    stored: list[dict[str, Any]] = []
    monkeypatch.setattr(
        me_routes.subscription_service,
        "ensure_subscription",
        lambda *_a, **_kw: {"plan_code": "pro", "status": "active", "auto_topup_enabled": True},
    )
    monkeypatch.setattr(
        me_routes.subscription_service,
        "set_auto_topup",
        lambda *_a, **kw: stored.append(kw) or False,
    )

    resp = client.patch("/v1/me/billing/auto-topup", headers=_AUTH, json={"enabled": False})

    assert resp.status_code == 200
    assert stored[0]["enabled"] is False
    assert stored[0]["consent"] is None


# --- the service refuses to arm without a record -----------------------------------


def test_the_service_refuses_to_arm_without_a_consent_record() -> None:
    engine = MagicMock()
    with pytest.raises(ImmediateStartConsentMissingError):
        subscription_service.set_auto_topup(engine, user_id="u1", enabled=True, consent=None)
    engine.begin.assert_not_called()  # refused before any write


# --- the off-session top-up carries the stored record ------------------------------


def _armed_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "plan_code": "pro",
        "status": "active",
        "auto_topup_enabled": True,
        "stripe_customer_id": "cus_1",
        "auto_topup_consent_at": _GIVEN_AT,
        "auto_topup_consent_version": AUTO_TOPUP_CONSENT_VERSION,
    }
    row.update(overrides)
    return row


class _TopupGateway:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def create_off_session_topup(self, **kwargs: Any) -> tuple[str, str]:  # noqa: ANN401
        self.calls.append(kwargs)
        return "in_1", "paid"


def _run_topup(monkeypatch: pytest.MonkeyPatch, row: dict[str, object]) -> tuple[Any, Any]:
    gateway = _TopupGateway()
    monkeypatch.setattr(
        autotopup_module.subscription_service, "get_subscription", lambda *_a, **_kw: row
    )
    monkeypatch.setattr(autotopup_module, "_notify_outcome", lambda *_a, **_kw: None)
    outcome = maybe_auto_topup(
        rls_engine=MagicMock(),
        gateway=gateway,  # type: ignore[arg-type]
        user_id="u1",
        old_balance=250,
        new_balance=50,
        now=_GIVEN_AT + timedelta(days=3),
    )
    return outcome, gateway


def test_an_auto_topup_passes_the_stored_consent_to_the_invoice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome, gateway = _run_topup(monkeypatch, _armed_row())

    assert outcome is AutoTopupOutcome.CHARGED
    (kwargs,) = gateway.calls
    # The time the user ARMED it, never the time of the charge.
    assert kwargs["consent"] == ImmediateStartConsent(
        given_at=_GIVEN_AT, version=AUTO_TOPUP_CONSENT_VERSION
    )


def test_a_row_armed_without_a_recorded_consent_never_reaches_stripe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome, gateway = _run_topup(
        monkeypatch, _armed_row(auto_topup_consent_at=None, auto_topup_consent_version=None)
    )

    assert outcome is AutoTopupOutcome.NOT_ELIGIBLE
    assert gateway.calls == []


# --- the shared predicate: no stored request, not eligible -----------------------------------


@pytest.mark.parametrize(
    "missing",
    [
        {"auto_topup_consent_at": None, "auto_topup_consent_version": None},
        {"auto_topup_consent_at": None},
        {"auto_topup_consent_version": None},
    ],
)
def test_an_armed_active_pro_row_is_not_eligible_without_a_stored_request(
    missing: dict[str, object],
) -> None:
    """The predicate the route's arm probe and the engine share (D-M5-28) refuses on its own;
    the engine's later check is a second guard, not the only one (mutation review)."""
    assert autotopup_module._is_auto_topup_eligible(_armed_row()) is True
    assert autotopup_module._is_auto_topup_eligible(_armed_row(**missing)) is False


# --- each wording has its own id, pinned to its text ---------------------------------------

_EN = Path(__file__).resolve().parents[4] / "web" / "src" / "i18n" / "messages" / "en.json"

#: The en.json key, and the sha256 of its text, each version id was issued for. A text change
#: fails here: give the text a new id in ``billing/consent.py`` and pin the new hash to it.
_PINNED = {
    WITHDRAWAL_CONSENT_VERSION: (
        "immediateStartConsent",
        "a93cbfc41658e8e21225131306a6f820cea9e4aad7fef49edf1943a92b3c3d27",
    ),
    AUTO_TOPUP_CONSENT_VERSION: (
        "autoTopupConsent",
        "8da09e979e9a5fcd5f7cea4554610a5e06abc9342cb7f0da76fb92038ad6bcea",
    ),
}


def test_each_consent_text_is_the_one_its_version_id_was_issued_for() -> None:
    billing = json.loads(_EN.read_text(encoding="utf-8"))["billing"]
    for version, (key, pinned) in _PINNED.items():
        text = billing[key]
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert digest == pinned, (
            f"billing.{key} changed but still claims {version!r}: give it a new version id "
            "in persona_api/billing/consent.py and pin the new hash here"
        )


def test_the_purchase_and_auto_topup_texts_have_separate_ids() -> None:
    assert WITHDRAWAL_CONSENT_VERSION != AUTO_TOPUP_CONSENT_VERSION
    for version in _PINNED:
        assert 0 < len(version) <= 40  # Stripe caps metadata values far above; keys at 40
