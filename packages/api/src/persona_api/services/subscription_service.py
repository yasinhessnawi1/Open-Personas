"""Subscription store + Stripe-customer reconciliation (Spec M4, T2b).

The per-user ``subscription`` row (one per user; default ``plan_code='free'`` — a user
with no paid sub is permanently Free, D-M4-9) + the create-or-fetch of the ONE Stripe
customer per user. RLS-scoped by ``user_id`` (the caller's tenant scope), so a
subscription/customer is only ever read/written under its owner.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import case, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from persona_api.db.models import subscription as _sub_t

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from sqlalchemy import Engine

    from persona_api.billing import StripeGateway
    from persona_api.billing.consent import ImmediateStartConsent

__all__ = [
    "apply_subscription_update",
    "bind_subscription",
    "ensure_subscription",
    "get_subscription",
    "has_live_subscription",
    "mark_canceled",
    "mark_past_due",
    "resolve_stripe_customer",
    "resolve_user_by_customer",
    "set_auto_topup",
    "set_replacement_customer",
    "set_stripe_customer",
]


def ensure_subscription(rls_engine: Engine, *, user_id: str) -> Mapping[str, object]:
    """Ensure the caller's subscription row exists (default Free); return it.

    Insert-if-absent (``ON CONFLICT DO NOTHING``) then read — mirrors
    ``credits.ensure_balance``. A fresh user gets a ``plan_code='free'`` row.
    """
    with rls_engine.begin() as conn:
        conn.execute(
            pg_insert(_sub_t)
            .values(user_id=user_id)
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        row = conn.execute(select(_sub_t).where(_sub_t.c.user_id == user_id)).mappings().one()
    return dict(row)


def get_subscription(rls_engine: Engine, *, user_id: str) -> Mapping[str, object] | None:
    """The caller's subscription row, or ``None`` if it has never been provisioned."""
    with rls_engine.begin() as conn:
        row = conn.execute(select(_sub_t).where(_sub_t.c.user_id == user_id)).mappings().first()
    return dict(row) if row is not None else None


#: Stripe statuses after which a subscription no longer exists and never bills again.
#: Every other status, including ``unpaid``, ``paused``, ``incomplete`` and any status
#: Stripe adds later, counts as still there: the wrong answer on that side is a refused
#: checkout the user can route through Manage subscription, the wrong answer on the
#: other side is a second subscription charging the same card (R9-349).
ENDED_SUBSCRIPTION_STATUSES: frozenset[str] = frozenset({"canceled", "incomplete_expired"})


def has_live_subscription(row: Mapping[str, object] | None) -> bool:
    """Whether the stored row holds a subscription that has not ended (R9-349).

    A stored Stripe subscription id whose status is not an ended one. The plan alone
    does not count: a late ``customer.subscription.updated`` after ``mark_canceled`` can
    leave ``plus``/``active`` with no id, and reading that as live would hide every plan
    button from someone the portal has nothing for. The status alone says nothing
    either: the table defaults it to ``'active'`` for every row, subscriber or not. A
    cancellation at period end keeps ``active`` until the period ends;
    ``customer.subscription.deleted`` then clears the id (``mark_canceled``).

    This is the Billing page's hint and the bind-over alarm's test. The checkout route
    does not refuse on it: it asks Stripe, which also covers a subscription whose id
    has not reached the row yet.
    """
    if row is None or not row.get("stripe_subscription_id"):
        return False
    return str(row.get("status") or "") not in ENDED_SUBSCRIPTION_STATUSES


def set_stripe_customer(rls_engine: Engine, *, user_id: str, customer_id: str) -> str:
    """Store the Stripe customer id IF NOT ALREADY SET; return the effective id.

    Conditional (``WHERE stripe_customer_id IS NULL``) so a concurrent set never
    clobbers — the second writer's UPDATE matches no row and the already-stored id
    is returned. Combined with the ``create_customer`` idempotency key (same id for
    concurrent creates), this yields exactly one customer per user with no orphan.
    """
    with rls_engine.begin() as conn:
        conn.execute(
            update(_sub_t)
            .where(_sub_t.c.user_id == user_id, _sub_t.c.stripe_customer_id.is_(None))
            .values(stripe_customer_id=customer_id, updated_at=text("now()"))
        )
        stored = conn.execute(
            select(_sub_t.c.stripe_customer_id).where(_sub_t.c.user_id == user_id)
        ).scalar_one()
    return str(stored)


def resolve_stripe_customer(
    rls_engine: Engine, *, user_id: str, email: str | None, gateway: StripeGateway
) -> str:
    """The caller's Stripe customer id — reused if present, else created + stored.

    Ensures the subscription row, returns its ``stripe_customer_id`` when set, else
    creates the customer (idempotent on the user) and stores it. Exactly one customer
    per user (create-or-fetch), reused by every checkout / portal call.
    """
    row = ensure_subscription(rls_engine, user_id=user_id)
    existing = row.get("stripe_customer_id")
    if existing:
        return str(existing)
    customer_id = gateway.create_customer(user_id=user_id, email=email)
    return set_stripe_customer(rls_engine, user_id=user_id, customer_id=customer_id)


#: The Stripe customer metadata key naming the deleted customer a new one stands in for.
REPLACES_KEY = "replaces"


def set_replacement_customer(
    rls_engine: Engine,
    *,
    user_id: str,
    email: str | None,
    deleted_customer_id: str,
    gateway: StripeGateway,
) -> str:
    """Give the caller a new Stripe customer for one deleted at Stripe; return its id (R9-453).

    Call it only once Stripe itself has said that ``deleted_customer_id`` is deleted.

    Stripe ends a customer's subscriptions with the customer, so the row goes to free in the
    same write. It cannot wait for the webhook that says so: that one names the old customer,
    which no row holds any more, and the paid plan would stay for good.

    The write lands only while the row still names the deleted customer, and two calls at once
    get the same new customer from Stripe, so both return the one id that is stored.
    """
    customer_id = gateway.create_customer(
        user_id=user_id, email=email, replaces=deleted_customer_id
    )
    with rls_engine.begin() as conn:
        conn.execute(
            update(_sub_t)
            .where(
                _sub_t.c.user_id == user_id,
                _sub_t.c.stripe_customer_id == deleted_customer_id,
            )
            .values(
                stripe_customer_id=customer_id,
                plan_code="free",
                # A row that never had a subscription keeps its default status.
                status=case(
                    (_sub_t.c.stripe_subscription_id.is_not(None), "canceled"),
                    else_=_sub_t.c.status,
                ),
                stripe_subscription_id=None,
                current_period_start=None,
                current_period_end=None,
                cancel_at_period_end=False,
                updated_at=text("now()"),
            )
        )
        stored = conn.execute(
            select(_sub_t.c.stripe_customer_id).where(_sub_t.c.user_id == user_id)
        ).scalar_one()
    return str(stored)


# --- T3b: webhook resolution (READ-ONLY, admin engine) + lifecycle writes (RLS engine) -----


def resolve_user_by_customer(admin_engine: Engine, *, stripe_customer_id: str) -> str | None:
    """Resolve which user owns a Stripe customer — a cross-tenant READ-ONLY lookup (Spec M4, T3b).

    The ONLY cross-tenant / admin-engine access in the webhook path: an exact-match SELECT on
    ``subscription`` (whose ``stripe_customer_id`` we populated at checkout under the
    authenticated user's OWN scope, so the binding is trustworthy — the event itself is
    signature-verified, so the customer id is real). NEVER a write. The caller then sets
    ``current_user_id`` to this result and does every WRITE on the RLS-scoped engine, so a
    handler bug can only touch the resolved user's rows. ``None`` for an unknown customer →
    the handler no-ops (200, zero write).
    """
    with admin_engine.begin() as conn:
        row = conn.execute(
            select(_sub_t.c.user_id).where(_sub_t.c.stripe_customer_id == stripe_customer_id)
        ).first()
    return str(row[0]) if row is not None else None


def bind_subscription(
    rls_engine: Engine, *, user_id: str, stripe_subscription_id: str, status: str
) -> None:
    """Bind the Stripe subscription id + status on the resolved user's row (checkout.completed)."""
    with rls_engine.begin() as conn:
        conn.execute(
            update(_sub_t)
            .where(_sub_t.c.user_id == user_id)
            .values(
                stripe_subscription_id=stripe_subscription_id,
                status=status,
                updated_at=text("now()"),
            )
        )


def apply_subscription_update(
    rls_engine: Engine,
    *,
    user_id: str,
    plan_code: str,
    status: str,
    current_period_start: datetime,
    current_period_end: datetime,
    cancel_at_period_end: bool,
) -> None:
    """Apply a ``customer.subscription.updated`` — plan/status/period/cancel (Spec M4, T3b).

    MONOTONIC guard: the UPDATE only applies when the event's ``current_period_start`` is
    not older than the stored one (``stored IS NULL OR stored <= :new_start``), so a stale
    out-of-order delivery cannot regress the row to an earlier period/state.
    """
    with rls_engine.begin() as conn:
        conn.execute(
            update(_sub_t)
            .where(
                _sub_t.c.user_id == user_id,
                (_sub_t.c.current_period_start.is_(None))
                | (_sub_t.c.current_period_start <= current_period_start),
            )
            .values(
                plan_code=plan_code,
                status=status,
                current_period_start=current_period_start,
                current_period_end=current_period_end,
                cancel_at_period_end=cancel_at_period_end,
                updated_at=text("now()"),
            )
        )


def mark_canceled(rls_engine: Engine, *, user_id: str) -> None:
    """``customer.subscription.deleted`` — drop to Free, clear the sub id, status canceled.

    NO ledger change: the allowance is left as-is until T6's monthly free reset overwrites it.
    """
    with rls_engine.begin() as conn:
        conn.execute(
            update(_sub_t)
            .where(_sub_t.c.user_id == user_id)
            .values(
                plan_code="free",
                status="canceled",
                stripe_subscription_id=None,
                cancel_at_period_end=False,
                updated_at=text("now()"),
            )
        )


def mark_past_due(rls_engine: Engine, *, user_id: str) -> None:
    """``invoice.payment_failed`` — flip the subscription to ``past_due`` (no grant)."""
    with rls_engine.begin() as conn:
        conn.execute(
            update(_sub_t)
            .where(_sub_t.c.user_id == user_id)
            .values(status="past_due", updated_at=text("now()"))
        )


def set_auto_topup(
    rls_engine: Engine,
    *,
    user_id: str,
    enabled: bool,
    consent: ImmediateStartConsent | None = None,
) -> bool:
    """Set the caller's auto-top-up opt-in; return the STORED value (Spec M5, B1).

    RLS-scoped to the caller's own row (the engine is already pinned), and returns what
    the DB actually holds rather than the requested value — so a caller with no
    subscription row (never provisioned) reads back ``False`` instead of a phantom
    ``True`` the engine would never honour.

    Eligibility is NOT decided here: the route enforces it with the same predicate the
    auto-top-up engine checks (D-M5-28), so the API can never persist an armed toggle
    for a plan the engine will silently refuse.

    Arming needs ``consent``, the user's request for an immediate start (D-OWNER-12-10-b,
    ruling 7). Its time and wording version are written in the same statement as the flag,
    so no row is ever armed without them; every top-up invoice later carries that record.
    Disarming leaves the last record in place: it says what the earlier charges rode on.

    Raises:
        ImmediateStartConsentMissingError: ``enabled`` without ``consent``; nothing written.
    """
    from persona_api.billing.consent import (  # noqa: PLC0415 (billing imports this module)
        ImmediateStartConsentMissingError,
    )

    values: dict[str, object] = {"auto_topup_enabled": enabled, "updated_at": text("now()")}
    if enabled:
        if consent is None:
            raise ImmediateStartConsentMissingError(
                "auto top-up cannot be armed without the request for an immediate start",
                context={"user_id": user_id},
            )
        values["auto_topup_consent_at"] = consent.given_at
        values["auto_topup_consent_version"] = consent.version
    with rls_engine.begin() as conn:
        conn.execute(update(_sub_t).where(_sub_t.c.user_id == user_id).values(**values))
        stored = conn.execute(
            select(_sub_t.c.auto_topup_enabled).where(_sub_t.c.user_id == user_id)
        ).scalar_one_or_none()
    return bool(stored)
