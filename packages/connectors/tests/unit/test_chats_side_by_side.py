"""One person's long answer holds up nobody else (R9-412).

Through the service's own wiring: ``_setup_telegram`` / ``_setup_discord`` / ``_setup_slack``
build the runner that the api and the standalone service start, and it runs here against a
stand-in for the platform (its HTTP api, and the socket where messages come over one).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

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

_ADA, _BOB = "111", "222"
#: What the platform hands over in one go: Ada's long question, Bob's quick one, Ada's next.
_MESSAGES = [(_ADA, "long question"), (_BOB, "quick question"), (_ADA, "second question")]


class _Platform:
    """The platform's side: hands the messages over, and keeps what is sent to each chat."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.slowed: str | None = None  # the chat that is asked for a slower pace
        self.refused = 0
        self._updates = [
            {
                "update_id": number,
                "message": {
                    "message_id": number,
                    "from": {"id": int(chat)},
                    "chat": {"id": int(chat), "type": "private"},
                    "text": text,
                },
            }
            for number, (chat, text) in enumerate(_MESSAGES, start=1)
        ]

    def answered(self, chat: str) -> list[str]:
        return [text for to, text in self.sent if to == chat]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path.endswith("/getUpdates"):
            offset = body.get("offset", 0)
            self._updates = [u for u in self._updates if u["update_id"] >= offset]  # type: ignore[operator]
            await asyncio.sleep(0.01)
            return httpx.Response(200, json={"ok": True, "result": self._updates})
        message: tuple[str, str] | None = None
        if path.endswith("/sendMessage"):
            message = (str(body["chat_id"]), body["text"])
        elif path.endswith("/messages"):
            message = (path.split("/")[-2], body["content"])
        elif path.endswith("/chat.postMessage"):
            message = (body["channel"], body["text"])
        if message is not None and message[0] == self.slowed:
            self.refused += 1
            pause = {"retry_after": 1}
            return httpx.Response(
                429, json={"ok": False, "parameters": pause, **pause}, headers={"Retry-After": "1"}
            )
        if message is not None:
            self.sent.append(message)
        # One body that says who the bot is, on all three platforms, and where the socket is.
        me = {"ok": True, "id": "9", "user_id": "U9", "url": "wss://socket.test/link"}
        return httpx.Response(200, json={**me, "result": {"username": "bot"}})


class _Socket:
    """A connection that delivers its frames and then stays open."""

    def __init__(self, frames: list[object]) -> None:
        self._frames = frames

    async def send(self, _message: str) -> None:
        return None

    async def recv(self) -> str:
        if self._frames:
            return json.dumps(self._frames.pop(0))
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def close(self) -> None:
        return None


def _discord_frames() -> list[object]:
    return [
        {"op": 10, "d": {"heartbeat_interval": 45000}},
        *(
            {
                "op": 0,
                "t": "MESSAGE_CREATE",
                "s": number,
                "d": {
                    "id": str(number),
                    "channel_id": chat,
                    "author": {"id": chat},
                    "content": text,
                },
            }
            for number, (chat, text) in enumerate(_MESSAGES, start=1)
        ),
    ]


def _slack_frames() -> list[object]:
    return [
        {
            "type": "events_api",
            "envelope_id": f"e{number}",
            "payload": {
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "channel": chat,
                    "user": chat,
                    "text": text,
                    "ts": f"{number}.0",
                }
            },
        }
        for number, (chat, text) in enumerate(_MESSAGES, start=1)
    ]


class _Resolver:
    def resolve(self, inbound: object) -> ResolvedIdentity:
        return ResolvedIdentity(owner_id=f"owner of {inbound.sender_id}")  # type: ignore[attr-defined]


class _Store:
    def current_foreground(self, **_channel: object) -> None:
        return None

    def foreground(self, *, channel_key: str, **_channel: object) -> ForegroundResult:
        return ForegroundResult(conversation_id=f"conversation {channel_key}", resumed=False)


@contextlib.asynccontextmanager
async def _running(
    name: str,
    platform: _Platform,
    run_turn: Callable[[TurnRequest], object],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[None]:
    """Start the runner that the service builds for this platform, and stop it at the end."""

    async def discord_socket(_url: str) -> _Socket:
        return _Socket(_discord_frames())

    async def slack_socket(_url: str) -> _Socket:
        return _Socket(_slack_frames())

    monkeypatch.setattr(service, "_gateway_connect", discord_socket)
    monkeypatch.setattr(service, "_socket_connect", slack_socket)
    secret = "test"
    config = ConnectorConfig(
        edition="cloud",
        jwt_secret=secret,
        discord_oauth_client_id="client",
        discord_oauth_client_secret=secret,
        discord_oauth_redirect_uri="https://example.test/discord/oauth/callback",
        slack_app_token=secret,
        slack_oauth_client_id="client",
        slack_oauth_client_secret=secret,
        slack_oauth_redirect_uri="https://example.test/slack/oauth/callback",
    )
    linking = MagicMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(platform)) as http:
        _, _, runner = await getattr(service, f"_setup_{name}")(
            config=config,
            token=SecretStr(secret),
            http=http,
            linking_service=linking,
            resolver=_Resolver(),
            conversation_store=_Store(),
            list_persona_names=lambda _owner: {"astrid": ["Astrid"]},
            run_turn=run_turn,
            owner_scope=contextlib.nullcontext,
        )
        task = asyncio.create_task(runner())
        try:
            yield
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


@pytest.mark.parametrize("name", ["telegram", "discord", "slack"])
@pytest.mark.asyncio
async def test_others_are_answered_while_one_person_waits_for_a_long_answer(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bob gets his answer while Ada's is still being made. Ada's two messages keep their
    order: the second one is not even started before the first is answered."""
    platform = _Platform()
    long_answer = asyncio.Event()
    started: list[str] = []

    async def run_turn(request: TurnRequest) -> str:
        started.append(request.text)
        if request.text == "long question":
            await long_answer.wait()
        return f"the answer to: {request.text}"

    async with _running(name, platform, run_turn, monkeypatch):
        await _eventually(lambda: bool(platform.answered(_BOB)), "an answer for Bob")
        assert "the answer to: quick question" in platform.answered(_BOB)[0]
        assert platform.answered(_ADA) == []
        assert started == ["long question", "quick question"]

        long_answer.set()
        await _eventually(lambda: len(platform.sent) == 3, "both answers for Ada")

    first, second = platform.answered(_ADA)
    assert "the answer to: long question" in first
    assert "the answer to: second question" in second
    assert started == ["long question", "quick question", "second question"]


@pytest.mark.parametrize("name", ["telegram", "discord", "slack"])
@pytest.mark.asyncio
async def test_others_are_answered_while_the_platform_slows_one_chat_down(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ada's finished answer waits for the platform (R9-413). Only her chat waits with it."""
    platform = _Platform()
    platform.slowed = _ADA

    async def run_turn(request: TurnRequest) -> str:
        return f"the answer to: {request.text}"

    async with _running(name, platform, run_turn, monkeypatch):
        await _eventually(lambda: bool(platform.answered(_BOB)), "an answer for Bob")
        assert platform.answered(_ADA) == []

        platform.slowed = None
        await _eventually(lambda: len(platform.answered(_ADA)) == 2, "both answers for Ada")

    first, second = platform.answered(_ADA)
    assert "the answer to: long question" in first
    assert "the answer to: second question" in second


@pytest.mark.parametrize("name", ["telegram", "discord", "slack"])
@pytest.mark.asyncio
async def test_a_stop_asks_once_for_what_it_could_not_answer(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ada's long answer is cut short and her next question never starts. Bob has his answer,
    so nothing is said to him, and Telegram cannot send Ada's older message again either."""
    monkeypatch.setattr(service, "ChatQueue", functools.partial(ChatQueue, grace_seconds=0))
    platform = _Platform()

    async def run_turn(request: TurnRequest) -> str:
        if request.text == "long question":
            await asyncio.Event().wait()
        return "an answer"

    async with _running(name, platform, run_turn, monkeypatch):
        await _eventually(lambda: bool(platform.answered(_BOB)), "an answer for Bob")

    assert platform.answered(_ADA) == [RESTARTED_MESSAGE]
    assert len(platform.answered(_BOB)) == 1


@pytest.mark.parametrize("name", ["telegram", "discord", "slack"])
@pytest.mark.asyncio
async def test_a_stop_while_an_answer_is_being_sent_does_not_repeat_the_turn(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ada's first answer is finished and paid for, and waits because the platform asks for a
    slower pace. She is told where it is, and only her second question is open: Telegram gives
    it to the next process, on the others she is asked to send it again."""
    monkeypatch.setattr(service, "ChatQueue", functools.partial(ChatQueue, grace_seconds=0))
    platform = _Platform()
    platform.slowed = _ADA
    turns: list[str] = []

    async def run_turn(request: TurnRequest) -> str:
        turns.append(request.text)
        return f"the answer to: {request.text}"

    async with _running(name, platform, run_turn, monkeypatch):
        await _eventually(lambda: bool(platform.answered(_BOB)), "an answer for Bob")
        await _eventually(lambda: platform.refused > 0, "a request for a slower pace")
        platform.slowed = None

    assert sorted(turns) == ["long question", "quick question"]
    if name != "telegram":
        assert platform.answered(_ADA) == [ANSWER_NOT_DELIVERED_MESSAGE, RESTARTED_MESSAGE]
        return
    assert platform.answered(_ADA) == [ANSWER_NOT_DELIVERED_MESSAGE]

    async with _running(name, platform, run_turn, monkeypatch):
        await _eventually(lambda: len(platform.answered(_ADA)) == 2, "the second answer for Ada")
    assert sorted(turns) == ["long question", "quick question", "second question"]
