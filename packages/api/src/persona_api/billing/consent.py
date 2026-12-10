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
    "WITHDRAWAL_CONSENT_VERSION",
    "ImmediateStartConsent",
    "ImmediateStartConsentMissingError",
]

#: The wording the web shows beside the checkbox (``billing.immediateStartConsent`` in
#: ``packages/web/src/i18n/messages/en.json``). Change the wording and this id changes with
#: it, so each record names the exact text the buyer agreed to.
WITHDRAWAL_CONSENT_VERSION = "withdrawal-2026-12-10"


class ImmediateStartConsentMissingError(PersonaError):
    """A purchase path was asked to proceed without the buyer's request on record."""


@dataclass(frozen=True)
class ImmediateStartConsent:
    """The buyer asked for the service to start now, at ``given_at``, under ``version``.

    Args:
        given_at: when the buyer asked. Must carry a timezone, since the record is a moment.
        version: the id of the wording shown (:data:`WITHDRAWAL_CONSENT_VERSION` for a new
            request; the stored id for one read back from the subscription row).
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
