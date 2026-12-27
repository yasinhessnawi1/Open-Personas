"""The email that confirms a withdrawal from a purchase (R9-456).

It goes out through the email channel of the connectors this process hosts, the only thing
here that can send an email. Without that channel, or without a real address, none is sent and
the page is the only confirmation; the caller is told which it was.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final, Protocol

from persona.billing import credits_to_dollars, format_dollars
from persona.logging import get_logger

if TYPE_CHECKING:
    from datetime import datetime

    from persona_api.billing.withdrawal import Purchase

__all__ = ["NO_REAL_ADDRESS", "SystemEmail", "confirm_by_email", "confirmation_text"]

_log = get_logger("api.billing.withdrawal")

SUBJECT: Final = "You withdrew from a purchase"

#: How the stored address of an account without an email ends (``user_service.ensure_user``).
NO_REAL_ADDRESS: Final = "@users.noreply"

#: The person waits for the page meanwhile, so not for long.
_TIMEOUT_S: Final = 10.0


class SystemEmail(Protocol):
    """What can send an email from the product itself."""

    async def send_system_email(self, *, to: str, subject: str, text: str) -> bool:
        """``False`` when there is no email channel. Raises when sending failed."""
        ...


async def confirm_by_email(sender: SystemEmail | None, purchase: Purchase, *, to: str) -> bool:
    """Send the confirmation; whether it went out. Never raises: the withdrawal is stored."""
    if sender is None or not to or to.endswith(NO_REAL_ADDRESS):
        return False
    try:
        async with asyncio.timeout(_TIMEOUT_S):
            return await sender.send_system_email(
                to=to, subject=SUBJECT, text=confirmation_text(purchase)
            )
    except Exception as exc:  # noqa: BLE001 - a failed email must not undo or hide the withdrawal
        _log.warning(
            "the confirmation of a withdrawal was not emailed",
            purchase_id=purchase.id,
            error=type(exc).__name__,
        )
        return False


def confirmation_text(purchase: Purchase) -> str:
    """What was withdrawn from, when, and what is refunded."""
    assert purchase.requested_at is not None  # noqa: S101 - only a stored withdrawal is confirmed
    what = (
        f"a credit pack of ${credits_to_dollars(purchase.price_credits)}"
        if purchase.kind == "pack"
        else f"the {purchase.product.capitalize()} plan"
    )
    refund = (
        f"Refund: {format_dollars(purchase.refund_cents)}. You get it within 14 days, with the "
        "payment method you used."
        if purchase.refund_cents
        else "All of it was used, so there is nothing to refund."
    )
    return (
        f"You withdrew from this purchase: {what}, bought on {_day(purchase.purchased_at)}.\n"
        f"We received it on {_day(purchase.requested_at)} at "
        f"{purchase.requested_at:%H:%M} UTC.\n\n"
        f"{refund}\n\n"
        f"Number of this purchase: {purchase.id}\n\n"
        "Open Personas"
    )


def _day(at: datetime) -> str:
    return f"{at.day} {at:%B %Y}"
