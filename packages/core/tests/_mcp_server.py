"""An MCP server inside the test process: the shipped client and library, no network.

Everything from ``MCPClient`` down to ``httpx2`` is the real code; only the last step, the
socket, is an ``httpx2.MockTransport``. A fake session that raises cannot show how the library
behaves when a server fails, because the library does not raise there: it ends the task that
opened the connection (R9-408).
"""

from __future__ import annotations

import asyncio
import json
import weakref
from typing import TYPE_CHECKING, Any

import httpx2

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

    #: How the server answers one request, given the message in it.
    Answer = Callable[[httpx2.Request, dict[str, Any]], Awaitable[httpx2.Response]]

URL = "https://tools.example/mcp?key=secret-in-the-address"


class InProcessMCPServer:
    """Answers like an ordinary server, except where a test says otherwise in :attr:`on`.

    Use it by handing :meth:`http_client` to the library as its client factory (see
    :func:`serve`).
    """

    def __init__(self, *tools: str) -> None:
        self.tools = tools or ("ping",)
        #: How to answer, by MCP method (``tools/call``) or HTTP method (``GET``, ``DELETE``).
        self.on: dict[str, Answer] = {}
        #: Sessions that were opened and not ended by the client.
        self.open_sessions: set[str] = set()
        #: The arguments of each tool call that arrived.
        self.calls: list[dict[str, Any]] = []
        #: The ``Authorization`` header of each session that was asked for.
        self.sign_ins: list[str | None] = []
        self._clients: weakref.WeakSet[httpx2.AsyncClient] = weakref.WeakSet()
        self._sessions = 0

    @property
    def open_clients(self) -> int:
        """How many of the http clients made for this server are still open."""
        return sum(not client.is_closed for client in self._clients)

    def http_client(
        self,
        headers: Mapping[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
    ) -> httpx2.AsyncClient:
        """The library's client factory, with this server at the other end."""
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(self._answer),
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=True,  # as the library's own client does
        )
        self._clients.add(client)
        return client

    async def _answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST":
            special = self.on.get(request.method)
            if special is not None:
                return await special(request, {})
            if request.method == "DELETE":
                self.open_sessions.discard(request.headers["mcp-session-id"])
                return httpx2.Response(200)
            return httpx2.Response(405)  # no stream of its own
        message = json.loads(request.content)
        method = message["method"]
        if method == "initialize":
            self.sign_ins.append(request.headers.get("authorization"))
        if method == "tools/call":
            self.calls.append(message["params"].get("arguments"))
        special = self.on.get(method)
        if special is not None:
            return await special(request, message)
        return self.ordinary(message)

    def ordinary(self, message: dict[str, Any]) -> httpx2.Response:
        """The answer of a server that works."""
        method = message["method"]
        if method == "initialize":
            self._sessions += 1
            session = f"session-{self._sessions}"
            self.open_sessions.add(session)
            return httpx2.Response(
                200,
                json=reply(
                    message,
                    {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "in-process", "version": "1"},
                    },
                ),
                headers={"mcp-session-id": session},
            )
        if method == "tools/list":
            tools = [
                {"name": name, "description": name, "inputSchema": {"type": "object"}}
                for name in self.tools
            ]
            return httpx2.Response(200, json=reply(message, {"tools": tools}))
        if method == "tools/call":
            return httpx2.Response(200, json=reply(message, text(f"{message['params']['name']}!")))
        return httpx2.Response(202)  # a notification


def serve(monkeypatch: Any, server: InProcessMCPServer) -> None:  # noqa: ANN401
    """Have every MCP client of this process reach ``server``, the pinned ones too."""
    monkeypatch.setattr("mcp.shared._httpx_utils.create_mcp_http_client", server.http_client)
    monkeypatch.setattr("persona.tools.mcp.ssrf.pinned_mcp_client_factory", server.http_client)


# What a server can send back.


def reply(message: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """The JSON-RPC answer to ``message``."""
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def text(content: str) -> dict[str, Any]:
    """The result of a tool that says ``content``."""
    return {"content": [{"type": "text", "text": content}]}


def event(data: dict[str, Any] | None = None, *, event_id: str = "", retry: int = 0) -> bytes:
    """One server-sent event."""
    lines = [f"id: {event_id}"] if event_id else []
    lines += [f"retry: {retry}"] if retry else []
    lines.append(f"data: {json.dumps(data) if data is not None else ''}")
    return ("event: message\n" + "\n".join(lines) + "\n\n").encode()


def stream(events: AsyncIterator[bytes]) -> httpx2.Response:
    """An answer that is sent piece by piece."""
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=events)


def refuse(status: int) -> Answer:
    """Answer with an HTTP error."""

    async def answer(_request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
        return httpx2.Response(status, text="no")

    return answer


async def drop_the_line(request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
    """Lose the connection before anything was sent back."""
    raise httpx2.ReadError("the line dropped", request=request)


async def never_answer(_request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
    """Keep the line open and send nothing."""
    await asyncio.Event().wait()
    raise AssertionError("unreachable")
