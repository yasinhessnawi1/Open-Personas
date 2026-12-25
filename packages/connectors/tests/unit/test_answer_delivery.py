"""A finished answer arrives, or the person is told where it is (R9-413).

On all six platforms, from the shared flow down to the HTTP request: the real flow, transport,
connector and client run against a stand-in for the platform's send endpoint, which takes a
message, asks to slow down, or refuses.
"""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import parse_qs

import httpx
import pytest
from loguru import logger as _loguru
from persona_connectors._postmark.client import PostmarkClient
from persona_connectors._twilio.client import TwilioClient
from persona_connectors.discord.client import DiscordClient
from persona_connectors.discord.connector import DiscordConnector
from persona_connectors.discord.flow import _DiscordFlowTransport
from persona_connectors.domain.conversation_model import ForegroundResult
from persona_connectors.domain.flow import SharedInboundFlow
from persona_connectors.domain.normalise import NormalisedInbound
from persona_connectors.domain.resolution import ResolvedIdentity
from persona_connectors.domain.system_replies import ANSWER_NOT_DELIVERED_MESSAGE
from persona_connectors.email.connector import EmailConnector
from persona_connectors.email.transport import EmailFlowTransport
from persona_connectors.slack.client import SlackClient
from persona_connectors.slack.connector import SlackConnector
from persona_connectors.slack.flow import _SlackFlowTransport
from persona_connectors.sms.connector import SmsConnector
from persona_connectors.sms.flow import SmsFlowTransport
from persona_connectors.telegram.client import TelegramClient
from persona_connectors.telegram.connector import TelegramConnector
from persona_connectors.telegram.flow import _TelegramFlowTransport
from persona_connectors.whatsapp.connector import WhatsAppConnector
from persona_connectors.whatsapp.flow import WhatsAppFlowTransport
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from persona_connectors.domain.flow import FlowTransport, TurnRequest

_KEY = SecretStr("test")
_CHAT = "chat-1"
# Long enough for several parts on every platform that splits; every line is another one.
_LONG_ANSWER = "\n".join(f"line {number} of the answer" for number in range(700))


def _telegram(http: httpx.AsyncClient, sleep: Callable[[float], Awaitable[None]]) -> FlowTransport:
    client = TelegramClient(bot_token=_KEY, http=http)
    connector = TelegramConnector(
        client=client,
        conversation_store=None,  # type: ignore[arg-type]
        owner_scope=contextlib.nullcontext,
        sleep=sleep,
    )
    return _TelegramFlowTransport(client=client, connector=connector)


def _discord(http: httpx.AsyncClient, sleep: Callable[[float], Awaitable[None]]) -> FlowTransport:
    client = DiscordClient(bot_token=_KEY, http=http)
    connector = DiscordConnector(
        client=client,
        conversation_store=None,  # type: ignore[arg-type]
        owner_scope=contextlib.nullcontext,
        sleep=sleep,
    )
    return _DiscordFlowTransport(client=client, connector=connector)


def _slack(http: httpx.AsyncClient, sleep: Callable[[float], Awaitable[None]]) -> FlowTransport:
    client = SlackClient(bot_token=_KEY, http=http)
    connector = SlackConnector(
        client=client,
        conversation_store=None,  # type: ignore[arg-type]
        owner_scope=contextlib.nullcontext,
        sleep=sleep,
    )
    return _SlackFlowTransport(client=client, connector=connector)


def _whatsapp(http: httpx.AsyncClient, sleep: Callable[[float], Awaitable[None]]) -> FlowTransport:
    client = TwilioClient(account_sid="AC1", auth_token=_KEY, http=http)
    connector = WhatsAppConnector(
        client=client,
        from_address="whatsapp:+15550000000",
        conversation_store=None,  # type: ignore[arg-type]
        owner_scope=contextlib.nullcontext,
        sleep=sleep,
    )
    return WhatsAppFlowTransport(client=client, connector=connector)


def _sms(http: httpx.AsyncClient, sleep: Callable[[float], Awaitable[None]]) -> FlowTransport:
    client = TwilioClient(account_sid="AC1", auth_token=_KEY, http=http)
    connector = SmsConnector(
        client=client,
        from_address="+15550000000",
        conversation_store=None,  # type: ignore[arg-type]
        owner_scope=contextlib.nullcontext,
        sleep=sleep,
    )
    return SmsFlowTransport(client=client, connector=connector)


def _email(http: httpx.AsyncClient, sleep: Callable[[float], Awaitable[None]]) -> FlowTransport:
    connector = EmailConnector(
        client=PostmarkClient(server_token=_KEY, http=http),
        from_address="personas@service.example",
        recipient_for=lambda _owner: None,
        sleep=sleep,
    )
    return EmailFlowTransport(
        connector=connector, to="bob@example.com", subject="Hi", in_reply_to=None, references=None
    )


class _Answer(NamedTuple):
    """One answer of a platform's send endpoint."""

    status: int
    body: object = None
    headers: dict[str, str] | None = None


class _Platform(NamedTuple):
    """How one platform is spoken to, and what it answers."""

    transport: Callable[[httpx.AsyncClient, Callable[[float], Awaitable[None]]], FlowTransport]
    text_field: str
    took: _Answer
    slow_down: _Answer
    refused: _Answer
    reason: str  # what the log says about the refusal
    splits: bool = True  # whether a long answer goes out in several parts


def _twilio(transport: Callable[..., FlowTransport], *, splits: bool) -> _Platform:
    return _Platform(
        transport=transport,
        text_field="Body",
        took=_Answer(201, {"sid": "SM1", "status": "queued", "error_code": None}),
        slow_down=_Answer(429, {"code": 20429, "message": "Too Many Requests"}),
        refused=_Answer(400, {"code": 21610, "message": "unsubscribed recipient"}),
        reason="error_code=21610",
        splits=splits,
    )


_PLATFORMS = {
    "telegram": _Platform(
        transport=_telegram,
        text_field="text",
        took=_Answer(200, {"ok": True, "result": {"message_id": 1}}),
        slow_down=_Answer(429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 1}}),
        refused=_Answer(403, {"ok": False, "error_code": 403, "description": "Forbidden"}),
        reason="error_code=403",
    ),
    "discord": _Platform(
        transport=_discord,
        text_field="content",
        took=_Answer(200, {"id": "1"}),
        slow_down=_Answer(429, {"message": "You are being rate limited.", "retry_after": 1.0}),
        refused=_Answer(403, {"code": 50001, "message": "Missing Access"}),
        reason="code=50001",
    ),
    "slack": _Platform(
        transport=_slack,
        text_field="text",
        took=_Answer(200, {"ok": True}),
        slow_down=_Answer(429, headers={"Retry-After": "1"}),
        refused=_Answer(200, {"ok": False, "error": "channel_not_found"}),
        reason="error=channel_not_found",
    ),
    "whatsapp": _twilio(_whatsapp, splits=True),
    "sms": _twilio(_sms, splits=False),
    "email": _Platform(
        transport=_email,
        text_field="TextBody",
        took=_Answer(200, {"ErrorCode": 0, "MessageID": "m1"}),
        slow_down=_Answer(429, {"ErrorCode": 429, "Message": "Rate Limit Exceeded"}),
        refused=_Answer(422, {"ErrorCode": 406, "Message": "Inactive recipient"}),
        reason="error_code=406",
        splits=False,
    ),
}


class _Chat:
    """One person's chat on a platform: what arrived there, in order."""

    def __init__(self, name: str, *, answers: dict[int, _Answer] | None = None) -> None:
        """``answers`` gives another answer than "took it" to the call with that number."""
        self._name = name
        self._platform = _PLATFORMS[name]
        self._answers = answers or {}
        self._calls = 0
        self.arrived: list[str] = []
        self.waits: list[float] = []
        self.events: list[object] = []

    def _endpoint(self, request: httpx.Request) -> httpx.Response:
        if request.headers["content-type"].startswith("application/json"):
            text = json.loads(request.content).get(self._platform.text_field)
        else:
            text = parse_qs(request.content.decode())[self._platform.text_field][0]
        answer = self._platform.took
        if text is not None:  # not a "typing" signal
            self._calls += 1
            answer = self._answers.get(self._calls, answer)
            if answer is self._platform.took:
                self.arrived.append(text)
        return httpx.Response(answer.status, json=answer.body, headers=answer.headers)

    async def _sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    async def ask(self) -> None:
        async def run_turn(_request: TurnRequest) -> str:
            return _LONG_ANSWER

        class Resolver:
            def resolve(self, _inbound: object) -> ResolvedIdentity:
                return ResolvedIdentity(owner_id="user_a")

        class Store:
            def current_foreground(self, **_channel: object) -> None:
                return None

            def foreground(self, **_channel: object) -> ForegroundResult:
                return ForegroundResult(conversation_id="conv_1", resumed=False)

        flow = SharedInboundFlow(
            resolver=Resolver(),  # type: ignore[arg-type]
            conversation_store=Store(),  # type: ignore[arg-type]
            list_persona_names=lambda _owner: {"astrid": ["Astrid"]},
            run_turn=run_turn,
            emit_message_received=lambda **event: self.events.append(event["message_id"]),
        )
        inbound = NormalisedInbound(
            platform=self._name,
            sender_id="777",
            conversation_key=_CHAT,
            message_id="m-1",
            text="Tell me everything",
            received_at=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(self._endpoint)) as http:
            transport = self._platform.transport(http, self._sleep)
            await flow.handle_text(inbound, transport=transport)


@pytest.fixture
def warnings_logged() -> Iterator[list[str]]:
    """Every line at WARNING or above (``persona.logging`` is loguru, so not ``caplog``)."""
    lines: list[str] = []
    sink_id = _loguru.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        yield lines
    finally:
        _loguru.remove(sink_id)


def _part_to_disturb(name: str) -> int:
    """The number of the send call to interfere with: the second part, where there is one."""
    return 2 if _PLATFORMS[name].splits else 1


@pytest.mark.parametrize("name", _PLATFORMS)
@pytest.mark.asyncio
async def test_a_slow_down_costs_time_and_nothing_else(
    name: str, warnings_logged: list[str]
) -> None:
    """Every part arrives once and in order, as on a platform that took them all at once."""
    undisturbed = _Chat(name)
    await undisturbed.ask()
    assert undisturbed.waits == []
    assert (len(undisturbed.arrived) > 2) is _PLATFORMS[name].splits

    chat = _Chat(name, answers={_part_to_disturb(name): _PLATFORMS[name].slow_down})
    await chat.ask()

    assert chat.arrived == undisturbed.arrived
    assert chat.waits == [1]
    assert chat.events == ["m-1"]
    assert warnings_logged == []


@pytest.mark.parametrize("name", _PLATFORMS)
@pytest.mark.asyncio
async def test_a_refused_answer_is_logged_and_the_person_is_told_where_it_is(
    name: str, warnings_logged: list[str]
) -> None:
    """One warning with the platform's own reason, one line to the person, and no event that
    says the message was answered."""
    undisturbed = _Chat(name)
    await undisturbed.ask()

    disturbed = _part_to_disturb(name)
    chat = _Chat(name, answers={disturbed: _PLATFORMS[name].refused})
    await chat.ask()

    assert chat.arrived == [*undisturbed.arrived[: disturbed - 1], ANSWER_NOT_DELIVERED_MESSAGE]
    assert chat.waits == []
    assert chat.events == []
    assert len(warnings_logged) == 1, warnings_logged
    assert f"platform={name} persona=astrid message=m-1 outcome=failed" in warnings_logged[0]
    assert _PLATFORMS[name].reason in warnings_logged[0]
    assert "of the answer" not in warnings_logged[0]
