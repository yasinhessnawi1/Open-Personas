"""One email, one answer, one charge (R9-415).

Postmark sends a mail again when the webhook does not answer in time, and a turn can take
minutes. So a mail that will be answered is written down first, Postmark gets its answer at
once, and the turn runs afterwards in the queue of its sender. A second copy of the mail finds
the row and is left alone.

"Received" is a promise. A mail that has no answer when the process stops stays open in the
store. The next start logs it and asks the person to send it again. It is never run a second
time by itself: the first run may already have been charged.

A mail from a sender who is not linked costs nothing and is handled before Postmark is
answered, so a failure there still makes Postmark send it again. A copy that comes meanwhile
is left alone too.

api-free: the store is injected (:class:`ReceivedEmails`).
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Protocol

from persona.logging import get_logger

from persona_connectors.domain.chat_queue import SHUTDOWN_GRACE_SECONDS, ChatQueue
from persona_connectors.domain.isolation import apologise_on_fault, error_label, send_notice
from persona_connectors.domain.system_replies import RESTARTED_MESSAGE
from persona_connectors.email.connector import PLATFORM
from persona_connectors.email.transport import EmailFlowTransport
from persona_connectors.errors import EmailNotTakenError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from persona_connectors.email.connector import EmailConnector
    from persona_connectors.email.flow import EmailInboundFlow
    from persona_connectors.email.inbound import ParsedEmail

__all__ = ["EmailInbox", "OpenEmail", "ReceivedEmails"]

_log = get_logger("connectors.email_inbox")

#: How long after a start the first look for open mails waits. A process that is still being
#: replaced may be finishing them.
SETTLE_SECONDS = 60.0
_DAY_SECONDS = 24 * 60 * 60.0
#: How long a mail is remembered. Postmark gives up on a mail after about eleven hours.
REMEMBERED_FOR = timedelta(days=30)


@dataclass(frozen=True)
class OpenEmail:
    """A mail that was taken and has no answer yet, with what is needed to write back."""

    owner_id: str
    message_key: str
    reply_to: str
    subject: str


class ReceivedEmails(Protocol):
    """Where the inbox remembers the mails it has taken."""

    def take(self, mail: OpenEmail, *, now: datetime) -> bool:
        """Write the mail down; ``False`` when it was written down before."""
        ...

    def finish(self, *, owner_id: str, message_key: str) -> None:
        """Close the mail: nothing more will be sent for it."""
        ...

    def left_open(self, *, before: datetime) -> list[OpenEmail]:
        """The mails that were taken before ``before`` and are still open."""
        ...

    def forget(self, *, before: datetime) -> None:
        """Delete what was taken before ``before``."""
        ...


@dataclass(frozen=True)
class _Taken:
    mail: ParsedEmail
    row: OpenEmail


def _key_of(mail: ParsedEmail) -> str:
    """The mail's id at a fixed length: the sender writes it, so it can be any text."""
    return hashlib.sha256(mail.inbound.message_id.encode("utf-8", "surrogatepass")).hexdigest()


class EmailInbox:
    """Takes the parsed mails of the webhook and has each one answered once.

    Args:
        flow: The email flow, which decides who may enter and gives the answer.
        connector: Sends the line to a person whose mail a restart left open.
        received: Where taken mails are remembered.
        now: Tz-aware UTC clock.
        sleep: The pause between two rounds of :meth:`run` (injected for tests).
        grace_seconds: How long a running answer gets to finish at a stop.
    """

    def __init__(
        self,
        *,
        flow: EmailInboundFlow,
        connector: EmailConnector,
        received: ReceivedEmails,
        now: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        grace_seconds: float = SHUTDOWN_GRACE_SECONDS,
    ) -> None:
        self._flow = flow
        self._connector = connector
        self._received = received
        self._now = now
        self._sleep = sleep
        self._started = now()
        #: The mails of unlinked senders that are being handled: sender and message key.
        self._unlinked_now: set[tuple[str, str]] = set()
        self._queue: ChatQueue[_Taken] = ChatQueue(
            self, platform=PLATFORM, grace_seconds=grace_seconds
        )

    async def receive(self, mail: ParsedEmail) -> None:
        """Take one parsed mail (the webhook's ``on_inbound``); its answer comes later.

        Raises:
            EmailNotTakenError: The mail was not taken, and Postmark should send it again.
        """
        if not self._flow.admits(mail):
            return
        ref = mail.inbound.message_id
        if (mail.inbound.sender_id, _key_of(mail)) in self._unlinked_now:
            _log.info("an email came a second time and is left alone (message={ref})", ref=ref)
            return
        try:
            row = self._row_of(mail)
            if row is None:
                await self._handle_unlinked(mail)
                return
            taken = self._received.take(row, now=self._now())
        except Exception as exc:
            _log.error(
                "an email could not be taken, so Postmark is asked to send it again "
                "(message={ref} error={error})",
                ref=ref,
                error=error_label(exc),
            )
            # Not chained: the text of a database error quotes the row.
            raise EmailNotTakenError("the email was not taken", context={}) from None
        if not taken:
            _log.info("an email came a second time and is left alone (message={ref})", ref=ref)
            return
        if self._queue.put(_Taken(mail, row), ref=ref) is None:
            self._finish(row)  # the queue is full and has told the person

    async def _handle_unlinked(self, mail: ParsedEmail) -> None:
        key = (mail.inbound.sender_id, _key_of(mail))
        self._unlinked_now.add(key)
        try:
            await self._flow.handle(mail)
            # A mail that linked its sender would count as a message the next time.
            row = self._row_of(mail)
            if row is not None and self._received.take(row, now=self._now()):
                self._finish(row)
        finally:
            self._unlinked_now.discard(key)

    def chat_of(self, taken: _Taken) -> str:
        """The queue of this mail: one for each sender, whatever the thread."""
        return taken.row.reply_to

    async def handle(self, taken: _Taken) -> None:
        """Answer one mail. A cancel leaves it open, for the next start."""
        mail = taken.mail
        async with apologise_on_fault(self._flow.transport_for(mail), mail.inbound):
            await self._flow.handle(mail)
        self._finish(taken.row)

    async def tell(self, taken: _Taken, text: str) -> None:
        """Reply to this mail with one short line in the bot's own voice."""
        mail = taken.mail
        await send_notice(
            self._flow.transport_for(mail),
            platform=PLATFORM,
            conversation_key=mail.inbound.conversation_key,
            text=text,
        )

    async def join(self) -> None:
        """Wait until every mail that was taken has been handled."""
        await self._queue.join()

    async def run(self) -> None:
        """The runner: look after what a restart left open; at a stop, finish what is running."""
        pause = SETTLE_SECONDS
        try:
            while True:
                await self._sleep(pause)
                try:
                    await self._tidy()
                    pause = _DAY_SECONDS
                except Exception as exc:  # noqa: BLE001 - tried again after a short pause
                    _log.error(
                        "the emails that a restart left open were not looked at (error={error})",
                        error=error_label(exc),
                    )
                    pause = SETTLE_SECONDS
        finally:
            if left := await self._queue.close():
                _log.warning(
                    "stopped before {count} email(s) were answered: the next start asks for "
                    "them again",
                    count=len(left),
                )

    async def _tidy(self) -> None:
        for row in self._received.left_open(before=self._started):
            _log.warning(
                "an email was received before the restart and not answered: the person is asked "
                "to send it again (owner={owner} message={key})",
                owner=row.owner_id,
                key=row.message_key,
            )
            transport = EmailFlowTransport(
                connector=self._connector,
                to=row.reply_to,
                subject=row.subject,
                in_reply_to=None,
                references=None,
            )
            await send_notice(
                transport, platform=PLATFORM, conversation_key=row.reply_to, text=RESTARTED_MESSAGE
            )
            self._finish(row)
        self._received.forget(before=self._now() - REMEMBERED_FOR)

    def _row_of(self, mail: ParsedEmail) -> OpenEmail | None:
        """The row for this mail, or ``None`` when its sender is not linked."""
        owner_id = self._flow.owner_of(mail)
        if owner_id is None:
            return None
        return OpenEmail(
            owner_id=owner_id,
            message_key=_key_of(mail),
            reply_to=mail.inbound.sender_id,
            subject=mail.subject,
        )

    def _finish(self, row: OpenEmail) -> None:
        self._received.finish(owner_id=row.owner_id, message_key=row.message_key)
