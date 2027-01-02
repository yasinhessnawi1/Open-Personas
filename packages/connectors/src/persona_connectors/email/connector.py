"""The email connector — C1 ``Connector`` + C0 ``MessageDeliverer`` (Spec C5, Group C).

One object satisfying both seams over the Postmark send client. Email is the top render
tier: the persona rides in the ``From`` display-name (author-affordance, D-C5-3), the body
stays plain text (v1). Two send shapes, because email — unlike the flat-address chat
platforms — separates the *conversation boundary* (the thread) from the *delivery target*
(the address):

- :meth:`send_reply` — the inbound-reply path (used by the webhook's per-request transport,
  Group E): a real ``Re:`` subject + ``In-Reply-To``/``References`` threading (criterion 8).
- :meth:`send` — the C1 protocol / C0-originated path: ``conversation_key`` is the recipient
  address, a clear name-identified subject, a fresh thread (criteria 5/7).

**Email is the FREEST C0 channel** (``can_initiate_freely=True``): :meth:`deliver` sends an
originated email **regardless of any window** (the inverse of WhatsApp — criterion 7), to the
owner's linked address. Outcomes are never silent (delivered / pending / failed), mapped from
the Postmark result. api-free (the thin-adapter ideal, C1-D-1).
"""

from __future__ import annotations

import asyncio
from email.utils import parseaddr
from typing import TYPE_CHECKING

from persona.delivery import DeliveryOutcome, DeliveryResult

from persona_connectors.domain.isolation import error_label
from persona_connectors.domain.normalise import Capabilities, NormalisedOutbound
from persona_connectors.domain.patience import Patience
from persona_connectors.email.render import (
    originated_subject,
    render_from,
    render_system_from,
    reply_subject,
    thread_headers,
)
from persona_connectors.errors import PostmarkApiError, PostmarkRateLimitError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from persona.schema.origination import OriginatedMessage, PersonaIdentityTag

    from persona_connectors._postmark.client import PostmarkClient

__all__ = ["EMAIL_CAPABILITIES", "PLATFORM", "EmailConnector"]

# The opaque platform key (DeliveryRouter registration + NormalisedInbound.platform).
PLATFORM = "email"

# Email's channel capabilities. Author-affordance (From display-name) is the top render
# tier; async (no realtime push, no typing); **can_initiate_freely=True** — the freest C0
# channel, no window/cost (criterion 7); native threading; unbounded body; sending needs
# domain auth (SPF/DKIM/DMARC on our Postmark domain — requires_delivery_auth).
EMAIL_CAPABILITIES = Capabilities(
    supports_rich_formatting=False,
    supports_author_affordance=True,
    supports_threads=True,
    supports_typing_indicator=False,
    is_realtime_push=False,
    can_initiate_freely=True,
    max_body_chars=None,
    encoding_sensitive=False,
    requires_delivery_auth=True,
)


def _mailbox(address: str) -> str:
    """The bare address in lower case, without a display name and without its ``+tag``."""
    local, _, domain = parseaddr(address)[1].lower().rpartition("@")
    return f"{local.partition('+')[0]}@{domain}"


class EmailConnector:
    """The email adapter — implements C1's ``Connector`` + C0's ``MessageDeliverer``.

    Dependencies are injected (DI; no globals): the Postmark client, the ``from_address`` we
    write from (the persona rides in its display-name), the shared ``inbound_address`` answers
    must reach (the same one when it is not given), and ``recipient_for``, an owner-id to
    linked-email resolver the composition root backs with the link store (the C0-originated
    recipient; the reply path already knows the address from the inbound).
    """

    def __init__(
        self,
        *,
        client: PostmarkClient,
        from_address: str,
        recipient_for: Callable[[str], str | None],
        inbound_address: str | None = None,
        capabilities: Capabilities = EMAIL_CAPABILITIES,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.platform = PLATFORM
        self.capabilities = capabilities
        self._client = client
        self._from = from_address
        self._inbound = inbound_address or from_address
        # Without it an answer would go to the sender address, where no persona reads it.
        self._reply_to = self._inbound if self._inbound != from_address else None
        self._recipient_for = recipient_for
        self._sleep = sleep

    def is_own_address(self, address: str) -> bool:
        """Whether this service writes from or is reached at ``address``, with any ``+tag``."""
        return _mailbox(address) in {_mailbox(self._from), _mailbox(self._inbound)}

    async def _send(
        self,
        *,
        to: str,
        subject: str,
        persona: PersonaIdentityTag,
        text: str,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> DeliveryResult:
        """Render + send one email, mapping the Postmark outcome (never silent).

        When Postmark asks to slow down, the email waits and is sent again (:class:`Patience`).
        """
        headers = thread_headers(references=references, in_reply_to=in_reply_to)
        try:
            await Patience(sleep=self._sleep).call(
                self._client.send_email,
                from_=render_from(persona, address=self._from),
                to=to,
                subject=subject,
                text_body=text,
                reply_to=self._reply_to,
                headers=headers or None,
            )
        except PostmarkRateLimitError:
            return DeliveryResult(
                outcome=DeliveryOutcome.PENDING,
                channel=PLATFORM,
                detail="postmark rate-limited; retry later",
            )
        except PostmarkApiError as exc:
            return DeliveryResult(
                outcome=DeliveryOutcome.FAILED,
                channel=PLATFORM,
                detail=f"email send rejected ({error_label(exc)})",
            )
        return DeliveryResult(outcome=DeliveryOutcome.DELIVERED, channel=PLATFORM)

    async def send(self, outbound: NormalisedOutbound) -> DeliveryResult:
        """Send an outbound (the C1 protocol / C0-originated path) — no window (criterion 5/7).

        ``conversation_key`` is the recipient address; the subject is the clear,
        name-identified originated subject; ``reply_to_message_id`` threads it if present
        (else a fresh thread). Reports pending/failed — never silent.
        """
        return await self._send(
            to=outbound.conversation_key,
            subject=originated_subject(outbound.persona),
            persona=outbound.persona,
            text=outbound.text,
            in_reply_to=outbound.reply_to_message_id,
        )

    async def send_reply(
        self,
        *,
        to: str,
        original_subject: str | None,
        in_reply_to: str | None,
        references: str | None,
        persona: PersonaIdentityTag,
        text: str,
    ) -> DeliveryResult:
        """Send a reply email (inbound path): one ``Re:`` + thread headers (criterion 8)."""
        return await self._send(
            to=to,
            subject=reply_subject(original_subject),
            persona=persona,
            text=text,
            in_reply_to=in_reply_to,
            references=references,
        )

    async def send_system_email(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        in_reply_to: str | None = None,
        references: str | None = None,
        answers_to_sender: bool = False,
    ) -> None:
        """Send a plain system email — the bot speaking, no persona (link-instruction, etc.).

        The ``From`` is our product identity (no persona display-name); used by the flow
        transport's ``send_system`` for the link-instruction / no-personas / ``/new`` replies.
        With ``answers_to_sender`` an answer goes to the sender address, where a person reads
        it, and not to the inbound one, where a persona would answer.

        Raises:
            PostmarkApiError: Postmark refused it. The caller waits, or logs it, as it does
                for a short reply on every other platform.
        """
        headers = thread_headers(references=references, in_reply_to=in_reply_to)
        await self._client.send_email(
            from_=render_system_from(self._from),
            to=to,
            subject=subject,
            text_body=text,
            reply_to=None if answers_to_sender else self._reply_to,
            headers=headers or None,
        )

    async def deliver(self, message: OriginatedMessage) -> DeliveryResult:
        """Deliver a C0-originated email — the FREEST channel: no window (criterion 7).

        The recipient is the owner's linked email (``recipient_for``); no linked email →
        ``pending`` (the content is durably persisted upstream, C0 D-C0-4 — never lost).
        Unlike WhatsApp there is **no window check** — a persona emails unprompted anytime.
        """
        to = self._recipient_for(message.owner_user_id)
        if to is None:
            return DeliveryResult(
                outcome=DeliveryOutcome.PENDING,
                channel=PLATFORM,
                detail="no linked email for owner",
            )
        return await self.send(
            NormalisedOutbound(persona=message.persona, text=message.content, conversation_key=to)
        )

    async def start(self) -> None:
        """No-op — each send is a stateless Postmark call; receive is the webhook's concern."""

    async def close(self) -> None:
        """No-op — the injected httpx client's lifecycle is owned by the composition root."""
