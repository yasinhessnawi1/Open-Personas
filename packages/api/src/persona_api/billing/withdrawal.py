"""Withdrawing from a purchase within 14 days (R9-456, D-OWNER-12-27-g).

A person sees what they bought in the last 14 days and can withdraw from it. That stores one
row for the purchase, with what is refunded for it. Nobody is paid from here: the operator
makes the refund at Stripe by hand (``deploy/server/RUNBOOK.md``).

What is refunded is what the person agreed to at checkout
(:data:`~persona_api.billing.consent.WITHDRAWAL_CONSENT_VERSION`): a pack for its unused
credits; a plan pro rata, by whichever is smaller, the unused part of the billing period or the
unused part of its credits. Where that text leaves room, the person gets the better reading:

* the 14 days run to the end of the 14th day after the day of the purchase, wherever the person
  lives: one day more than the count in UTC;
* a renewal counts as a purchase of the plan, and so does an automatic top-up of a pack;
* a day of the period counts as used once it is over, and a part of a cent is rounded up;
* when the billing period is not known, only the credits count.

The credits that are paid back leave the balance in the same transaction. After a plan the
person keeps as many as the Free plan gives (:func:`_take_back`), also when those are paid back:
nobody is left with less than somebody who never paid. Automatic top-up is switched off, so
nothing is bought for somebody who is leaving.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from fractions import Fraction
from math import ceil
from typing import TYPE_CHECKING, Any, Final, Literal

from persona.billing import PaygPack, default_plan, get_plan, payg_pack_code
from persona.logging import get_logger
from sqlalchemy import func, insert, select, update

from persona_api.db.engine import aware_utc
from persona_api.db.models import credit_transactions as ledger_t
from persona_api.db.models import credits as credits_t
from persona_api.db.models import payg_grants as lots_t
from persona_api.db.models import purchase_withdrawals as withdrawals_t
from persona_api.db.models import subscription as subscription_t
from persona_api.services import audit_service

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, Engine

__all__ = ["WITHDRAWAL_DAYS", "WITHDRAWAL_REASON", "Purchase", "purchases", "withdraw"]

_log = get_logger("api.billing.withdrawal")

WITHDRAWAL_DAYS: Final = 14

#: The ledger reason of the credits that left the balance with a purchase.
WITHDRAWAL_REASON: Final = "purchase_withdrawal"

#: The ledger reason a plan's payment writes, the first one and every renewal.
_PLAN_PAID: Final = "subscription_renewal"

_DAY: Final = timedelta(days=1)

#: From the start of the day of the purchase in UTC: that day, the 14 after it, and one more,
#: since the day of the purchase can already be the next one where the person lives.
_IN_TIME: Final = timedelta(days=WITHDRAWAL_DAYS + 2)


@dataclass(frozen=True, slots=True)
class Purchase:
    """One purchase, and what withdrawing from it gives back.

    Without ``requested_at`` the amounts are those of now. With it they are what was stored.
    """

    id: str
    kind: Literal["pack", "plan"]
    product: str
    billing_key: str
    purchased_at: datetime
    price_credits: int
    unused_credits: int
    refund_cents: int
    requested_at: datetime | None = None
    refunded_at: datetime | None = None

    @property
    def withdraw_until(self) -> datetime:
        """The first moment at which it is too late."""
        first_day = datetime.combine(self.purchased_at.astimezone(UTC), time.min, tzinfo=UTC)
        return first_day + _IN_TIME


def purchases(rls_engine: Engine, *, user_id: str, now: datetime) -> list[Purchase]:
    """What ``user_id`` can still withdraw from, and every withdrawal of theirs, newest first."""
    with rls_engine.begin() as conn:
        found = _purchases(conn, user_id=user_id, now=now)
    return sorted(found, key=lambda p: p.purchased_at, reverse=True)


def withdraw(
    rls_engine: Engine, *, user_id: str, purchase_id: str, now: datetime
) -> tuple[Purchase, bool] | None:
    """Store the withdrawal from one purchase; the stored one, and whether this call did it.

    Safe to repeat: a second request finds the first and changes nothing, whatever the time.
    ``None`` when the person has no such purchase, or when its 14 days are over.
    """
    with rls_engine.begin() as conn:
        # Every charge takes this row first, so what is unused cannot change under us, and of
        # two requests at once the second waits here and then finds the stored one.
        conn.execute(
            select(credits_t.c.balance).where(credits_t.c.user_id == user_id).with_for_update()
        )
        found = {p.id: p for p in _purchases(conn, user_id=user_id, now=now)}
        purchase = found.get(purchase_id)
        if purchase is None:
            return None
        if purchase.requested_at is not None:
            return purchase, False
        purchase = replace(purchase, requested_at=now)
        _store(conn, purchase, user_id=user_id)
        _take_back(conn, purchase, user_id=user_id, reason=WITHDRAWAL_REASON)
        audit_service.record_in(
            conn,
            user_id=user_id,
            action="billing.withdraw",
            target=purchase.id,
            metadata={"kind": purchase.kind, "refund_cents": str(purchase.refund_cents)},
        )
    # The server's hourly check raises the alert (deploy/server/bin/erasurecheck.sh). This line
    # says the same at once, for whoever reads the log.
    _log.warning(
        "a person withdrew from a purchase; refund it at Stripe by hand",
        user_id=user_id,
        purchase_id=purchase.id,
        product=f"{purchase.kind} {purchase.product}",
        billing_key=purchase.billing_key,
        refund_cents=purchase.refund_cents,
    )
    return purchase, True


# --- what was bought ----------------------------------------------------------


def _purchases(conn: Connection, *, user_id: str, now: datetime) -> list[Purchase]:
    """The stored withdrawals, and the purchases that are still in time and have none."""
    stored = [
        _stored(row)
        for row in conn.execute(
            select(withdrawals_t).where(withdrawals_t.c.user_id == user_id)
        ).mappings()
    ]
    withdrawn = {p.id for p in stored}
    bought = [*_packs(conn, user_id=user_id, now=now), *_plan(conn, user_id=user_id, now=now)]
    return stored + [p for p in bought if p.id not in withdrawn and now < p.withdraw_until]


def _stored(row: Any) -> Purchase:  # noqa: ANN401 - a RowMapping
    return Purchase(
        id=row["purchase_id"],
        kind=row["kind"],
        product=row["product"],
        billing_key=row["billing_key"],
        purchased_at=_at(row["purchased_at"]),
        price_credits=row["price_credits"],
        unused_credits=row["unused_credits"],
        refund_cents=row["refund_cents"],
        requested_at=_at(row["requested_at"]),
        refunded_at=aware_utc(row["refunded_at"]),
    )


def _packs(conn: Connection, *, user_id: str, now: datetime) -> list[Purchase]:
    rows = conn.execute(
        select(lots_t).where(lots_t.c.user_id == user_id, lots_t.c.granted_at >= _earliest(now))
    ).mappings()
    # A pack costs what it grants, 1 credit for 1 cent, so its unused credits are the refund.
    return [
        Purchase(
            id=row["id"],
            kind="pack",
            product=payg_pack_code(PaygPack(price_credits=row["credits_total"])),
            billing_key=row["source_billing_key"],
            purchased_at=_at(row["granted_at"]),
            price_credits=row["credits_total"],
            unused_credits=row["credits_remaining"],
            refund_cents=row["credits_remaining"],
        )
        for row in rows
    ]


def _plan(conn: Connection, *, user_id: str, now: datetime) -> list[Purchase]:
    """The newest payment for the plan the person is on; none or one.

    An older payment is for a period this one replaced, or for a plan that has ended.
    """
    sub = (
        conn.execute(select(subscription_t).where(subscription_t.c.user_id == user_id))
        .mappings()
        .first()
    )
    if sub is None or sub["plan_code"] == default_plan().code:
        return []
    paid = conn.execute(
        select(ledger_t.c.id, ledger_t.c.billing_key, ledger_t.c.created_at)
        .where(
            ledger_t.c.user_id == user_id,
            ledger_t.c.reason == _PLAN_PAID,
            ledger_t.c.created_at >= _earliest(now),
        )
        .order_by(ledger_t.c.created_at.desc())
        .limit(1)
    ).first()
    if paid is None:
        return []
    plan = get_plan(sub["plan_code"])
    balance = conn.execute(
        select(credits_t.c.balance).where(credits_t.c.user_id == user_id)
    ).scalar_one_or_none()
    unused = min(balance or 0, plan.included_allowance_credits)
    share = min(
        Fraction(unused, plan.included_allowance_credits),
        _unused_period(
            aware_utc(sub["current_period_start"]), aware_utc(sub["current_period_end"]), now=now
        ),
    )
    return [
        Purchase(
            id=paid.id,
            kind="plan",
            product=str(plan.code),
            billing_key=paid.billing_key or "",
            purchased_at=_at(paid.created_at),
            price_credits=plan.monthly_price_credits,
            unused_credits=unused,
            refund_cents=ceil(plan.monthly_price_credits * share),
        )
    ]


def _unused_period(start: datetime | None, end: datetime | None, *, now: datetime) -> Fraction:
    """The part of the billing period that is not over, in whole days.

    A stored period that does not hold this moment belongs to another payment (the webhook that
    stores the new one can come later), so it says nothing: then it is all unused.
    """
    if start is None or end is None or not start <= now < end:
        return Fraction(1)
    days = max(1, round((end - start) / _DAY))
    return Fraction(max(0, days - (now - start) // _DAY), days)


def _earliest(now: datetime) -> datetime:
    """No purchase from before this is still in time."""
    return now - _IN_TIME


def _at(value: datetime | str) -> datetime:
    at = aware_utc(value)
    assert at is not None  # noqa: S101 - the column is NOT NULL
    return at


# --- what a withdrawal writes ---------------------------------------------------


def _store(conn: Connection, purchase: Purchase, *, user_id: str) -> None:
    conn.execute(
        insert(withdrawals_t).values(
            purchase_id=purchase.id,
            user_id=user_id,
            kind=purchase.kind,
            product=purchase.product,
            billing_key=purchase.billing_key,
            purchased_at=purchase.purchased_at,
            requested_at=purchase.requested_at,
            price_credits=purchase.price_credits,
            unused_credits=purchase.unused_credits,
            refund_cents=purchase.refund_cents,
        )
    )


def _take_back(conn: Connection, purchase: Purchase, *, user_id: str, reason: str) -> None:
    """Take the unused credits off the balance, with one ledger row that says so."""
    if purchase.kind == "pack":
        taken = purchase.unused_credits
        conn.execute(
            update(lots_t)
            .where(lots_t.c.id == purchase.id, lots_t.c.user_id == user_id)
            .values(credits_remaining=0)
        )
    else:
        kept = min(purchase.unused_credits, default_plan().included_allowance_credits)
        taken = purchase.unused_credits - kept
        conn.execute(
            update(credits_t)
            .where(credits_t.c.user_id == user_id)
            .values(balance=credits_t.c.balance - taken, updated_at=func.now())
        )
        conn.execute(
            update(subscription_t)
            .where(subscription_t.c.user_id == user_id)
            .values(auto_topup_enabled=False)
        )
    if taken:
        conn.execute(
            insert(ledger_t).values(
                id=f"ctx_{uuid.uuid4().hex}",
                user_id=user_id,
                delta=-taken,
                reason=reason,
                billing_key=f"withdrawal:{purchase.id}",
            )
        )
