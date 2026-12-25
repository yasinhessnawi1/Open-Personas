"""The email inbound-flow orchestrator (Spec C5, Group E) — the reachable chain's core.

The email analogue of ``_phone/flow.py``: wires one parsed inbound email through the
framework. The order is the load-bearing part of the spec (D-C5-5): the webhook app runs
**B1** (Basic-Auth) then parses; this orchestrator then runs **B2** (the sender-authenticity
verdict) — so ``handle`` is only ever called on a B1-authenticated payload, and B2 trusts
these headers only because of that (B1's Basic-Auth is what makes them genuinely Postmark's;
see :mod:`persona_connectors._postmark.authentication` for how B2 itself decides). Then:
attachment-only acknowledge → (unlinked) OTP redeem → C1's
:class:`~persona_connectors.domain.flow.SharedInboundFlow` (resolve → route → turn → send),
with the plus-address ``envelope_persona_tag`` supplied (A2 / D-C5-3).

**B2 reads one line (R9-072, R9-411):** the ``X-Spam-Tests`` line that Postmark itself wrote,
and in it SpamAssassin's ``DKIM_VALID_AU`` token: a valid DKIM signature aligned with the
``From:`` domain, which is exactly DMARC's DKIM leg. No other header line has a say. **SPF
alone remains categorically insufficient**: it authenticates the envelope sender, not
``From:``. See the authentication module's docstring for the full reasoning.

**The service never writes to itself (R9-411).** A mail from the service's own address is
dropped before anything else looks at it: no check, no link, no turn, no reply.

**Anti-spoofing is fail-closed:** a sender whose ``From`` is not authenticated by the above
gets **zero access** — no bind, no turn, and no reply (a reply would go to the spoofed
address). The OTP redeem binds the **B1+B2-validated** ``sender_id``, never the editable
body (C1-D-5).

api-free: every api-coupled callable behind ``shared`` is owner-scoped by the composition root.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from persona.logging import get_logger

from persona_connectors._phone.linking import RedeemStatus
from persona_connectors._postmark.authentication import (
    parse_received_spf_verdict,
    sender_is_authentic,
)
from persona_connectors.domain.isolation import send_notice
from persona_connectors.email.transport import EmailFlowTransport
from persona_connectors.errors import IdentityNotLinkedError

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from persona_connectors.domain.flow import SharedInboundFlow
    from persona_connectors.email.connector import EmailConnector
    from persona_connectors.email.inbound import ParsedEmail
    from persona_connectors.email.linking import EmailLinkingService

__all__ = ["EmailInboundFlow"]

_log = get_logger("connectors.email_flow")

_ATTACHMENT_ACK = (
    "Thanks for your message. I work over the text of an email, so I've read what you "
    "wrote — but I can't open attachments yet."
)


def _fingerprint(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


class EmailInboundFlow:
    """Orchestrates one parsed inbound email over the shared flow (B2 → redeem → shared).

    Dependencies injected (DI; no globals): the connector (for the per-request transport),
    the email OTP carrier, the C1 ``SharedInboundFlow`` (owner-scoped api-coupled callables),
    and ``now``. Built once; ``handle`` runs per inbound.
    """

    def __init__(
        self,
        *,
        connector: EmailConnector,
        linking: EmailLinkingService,
        shared: SharedInboundFlow,
        now: Callable[[], datetime],
    ) -> None:
        self._connector = connector
        self._linking = linking
        self._shared = shared
        self._now = now

    def admits(self, parsed: ParsedEmail) -> bool:
        """Whether this mail may get anything at all; a refusal is logged."""
        if self._connector.is_own_address(parsed.inbound.sender_id):
            _log.warning(
                "email inbound dropped: it comes from the service's own address (fp={fp})",
                fp=_fingerprint(parsed.inbound.sender_id),
            )
            return False

        # B2: sender authenticity (the payload is already B1-authenticated by the app). A
        # sender we can't prove is genuinely `From:` this address gets ZERO access: no bind,
        # no turn, no reply. See _postmark.authentication for the decision.
        if not sender_is_authentic(parsed.spam_tests):
            # Log the OBSERVED signals, not just the refusal: tokens only, never message
            # content. `line` tells "the sender failed" (read) from "there was no line of
            # Postmark's to go by" (absent, repeated, misplaced), which on ordinary mail
            # means that Postmark's format is not what this gate expects.
            _log.warning(
                "email inbound rejected: From not authenticated "
                "(fp={fp} line={line} spam_tests={tests} received_spf={spf})",
                fp=_fingerprint(parsed.inbound.sender_id),
                line=parsed.spam_tests.problem or "read",
                tests=", ".join(sorted(parsed.spam_tests.tokens)) or "<none>",
                spf=parse_received_spf_verdict(parsed.received_spf) or "<absent>",
            )
            return False
        return True

    def owner_of(self, parsed: ParsedEmail) -> str | None:
        """The owner the sender is linked to, or ``None``. Only for a mail that is admitted."""
        try:
            return self._linking.resolve_owner(platform_identity=parsed.inbound.sender_id)
        except IdentityNotLinkedError:
            return None

    def transport_for(self, parsed: ParsedEmail) -> EmailFlowTransport:
        """What replies to this mail, in its thread."""
        return EmailFlowTransport(
            connector=self._connector,
            to=parsed.inbound.sender_id,
            subject=parsed.subject,
            in_reply_to=parsed.inbound.message_id,
            references=self._reply_references(parsed),
        )

    async def handle(self, parsed: ParsedEmail) -> None:
        """Handle one B1-authenticated, parsed inbound email from beginning to end."""
        if not self.admits(parsed):
            return

        inbound = parsed.inbound
        transport = self.transport_for(parsed)

        # AUTH CARRIER (unlinked-only, the binding WRITE): an emailed-back OTP code redeems +
        # binds the B1+B2-validated From (never the editable body — C1-D-5). A linked sender's
        # code-shaped message is normal conversation, so the redeem is gated unlinked-only. An
        # unlinked non-code message falls through to the shared flow (its link-instruction).
        # R9-077 (observability first): every branch below used to return SILENTLY, so a
        # message that reached this method and never produced a turn left no trace at all —
        # production showed `POST /email/webhook 200` and then 23 minutes of nothing. Each
        # branch now names itself, with the sender fingerprinted (never the address, never
        # the message content, never the code).
        fp = _fingerprint(inbound.sender_id)
        if self.owner_of(parsed) is None:
            redeem = self._linking.redeem_emailed_code(
                text=inbound.text, platform_identity=inbound.sender_id, now=self._now()
            )
            if redeem.status in (RedeemStatus.linked, RedeemStatus.failed):
                _log.info(
                    "email inbound handled by the OTP carrier: no turn this message "
                    "(fp={fp} redeem={status})",
                    fp=fp,
                    status=redeem.status.value,
                )
                await send_notice(
                    transport,
                    platform=inbound.platform,
                    conversation_key=inbound.conversation_key,
                    text=redeem.message or "",
                )
                return
            _log.info(
                "email inbound from an UNLINKED sender, not a code — the shared flow will "
                "reply with the link instruction (fp={fp} redeem={status})",
                fp=fp,
                status=redeem.status.value,
            )
        elif not inbound.text.strip():
            # A LINKED sender with an empty body: acknowledge an attachment-only email
            # gracefully (criterion 9), else nothing to do. (An UNLINKED empty body falls
            # through above to the shared flow's link-instruction — zero access, not an ack.)
            _log.warning(
                "email inbound has no usable text after quote-stripping: no turn "
                "(fp={fp} attachments={attachments})",
                fp=fp,
                attachments=parsed.has_attachments,
            )
            if parsed.has_attachments:
                await send_notice(
                    transport,
                    platform=inbound.platform,
                    conversation_key=inbound.conversation_key,
                    text=_ATTACHMENT_ACK,
                )
            return

        # The platform-agnostic sequence (resolve → /new → route → drive → send) is C1's; the
        # plus-address tag (A2) selects the persona deterministically when present.
        _log.info(
            "email inbound accepted → shared flow (fp={fp} persona_tag={tag})",
            fp=fp,
            tag=parsed.envelope_persona_tag or "<none>",
        )
        await self._shared.handle_text(
            inbound, transport=transport, envelope_persona_tag=parsed.envelope_persona_tag
        )

    @staticmethod
    def _reply_references(parsed: ParsedEmail) -> str | None:
        """The reply's ``References`` — the inbound chain plus the inbound's own ``Message-ID``."""
        references = parsed.references
        message_id = parsed.inbound.message_id
        if references and message_id:
            return f"{references} {message_id}"
        return references or message_id or None
