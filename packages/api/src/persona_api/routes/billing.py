"""Billing routes (Spec M4, T2) — the Stripe surface, gated dark.

Every billing entrypoint runs through :func:`require_billing_gateway`: a community /
flag-off install has ``app.state.stripe_gateway is None`` → **404** (the surface
conceptually does not exist), never a partial response or a 500. T2a ships only the
read-only ``GET /v1/billing/config`` (the publishable key the web needs for Stripe.js);
T2b adds checkout + portal, T3 the webhook — all behind the same gate.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from persona.billing import PAYG_PACKS, all_plans, get_payg_pack, payg_pack_code
from persona.logging import get_logger

from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.billing import (
    StripeGateway,
    WebhookContext,
    WebhookVerificationError,
    verify_and_dispatch,
)
from persona_api.billing.autotopup import (
    AUTO_TOPUP_AMOUNT_CREDITS,
    AUTO_TOPUP_THRESHOLD_CREDITS,
)
from persona_api.billing.consent import ImmediateStartConsent
from persona_api.billing.withdrawal import Purchase, purchases, withdraw
from persona_api.billing.withdrawal_email import confirm_by_email
from persona_api.config import Edition
from persona_api.errors import BillingProviderUnavailableError
from persona_api.schemas import (
    BillingConfigResponse,
    CheckoutRequest,
    CheckoutSessionResponse,
    PackCheckoutRequest,
    PaygPackOut,
    PlanOut,
    PortalSessionResponse,
    PurchaseOut,
    PurchasesResponse,
    WithdrawalResponse,
)
from persona_api.services import subscription_service, user_service

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_T = TypeVar("_T")

_log = get_logger("api.billing.routes")

router = APIRouter(prefix="/v1/billing", tags=["billing"])

__all__ = ["require_billing_gateway", "router"]


def require_billing_gateway(request: Request) -> StripeGateway:
    """Resolve the active Stripe gateway, or 404 when billing is disabled.

    The single dark-flag gate for every billing entrypoint (T2b checkout/portal +
    T3 webhook all depend on it). ``app.state.stripe_gateway`` is ``None`` on a
    community / flag-off boot (:func:`~persona_api.editions.factory.build_stripe_gateway`
    returns ``None``), so this 404s the whole surface there.
    """
    gateway: StripeGateway | None = getattr(request.app.state, "stripe_gateway", None)
    if gateway is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="billing is not enabled")
    return gateway


_STRIPE_UNAVAILABLE_DETAIL = "the payment provider is unavailable; nothing was charged"


def _stripe_call(what: str, call: Callable[[], _T]) -> _T:
    """Run one Stripe-backed call, converting a provider failure into a clean 502.

    Spec M5 (T3-fix). Every Stripe call in this module goes through here. Without it a
    Stripe outage (or a bad key) escapes as a **500 with a stack trace** — leaking
    internals and giving the web no structured error, so the purchase button spins
    forever instead of saying nothing was charged.

    Catch-at-the-boundary is deliberate (ENGINEERING_STANDARDS §1): the provider SDK's
    exceptions stop at the seam that owns the provider. ``502`` rather than a 4xx because
    the caller did nothing wrong — the dependency is down. No session is created when
    this fires, so there is no partial state and nothing to reconcile.
    """
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 — the provider seam: ANY SDK failure maps here
        _log.warning(
            "stripe call failed ({what}); returning 502: {err}", what=what, err=repr(exc)[:200]
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=_STRIPE_UNAVAILABLE_DETAIL
        ) from BillingProviderUnavailableError(_STRIPE_UNAVAILABLE_DETAIL)


def _call_with_customer(
    request: Request,
    gateway: StripeGateway,
    user: AuthenticatedUser,
    what: str,
    call: Callable[[str], _T],
) -> _T:
    """Run ``call`` with the caller's own Stripe customer id, created if there is none yet.

    When the stored customer was deleted at Stripe (by hand, in the dashboard), Stripe refuses
    every session for it, and the caller could never buy or open the portal again (R9-453).
    Then a new customer takes its place on the caller's row and ``call`` runs once more.
    Nothing was opened for the deleted one. Stripe is asked only after a refusal, so a normal
    checkout makes no extra call. Every other failure is :func:`_stripe_call`'s 502.
    """
    rls_engine = request.app.state.rls_engine
    customer_id = _stripe_call(
        "resolve_customer",
        lambda: subscription_service.resolve_stripe_customer(
            rls_engine, user_id=user.id, email=user.email, gateway=gateway
        ),
    )

    def _once_more_if_deleted() -> _T:
        try:
            return call(customer_id)
        except Exception as exc:
            if not gateway.customer_was_deleted(customer_id=customer_id, error=exc):
                raise
        _log.warning(
            "the stored stripe customer was deleted at Stripe; making a new one "
            "(user {user_id}, deleted customer {customer_id})",
            user_id=user.id,
            customer_id=customer_id,
        )
        return call(
            subscription_service.set_replacement_customer(
                rls_engine,
                user_id=user.id,
                email=user.email,
                deleted_customer_id=customer_id,
                gateway=gateway,
            )
        )

    return _stripe_call(what, _once_more_if_deleted)


@router.get("/config", response_model=BillingConfigResponse)
async def get_billing_config(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),  # noqa: ARG001 — auth-gated read
) -> BillingConfigResponse:
    """The client-side billing config + the plan/pack catalog (Spec M4 T2a; M5 B3).

    404 when billing is disabled (community / flag-off). Never returns the secret key —
    only the client-safe publishable key.

    The catalog (D-M5-25) is projected straight from ``persona.billing.plans``, the
    owner-locked single source of truth, so the web renders prices and allowances it can
    never hardcode and can never drift from when the owner changes a number. It
    describes the OFFERING only — caller state lives on ``GET /v1/me/wallet``
    (D-M5-12), so the two responses cannot disagree about the same fact.
    """
    gateway = require_billing_gateway(request)
    return BillingConfigResponse(
        enabled=True,
        publishable_key=gateway.publishable_key,
        plans=[
            PlanOut(
                code=str(plan.code),
                monthly_price_credits=plan.monthly_price_credits,
                included_allowance_credits=plan.included_allowance_credits,
                auto_topup_eligible=plan.auto_topup_eligible,
                is_default=plan.is_default,
            )
            for plan in all_plans()
        ],
        # ``payg_pack_code`` is the inverse of the ``get_payg_pack`` lookup the pack
        # checkout route uses, so a rendered pack posts straight back to
        # ``/v1/billing/checkout/pack`` with no client-side code mapping to drift.
        packs=[
            PaygPackOut(
                code=payg_pack_code(pack),
                price_credits=pack.price_credits,
                granted_credits=pack.granted_credits,
                expiry_months=pack.expiry_months,
            )
            for pack in PAYG_PACKS
        ],
        auto_topup_threshold_credits=AUTO_TOPUP_THRESHOLD_CREDITS,
        auto_topup_amount_credits=AUTO_TOPUP_AMOUNT_CREDITS,
        withdrawals_enabled=request.app.state.config.withdrawals_enabled,
    )


_SECOND_SUBSCRIPTION_DETAIL = (
    "you already have a subscription; manage or cancel it in Manage subscription "
    "before choosing a plan here"
)


def _row_claims_a_subscription(row: Mapping[str, object] | None) -> bool:
    """The row says a subscription is still on: a stored id or a paid plan, not ended.

    Wider than ``has_live_subscription`` on purpose: it only decides whether a checkout
    Stripe lets through is worth a WARNING about the row (a stale paid plan with no id is
    exactly such a row), never whether to refuse.
    """
    if row is None:
        return False
    claims = bool(row.get("stripe_subscription_id")) or (
        str(row.get("plan_code") or "free") != "free"
    )
    status_ = str(row.get("status") or "")
    return claims and status_ not in subscription_service.ENDED_SUBSCRIPTION_STATUSES


def _refuse_a_second_subscription(
    request: Request, gateway: StripeGateway, *, user_id: str
) -> None:
    """409 while the caller already has a subscription that can bill (R9-349).

    A subscribe Checkout Session always creates a NEW Stripe subscription on the
    customer; it never replaces one. Without this a Plus subscriber who picked Pro got
    a second subscription, the webhook overwrote the stored id, and the first kept
    billing with nothing in the app pointing at it.

    Stripe decides, not the stored row: the row lags the webhooks (a refusal from it
    alone races them) and can go stale (a refusal from it alone could lock a user out
    for good). So with a stored customer the gateway lists that customer's
    subscriptions; any one not ended refuses. A row that claims a live subscription
    Stripe does not have is logged and let through. No customer yet means nothing at
    Stripe can bill. A Stripe error is the route's usual 502, with no checkout opened.
    Packs do not come through here: they are one-off payments, never a subscription.
    """
    row = subscription_service.get_subscription(request.app.state.rls_engine, user_id=user_id)
    customer_id = str(row.get("stripe_customer_id") or "") if row is not None else ""
    if not customer_id:
        return
    live = _stripe_call(
        "list_live_subscriptions",
        lambda: gateway.list_live_subscription_ids(customer_id=customer_id),
    )
    if live:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=_SECOND_SUBSCRIPTION_DETAIL
        )
    if _row_claims_a_subscription(row):
        stored = str(row.get("stripe_subscription_id") or "") if row is not None else ""
        _log.warning(
            "checkout: the stored row claims a live subscription Stripe does not have; "
            "proceeding (user {user_id}, stored subscription {stored})",
            user_id=user_id,
            stored=stored or "none",
        )


@router.post("/checkout", response_model=CheckoutSessionResponse)
async def create_checkout(
    request: Request,
    body: CheckoutRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> CheckoutSessionResponse:
    """Start a subscribe Checkout Session for the caller's own account (Spec M4, T2b).

    Resolves the plan's Stripe Price id from config (400 if the plan is not purchasable /
    the owner has not configured its Price id), reuses-or-creates the caller's ONE Stripe
    customer (stored on their own RLS-scoped ``subscription`` row), and returns the hosted
    checkout url with Stripe Tax on. 404 when billing is disabled; 401 unauthenticated;
    409 while Stripe shows the caller a subscription that can still bill (R9-349; it is
    managed or cancelled in the portal). The session is bound to the caller's customer,
    so a user can never check out for another tenant.

    The body must carry ``immediate_start_consent: true`` (422 otherwise); the request is
    stamped on the session with the time it arrived here (D-OWNER-12-10-b, ruling 7). The
    422 comes from the request schema, so it is decided before the 409 guard, whose
    subscription list is the first Stripe call and comes before any customer or session.
    """
    consent = ImmediateStartConsent(given_at=datetime.now(UTC))
    gateway = require_billing_gateway(request)
    config = request.app.state.config
    price_id = config.stripe_price_id(body.plan_code)
    if not price_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"plan {body.plan_code!r} is not purchasable (no Stripe Price configured)",
        )
    _refuse_a_second_subscription(request, gateway, user_id=user.id)
    url = _call_with_customer(
        request,
        gateway,
        user,
        "create_subscription_checkout",
        lambda customer_id: gateway.create_subscription_checkout(
            customer_id=customer_id,
            price_id=price_id,
            success_url=config.stripe_checkout_success_url,
            cancel_url=config.stripe_checkout_cancel_url,
            user_id=user.id,
            consent=consent,
        ),
    )
    return CheckoutSessionResponse(url=url)


@router.post("/checkout/pack", response_model=CheckoutSessionResponse)
async def create_pack_checkout(
    request: Request,
    body: PackCheckoutRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> CheckoutSessionResponse:
    """Start a one-time PAYG dollar-pack Checkout Session for the caller (Spec M4, T4a).

    Resolves the pack's Price id from config (400 if the owner has not configured it) + its
    credit amount from the registry, reuses-or-creates the caller's ONE Stripe customer, and
    returns the hosted checkout url (Stripe Tax on; the card is saved for Pro auto-top-up).
    The grant happens on ``payment_intent.succeeded`` (T4a webhook handler). 404 when dark;
    401 unauthenticated; scoped to the caller. Like a plan, it needs
    ``immediate_start_consent: true`` and stamps it on the session (ruling 7).
    """
    consent = ImmediateStartConsent(given_at=datetime.now(UTC))
    gateway = require_billing_gateway(request)
    config = request.app.state.config
    pack = get_payg_pack(body.pack)
    price_id = config.stripe_price_for_pack(body.pack)
    if pack is None or not price_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"pack {body.pack!r} is not purchasable (no Stripe Price configured)",
        )
    url = _call_with_customer(
        request,
        gateway,
        user,
        "create_payg_checkout",
        lambda customer_id: gateway.create_payg_checkout(
            customer_id=customer_id,
            price_id=price_id,
            credit_amount=pack.granted_credits,
            user_id=user.id,
            success_url=config.stripe_checkout_success_url,
            cancel_url=config.stripe_checkout_cancel_url,
            consent=consent,
        ),
    )
    return CheckoutSessionResponse(url=url)


@router.post("/portal", response_model=PortalSessionResponse)
async def create_portal(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PortalSessionResponse:
    """Open the Stripe billing portal for the caller (Spec M4, T2b).

    Self-serve plan change / cancel / payment-method / invoices; the changes flow back
    as the T3 webhook lifecycle. Reuses the caller's own customer (RLS-scoped). 404 when
    disabled; 401 unauthenticated.
    """
    gateway = require_billing_gateway(request)
    config = request.app.state.config
    url = _call_with_customer(
        request,
        gateway,
        user,
        "create_portal_session",
        lambda customer_id: gateway.create_portal_session(
            customer_id=customer_id, return_url=config.stripe_portal_return_url
        ),
    )
    return PortalSessionResponse(url=url)


def _require_withdrawals(request: Request) -> None:
    """404 unless billing is on and the operator switched withdrawals on (R9-456)."""
    require_billing_gateway(request)
    if not request.app.state.config.withdrawals_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="withdrawals are not enabled"
        )


def _purchase_out(purchase: Purchase) -> PurchaseOut:
    return PurchaseOut(
        id=purchase.id,
        kind=purchase.kind,
        product=purchase.product,
        purchased_at=purchase.purchased_at,
        withdraw_until=purchase.withdraw_until,
        price_credits=purchase.price_credits,
        refund_cents=purchase.refund_cents,
        requested_at=purchase.requested_at,
        refunded_at=purchase.refunded_at,
    )


@router.get("/purchases", response_model=PurchasesResponse)
async def get_purchases(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PurchasesResponse:
    """What the caller can withdraw from, and what they withdrew from (R9-456).

    The credit packs and the plan they paid for in the last 14 days, each with what would be
    refunded now, and every withdrawal of theirs as it was stored. 404 where it is off.
    """
    _require_withdrawals(request)
    found = await run_in_threadpool(
        purchases, request.app.state.rls_engine, user_id=user.id, now=datetime.now(UTC)
    )
    return PurchasesResponse(purchases=[_purchase_out(p) for p in found])


@router.post("/purchases/{purchase_id}/withdraw", response_model=WithdrawalResponse)
async def withdraw_from_purchase(
    request: Request,
    purchase_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> WithdrawalResponse:
    """Withdraw from one of the caller's purchases (R9-456).

    Stores the request once, with its time and what is refunded, and takes the credits that are
    paid back off the balance. Safe to repeat: the answer is then the stored request. Nothing
    is sent to Stripe; the operator makes the refund there. ``emailed`` says whether a
    confirmation went out, and is null for a repeated request, which does not know.

    404 where it is off, and for a purchase that is not the caller's or whose 14 days are over.
    """
    _require_withdrawals(request)
    rls_engine = request.app.state.rls_engine
    done = await run_in_threadpool(
        withdraw, rls_engine, user_id=user.id, purchase_id=purchase_id, now=datetime.now(UTC)
    )
    if done is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no such purchase to withdraw from"
        )
    purchase, is_new = done
    emailed: bool | None = None
    if is_new:
        profile = await run_in_threadpool(
            user_service.get_user_profile, rls_engine, user_id=user.id
        )
        emailed = await confirm_by_email(
            getattr(request.app.state, "embedded_connectors", None),
            purchase,
            to=str((profile or {}).get("email") or ""),
        )
    return WithdrawalResponse(purchase=_purchase_out(purchase), emailed=emailed)


@router.post("/webhook")
async def stripe_webhook(request: Request) -> dict[str, bool]:
    """The Stripe webhook — the payment system's security boundary (Spec M4, T3a).

    **UNAUTHENTICATED** (Stripe calls it server-to-server): the SIGNATURE is the only
    auth. Deliberately carries NO ``Depends(get_current_user)`` and NO Pydantic body
    model — a body model would auto-parse + re-encode the payload and break the HMAC.

    The RAW request body is read (``await request.body()``) BEFORE any parsing and
    verified against ``PERSONA_STRIPE_WEBHOOK_SECRET``. An absent header / forged or
    stale signature / malformed body → **400 with ZERO side effect** (rejected before
    any handler runs). A verified event dispatches to its handler (T3b; idempotent on
    ``event.id``); an unhandled type is a 200 no-op (never 4xx — that makes Stripe
    retry forever). 404 when billing is disabled (the dark gate).
    """
    gateway = require_billing_gateway(request)
    # RAW bytes, before any JSON parsing (the re-serialisation footgun).
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")
    stripe_client = gateway.client
    if stripe_client is None and request.app.state.config.edition is Edition.cloud:
        # Without it a subscription event fails (R9-395), and a subscription made for an erased
        # account's Customer cannot be cancelled (R9-284 T9, round 3 LOW-6).
        _log.warning(
            "stripe webhook: the gateway has no client; subscription events fail and the "
            "erased-account guard is off"
        )
    context = WebhookContext(
        rls_engine=request.app.state.rls_engine,
        # admin_engine is used ONLY for the read-only customer→user resolve (never a write).
        admin_engine=request.app.state.admin_engine,
        credits_policy=request.app.state.credits_policy,
        config=request.app.state.config,
        stripe_client=stripe_client,
    )
    try:
        # In the threadpool: the handlers read the database and call Stripe (R9-284 T9
        # review L-2, R9-395); neither may block the event loop.
        await run_in_threadpool(
            verify_and_dispatch,
            gateway=gateway,
            dispatcher=request.app.state.webhook_dispatcher,
            payload=payload,
            sig_header=sig_header,
            context=context,
        )
    except WebhookVerificationError as exc:
        # Bare 400 — never echo the reason/payload to an unauthenticated caller.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="invalid webhook signature"
        ) from exc
    return {"received": True}
