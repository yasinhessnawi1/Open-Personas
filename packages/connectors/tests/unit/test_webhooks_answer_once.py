"""A webhook confirms a message at once, and the message gets one answer (R9-413).

A platform that waits too long for the confirmation sends the message again (Slack after three
seconds), and an answer may wait two minutes when the platform asks for a slower pace. Through
the service's own wiring, for every channel whose messages come over a webhook: the real app
with its signature check, flow, queue and client. Stand-ins: the platform's api, the links, the
conversations, the turn, and for email the table of received mails.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import hmac
import json
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock
from urllib.parse import parse_qs

import httpx
import pytest
from persona_connectors import service
from persona_connectors.config import ConnectorConfig
from persona_connectors.domain.chat_queue import ChatQueue
from persona_connectors.domain.conversation_model import ForegroundResult
from persona_connectors.domain.resolution import ResolvedIdentity
from persona_connectors.domain.system_replies import (
    ANSWER_NOT_DELIVERED_MESSAGE,
    RESTARTED_MESSAGE,
)
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from persona_connectors.domain.flow import TurnRequest
    from persona_connectors.email.inbox import OpenEmail

_SECRET = "test"  # noqa: S105 - test literal
_EVERY = ["telegram", "slack", "whatsapp", "sms", "email"]
_ADA, _BOB = "+111", "+222"


class _Platform:
    """The platform's api. ``slowed`` is the person whose answers it asks to send later."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.refused = 0
        self.slowed: str | None = None

    def answered(self, person: str) -> list[str]:
        return [text for to, text in self.sent if to == person]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/Messages.json"):
            form = {key: value for key, (value, *_) in parse_qs(request.content.decode()).items()}
            to, text = form["To"].removeprefix("whatsapp:"), form["Body"]
        elif path.endswith(("/sendMessage", "/chat.postMessage", "/email")):
            body = json.loads(request.content)
            to = str(body.get("chat_id") or body.get("channel") or body.get("To"))
            text = str(body.get("text") or body.get("TextBody"))
        else:
            who = {"ok": True, "user_id": "U9", "result": {"username": "bot"}}
            return httpx.Response(200, json=who)
        person = _person(to)
        if person == self.slowed:
            self.refused += 1
            pause = {"ok": False, "parameters": {"retry_after": 1}}
            return httpx.Response(429, json=pause, headers={"Retry-After": "1"})
        self.sent.append((person, text))
        taken = {"ok": True, "result": {"message_id": 1}, "sid": "SM1", "ErrorCode": 0}
        return httpx.Response(200, json=taken | {"MessageID": "1"})


def _person(address: str) -> str:
    return "+" + address.removeprefix("whatsapp:").removeprefix("+").partition("@")[0]


class _Received:
    """The table of received mails, in memory."""

    def __init__(self) -> None:
        self._keys: set[str] = set()
        self.open: set[str] = set()

    def take(self, mail: OpenEmail, **_at: object) -> bool:
        new = mail.message_key not in self._keys
        self._keys.add(mail.message_key)
        self.open.add(mail.message_key)
        return new

    def finish(self, *, message_key: str, **_mail: object) -> None:
        self.open.discard(message_key)


class _Resolver:
    def resolve(self, inbound: Any) -> ResolvedIdentity:  # noqa: ANN401 - a stand-in
        return ResolvedIdentity(owner_id=f"owner of {inbound.sender_id}")


class _Store:
    def current_foreground(self, **_channel: object) -> None:
        return None

    def foreground(self, *, channel_key: str, **_channel: object) -> ForegroundResult:
        return ForegroundResult(conversation_id=f"conversation {channel_key}", resumed=False)


class _Channel:
    """One channel as the service builds it, with its runner started."""

    def __init__(self, name: str, http: httpx.AsyncClient, received: _Received) -> None:
        self.received = received
        self._name = name
        self._http = http

    async def receive(self, person: str, text: str, number: int) -> int:
        """Deliver one message; returns what the platform gets for it, and how soon."""
        digits = person.removeprefix("+")
        if self._name == "telegram":
            update = {
                "update_id": number,
                "message": {
                    "message_id": number,
                    "from": {"id": int(digits)},
                    "chat": {"id": int(digits), "type": "private"},
                    "text": text,
                },
            }
            secret = {"X-Telegram-Bot-Api-Secret-Token": _SECRET}
            send = self._http.post("/telegram/webhook", json=update, headers=secret)
        elif self._name == "slack":
            event = {
                "type": "message",
                "channel_type": "im",
                "channel": digits,
                "user": digits,
                "text": text,
                "ts": f"{number}.0",
            }
            body = json.dumps({"type": "event_callback", "event_id": f"E{number}", "event": event})
            now = str(int(time.time()))
            mac = hmac.new(_SECRET.encode(), f"v0:{now}:{body}".encode(), hashlib.sha256)
            headers = {
                "X-Slack-Signature": f"v0={mac.hexdigest()}",
                "X-Slack-Request-Timestamp": now,
            }
            send = self._http.post("/slack/events", content=body, headers=headers)
        elif self._name == "email":
            lines = {
                "X-Spam-Tests": "DKIM_VALID_AU",
                "Received": "from mail.example.com by in1.inbound.example",
                "Message-ID": f"<{number}@example.com>",
            }
            mail = {
                "From": f"{digits}@example.com",
                "Subject": "A question",
                "TextBody": text,
                "Headers": [{"Name": name, "Value": value} for name, value in lines.items()],
            }
            login = base64.b64encode(f"u:{_SECRET}".encode()).decode()
            headers = {"Authorization": f"Basic {login}"}
            send = self._http.post("/email/webhook", json=mail, headers=headers)
        else:
            prefix = "whatsapp:" if self._name == "whatsapp" else ""
            form = {"MessageSid": f"SM{number}", "From": f"{prefix}{person}", "Body": text}
            signed = f"http://test/{self._name}/webhook" + "".join(
                f"{key}{form[key]}" for key in sorted(form)
            )
            mac = hmac.new(_SECRET.encode(), signed.encode(), hashlib.sha1)
            headers = {"X-Twilio-Signature": base64.b64encode(mac.digest()).decode()}
            send = self._http.post(f"/{self._name}/webhook", data=form, headers=headers)
        async with asyncio.timeout(3):
            return (await send).status_code


@contextlib.asynccontextmanager
async def _running(
    name: str,
    platform: _Platform,
    run_turn: Callable[[TurnRequest], object],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Channel]:
    received = _Received()
    monkeypatch.setattr(service, "PostgresReceivedEmailStore", lambda **_engines: received)
    config = ConnectorConfig(
        edition="cloud",
        jwt_secret=_SECRET,
        telegram_transport="webhook",
        telegram_webhook_url="https://example.test/telegram/webhook",
        telegram_webhook_secret=_SECRET,
        slack_transport="http",
        slack_signing_secret=_SECRET,
        slack_oauth_client_id="client",
        slack_oauth_client_secret=_SECRET,
        slack_oauth_redirect_uri="https://example.test/slack/oauth/callback",
        twilio_account_sid="AC1",
        twilio_auth_token=_SECRET,
        twilio_webhook_auth_token=_SECRET,
        twilio_whatsapp_from="whatsapp:+999",
        twilio_sms_from="+999",
        email_inbound_address="personas@service.example",
        postmark_webhook_username="u",
        postmark_webhook_password=_SECRET,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(platform)) as http:
        own: dict[str, object] = {"token": SecretStr(_SECRET)}
        if name in ("whatsapp", "sms"):
            own = {"twilio_client": service._build_twilio_client(config, http)}  # noqa: SLF001
        elif name == "email":
            own |= {"rls_engine": MagicMock(), "dispatch_engine": MagicMock()}
        _, app, runner = await getattr(service, f"_setup_{name}")(
            config=config,
            http=http,
            linking_service=MagicMock(),
            resolver=_Resolver(),
            conversation_store=_Store(),
            list_persona_names=lambda _owner: {"astrid": ["Astrid"]},
            run_turn=run_turn,
            owner_scope=contextlib.nullcontext,
            **own,
        )
        task = asyncio.create_task(runner())
        web = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=web, base_url="http://test") as client:
            try:
                yield _Channel(name, client, received)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


async def _eventually(condition: Callable[[], bool], what: str) -> None:
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"never happened: {what}")


@pytest.mark.parametrize("name", _EVERY)
@pytest.mark.asyncio
async def test_a_copy_that_comes_while_the_answer_waits_gets_no_second_turn(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ada's finished answer waits because the platform asks for a slower pace. Her message
    comes again meanwhile and once more afterwards; Bob is answered at once."""
    platform = _Platform()
    platform.slowed = _ADA
    turns: list[str] = []

    async def run_turn(request: TurnRequest) -> str:
        turns.append(request.text)
        return f"the answer to: {request.text}"

    async with _running(name, platform, run_turn, monkeypatch) as channel:
        assert await channel.receive(_ADA, "a question", 1) == 200
        await _eventually(lambda: platform.refused > 0, "a request for a slower pace")
        assert await channel.receive(_ADA, "a question", 1) == 200
        assert await channel.receive(_BOB, "another question", 2) == 200
        await _eventually(lambda: bool(platform.answered(_BOB)), "an answer for Bob")
        assert platform.answered(_ADA) == []

        platform.slowed = None
        await _eventually(lambda: bool(platform.answered(_ADA)), "an answer for Ada")
        assert await channel.receive(_ADA, "a question", 1) == 200
        assert await channel.receive(_ADA, "a new question", 3) == 200
        await _eventually(lambda: len(platform.answered(_ADA)) > 1, "a second answer for Ada")

    assert turns == ["a question", "another question", "a new question"]
    first, second = platform.answered(_ADA)
    assert "the answer to: a question" in first
    assert "the answer to: a new question" in second


@pytest.mark.parametrize("name", [name for name in _EVERY if name != "email"])
@pytest.mark.asyncio
async def test_a_stop_asks_for_a_confirmed_message_that_has_no_answer(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The platform will not send it again. Email asks at the next start (R9-415)."""
    monkeypatch.setattr(service, "ChatQueue", functools.partial(ChatQueue, grace_seconds=0))
    platform = _Platform()
    started = asyncio.Event()

    async def run_turn(_request: TurnRequest) -> str:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with _running(name, platform, run_turn, monkeypatch) as channel:
        assert await channel.receive(_ADA, "a question", 1) == 200
        await _eventually(started.is_set, "a turn")

    assert platform.answered(_ADA) == [RESTARTED_MESSAGE]


@pytest.mark.parametrize("name", _EVERY)
@pytest.mark.asyncio
async def test_a_stop_while_an_answer_is_being_sent_leaves_nothing_open(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is finished and paid for: she is told where it is, not to send it again, and
    the next process finds no open email."""
    for queue in ("ChatQueue", "EmailInbox"):
        now = functools.partial(getattr(service, queue), grace_seconds=0)
        monkeypatch.setattr(service, queue, now)
    platform = _Platform()
    platform.slowed = _ADA

    async def run_turn(_request: TurnRequest) -> str:
        return "the answer"

    async with _running(name, platform, run_turn, monkeypatch) as channel:
        assert await channel.receive(_ADA, "a question", 1) == 200
        await _eventually(lambda: platform.refused > 0, "a request for a slower pace")
        assert bool(channel.received.open) == (name == "email")
        platform.slowed = None

    assert platform.answered(_ADA) == [ANSWER_NOT_DELIVERED_MESSAGE]
    assert channel.received.open == set()
