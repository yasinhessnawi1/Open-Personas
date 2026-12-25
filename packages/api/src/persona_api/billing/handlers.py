"""Stripe subscription-lifecycle handlers (Spec M4, T3b).

Each handler applies one VERIFIED event (T3a already checked the signature). The
security invariant (Option A): the target user is resolved by a single READ-ONLY
``stripe_customer_id → user_id`` lookup on ``admin_engine``; then ``current_user_id``
is set to that user and EVERY write runs on ``rls_engine`` (RLS-scoped) — so a handler
bug can only ever touch the resolved user's rows. A ``metadata.user_id`` tripwire (set
by us at checkout) must match the DB resolution when present; an unknown customer is a
safe no-op (200, zero write).

The load-bearing money handler is ``invoice.paid``: it RESETS the allowance to the
plan's amount via :meth:`CreditsPolicy.reset_allowance_idempotent`, keyed on the invoice
id, so a re-delivery resets exactly once (never re-inflating a spent-down balance).

The subscription row itself is never written from an event's payload: Stripe promises no
event order, so each such event only makes us ask Stripe and store its answer
(:func:`_sync_subscription`).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from persona.billing import PAYG_PACKS, PaygPack, get_plan
from persona.billing.plans import ENTITLED_SUBSCRIPTION_STATUSES
from persona.logging import get_logger

from persona_api.billing.account_erasure import cancel_if_erased
from persona_api.billing.gateway import AUTO_TOPUP_SOURCE, list_live_subscriptions
from persona_api.editions import build_background_hold
from persona_api.errors import SubscriptionSyncError
from persona_api.jobs.queue import JobQueue
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import subscription_service
from persona_api.services.background_limit import CATCH_UP_WITHIN

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import stripe

    from persona_api.billing.events import WebhookContext

__all__ = ["lifecycle_handlers"]

_log = get_logger("api.billing.handlers")


# --- Stripe object field extraction ------------------------------------------
#
# ``event.data.object`` is a ``stripe.StripeObject`` — NOT a dict/Mapping (no ``.get``),
# but it supports SUBSCRIPT access (``obj["k"]`` → value, ``KeyError`` if missing) and
# list indexing. ``_field`` navigates a path safely (any missing/None hop → ``None``).


def _obj(event: stripe.Event) -> Any:  # noqa: ANN401 — a StripeObject (dynamic)
    """The event's ``data.object`` (a StripeObject; access via :func:`_field`)."""
    return event.data.object


def _field(obj: Any, *path: str | int) -> Any:  # noqa: ANN401 — StripeObject navigation
    """Safely navigate ``obj[path[0]][path[1]]…`` (StripeObject subscript / list index).

    Any missing key, ``None`` hop, or out-of-range index → ``None`` (never raises).
    """
    node = obj
    for key in path:
        if node is None:
            return None
        try:
            node = node[key]
        except (KeyError, IndexError, TypeError):
            return None
    return node


# Stripe moved several fields in API version 2025-03-31. An event has the shape of the
# version its webhook endpoint is set to, an object the SDK returns has the new one, so each
# read below knows both (the new shape as in the installed SDK's own types).


def _nested_price_id(container: Any) -> str | None:  # noqa: ANN401
    """The first line/item's Price id from an invoice or subscription object.

    A subscription item, and an invoice line in the old shape: ``price.id``. An invoice line
    in the new shape: ``pricing.price_details.price``. Resolving the plan from the INVOICE
    LINE price (rather than the stored subscription row) is robust vs event ordering.
    """
    for collection in ("lines", "items"):
        for price_path in (("price", "id"), ("pricing", "price_details", "price")):
            price_id = _field(container, collection, "data", 0, *price_path)
            if price_id:
                return str(price_id)
    return None


def _metadata_user_id(container: Any) -> str | None:  # noqa: ANN401
    """The ``user_id`` we stamped at checkout, from the object's metadata (the tripwire).

    On a session or subscription: ``metadata``. On an invoice: the subscription's metadata,
    under ``parent.subscription_details`` (new shape) or ``subscription_details`` (old).
    Absent → ``None`` (DB resolution stands).
    """
    for path in ((), ("parent", "subscription_details"), ("subscription_details",)):
        uid = _field(container, *path, "metadata", "user_id")
        if uid:
            return str(uid)
    return None


def _invoice_subscription_id(invoice: Any) -> str | None:  # noqa: ANN401
    """The subscription an invoice bills (new shape, then old); ``None`` for a one-off one."""
    subscription_id = _field(invoice, "parent", "subscription_details", "subscription") or _field(
        invoice, "subscription"
    )
    return str(subscription_id) if subscription_id else None


def _period_bound(sub: Any, name: str) -> datetime | None:  # noqa: ANN401
    """``current_period_start`` / ``_end``: on the item (new shape) or the subscription (old)."""
    return _epoch_to_dt(_field(sub, "items", "data", 0, name) or _field(sub, name))


def _ends_with_its_period(sub: Any, period_end: datetime | None) -> bool:  # noqa: ANN401
    """Whether the subscription stops at ``period_end`` instead of renewing.

    Stripe's API can say so in two ways: with the ``cancel_at_period_end`` flag, or with a
    ``cancel_at`` date that is the period's end.
    """
    cancel_at = _epoch_to_dt(_field(sub, "cancel_at"))
    return bool(_field(sub, "cancel_at_period_end")) or (
        cancel_at is not None and period_end is not None and cancel_at <= period_end
    )


def _epoch_to_dt(epoch: object) -> datetime | None:
    """A Stripe unix-epoch field → an aware UTC datetime (``None`` if absent)."""
    if not epoch:
        return None
    return datetime.fromtimestamp(int(cast("int", epoch)), tz=UTC)


def _utc_month() -> str:
    """The current UTC calendar month ``'YYYY-MM'`` — matches T6's DB ``to_char`` marker."""
    return datetime.now(UTC).strftime("%Y-%m")


# --- resolve + scope + tripwire (the security core) ---------------------------


def _apply_scoped(context: WebhookContext, container: Any, write_fn: Callable[[str], None]) -> None:  # noqa: ANN401
    """Resolve the customer's user, verify the tripwire, then run ``write_fn`` RLS-scoped.

    The admin engine does ONLY the read-only resolve; ``write_fn`` runs with
    ``current_user_id`` set to the resolved user, so its writes (on ``context.rls_engine``)
    are RLS-enforced. Unknown customer → no-op; ``metadata.user_id`` mismatch → refuse.
    """
    customer = _field(container, "customer")
    if not customer:
        return  # no customer on the event → nothing to scope
    customer_id = str(customer)
    user_id = subscription_service.resolve_user_by_customer(
        context.admin_engine, stripe_customer_id=customer_id
    )
    if user_id is None:
        _log.info("stripe webhook: unknown customer — no-op", customer_id=customer_id)
        return  # safe no-op, zero write
    meta_uid = _metadata_user_id(container)
    if meta_uid is not None and meta_uid != user_id:
        # The customer→user binding (DB) and the metadata we stamped disagree — refuse.
        _log.warning(
            "stripe webhook: metadata.user_id mismatch — refusing",
            customer_id=customer_id,
            db_user=user_id,
            meta_user=meta_uid,
        )
        return  # refuse, zero write
    _write_as(user_id, write_fn)


def _write_as(user_id: str, write_fn: Callable[[str], None]) -> None:
    """Run ``write_fn`` with the RLS scope set to ``user_id``."""
    token = current_user_id.set(user_id)
    try:
        write_fn(user_id)
    finally:
        current_user_id.reset(token)


def _grant_paid(context: WebhookContext, container: Any, write_fn: Callable[[str], None]) -> None:  # noqa: ANN401
    """Like :func:`_apply_scoped`, for credits that were paid for: no refusal is silent.

    A customer deleted at Stripe is replaced on the user's row (R9-453), and a payment made
    before that can still arrive naming the old one. It goes to its buyer when Stripe holds
    our own record of the replacement; otherwise nothing is granted and an ERROR says so.

    The customer is resolved once: asked again, after a replacement in between, the same
    question would find nobody.
    """
    customer_id = str(_field(container, "customer") or "")
    user_id = (
        subscription_service.resolve_user_by_customer(
            context.admin_engine, stripe_customer_id=customer_id
        )
        if customer_id
        else None
    )
    if user_id is None:
        user_id = _buyer_of_a_replaced_customer(context, container, customer_id=customer_id)
    if user_id is None:
        _log.error(
            "stripe webhook: paid credits were not granted, no user matches the payment",
            event_id=context.event_id,
        )
        return
    if _metadata_user_id(container) not in (None, user_id):
        _log.error(
            "stripe webhook: paid credits were not granted, the payment names another user",
            event_id=context.event_id,
        )
        return
    _write_as(user_id, write_fn)


def _buyer_of_a_replaced_customer(
    context: WebhookContext,
    container: Any,  # noqa: ANN401
    *,
    customer_id: str,
) -> str | None:
    """The user whose customer ``customer_id`` was replaced by us, or ``None`` if unproven.

    The payment's stamp alone is not enough. The stamped user's customer of today must carry
    what we wrote when we made it: this user, in place of this very customer. Only our secret
    key can write either. A failed read raises, so Stripe delivers the event again.
    """
    user_id = _metadata_user_id(container)
    if not customer_id or user_id is None or context.stripe_client is None:
        return None
    # A read, like the resolve above: no write goes through the admin engine.
    row = subscription_service.get_subscription(context.admin_engine, user_id=user_id)
    current = str(row.get("stripe_customer_id") or "") if row is not None else ""
    if not current:
        return None
    customer = context.stripe_client.customers.retrieve(current)
    ours = (
        _field(customer, "metadata", "user_id") == user_id
        and _field(customer, "metadata", subscription_service.REPLACES_KEY) == customer_id
    )
    return user_id if ours else None


# --- the per-event handlers ---------------------------------------------------


def _cancelled_for_an_erased_account(
    context: WebhookContext,
    container: Any,  # noqa: ANN401
    subscription_id: str,
) -> bool:
    """R9-284 T9 (review M4): a subscription for a Customer no user owns any more is checked
    against the erasure relabel and, if it is an erased account's, cancelled at once. Only for
    an unknown customer, so the normal path makes no extra Stripe call."""
    customer = str(_field(container, "customer") or "")
    if not customer or context.stripe_client is None or not subscription_id:
        return False
    if subscription_service.resolve_user_by_customer(
        context.admin_engine, stripe_customer_id=customer
    ):
        return False
    return cancel_if_erased(
        context.stripe_client, customer_id=customer, subscription_id=subscription_id
    )


#: How often one webhook asks Stripe again after another webhook changed the row meanwhile.
_SYNC_ATTEMPTS = 3


def _sync_subscription(context: WebhookContext, *, user_id: str, customer_id: str) -> None:
    """Make the user's row say what Stripe says NOW about the customer's subscriptions.

    THE RULE: an event is only the signal to look; what it says about the subscription is
    never stored. Of the customer's subscriptions that have begun and not ended, the row gets
    the one on a plan of ours, a paid-up one before one that is not, then the newest. With
    none left the row is free. So no order of events matters: a late ``updated`` finds the
    subscription ended, the end of an old one finds the one still paid for, and of a first
    purchase ``updated`` or ``checkout.session.completed``, whichever comes first, stores the
    plan, its id and its period together.

    A failed read raises, the route answers 5xx, and Stripe delivers the event again. A write
    lands only if nothing wrote the row since before our read; else we read again.
    """
    if context.stripe_client is None:
        raise SubscriptionSyncError(
            "no Stripe client to read the subscription from", context={"user_id": user_id}
        )
    for _ in range(_SYNC_ATTEMPTS):
        row = subscription_service.get_subscription(context.rls_engine, user_id=user_id)
        if row is None:
            return  # the account was erased since the customer was resolved
        live = list_live_subscriptions(context.stripe_client, customer_id=customer_id)
        if subscription_service.store_subscription_state(
            context.rls_engine,
            user_id=user_id,
            expected_updated_at=cast("datetime", row["updated_at"]),
            **_state_to_store(context, live, row=row, user_id=user_id),
        ):
            return
    raise SubscriptionSyncError(
        "the subscription row kept changing while Stripe was read", context={"user_id": user_id}
    )


def _release_waiting_work(context: WebhookContext, *, user_id: str) -> None:
    """Start the background work that waited for next month, if there is room again (R9-094).

    An upgrade raises the limit at once. At a renewal the work is due within hours anyway and
    keeps its time, because the new month's credits only come with the paid invoice. Never
    raises: the plan is stored, and the work goes on at its own time.
    """
    try:
        held_until = build_background_hold(context.config, rls_engine=context.rls_engine)
        if held_until is None or held_until(user_id, "") is not None:
            return
        now = datetime.now(UTC)
        released = JobQueue(context.rls_engine).release_held(
            user_id, now=now, due_after=now + CATCH_UP_WITHIN
        )
    except Exception as exc:  # noqa: BLE001 - see above
        _log.warning("held background work was not released: {err}", err=str(exc), user_id=user_id)
        return
    if released:
        _log.info("held background work goes on", user_id=user_id, jobs=released)


def _state_to_store(
    context: WebhookContext,
    live: list[Any],
    *,
    row: Mapping[str, object],
    user_id: str,
) -> dict[str, Any]:
    """The row's subscription columns for the customer's ``live`` subscriptions."""
    # One stamped for another user is never this user's plan: the same check the event gets in
    # ``_apply_scoped``. One without a stamp (made by hand in Stripe) is the customer's own.
    own = [s for s in live if _metadata_user_id(s) in (None, user_id)]
    # The first payment of an ``incomplete`` one has not gone through: nothing is bought yet.
    begun = [s for s in own if _field(s, "status") != "incomplete"]
    if not begun:
        return {
            "plan_code": "free",
            "status": "canceled",
            "stripe_subscription_id": None,
            "current_period_start": None,
            "current_period_end": None,
            "cancel_at_period_end": False,
        }

    def _plan(sub: Any) -> str | None:  # noqa: ANN401
        return context.config.plan_code_for_price(_nested_price_id(sub) or "")

    sub = max(
        begun,
        key=lambda s: (
            _plan(s) is not None,
            _field(s, "status") in ENTITLED_SUBSCRIPTION_STATUSES,
            _field(s, "created") or 0,
        ),
    )
    subscription_id = str(_field(sub, "id") or "")
    if len(begun) > 1:
        # The checkout route refuses a second subscription, so this should never fire; if it
        # does, both may bill. Nothing is cancelled automatically: which one the customer
        # meant to keep is a human call (R9-349).
        _log.error(
            "stripe webhook: the customer has a second subscription that may still bill",
            user_id=user_id,
            stored_subscription_id=subscription_id,
            other_subscription_ids=[str(_field(s, "id")) for s in begun if s is not sub],
        )
    plan_code = _plan(sub)
    period_start = _period_bound(sub, "current_period_start")
    period_end = _period_bound(sub, "current_period_end")
    if plan_code is None or period_start is None or period_end is None:
        _log.warning(
            "stripe webhook: a customer's subscription matches no plan or has no period",
            user_id=user_id,
            subscription_id=subscription_id,
            price_id=_nested_price_id(sub),
        )
    if plan_code is None:
        # A price we do not know never grants a plan, nor takes away the one this same
        # subscription already has (a Price id that left the config).
        same = row.get("stripe_subscription_id") == subscription_id
        plan_code = str(row.get("plan_code") or "free") if same else "free"
    return {
        "plan_code": plan_code,
        "status": str(_field(sub, "status") or ""),
        "stripe_subscription_id": subscription_id,
        "current_period_start": period_start,
        "current_period_end": period_end,
        "cancel_at_period_end": _ends_with_its_period(sub, period_end),
    }


def _apply_sync(context: WebhookContext, container: Any) -> None:  # noqa: ANN401
    """:func:`_sync_subscription` for the event object's customer, scoped to its user."""
    customer_id = str(_field(container, "customer") or "")

    def _sync(user_id: str) -> None:
        _sync_subscription(context, user_id=user_id, customer_id=customer_id)
        _release_waiting_work(context, user_id=user_id)

    _apply_scoped(context, container, _sync)


def handle_checkout_completed(event: stripe.Event, context: WebhookContext) -> None:
    """``checkout.session.completed``: store the subscription the user just bought.

    Only a subscribe session carries a subscription. A pack session (``mode=payment``)
    completes here too and has none; it returns at once. A pack's credits are granted on
    ``payment_intent.succeeded``, never on this path.
    """
    session = _obj(event)
    subscription_id = str(_field(session, "subscription") or "")
    if not subscription_id:
        return
    if _cancelled_for_an_erased_account(context, session, subscription_id):
        return
    _apply_sync(context, session)


def handle_subscription_updated(event: stripe.Event, context: WebhookContext) -> None:
    """``customer.subscription.updated``: plan, status, period or cancellation changed."""
    sub = _obj(event)
    if _cancelled_for_an_erased_account(context, sub, str(_field(sub, "id") or "")):
        return
    _apply_sync(context, sub)


def handle_subscription_created(event: stripe.Event, context: WebhookContext) -> None:
    """``customer.subscription.created``: the same look at Stripe as for an update.

    A subscription made by hand in the Stripe dashboard has no checkout session, so this can
    be the only event that says it is there. Made for an erased account's Customer, it is
    cancelled at once (R9-284 T9 M4).
    """
    handle_subscription_updated(event, context)


def handle_subscription_deleted(event: stripe.Event, context: WebhookContext) -> None:
    """``customer.subscription.deleted``: free, unless another subscription is live (NO grant)."""
    _apply_sync(context, _obj(event))


def _stamped_payg_credits(container: Any) -> int | None:  # noqa: ANN401
    """The exact, tax-free credits we stamped as ``metadata.payg_credits``, else ``None``.

    Read from OUR stamp, never from the charged amount (which includes tax). Absent,
    unparseable or non-positive → ``None`` (the caller no-ops).
    """
    raw = _field(container, "metadata", "payg_credits")
    if not raw:
        return None
    try:
        amount = int(raw)
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


#: The only currency this system bills in (the currency audit of 2026-09-14).
_BILLING_CURRENCY = "usd"


def _paid_for_its_pack(invoice: Any, *, credit_amount: int) -> bool:  # noqa: ANN401
    """Whether a top-up invoice was settled for the pack its stamp grants (review M3).

    The stamp says what to grant; only the invoice says it was bought. A draft that lost
    its line in a cleanup can be replayed within the hour, finalize at $0 and be marked
    paid by Stripe with the stamp intact, so a stamp alone must never grant. Three
    conditions, all from the invoice:

    - it is in USD, the only currency the credit arithmetic is valid for;
    - ``subtotal`` equals the pack's price: the pack's line is on it, once. ``subtotal``
      is before exclusive tax and invoice-level discounts, so this holds with tax either
      way and under a coupon we deliberately put on a customer. It alone defeats the
      lineless $0 replay, whose subtotal is 0;
    - it is fully settled: status ``paid`` and ``amount_remaining == 0``. NOT
      ``amount_paid`` against the price: Stripe applies a customer credit balance before
      charging the card, and ``amount_paid`` excludes that balance, so a $10 top-up paid
      $4 from the balance has ``amount_paid`` 600. Comparing it with the price took the
      balance and granted nothing (review HIGH).
    """
    pack = _pack_granting(credit_amount)
    if pack is None or not _billed_in_usd(invoice):
        return False
    subtotal = _field(invoice, "subtotal")
    amount_remaining = _field(invoice, "amount_remaining")
    if not isinstance(subtotal, int) or not isinstance(amount_remaining, int):
        return False
    settled = str(_field(invoice, "status") or "") == "paid" and amount_remaining == 0
    return subtotal == pack.price_credits and settled


def _received_for_its_pack(pi: Any, *, credit_amount: int) -> bool:  # noqa: ANN401
    """Whether a Checkout pack's PaymentIntent received the pack its stamp grants.

    The same rule as :func:`_paid_for_its_pack`, from what a PaymentIntent carries: USD,
    and ``amount_received`` at least the pack's price. A PaymentIntent has no pre-tax
    subtotal; it carries the Checkout session's TOTAL, which with Stripe Tax on is the
    price plus any exclusive tax (or the price, tax included). Checkout offers no
    promotion codes, so nothing can legitimately bring a pack's total below its price,
    and requiring equality would refuse every taxed pack the customer paid for.
    """
    pack = _pack_granting(credit_amount)
    if pack is None or not _billed_in_usd(pi):
        return False
    amount_received = _field(pi, "amount_received")
    return isinstance(amount_received, int) and amount_received >= pack.price_credits


def _pack_granting(credit_amount: int) -> PaygPack | None:
    """The catalog pack that grants ``credit_amount`` credits, if one does."""
    return next((p for p in PAYG_PACKS if p.granted_credits == credit_amount), None)


def _billed_in_usd(container: Any) -> bool:  # noqa: ANN401
    """Whether the Stripe object is in USD, the only currency the credit arithmetic fits."""
    return str(_field(container, "currency") or "").lower() == _BILLING_CURRENCY


def _is_auto_topup(container: Any) -> bool:  # noqa: ANN401
    """Whether the object carries the ``source=auto_topup`` stamp the gateway sets.

    The one signal that tells a top-up invoice (and its PaymentIntent) apart from a
    subscription invoice (and its PaymentIntent). Metadata, never a guess from the shape.
    """
    return str(_field(container, "metadata", "source") or "") == AUTO_TOPUP_SOURCE


def handle_invoice_paid(event: stripe.Event, context: WebhookContext) -> None:
    """``invoice.paid``: a renewal RESETS the allowance; a top-up invoice GRANTS a lot.

    Both exactly once per invoice, keyed on the invoice id, so a re-delivery neither
    re-inflates a spent-down balance nor grants a second lot.

    A top-up invoice is the off-session auto top-up (R9-177 B9: a taxed Invoice, not a
    bare PaymentIntent). It is told apart by the ``source=auto_topup`` stamp the gateway
    set at create time, and its lot is the stamped ``payg_credits`` (tax-free), never the
    charged amount. Its own ``payment_intent.succeeded`` is left alone by that handler.

    Otherwise the plan is resolved from the invoice LINE's Price id (robust vs event
    ordering) and the allowance reset to the plan amount. PAYG lots are untouched.
    """
    invoice = _obj(event)
    invoice_id = str(_field(invoice, "id") or "")
    if not invoice_id:
        return  # no invoice id to key on → no-op
    if _is_auto_topup(invoice):
        _grant_topup_invoice(context, invoice, invoice_id=invoice_id)
        return
    plan_code = context.config.plan_code_for_price(_nested_price_id(invoice) or "")
    if plan_code is None:
        _warn_if_a_subscription_was_paid(context, invoice, invoice_id=invoice_id)
        return  # not our plan → no-op
    allowance = get_plan(plan_code).included_allowance_credits
    period = _utc_month()

    def _write(user_id: str) -> None:
        context.credits_policy.reset_allowance_idempotent(
            rls_engine=context.rls_engine,
            user_id=user_id,
            allowance=allowance,
            allowance_period=period,
            reason="subscription_renewal",
            billing_key=invoice_id,
            cost_basis="grant_subscription",
        )

    _apply_scoped(context, invoice, _write)


def _warn_if_a_subscription_was_paid(
    context: WebhookContext,
    invoice: Any,  # noqa: ANN401
    *,
    invoice_id: str,
) -> None:
    """WARNING when a customer of ours paid for a subscription that matches no plan.

    They paid and get no allowance, so it must not pass in silence. Ids only.
    """
    subscription_id = _invoice_subscription_id(invoice)
    if subscription_id is None:
        return  # a one-off invoice, never a plan
    _apply_scoped(
        context,
        invoice,
        lambda user_id: _log.warning(
            "stripe webhook: a paid subscription invoice matches no plan, no allowance",
            user_id=user_id,
            invoice_id=invoice_id,
            subscription_id=subscription_id,
            price_id=_nested_price_id(invoice),
        ),
    )


def _grant_topup_invoice(context: WebhookContext, invoice: Any, *, invoice_id: str) -> None:  # noqa: ANN401
    """Grant the auto top-up's PAYG lot, exactly once, keyed on the invoice id.

    The same ledger seam the Checkout pack path uses (``grant_payg_lot_idempotent``), so
    a pack bought either way lands as the same kind of lot with the same expiry; only the
    ``reason`` says which door it came through. The stamp says how much to grant, and the
    invoice's own amounts must show that pack was paid for (:func:`_paid_for_its_pack`).
    """
    credit_amount = _stamped_payg_credits(invoice)
    if credit_amount is None:
        _log.warning(
            "stripe webhook: auto top-up invoice without usable payg_credits, no-op",
            invoice_id=invoice_id,
        )
        return
    if not _paid_for_its_pack(invoice, credit_amount=credit_amount):
        _log.warning(
            "stripe webhook: auto top-up invoice was not paid for its pack, no grant",
            invoice_id=invoice_id,
        )
        return

    def _write(user_id: str) -> None:
        context.credits_policy.grant_payg_lot_idempotent(
            rls_engine=context.rls_engine,
            user_id=user_id,
            credit_amount=credit_amount,
            reason="auto_topup",
            source_billing_key=invoice_id,
            cost_basis="topup_payg",
        )

    _grant_paid(context, invoice, _write)


def handle_invoice_payment_failed(event: stripe.Event, context: WebhookContext) -> None:
    """``invoice.payment_failed``: store what the failure made of the subscription (no grant).

    Stripe turns the subscription ``past_due`` itself, and only the one that failed. A refused
    auto top-up invoice is NOT a missed subscription payment: the gateway voids it and the
    user gets the on-session prompt, so it must never touch the plan.
    """
    invoice = _obj(event)
    if _is_auto_topup(invoice):
        return
    _apply_sync(context, invoice)


def handle_payment_intent_succeeded(event: stripe.Event, context: WebhookContext) -> None:
    """``payment_intent.succeeded`` — grant a PAYG lot, exactly once per payment (Spec M4, T4a).

    A one-time pack purchase. The exact credit amount (tax-free) is read from
    ``payment_intent.metadata.payg_credits`` (stamped at checkout), NOT the charged amount
    (which includes tax). The lot is idempotent on the payment_intent id — a re-delivery
    grants ONE lot. Only fires for our PAYG intents (those carrying ``payg_credits``); a
    subscription invoice's own PI has no such metadata → no-op. The stamp says how much to
    grant, and the PaymentIntent's own amounts must show the pack was paid for
    (:func:`_received_for_its_pack`); a stamp alone never grants.

    The auto top-up invoice's PI carries the same stamp (for the tripwire) plus
    ``source=auto_topup``; that lot is ``invoice.paid``'s to grant, keyed on the invoice
    id, so this handler steps aside for it rather than granting the same pack twice.
    """
    pi = _obj(event)
    pi_id = str(_field(pi, "id") or "")
    if not pi_id or _is_auto_topup(pi):
        return  # no id to key on, or the invoice path owns this grant → no-op
    credit_amount = _stamped_payg_credits(pi)
    if credit_amount is None:
        return  # not a PAYG pack purchase we stamped → no-op
    if not _received_for_its_pack(pi, credit_amount=credit_amount):
        _log.warning(
            "stripe webhook: pack payment was not paid for its pack, no grant",
            payment_intent_id=pi_id,
        )
        return

    def _write(user_id: str) -> None:
        context.credits_policy.grant_payg_lot_idempotent(
            rls_engine=context.rls_engine,
            user_id=user_id,
            credit_amount=credit_amount,
            reason="payg_topup",
            source_billing_key=pi_id,
            cost_basis="topup_payg",
        )

    _grant_paid(context, pi, _write)


def lifecycle_handlers() -> dict[str, Callable[[stripe.Event, WebhookContext], None]]:
    """The subscription-lifecycle + PAYG handler registry (Spec M4, T3b/T4a)."""
    return {
        "checkout.session.completed": handle_checkout_completed,
        "customer.subscription.created": handle_subscription_created,
        "customer.subscription.updated": handle_subscription_updated,
        "customer.subscription.deleted": handle_subscription_deleted,
        "invoice.paid": handle_invoice_paid,
        "invoice.payment_failed": handle_invoice_payment_failed,
        "payment_intent.succeeded": handle_payment_intent_succeeded,
    }
