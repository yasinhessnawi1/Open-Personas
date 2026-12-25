"""One email, one answer, one charge (R9-415).

Real: the webhook route, the parser, the sender check, the email flow, the queue and the store
on the real schema (SQLite; the same store on Postgres, under row-level security, is in
``tests/integration/test_received_emails_rls.py``). Stand-ins: the links, Postmark's send call
and the turn, whose runs are counted.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import connector_received_emails as received_t
from persona_connectors._phone.linking import RedeemResult, RedeemStatus
from persona_connectors._postmark.webhook import PostmarkWebhookAuth
from persona_connectors.domain.chat_queue import MAX_WAITING
from persona_connectors.domain.system_replies import (
    QUEUE_FULL_MESSAGE,
    RESTARTED_MESSAGE,
    TURN_FAILED_MESSAGE,
)
from persona_connectors.email import inbox as inbox_module
from persona_connectors.email.app import build_email_app
from persona_connectors.email.connector import EmailConnector
from persona_connectors.email.flow import EmailInboundFlow
from persona_connectors.email.inbox import REMEMBERED_FOR, EmailInbox
from persona_connectors.errors import IdentityNotLinkedError
from persona_connectors.infra import PostgresReceivedEmailStore
from pydantic import SecretStr
from sqlalchemy import select

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from persona_connectors.domain.normalise import NormalisedInbound
    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_BOB = "bob@example.com"
_CAROL = "carol@example.com"
_OWNERS = {_BOB: "owner_bob", _CAROL: "owner_carol"}
_CODE = "ABCD2345"


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    engine = make_community_engine(tmp_path / "mail.db")
    create_community_schema(engine)
    for address, owner_id in _OWNERS.items():
        ensure_owner(engine, owner_id=owner_id, email=address)
    return engine


class _Service:
    """One process with the email channel. ``release`` lets the turns that wait go on."""

    def __init__(self, engine: Engine, *, now: datetime = _NOW, linked: bool = True) -> None:
        self.now = now
        self.engine = engine
        self.turns: list[str] = []
        self.sent: list[tuple[str, str, str]] = []
        self.release = asyncio.Event()
        self.release.set()
        self.fails = False
        self.takes_mail = asyncio.Event()  # Postmark's side of a reply
        self.takes_mail.set()
        self._owners = dict(_OWNERS) if linked else {}
        self._rounds = asyncio.Event()
        connector = EmailConnector(
            client=self,  # type: ignore[arg-type]
            from_address="personas@service.example",
            recipient_for=lambda _owner: None,
        )
        flow = EmailInboundFlow(
            connector=connector,
            linking=self,  # type: ignore[arg-type]
            shared=self,  # type: ignore[arg-type]
            now=lambda: self.now,
        )
        self.inbox = EmailInbox(
            flow=flow,
            connector=connector,
            received=PostgresReceivedEmailStore(rls_engine=engine, dispatch_engine=engine),
            now=lambda: self.now,
            sleep=self._pause,
            grace_seconds=0,
        )
        app = build_email_app(
            webhook_auth=PostmarkWebhookAuth(username="u", password=SecretStr("p")),
            on_inbound=self.inbox.receive,
            issue_code=None,  # type: ignore[arg-type]
            verify_jwt=None,  # type: ignore[arg-type]
        )
        self._http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Basic " + base64.b64encode(b"u:p").decode()},
        )

    # --- the stand-ins ---

    async def send_email(self, *, to: str, subject: str, text_body: str, **_rest: object) -> None:
        await self.takes_mail.wait()
        self.sent.append((to, subject, text_body))

    def resolve_owner(self, *, platform_identity: str) -> str:
        if platform_identity not in self._owners:
            raise IdentityNotLinkedError("unlinked", context={})
        return self._owners[platform_identity]

    def redeem_emailed_code(
        self, *, text: str, platform_identity: str, **_at: object
    ) -> RedeemResult:
        if text != _CODE:
            return RedeemResult(status=RedeemStatus.not_a_link_attempt, owner_id=None, message=None)
        owner_id = self._owners[platform_identity] = _OWNERS[platform_identity]
        return RedeemResult(status=RedeemStatus.linked, owner_id=owner_id, message="Linked.")

    async def handle_text(
        self, inbound: NormalisedInbound, *, transport: object, **_tag: object
    ) -> None:
        self.turns.append(inbound.text)
        if self.fails:
            raise RuntimeError("the turn failed")
        await self.release.wait()
        await transport.send_system(  # type: ignore[attr-defined]
            conversation_key=inbound.conversation_key, text=f"an answer to {inbound.text}"
        )

    async def _pause(self, _seconds: float) -> None:
        """The first pause of the runner is over at once; the second one lasts."""
        if self._rounds.is_set():
            await asyncio.Event().wait()
        self._rounds.set()

    # --- what a test does ---

    async def receive(
        self,
        text: str = "hello",
        *,
        message_id: str | None = "<1@example.com>",
        postmark_id: str = "postmark-1",
        sender: str = _BOB,
    ) -> int:
        lines = [
            ("X-Spam-Tests", "DKIM_SIGNED,DKIM_VALID,DKIM_VALID_AU"),
            ("Received", "from mail.example.com by in1.inbound.example"),
        ]
        if message_id is not None:
            lines.append(("Message-ID", message_id))
        payload = {
            "From": sender,
            "Subject": "My question",
            "TextBody": text,
            "MessageID": postmark_id,
            "Headers": [{"Name": name, "Value": value} for name, value in lines],
        }
        async with asyncio.timeout(5):  # an answer that waits for the turn fails here
            return (await self._http.post("/email/webhook", json=payload)).status_code

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """The process from its start to its stop; it has looked for open mails once."""
        runner = asyncio.create_task(self.inbox.run())
        for _ in range(20):
            await asyncio.sleep(0)
        yield
        runner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner

    def open_rows(self) -> list[tuple[str, str]]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(received_t).where(received_t.c.reply_to.is_not(None)))
            return [(row.reply_to, row.subject) for row in rows]

    def rows(self) -> int:
        with self.engine.connect() as conn:
            return len(conn.execute(select(received_t)).all())


@pytest.mark.parametrize("message_id", ["<1@example.com>", None], ids=["its own id", "no id"])
@pytest.mark.asyncio
async def test_a_mail_that_comes_twice_is_answered_once(
    engine: Engine, message_id: str | None
) -> None:
    """Both copies are confirmed while the turn still runs, and there is one turn. A mail
    without a Message-ID is known by the id that Postmark gave it."""
    service = _Service(engine)
    service.release.clear()

    assert await service.receive(message_id=message_id) == 200
    assert await service.receive(message_id=message_id) == 200
    service.release.set()
    await service.inbox.join()
    assert await service.receive(message_id=message_id) == 200
    await service.inbox.join()

    assert service.turns == ["hello"]
    assert [text for _, _, text in service.sent] == ["an answer to hello"]
    assert service.open_rows() == []


@pytest.mark.asyncio
async def test_different_mails_and_different_people_each_get_an_answer(engine: Engine) -> None:
    service = _Service(engine)
    await service.receive("one", message_id=None, postmark_id="a")
    await service.receive("two", message_id=None, postmark_id="b")
    await service.receive("three", message_id=None, postmark_id="b", sender=_CAROL)
    await service.inbox.join()
    assert sorted(service.turns) == ["one", "three", "two"]


@pytest.mark.asyncio
async def test_a_mail_that_a_stop_left_without_an_answer_is_asked_for_once(engine: Engine) -> None:
    before = _Service(engine)
    async with before.running():
        await before.receive("answered", message_id="<1@example.com>")
        await before.inbox.join()
        before.release.clear()
        await before.receive("left open", message_id="<2@example.com>")
        await asyncio.sleep(0)
    assert before.open_rows() == [(_BOB, "My question")]

    after = _Service(engine, now=_NOW + timedelta(minutes=1))
    async with after.running():
        assert after.sent == [(_BOB, "Re: My question", RESTARTED_MESSAGE)]
        assert after.open_rows() == []
        # Postmark may still send the old copy again: it was asked for, so it is left alone.
        assert await after.receive("left open", message_id="<2@example.com>") == 200
    assert after.turns == []

    third = _Service(engine, now=_NOW + timedelta(minutes=2))
    async with third.running():
        assert third.sent == []


@pytest.mark.asyncio
async def test_the_runner_leaves_the_mails_of_its_own_process_alone(engine: Engine) -> None:
    service = _Service(engine)
    service.release.clear()
    await service.receive()
    async with service.running():
        assert service.sent == []
        assert service.open_rows() == [(_BOB, "My question")]


@pytest.mark.asyncio
async def test_a_mail_that_cannot_be_written_down_is_asked_for_again(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _Service(engine)
    with monkeypatch.context() as broken:
        broken.setattr(
            PostgresReceivedEmailStore, "take", lambda *_a, **_k: (_ for _ in ()).throw(OSError)
        )
        assert await service.receive() == 503
    assert service.turns == []

    assert await service.receive() == 200
    await service.inbox.join()
    assert service.turns == ["hello"]


@pytest.mark.asyncio
async def test_the_mail_that_links_its_sender_is_no_message_when_it_comes_again(
    engine: Engine,
) -> None:
    """Not while the reply to the first copy is still waiting to be sent, and not later."""
    service = _Service(engine, linked=False)
    service.takes_mail.clear()
    first = asyncio.create_task(service.receive(_CODE))
    for _ in range(20):
        await asyncio.sleep(0)
    assert await service.receive(_CODE) == 200
    assert not first.done()

    service.takes_mail.set()
    assert await first == 200
    assert await service.receive(_CODE) == 200
    await service.inbox.join()
    assert service.turns == []
    assert [text for _, _, text in service.sent] == ["Linked."]


@pytest.mark.asyncio
async def test_a_turn_that_fails_is_answered_and_not_asked_for_again(engine: Engine) -> None:
    service = _Service(engine)
    service.fails = True
    await service.receive()
    await service.inbox.join()
    assert [text for _, _, text in service.sent] == [TURN_FAILED_MESSAGE]
    assert service.open_rows() == []


@pytest.mark.asyncio
async def test_a_mail_that_finds_the_queue_full_is_answered_with_that(engine: Engine) -> None:
    service = _Service(engine)
    service.release.clear()
    for number in range(MAX_WAITING + 2):
        assert await service.receive(str(number), message_id=f"<{number}@example.com>") == 200
    await asyncio.sleep(0)
    assert [text for _, _, text in service.sent] == [QUEUE_FULL_MESSAGE]
    assert len(service.open_rows()) == MAX_WAITING + 1

    service.release.set()
    await service.inbox.join()
    assert len(service.turns) == MAX_WAITING + 1
    assert service.open_rows() == []


@pytest.mark.asyncio
async def test_old_mails_are_forgotten(engine: Engine) -> None:
    service = _Service(engine)
    await service.receive()
    await service.inbox.join()

    for age, kept in ((REMEMBERED_FOR, 1), (REMEMBERED_FOR + timedelta(seconds=1), 0)):
        async with _Service(engine, now=_NOW + age).running():
            assert service.rows() == kept


@pytest.mark.asyncio
async def test_a_first_look_that_fails_is_repeated_soon(engine: Engine) -> None:
    pauses: list[float] = []
    looks: list[datetime] = []

    class _Store(PostgresReceivedEmailStore):
        def left_open(self, *, before: datetime) -> list[inbox_module.OpenEmail]:
            looks.append(before)
            if len(looks) == 1:
                raise OSError
            return super().left_open(before=before)

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 3:
            raise asyncio.CancelledError

    inbox = EmailInbox(
        flow=None,  # type: ignore[arg-type]
        connector=None,  # type: ignore[arg-type]
        received=_Store(rls_engine=engine, dispatch_engine=engine),
        now=lambda: _NOW,
        sleep=sleep,
    )
    with pytest.raises(asyncio.CancelledError):
        await inbox.run()
    settle = inbox_module.SETTLE_SECONDS
    assert pauses == [settle, settle, 24 * 60 * 60]
