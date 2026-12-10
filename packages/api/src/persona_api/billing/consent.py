"""The buyer's request for an immediate start, kept on record (D-OWNER-12-10-b, ruling 7).

A consumer in the EU and Norway may withdraw from a digital service within 14 days of buying
it. The service may begin inside that window only when the buyer asks it to, and the request
has to be provable afterwards. The web asks with a required checkbox before every plan and
pack purchase, and once when auto top-up is armed; this module is the one shape that request
takes on its way to Stripe, so every purchase carries the same three facts: that it was asked,
when, and which wording the buyer was shown.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from persona.errors import PersonaError

__all__ = [
    "AUTO_TOPUP_CONSENT_VERSION",
    "WITHDRAWAL_CONSENT_VERSION",
    "ImmediateStartConsent",
    "ImmediateStartConsentMissingError",
]

# One id per text, so each record names the exact words the buyer was shown. Change a text in
# ``packages/web/src/i18n/messages/en.json`` and change its id: a unit test pins a hash of each
# text to its id and fails when one moves without the other.

#: The box before a plan or pack purchase (``billing.immediateStartConsent``).
WITHDRAWAL_CONSENT_VERSION = "withdrawal-2026-12-10"

#: The box when auto top-up is armed (``billing.autoTopupConsent``), stored on the
#: subscription row and carried by every top-up invoice.
AUTO_TOPUP_CONSENT_VERSION = "auto-topup-2026-12-10"


class ImmediateStartConsentMissingError(PersonaError):
    """A purchase path was asked to proceed without the buyer's request on record."""


@dataclass(frozen=True)
class ImmediateStartConsent:
    """The buyer asked for the service to start now, at ``given_at``, under ``version``.

    Args:
        given_at: when the buyer asked. Must carry a timezone, since the record is a moment.
        version: the id of the wording shown (:data:`WITHDRAWAL_CONSENT_VERSION` for a
            purchase, :data:`AUTO_TOPUP_CONSENT_VERSION` when auto top-up is armed, the
            stored id for one read back from the subscription row).
    """

    given_at: datetime
    version: str = WITHDRAWAL_CONSENT_VERSION

    def __post_init__(self) -> None:
        if self.given_at.tzinfo is None:
            raise ValueError("an immediate-start consent time needs a timezone")

    def as_metadata(self) -> dict[str, str]:
        """The Stripe metadata entries for this request (keys and values are strings)."""
        return {
            "immediate_start_consent": "true",
            "immediate_start_consent_at": self.given_at.astimezone(UTC).isoformat(),
            "immediate_start_consent_version": self.version,
        }
