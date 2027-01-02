"""Pro opt-in auto-top-up — the adversarial gate (Spec M4, T7b).

``maybe_auto_topup`` fires ONE off-session $10 charge when a Pro, opted-in user's balance
CROSSES below $2 — and NEVER for anyone else. The grant is not done here: the off-session
invoice (a taxed Stripe Invoice for the pack's Price, R9-177 B9) carries
``metadata.payg_credits`` + ``source=auto_topup`` and the ``invoice.paid`` webhook grants the
PAYG lot idempotent on the invoice id. These tests assert the CONCRETE decision + the Stripe
call (mocked, NO real charges):

- crossing (Pro, opted-in) → exactly ONE ``create_off_session_topup`` call → CHARGED;
- a retried trigger for the SAME crossing → the SAME hourly ``idempotency_key`` (Stripe then
  replays the same invoice ⇒ one charge; the grant is invoice-idempotent on top);
- non-Pro (free / plus) → NEVER calls Stripe (NOT_ELIGIBLE);
- Pro opted-OUT → NEVER calls Stripe (NOT_ELIGIBLE);
- 3DS ``authentication_required`` → REQUIRES_ACTION, no crash, no raise;
- not a crossing / no saved card / community (no gateway) → no Stripe call;
- the gateway bills the $10 pack as a taxed off-session invoice with the grant metadata + the key.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona_api.billing.autotopup import (
    AUTO_TOPUP_AMOUNT_CREDITS,
    AutoTopupOutcome,
    maybe_auto_topup,
)
from persona_api.billing.consent import ImmediateStartConsent
from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_FIXED_NOW = datetime(2026, 7, 24, 15, 30, tzinfo=UTC)  # → hourly bucket 2026-07-24-15


class _CardAuthRequiredError(Exception):
    """Mimics ``stripe.CardError`` for a 3DS-required off-session charge (has ``.code``)."""

    code = "authentication_required"


class _FakeGateway:
    """Records ``create_off_session_topup`` calls; configurable to raise 3DS / a generic error."""

    def __init__(self, *, raise_3ds: bool = False, raise_error: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self._raise_3ds = raise_3ds
        self._raise_error = raise_error

    def create_off_session_topup(
        self,
        *,
        customer_id: str,
        credit_amount: int,
        user_id: str,
        idempotency_key: str,
        consent: object,
    ) -> tuple[str, str]:
        self.calls.append(
            {
                "customer_id": customer_id,
                "credit_amount": credit_amount,
                "user_id": user_id,
                "idempotency_key": idempotency_key,
                "consent": consent,
            }
        )
        if self._raise_3ds:
            raise _CardAuthRequiredError
        if self._raise_error:
            msg = "network blip"
            raise RuntimeError(msg)
        return f"pi_{len(self.calls)}", "succeeded"


def _seed(
    engine: Engine,
    uid: str,
    *,
    plan_code: str = "pro",
    enabled: bool = True,
    customer: str | None = "cus_test",
    status: str = "active",
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, :e) ON CONFLICT DO NOTHING"),
            {"u": uid, "e": f"{uid}@x.test"},
        )
        conn.execute(
            text(
                "INSERT INTO subscription "
                "(user_id, plan_code, status, stripe_customer_id, auto_topup_enabled, "
                "auto_topup_consent_at, auto_topup_consent_version) "
                "VALUES (:u, :p, :s, :c, :a, now(), 'test-wording') "
                "ON CONFLICT (user_id) DO UPDATE SET plan_code = :p, status = :s, "
                "stripe_customer_id = :c, auto_topup_enabled = :a, "
                "auto_topup_consent_at = now(), auto_topup_consent_version = 'test-wording'"
            ),
            {"u": uid, "p": plan_code, "s": status, "c": customer, "a": enabled},
        )


def _fire(
    engine: Engine, gw: object, uid: str, *, old: int = 250, new: int = 50
) -> AutoTopupOutcome:
    return maybe_auto_topup(
        rls_engine=engine,
        gateway=gw,  # type: ignore[arg-type] — the fake mirrors the StripeGateway method
        user_id=uid,
        old_balance=old,
        new_balance=new,
        now=_FIXED_NOW,
    )


# --- Fires exactly once for a Pro, opted-in crossing --------------------------


def test_pro_opted_in_crossing_charges_once(migrated_engine: Engine) -> None:
    uid = "u_t7b_pro_on"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True)
    gw = _FakeGateway()

    outcome = _fire(migrated_engine, gw, uid)

    assert outcome is AutoTopupOutcome.CHARGED
    assert len(gw.calls) == 1  # exactly ONE off-session charge
    call = gw.calls[0]
    assert call["credit_amount"] == AUTO_TOPUP_AMOUNT_CREDITS == 1000  # $10
    assert call["customer_id"] == "cus_test"
    assert call["idempotency_key"] == f"autotopup:{uid}:2026-07-24-15"  # hourly bucket


def test_retried_trigger_same_crossing_reuses_idempotency_key(migrated_engine: Engine) -> None:
    """Retry/re-delivery of the SAME crossing → the SAME hourly idempotency_key, so Stripe
    replays the SAME invoice (one charge). The grant is invoice-idempotent on top."""
    uid = "u_t7b_retry"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True)
    gw = _FakeGateway()

    first = _fire(migrated_engine, gw, uid)
    second = _fire(migrated_engine, gw, uid)  # a retried trigger for the same low-balance episode

    assert first is AutoTopupOutcome.CHARGED
    assert second is AutoTopupOutcome.CHARGED
    assert len(gw.calls) == 2
    # The load-bearing anti-double-charge contract: identical key ⇒ Stripe dedupes to one invoice.
    assert gw.calls[0]["idempotency_key"] == gw.calls[1]["idempotency_key"]


# --- NEVER fires for the ineligible (no Stripe call at all) --------------------


def test_non_pro_never_fires(migrated_engine: Engine) -> None:
    for plan in ("free", "plus"):
        uid = f"u_t7b_{plan}"
        _seed(migrated_engine, uid, plan_code=plan, enabled=True)  # even "opted in", non-Pro
        gw = _FakeGateway()

        outcome = _fire(migrated_engine, gw, uid)

        assert outcome is AutoTopupOutcome.NOT_ELIGIBLE, plan
        assert gw.calls == [], f"{plan} must NEVER reach Stripe"


def test_pro_opted_out_never_fires(migrated_engine: Engine) -> None:
    uid = "u_t7b_pro_off"
    _seed(migrated_engine, uid, plan_code="pro", enabled=False)  # Pro but opted OUT
    gw = _FakeGateway()

    outcome = _fire(migrated_engine, gw, uid)

    assert outcome is AutoTopupOutcome.NOT_ELIGIBLE
    assert gw.calls == [], "an opted-out Pro user must NEVER reach Stripe"


def test_inactive_pro_never_fires(migrated_engine: Engine) -> None:
    uid = "u_t7b_pro_pastdue"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True, status="past_due")
    gw = _FakeGateway()

    assert _fire(migrated_engine, gw, uid) is AutoTopupOutcome.NOT_ELIGIBLE
    assert gw.calls == []


# --- Crossing guard: only the actual crossing fires ---------------------------


def test_no_crossing_when_already_below(migrated_engine: Engine) -> None:
    """Already below $2 (old < 200) → NOT a crossing → no-op, no Stripe (fires once per episode)."""
    uid = "u_t7b_already_low"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True)
    gw = _FakeGateway()

    outcome = _fire(migrated_engine, gw, uid, old=150, new=40)  # was already < 200

    assert outcome is AutoTopupOutcome.NOT_CROSSED
    assert gw.calls == []


def test_no_crossing_when_still_above(migrated_engine: Engine) -> None:
    uid = "u_t7b_still_ok"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True)
    gw = _FakeGateway()

    outcome = _fire(migrated_engine, gw, uid, old=500, new=250)  # still >= 200 after the deduct

    assert outcome is AutoTopupOutcome.NOT_CROSSED
    assert gw.calls == []


# --- 3DS + no-card + community fallbacks (graceful, no crash) ------------------


def test_3ds_required_falls_back_on_session(migrated_engine: Engine) -> None:
    uid = "u_t7b_3ds"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True)
    gw = _FakeGateway(raise_3ds=True)

    outcome = _fire(migrated_engine, gw, uid)  # must NOT raise

    assert outcome is AutoTopupOutcome.REQUIRES_ACTION  # → web surfaces an on-session prompt
    assert len(gw.calls) == 1


def test_generic_stripe_error_is_swallowed(migrated_engine: Engine) -> None:
    """A network/Stripe error must be logged + swallowed — never break the completed turn."""
    uid = "u_t7b_err"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True)
    gw = _FakeGateway(raise_error=True)

    outcome = _fire(migrated_engine, gw, uid)  # must NOT raise

    assert outcome is AutoTopupOutcome.ERROR


def test_pro_opted_in_no_saved_card_prompts_on_session(migrated_engine: Engine) -> None:
    uid = "u_t7b_nocard"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True, customer=None)
    gw = _FakeGateway()

    outcome = _fire(migrated_engine, gw, uid)

    assert outcome is AutoTopupOutcome.NO_CUSTOMER
    assert gw.calls == [], "no saved card → no off-session charge attempt"


def test_community_no_gateway_is_disabled(migrated_engine: Engine) -> None:
    uid = "u_t7b_community"
    _seed(migrated_engine, uid, plan_code="pro", enabled=True)

    outcome = maybe_auto_topup(
        rls_engine=migrated_engine,
        gateway=None,  # community / flag-off
        user_id=uid,
        old_balance=250,
        new_balance=50,
        now=_FIXED_NOW,
    )

    assert outcome is AutoTopupOutcome.DISABLED


def test_absent_subscription_row_never_fires(migrated_engine: Engine) -> None:
    """No subscription row = free (T5c) → never eligible, never Stripe."""
    uid = "u_t7b_norow"
    with migrated_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, :e) ON CONFLICT DO NOTHING"),
            {"u": uid, "e": f"{uid}@x.test"},
        )
    gw = _FakeGateway()

    assert _fire(migrated_engine, gw, uid) is AutoTopupOutcome.NOT_ELIGIBLE
    assert gw.calls == []


# --- The gateway builds the correct off-session Stripe request -----------------
#
# The wire shape (a taxed Invoice for the pack's own Price, paid off-session; R9-177 B9)
# is pinned in the unit suite, ``tests/unit/billing/test_autotopup_tax_invoice.py``.
# This leg keeps one end-to-end assertion here: the amount this module decides is the
# credits the gateway stamps, so the webhook grants exactly what was charged.


class _FakeInvoice:
    def __init__(self, invoice_id: str, status: str) -> None:
        self.id = invoice_id
        self.status = status
        self.payments = None  # no PI surfaced: the stamp is skipped, the pay is not


class _RecordingInvoices:
    def __init__(self) -> None:
        self.create_params: dict[str, Any] | None = None
        self.create_options: dict[str, Any] | None = None

    def create(self, *, params: dict[str, Any], options: dict[str, Any]) -> _FakeInvoice:
        self.create_params = params
        self.create_options = options
        return _FakeInvoice("in_live_1", "draft")

    def finalize_invoice(self, invoice_id: str, **_kw: Any) -> _FakeInvoice:  # noqa: ANN401
        return _FakeInvoice(invoice_id, "open")

    def pay(self, invoice_id: str, **_kw: Any) -> _FakeInvoice:  # noqa: ANN401
        return _FakeInvoice(invoice_id, "paid")


class _RecordingInvoiceItems:
    def __init__(self) -> None:
        self.params: dict[str, Any] | None = None

    def create(self, *, params: dict[str, Any], options: dict[str, Any]) -> object:  # noqa: ARG002
        self.params = params
        return object()


class _FakeStripeClient:
    def __init__(self, invoices: _RecordingInvoices, items: _RecordingInvoiceItems) -> None:
        self.invoices = invoices
        self.invoice_items = items


def test_gateway_bills_the_ten_dollar_pack_as_a_taxed_off_session_invoice() -> None:
    """The gateway bills the $10 pack's Price on a taxed invoice whose metadata carries the
    grant (payg_credits) + user_id, rooted on the idempotency_key, so the invoice.paid
    webhook grants 1000 credits idempotent on the invoice id."""
    from persona_api.billing.gateway import StripeGateway

    gw = StripeGateway(
        secret_key="sk_test_dummy",
        publishable_key="pk_test",
        webhook_secret="whsec",
        autotopup_price_id="price_pack_10_test",
    )
    invoices, items = _RecordingInvoices(), _RecordingInvoiceItems()
    gw._client = _FakeStripeClient(invoices, items)  # type: ignore[assignment]  # swap the whole client

    invoice_id, status = gw.create_off_session_topup(
        customer_id="cus_x",
        credit_amount=AUTO_TOPUP_AMOUNT_CREDITS,
        user_id="u_gw",
        idempotency_key="autotopup:u_gw:2026-07-24-15",
        consent=ImmediateStartConsent(given_at=_FIXED_NOW),
    )

    assert (invoice_id, status) == ("in_live_1", "paid")
    assert invoices.create_params is not None
    p = invoices.create_params
    assert p["customer"] == "cus_x"
    assert p["automatic_tax"] == {"enabled": True}  # the same pack is taxed either way
    assert p["metadata"]["payg_credits"] == "1000"  # the webhook grants exactly this
    assert p["metadata"]["user_id"] == "u_gw"
    assert p["metadata"]["source"] == "auto_topup"
    # Ruling 7: the request for an immediate start rides every top-up invoice.
    assert p["metadata"]["immediate_start_consent"] == "true"
    assert p["metadata"]["immediate_start_consent_at"] == _FIXED_NOW.isoformat()
    assert invoices.create_options == {"idempotency_key": "autotopup:u_gw:2026-07-24-15:invoice"}
    assert items.params is not None
    assert items.params["pricing"] == {"price": "price_pack_10_test"}  # never an ad-hoc amount
    assert "amount" not in items.params


# --- A charge with nobody looking (R9-418) ------------------------------------


def test_a_background_charge_on_the_real_ledger_queues_one_trigger(
    migrated_engine: Engine,
) -> None:
    """From 201 to 196 credits: one job, also when the charge is delivered twice."""
    from persona_api.config import APIConfig, Edition
    from persona_api.editions import build_background_credits_policy

    uid = "u_r9_418"
    _seed(migrated_engine, uid)
    with migrated_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO credits (user_id, balance) VALUES (:u, 201) "
                "ON CONFLICT (user_id) DO UPDATE SET balance = 201"
            ),
            {"u": uid},
        )
    policy = build_background_credits_policy(
        APIConfig(
            edition=Edition.cloud,
            background_limit_enabled=True,
            billing_stripe_enabled=True,
            stripe_secret_key="not-a-key",
        ),
        rls_engine=migrated_engine,
    )
    for _delivery in range(2):
        policy.capture_up_to_idempotent(
            rls_engine=migrated_engine,
            user_id=uid,
            amount=5,
            reason="task_leg_background:estimate_static",
            billing_key="task_r9_418:leg:1",
        )
    with migrated_engine.begin() as conn:
        jobs = conn.execute(
            text("SELECT type, payload FROM jobs WHERE owner_id = :u"), {"u": uid}
        ).all()
    assert [(job.type, job.payload["old_balance"], job.payload["new_balance"]) for job in jobs] == [
        ("auto_topup_trigger", 201, 196)
    ]


@pytest.mark.parametrize("choice", ["for_good", "this_month"])
def test_either_way_of_lifting_the_limit_counts(migrated_engine: Engine, choice: str) -> None:
    """Both let background work use all credits, so for both it must not buy more (R9-418)."""
    from persona_api.services.background_limit import (
        choose_background_limit,
        has_lifted_limit,
        month_usage,
    )

    uid = f"u_r9_418_{choice}"
    _seed(migrated_engine, uid)
    now = datetime.now(UTC)
    assert has_lifted_limit(migrated_engine, user_id=uid, now=now) is False
    if choice == "for_good":
        choose_background_limit(migrated_engine, user_id=uid, now=now, enabled=False)
    else:
        month = month_usage(migrated_engine, user_id=uid, now=now).month
        choose_background_limit(migrated_engine, user_id=uid, now=now, continue_month=month.start)
    assert has_lifted_limit(migrated_engine, user_id=uid, now=now) is True
