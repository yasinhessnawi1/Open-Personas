"""The connections of a turn to its MCP servers, end to end (R9-408).

A person writes, the persona uses a connected tool, and when the turn is over nothing of it is
left open: not when the server answered, not when it failed, not when the person pressed Stop.
The app, the runtime factory, the loops, the client and the library are the shipped ones. Only
the model is scripted, and the server is in this process.
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest
from _mcp_server import URL, InProcessMCPServer, drop_the_line, never_answer, refuse, serve
from fastapi.testclient import TestClient
from persona.backends import BackendConfig, ChatResponse, StreamChunk, TokenUsage
from persona.backends.types import ToolCallDelta
from persona.tools.mcp.connection import CLOSE_GRACE_S, CLOSE_LIMIT_S
from persona_api.app import create_app
from persona_api.background.shutdown import FINAL_RESERVE_S
from persona_api.config import APIConfig, Edition
from persona_api.middleware.rls_context import current_user_id
from persona_runtime.tier import TierConfig, TierRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
    from pathlib import Path

    from persona.backends import ToolSpec
    from persona.schema.conversation import ConversationMessage
    from persona.stores.embedder import Embedder
    from persona_api.services.runtime_factory import RuntimeFactory

_PERSONA_YAML = """\
schema_version: '1.0'
identity:
  name: Sigrid
  role: research assistant
  background: A research assistant with one connected tool.
tools:
  - mcp:demo
"""


class _ToolUser:
    """A model that uses the connected tool once and then says what came of it."""

    provider_name = "anthropic"
    model_name = "claude-sonnet-4-6"
    supports_native_tools = True
    supports_vision = False

    async def chat(self, _messages: list[ConversationMessage], **_: object) -> ChatResponse:
        """The small calls around a turn; none of them matters here."""
        return ChatResponse(
            content="",
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=1.0,
        )

    async def chat_stream(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None = None,
        **_: object,
    ) -> AsyncIterator[StreamChunk]:
        if messages[-1].role == "tool":
            yield StreamChunk(delta=f"The tool said: {messages[-1].content}")
        else:
            ping = next(tool.name for tool in tools or [] if tool.name.endswith("ping"))
            yield StreamChunk(
                delta="",
                tool_call_delta=ToolCallDelta(
                    call_id="call-1", name_delta=ping, arguments_delta="{}"
                ),
            )
        yield StreamChunk(
            delta="",
            is_final=True,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


class _App:
    """The running app, the person in it and the server of the persona's tool."""

    def __init__(self, client: TestClient, server: InProcessMCPServer) -> None:
        self.client = client
        self.server = server
        self.factory: RuntimeFactory = client.app.state.build_conversation_loop.__self__  # type: ignore[attr-defined]
        created = client.post("/v1/personas", json={"yaml": _PERSONA_YAML})
        self.persona_id = created.json()["id"]
        opened = client.post(f"/v1/personas/{self.persona_id}/conversations", json={"title": ""})
        self.conversation_id = opened.json()["id"]

    def say(self, text: str) -> str:
        """Send a message and return everything that was streamed back."""
        answer = self.client.post(
            f"/v1/conversations/{self.conversation_id}/messages", json={"content": text}
        )
        assert answer.status_code == 200, answer.text
        return answer.text

    def in_the_app(self, work: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401 - whatever it returns
        """Run ``work`` on the app's own event loop, as the person whose persona it is."""

        async def as_the_owner() -> Any:  # noqa: ANN401
            token = current_user_id.set("local-owner")
            try:
                return await work()
            finally:
                current_user_id.reset(token)

        return self.client.portal.call(as_the_owner)  # type: ignore[union-attr]

    def left_open(self) -> tuple[int, int, int]:
        """Tasks that hold a connection, open http clients, and clients the app remembers."""

        async def holders() -> int:
            return sum(t.get_name().startswith("mcp-connection:") for t in asyncio.all_tasks())

        return self.in_the_app(holders), self.server.open_clients, len(self.factory._mcp_clients)  # noqa: SLF001


def _until(condition: Callable[[], object]) -> bool:
    """Whether ``condition()`` comes to hold. A turn closes its connections after its answer."""
    deadline = time.monotonic() + 20
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_App]:
    """The self-hosted app with one connected server and the scripted model."""
    from persona_api.services import persona_service

    server = InProcessMCPServer("ping")
    serve(monkeypatch, server)
    model = TierConfig(
        name="mid",
        backend_config=BackendConfig(provider="anthropic", model="claude-sonnet-4-6"),
        preconstructed_backend=_ToolUser(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "persona_api.app.tier_registry_from_env", lambda **_k: TierRegistry({"mid": model})
    )
    monkeypatch.setattr(persona_service, "default_embedder", lambda *_a, **_k: embedder)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    monkeypatch.setenv("PERSONA_SAFETY_ENCODER_ENABLED", "false")
    monkeypatch.setenv("PERSONA_MCP_SERVERS", f"demo={URL}")
    config = APIConfig(
        edition=Edition.community,
        community_db_path=tmp_path / "community.db",
        community_memory_path=tmp_path / "chroma",
        workspace_root=tmp_path / "work",
        audit_root=str(tmp_path / "audit"),
        in_process_worker=False,
    )
    with TestClient(create_app(config)) as client:
        # What a finished turn queues for later needs Postgres, and is not the subject here.
        client.app.state.chat_turn_registry._job_queue = None  # type: ignore[attr-defined]  # noqa: SLF001
        yield _App(client, server)


def test_a_turn_closes_its_connection_when_it_is_over(app: _App) -> None:
    for said in (1, 2, 3):
        streamed = app.say("use your tool")
        assert "The tool said: ping!" in streamed
        assert "event: done" in streamed
        assert len(app.server.calls) == said
        assert _until(lambda: app.left_open() == (0, 0, 0)), app.left_open()
    assert len(app.server.sign_ins) == 3, "every turn has a connection of its own"
    assert app.server.open_sessions == set(), "and the server was told that it is over"


@pytest.mark.parametrize(
    ("failure", "told"),
    [
        pytest.param(refuse(401), "MCP server answered 401 Unauthorized", id="401"),
        pytest.param(refuse(500), "MCP server answered 500 Internal Server Error", id="500"),
        pytest.param(drop_the_line, "MCP server disconnected", id="the line drops"),
    ],
)
def test_a_server_that_fails_is_something_the_persona_can_talk_about(
    app: _App, failure: Callable[..., Awaitable[object]], told: str
) -> None:
    app.server.on["tools/call"] = failure
    streamed = app.say("use your tool")
    assert f"The tool said: {told}" in streamed
    assert "event: done" in streamed
    assert _until(lambda: app.left_open() == (0, 0, 0)), app.left_open()

    app.server.on.clear()
    assert "The tool said: ping!" in app.say("try again")
    assert _until(lambda: app.left_open() == (0, 0, 0)), app.left_open()


def test_stop_ends_the_call_and_closes_the_connection(app: _App) -> None:
    app.server.on["tools/call"] = never_answer
    with ThreadPoolExecutor(1) as person:
        turn = person.submit(app.say, "use your tool")
        assert _until(lambda: app.server.calls), "the tool was never called"
        stopped = app.client.post(f"/v1/conversations/{app.conversation_id}/active-turn/cancel")
        assert stopped.status_code == 202, stopped.text
        assert "The tool said" not in turn.result(timeout=20)
    assert _until(lambda: app.left_open() == (0, 0, 0)), app.left_open()
    assert app.server.open_sessions == set()


def test_a_run_and_an_approved_action_close_theirs_too(app: _App) -> None:
    """The two other things the factory builds connections for."""

    async def a_run_that_is_over() -> int:
        loop = await app.factory.build_agentic_loop(app.persona_id)
        opened = len(app.server.open_sessions)
        await loop.aclose()
        return opened

    async def an_approved_action() -> str:
        executor = app.factory.build_action_executor(app.persona_id)
        return (await executor.execute("mcp:demo:ping", {})).summary

    assert app.in_the_app(a_run_that_is_over) == 1
    assert app.left_open() == (0, 0, 0)
    assert app.in_the_app(an_approved_action) == "ping!"
    # Closed in the background, so that a stop cannot lose what the action did.
    assert _until(lambda: app.left_open() == (0, 0, 0)), app.left_open()
    assert app.server.open_sessions == set()


def test_the_end_of_the_process_closes_what_is_still_open(app: _App) -> None:
    """A loop that nobody closed: the shutdown knows its connections and closes them."""

    async def forget_to_close() -> None:
        await app.factory.build_agentic_loop(app.persona_id)

    app.in_the_app(forget_to_close)
    assert app.left_open() == (1, 1, 1)
    # While the event loop still runs: when that ends, it ends every task that is left anyway.
    app.in_the_app(app.factory.aclose)
    assert app.left_open() == (0, 0, 0)
    assert app.server.open_sessions == set()


def test_closing_fits_into_what_a_shutdown_holds_back() -> None:
    """The last steps of a deploy have a fixed time. A server that does not confirm the end of
    its session must not use it up, not even at worst: the sandboxes and the servers that the
    process started itself are closed in the same time."""
    assert CLOSE_LIMIT_S + CLOSE_GRACE_S <= FINAL_RESERVE_S / 2
