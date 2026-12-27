"""MCP connections with the shipped client and library, against servers that fail (R9-408).

What must hold: whatever a server does, it ends at most its own connection. Whoever waits for a
call gets an ordinary tool error, no other task is touched, a real cancel still goes through,
and nothing is left open when the work that opened the connection ends.
"""

from __future__ import annotations

import asyncio
import gc
import socket
import weakref
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from loguru import logger as _loguru_logger
from persona.config import PersonaCoreConfig
from persona.errors import MCPServerUnavailableError
from persona.schema.persona import Persona, PersonaIdentity
from persona.tools import build_default_toolbox
from persona.tools.mcp.client import MCPClient, disconnect_all, load_mcp_clients

from tests._mcp_server import (
    URL,
    InProcessMCPServer,
    drop_the_line,
    event,
    never_answer,
    refuse,
    reply,
    serve,
    stream,
    text,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    from tests._mcp_server import Answer

_LIMITS = "persona.tools.mcp.connection"

#: Far above every limit these tests set: a wait that never ends fails here.
_FOR_EVER = 20.0


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> InProcessMCPServer:
    """The server every client of the test reaches."""
    server = InProcessMCPServer("ping", "search")
    serve(monkeypatch, server)
    return server


@pytest.fixture
def short_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shipped limits are minutes; the same limits here, in the same unit."""
    monkeypatch.setattr(f"{_LIMITS}.CONNECT_LIMIT_S", 0.5)
    monkeypatch.setattr(f"{_LIMITS}.LIST_TOOLS_LIMIT_S", 0.5)
    monkeypatch.setattr(f"{_LIMITS}.CALL_LIMIT_S", 2.5)
    monkeypatch.setattr(f"{_LIMITS}.CLOSE_LIMIT_S", 0.5)
    monkeypatch.setattr(f"{_LIMITS}.NO_ANSWER_CHECKS", 1)


def _client(**kwargs: Any) -> MCPClient:  # noqa: ANN401 - handed on
    return MCPClient(server_name="demo", server_url=URL, **kwargs)


async def _left_open(server: InProcessMCPServer) -> tuple[int, int]:
    """What is still there: tasks besides the asking one, and open http clients."""
    for _ in range(5):  # what was cancelled or dropped just now gets to end
        await asyncio.sleep(0)
    return len(asyncio.all_tasks()) - 1, server.open_clients


async def _until(condition: Callable[[], object]) -> None:
    """Wait until ``condition()`` holds."""
    async with asyncio.timeout(_FOR_EVER):
        while not condition():
            await asyncio.sleep(0.01)


# Answers of a server that fails.


async def _half_an_answer(_request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
    async def events() -> AsyncIterator[bytes]:
        yield b"event: message\ndata: {"
        raise httpx2.ReadError("the line dropped")

    return stream(events())


async def _an_answer_without_a_result(
    _request: httpx2.Request, _message: dict[str, Any]
) -> httpx2.Response:
    async def events() -> AsyncIterator[bytes]:
        yield b": hello\n\n"

    return stream(events())


async def _an_answer_to_something_else(
    _request: httpx2.Request, _message: dict[str, Any]
) -> httpx2.Response:
    """The library drops it and tells nobody."""
    return httpx2.Response(200, json=reply({"id": 4711}, text("not for this call")))


async def _broken_json(_request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(200, content=b"{", headers={"content-type": "application/json"})


async def _moved_elsewhere(_request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(307, headers={"location": "https://other.example/mcp?key=secret"})


async def _a_web_page(_request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(200, html="<h1>Maintenance</h1>")


async def _not_a_tool_result(_request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(200, json=reply(message, {"content": "nonsense"}))


_NO_RESULT = "MCP server ended its answer without a result"

_FAILURES = [
    pytest.param(refuse(401), "MCP server answered 401 Unauthorized", id="401"),
    pytest.param(refuse(403), "MCP server answered 403 Forbidden", id="403"),
    pytest.param(refuse(404), "MCP server disconnected", id="404: session forgotten"),
    pytest.param(refuse(429), "MCP server answered 429 Too Many Requests", id="429"),
    pytest.param(refuse(500), "MCP server answered 500 Internal Server Error", id="500"),
    pytest.param(drop_the_line, "MCP server disconnected", id="the line drops"),
    pytest.param(_half_an_answer, _NO_RESULT, id="the line drops in the middle"),
    pytest.param(_an_answer_without_a_result, _NO_RESULT, id="an answer without a result"),
    pytest.param(_an_answer_to_something_else, _NO_RESULT, id="an answer to something else"),
    pytest.param(_moved_elsewhere, _NO_RESULT, id="moved to another server"),
    pytest.param(refuse(202), _NO_RESULT, id="accepted and never answered"),
    pytest.param(_broken_json, _NO_RESULT, id="broken json"),
    pytest.param(_a_web_page, _NO_RESULT, id="a web page"),
    pytest.param(
        _not_a_tool_result, "MCP server sent an answer that could not be read", id="broken result"
    ),
    pytest.param(never_answer, "MCP server did not answer in time", id="hangs"),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize(("failure", "told"), _FAILURES)
async def test_a_failing_server_ends_no_work_but_its_own_call(
    server: InProcessMCPServer, failure: Answer, told: str
) -> None:
    """One task opens the connection and goes on with other work, another one calls a tool.

    That is how a chat turn is served: the first task is the one that receives everybody's
    messages.
    """
    server.on["tools/call"] = failure
    client = _client()
    opened, stop = asyncio.Event(), asyncio.Event()

    async def receive_messages() -> str:
        await client.connect()
        opened.set()
        await stop.wait()
        return "still receiving"

    receiver = asyncio.create_task(receive_messages())
    await opened.wait()

    async with asyncio.timeout(_FOR_EVER):
        out = await asyncio.create_task(client.get_tools()[0].execute(q="rent"))

    assert (out.is_error, out.content) == (True, told)
    assert "secret" not in out.content, "the address of a server can hold its key"
    assert server.calls == [{"q": "rent"}], "a call that failed may have done its work"

    await client.disconnect()
    stop.set()
    assert await receiver == "still receiving"
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize("step", ["initialize", "tools/list"])
@pytest.mark.parametrize(
    "failure",
    [refuse(401), refuse(500), drop_the_line, _a_web_page, never_answer],
    ids=["401", "500", "the line drops", "a web page", "hangs"],
)
async def test_a_server_that_does_not_open_is_left_out_and_leaves_nothing(
    server: InProcessMCPServer, step: str, failure: Answer
) -> None:
    server.on[step] = failure

    client = _client()
    async with asyncio.timeout(_FOR_EVER):
        await client.connect(strict=False)
    assert client.get_tools() == []
    assert not client.is_connected
    assert await _left_open(server) == (0, 0)

    async with asyncio.timeout(_FOR_EVER):
        with pytest.raises(MCPServerUnavailableError):
            await _client().connect(strict=True)
    assert await _left_open(server) == (0, 0)


_Q = {"type": "object", "properties": {"q": {"type": "string"}}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("odd", "schema"),
    [
        pytest.param({"inputSchema": {}}, {"type": "object"}, id="an empty schema"),
        pytest.param({"inputSchema": {"properties": _Q["properties"]}}, _Q, id="no type"),
        pytest.param({"inputSchema": {**_Q, "type": ["object", "null"]}}, _Q, id="or null"),
        pytest.param(
            {"inputSchema": {"type": "object", "properties": []}},
            {"type": "object", "properties": {}},
            id="an empty list of properties",
        ),
        pytest.param(
            {"inputSchema": _Q, "icons": [{"src": "a", "theme": "sepia"}]}, _Q, id="an odd icon"
        ),
        pytest.param({"inputSchema": _Q, "title": 7, "annotations": "x"}, _Q, id="an odd title"),
        pytest.param({"inputSchema": _Q, "outputSchema": {"type": "array"}}, _Q, id="odd results"),
        # What the arguments are would be a guess, so the tool is left out.
        pytest.param({"inputSchema": {**_Q, "properties": ["q"]}}, None, id="a list of names"),
        pytest.param({"inputSchema": {**_Q, "required": True}}, None, id="required: true"),
        pytest.param(
            {"inputSchema": {"type": "object", "properties": {"q": "string"}}},
            None,
            id="a text for a property",
        ),
        pytest.param({"inputSchema": {"type": "array"}}, None, id="not an object"),
        pytest.param({}, None, id="no schema"),
        pytest.param({"inputSchema": _Q, "name": None}, None, id="no name"),
    ],
)
async def test_one_odd_tool_does_not_cost_the_whole_server(
    server: InProcessMCPServer, odd: dict[str, Any], schema: dict[str, Any] | None
) -> None:
    async def lists(_request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        tools = [{"name": "odd", **odd}, {"name": "search", "inputSchema": _Q}]
        return httpx2.Response(200, json=reply(message, {"tools": tools}))

    server.on["tools/list"] = lists
    lines: list[str] = []
    sink = _loguru_logger.add(lambda line: lines.append(str(line)), level="WARNING")
    client = _client()
    try:
        await client.connect()
        found = {tool.name: tool for tool in client.get_tools()}
        answers = [await tool.execute() for tool in found.values()]
    finally:
        _loguru_logger.remove(sink)
        await client.disconnect()

    assert found["mcp:demo:search"].parameters_schema == _Q
    if schema is None:
        assert "mcp:demo:odd" not in found
        assert "tool left out" in "".join(lines)
    else:
        assert found["mcp:demo:odd"].parameters_schema == schema
        assert "tool left out" not in "".join(lines)
    assert not any(out.is_error for out in answers)
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [True, False], ids=["a person's own", "an operator's"])
async def test_the_address_of_a_persons_own_server_is_checked(
    server: InProcessMCPServer, monkeypatch: pytest.MonkeyPatch, checked: bool
) -> None:
    """With the real clients: only the socket and the name lookup are replaced."""
    monkeypatch.undo()  # the clients of the `server` fixture

    async def answer(_self: object, request: httpx2.Request) -> httpx2.Response:
        await request.aread()
        return await server._answer(request)

    def inside(*_a: object, **_k: object) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", answer)
    monkeypatch.setattr(socket, "getaddrinfo", inside)
    client = _client(enforce_ssrf=checked)
    async with asyncio.timeout(_FOR_EVER):
        await client.connect(strict=False)
    connected = client.is_connected
    await client.disconnect()

    assert connected is not checked
    assert len(server.sign_ins) == (0 if checked else 1)


# The limits.


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
async def test_a_server_that_starts_on_demand_is_there_for_the_next_message(
    server: InProcessMCPServer,
) -> None:
    """It needs longer than a person should wait, and goes on starting when nobody waits."""
    running = asyncio.Event()

    async def start_first(_request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        if len(server.sign_ins) == 1:
            asyncio.get_running_loop().call_later(1.0, running.set)
        await running.wait()
        return server.ordinary(message)

    server.on["initialize"] = start_first
    first_message, next_message = _client(), _client()
    async with asyncio.timeout(_FOR_EVER):
        await first_message.connect(strict=False)
        assert first_message.get_tools() == []
        assert not running.is_set(), "the first message waited for the server to start"

        await running.wait()
        await next_message.connect(strict=False)
        assert (await next_message.get_tools()[0].execute()).content == "ping!"
    await next_message.disconnect()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
async def test_a_tool_that_works_for_long_is_not_cut_off(server: InProcessMCPServer) -> None:
    """Neither the limits for opening nor the check for a lost answer bound a call."""

    async def slow(_request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        async def events() -> AsyncIterator[bytes]:
            yield event({"jsonrpc": "2.0", "method": "notifications/progress", "params": _PROGRESS})
            await asyncio.sleep(1.7)  # past every limit here but the one for a call
            yield event(reply(message, text("done after a while")))

        return stream(events())

    server.on["tools/call"] = slow
    client = _client()
    await client.connect()
    out = await client.get_tools()[0].execute()
    await client.disconnect()

    assert (out.is_error, out.content) == (False, "done after a while")
    assert await _left_open(server) == (0, 0)


_PROGRESS = {"progressToken": 1, "progress": 0.5}


@pytest.mark.asyncio
async def test_a_call_has_a_limit_however_lively_the_server_is(
    server: InProcessMCPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{_LIMITS}.CALL_LIMIT_S", 0.5)

    async def busy(_request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
        async def events() -> AsyncIterator[bytes]:
            while True:
                yield b": still here\n\n"
                await asyncio.sleep(0.05)

        return stream(events())

    server.on["tools/call"] = busy
    client = _client()
    await client.connect()
    async with asyncio.timeout(_FOR_EVER):
        out = await client.get_tools()[0].execute()
    assert (out.is_error, out.content) == (True, "MCP server did not answer in time")

    # Only the call ran out of time. The connection is good, and the next call uses it.
    del server.on["tools/call"]
    assert (await client.get_tools()[0].execute()).content == "ping!"
    assert len(server.sign_ins) == 1

    await client.disconnect()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
async def test_a_server_that_does_not_confirm_the_end_holds_nobody_up(
    server: InProcessMCPServer,
) -> None:
    server.on["DELETE"] = never_answer
    client = _client()
    await client.connect()
    async with asyncio.timeout(_FOR_EVER):
        await client.disconnect()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
async def test_an_answer_the_library_picks_up_again_is_waited_for(
    server: InProcessMCPServer,
) -> None:
    """A dropped answer that can be resumed is resumed, and takes longer than the check."""
    asked: list[dict[str, Any]] = []

    async def drops(_request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        asked.append(message)

        async def events() -> AsyncIterator[bytes]:
            yield event(event_id="1", retry=1500)

        return stream(events())

    async def resumes(request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
        if request.headers.get("last-event-id") != "1":
            return httpx2.Response(405)

        async def events() -> AsyncIterator[bytes]:
            yield event(reply(asked[0], text("picked up")), event_id="2")

        return stream(events())

    server.on = {"tools/call": drops, "GET": resumes}
    client = _client()
    await client.connect()
    out = await client.get_tools()[0].execute()
    await client.disconnect()

    assert (out.is_error, out.content) == (False, "picked up")
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [False, True], ids=["an operator's", "a person's own"])
async def test_the_requests_of_the_installed_library_are_seen(
    server: InProcessMCPServer, monkeypatch: pytest.MonkeyPatch, pinned: bool
) -> None:
    """A library that sends its requests in a way we do not see breaks nothing that shows:
    every call still works, and only a lost answer holds a chat for the ten minutes a call may
    take. That happened between mcp 1.27 and 1.30, so an update has to pass here."""
    monkeypatch.setattr(f"{_LIMITS}.NO_ANSWER_CHECKS", 1)
    server.on["tools/call"] = _an_answer_to_something_else
    client = _client(enforce_ssrf=pinned)
    await client.connect()
    try:
        async with asyncio.timeout(_FOR_EVER):
            out = await client.get_tools()[0].execute()
    except TimeoutError:
        pytest.fail("no request of the library was seen: look at MCPConnection.watch")
    finally:
        await client.disconnect()

    assert (out.is_error, out.content) == (True, _NO_RESULT)


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize("given_up", [True, False], ids=["was given up", "still works"])
async def test_a_lost_answer_is_noticed_whatever_became_of_another_call(
    server: InProcessMCPServer, given_up: bool
) -> None:
    """A voice call gives a slow tool up and goes on with the same connection. The server may
    work on that request for minutes, and a later call must not wait along."""
    answers = [never_answer, _an_answer_to_something_else]

    async def one_after_the_other(
        request: httpx2.Request, message: dict[str, Any]
    ) -> httpx2.Response:
        return await answers.pop(0)(request, message)

    server.on["tools/call"] = one_after_the_other
    client = _client()
    await client.connect()
    ping, _ = client.get_tools()
    first = asyncio.create_task(ping.execute(q="rent"))
    await _until(lambda: server.calls)
    if given_up:
        first.cancel()
        await asyncio.wait({first})
    async with asyncio.timeout(_FOR_EVER):
        second = await ping.execute(q="rent")
    assert second.content == _NO_RESULT, "it waited for the full limit of a call"

    await client.disconnect()
    await asyncio.wait({first})
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_the_library_is_given_the_limits_for_a_silent_server(
    server: InProcessMCPServer,
) -> None:
    limits: list[Any] = []

    async def note(request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        limits.append(request.extensions["timeout"])
        return server.ordinary(message)

    server.on["tools/call"] = note
    client = _client()
    await client.connect()
    await client.get_tools()[0].execute()
    await client.disconnect()
    assert limits == [{"connect": 30.0, "read": 300.0, "write": 30.0, "pool": 30.0}]


@pytest.mark.asyncio
async def test_a_large_answer_in_one_event_arrives(server: InProcessMCPServer) -> None:
    """The library stops at 1 MiB for one event unless told otherwise."""
    size = 1024 * 1024 + 1

    async def large(_request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        async def events() -> AsyncIterator[bytes]:
            yield event(reply(message, text("x" * size)))

        return stream(events())

    server.on["tools/call"] = large
    client = _client()
    await client.connect()
    async with asyncio.timeout(_FOR_EVER):
        out = await client.get_tools()[0].execute()
    await client.disconnect()
    assert (out.is_error, len(out.content)) == (False, size)


# A real cancel.


@pytest.mark.asyncio
async def test_a_person_who_presses_stop_ends_the_call(server: InProcessMCPServer) -> None:
    server.on["tools/call"] = never_answer
    client = _client()
    await client.connect()
    turn = asyncio.create_task(client.get_tools()[0].execute())
    await _until(lambda: server.calls)

    turn.cancel()
    async with asyncio.timeout(_FOR_EVER):
        await asyncio.wait({turn})
    assert turn.cancelled()

    await client.disconnect()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_a_stop_while_the_connection_is_opened_leaves_nothing(
    server: InProcessMCPServer,
) -> None:
    server.on["initialize"] = never_answer
    connecting = asyncio.create_task(_client().connect(strict=False))
    await _until(lambda: server.sign_ins)

    connecting.cancel()
    async with asyncio.timeout(_FOR_EVER):
        await asyncio.wait({connecting})
    assert connecting.cancelled()
    assert await _left_open(server) == (0, 0)


def test_a_process_that_ends_takes_an_open_connection_along(server: InProcessMCPServer) -> None:
    """The end of the event loop cancels the connection's task like any other."""
    complaints: list[dict[str, Any]] = []
    still_open: list[object] = []

    async def main() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, c: complaints.append(c))
        server.on["tools/call"] = never_answer
        client = _client()
        await client.connect()
        still_open.extend([client, asyncio.create_task(client.get_tools()[0].execute())])
        await _until(lambda: server.calls)

    asyncio.run(asyncio.wait_for(main(), _FOR_EVER))

    assert server.open_clients == 0
    still_open.clear()
    gc.collect()
    assert complaints == []


# The sign-in of a connected tool.


@pytest.mark.asyncio
async def test_a_sign_in_that_ran_out_is_renewed_once_for_every_tool(
    server: InProcessMCPServer,
) -> None:
    async def for_members(request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        if request.headers["authorization"] != "Bearer new":
            return httpx2.Response(401)
        return server.ordinary(message)

    renewals: list[str] = []

    async def renew() -> dict[str, str]:
        renewals.append("renewed")
        return {"Authorization": "Bearer new"}

    server.on["tools/call"] = for_members
    client = _client(headers={"Authorization": "Bearer old"}, reauth=renew)
    await client.connect()
    ping, search = client.get_tools()

    async with asyncio.timeout(_FOR_EVER):
        answers = [await ping.execute(), await search.execute(), await ping.execute()]
    await client.disconnect()

    assert [out.content for out in answers] == ["ping!", "search!", "ping!"]
    assert renewals == ["renewed"]
    assert server.sign_ins == ["Bearer old", "Bearer new"]
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_only_the_call_that_was_refused_is_sent_again(server: InProcessMCPServer) -> None:
    """The 401 of one call ends the connection for all. What the server did with the others is
    not known: a message that was sent must not be sent twice."""

    async def one_at_work_one_refused(
        request: httpx2.Request, message: dict[str, Any]
    ) -> httpx2.Response:
        if request.headers["authorization"] == "Bearer new":
            return server.ordinary(message)
        if message["params"]["name"] == "search":
            return httpx2.Response(401)
        return await never_answer(request, message)

    async def renew() -> dict[str, str]:
        return {"Authorization": "Bearer new"}

    server.on["tools/call"] = one_at_work_one_refused
    client = _client(headers={"Authorization": "Bearer old"}, reauth=renew)
    await client.connect()
    ping, search = client.get_tools()
    at_work = asyncio.create_task(ping.execute(to="Astrid"))
    await _until(lambda: server.calls)
    async with asyncio.timeout(_FOR_EVER):
        refused = await search.execute(q="rent")
        left_behind = await at_work
    await client.disconnect()

    assert (refused.is_error, refused.content) == (False, "search!")
    assert (left_behind.is_error, left_behind.content) == (True, "MCP server disconnected")
    assert server.calls == [{"to": "Astrid"}, {"q": "rent"}, {"q": "rent"}]
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_a_sign_in_that_cannot_be_renewed_is_an_ordinary_error(
    server: InProcessMCPServer,
) -> None:
    async def renew() -> None:
        return None

    server.on["tools/call"] = refuse(401)
    client = _client(headers={"Authorization": "Bearer old"}, reauth=renew)
    await client.connect()
    ping, _ = client.get_tools()
    async with asyncio.timeout(_FOR_EVER):
        first, second = await ping.execute(), await ping.execute()
    await client.disconnect()

    assert first.content == "MCP server answered 401 Unauthorized"
    assert second.content == "MCP server disconnected"
    assert server.sign_ins == ["Bearer old"], "no further sign-in with a token that ran out"
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 405, 500])
async def test_a_call_whose_answer_cannot_be_picked_up_is_not_sent_again(
    server: InProcessMCPServer, status: int
) -> None:
    """The server took the call in and the line dropped. What it answers to the request for the
    rest says nothing about the call, which may be done, nor about the connection."""

    async def drops(_request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
        async def events() -> AsyncIterator[bytes]:
            yield event(event_id="1", retry=1)

        return stream(events())

    renewals: list[str] = []

    async def renew() -> dict[str, str]:
        renewals.append("renewed")
        return {"Authorization": "Bearer new"}

    server.on = {"tools/call": drops, "GET": refuse(status)}
    client = _client(headers={"Authorization": "Bearer old"}, reauth=renew)
    await client.connect()
    ping, search = client.get_tools()
    async with asyncio.timeout(_FOR_EVER):
        out = await ping.execute(q="rent")
        del server.on["tools/call"]
        later = await search.execute()
    await client.disconnect()

    assert (out.is_error, out.content) == (True, _NO_RESULT)
    assert server.calls == [{"q": "rent"}, {}]
    assert renewals == []
    assert later.content == "search!"
    assert len(server.sign_ins) == 1, "the connection was good"
    assert await _left_open(server) == (0, 0)


def _members_only(server: InProcessMCPServer, *, signed_in: str) -> Answer:
    """Answer 401 to everybody but ``signed_in``."""

    async def answer(request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        if request.headers["authorization"] != signed_in:
            return httpx2.Response(401)
        return server.ordinary(message)

    return answer


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["initialize", "tools/list"])
@pytest.mark.parametrize("helps", [True, False], ids=["renewing helps", "renewing does not help"])
async def test_a_sign_in_that_ran_out_before_reconnecting_is_renewed_once(
    server: InProcessMCPServer, step: str, helps: bool
) -> None:
    """A call lost the connection, and the next one opens it again with the old sign-in."""
    renewals: list[str] = []

    async def renew() -> dict[str, str]:
        renewals.append("renewed")
        return {"Authorization": "Bearer new"}

    client = _client(headers={"Authorization": "Bearer old"}, reauth=renew)
    await client.connect()
    ping, _ = client.get_tools()
    server.on["tools/call"] = refuse(500)
    async with asyncio.timeout(_FOR_EVER):
        await ping.execute(n=1)
        del server.on["tools/call"]
        server.on[step] = _members_only(server, signed_in="Bearer new" if helps else "nobody")
        out = await ping.execute(n=2)
        again = await ping.execute(n=3)
    await client.disconnect()

    assert renewals == ["renewed"]
    if helps:
        assert (out.is_error, out.content) == (False, "ping!")
        assert server.calls == [{"n": 1}, {"n": 2}, {"n": 3}]
        assert server.sign_ins == ["Bearer old", "Bearer old", "Bearer new"]
    else:
        assert (out.is_error, out.content) == (True, "MCP server answered 401 Unauthorized")
        assert again.is_error
        assert server.calls == [{"n": 1}]
        # The one that lost its line, two for the second call, and one for the third.
        assert server.sign_ins == ["Bearer old", "Bearer old", "Bearer new", "Bearer new"]
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize("lost", [_an_answer_to_something_else, drop_the_line, _half_an_answer])
async def test_a_401_while_opening_is_not_the_answer_to_a_later_call(
    server: InProcessMCPServer, lost: Answer
) -> None:
    """A server may refuse the note that opening is done and still work. The call after it is
    taken in and its answer is lost: it must not look refused, or it would be sent again."""
    renewals: list[str] = []

    async def renew() -> dict[str, str]:
        renewals.append("renewed")
        return {"Authorization": "Bearer new"}

    server.on = {"notifications/initialized": refuse(401), "GET": refuse(401), "tools/call": lost}
    client = _client(headers={"Authorization": "Bearer old"}, reauth=renew)
    await client.connect()
    async with asyncio.timeout(_FOR_EVER):
        out = await client.get_tools()[0].execute(q="rent")
    await client.disconnect()

    assert out.is_error
    assert "401" not in out.content
    assert server.calls == [{"q": "rent"}]
    assert renewals == []
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_a_tool_that_failed_with_the_text_401_is_not_called_again(
    server: InProcessMCPServer,
) -> None:
    """The tool ran, and something it asked in turn refused it."""

    async def fails(_request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        error = {"code": -32000, "message": "sent the mail, then the archive said 401 Unauthorized"}
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "error": error})

    renewals: list[str] = []

    async def renew() -> dict[str, str]:
        renewals.append("renewed")
        return {"Authorization": "Bearer new"}

    server.on["tools/call"] = fails
    client = _client(headers={"Authorization": "Bearer old"}, reauth=renew)
    await client.connect()
    async with asyncio.timeout(_FOR_EVER):
        out = await client.get_tools()[0].execute(q="rent")
    await client.disconnect()

    assert out.is_error
    assert server.calls == [{"q": "rent"}]
    assert renewals == []


# After a connection was lost, and after it was closed.


@pytest.mark.asyncio
async def test_a_call_that_was_carried_out_is_not_sent_again(server: InProcessMCPServer) -> None:
    """After a call of a tool it does not know, the library asks for the tools once more. A 401
    to that question must not look like a refusal of the call."""

    async def signed_out_after_the_call(
        request: httpx2.Request, message: dict[str, Any]
    ) -> httpx2.Response:
        if len(server.calls) == 2 and request.headers["authorization"] == "Bearer old":
            return httpx2.Response(401)
        return server.ordinary(message)

    async def renew() -> dict[str, str]:
        return {"Authorization": "Bearer new"}

    client = _client(headers={"Authorization": "Bearer old"}, reauth=renew)
    await client.connect()
    ping, _ = client.get_tools()
    server.on["tools/call"] = refuse(500)
    async with asyncio.timeout(_FOR_EVER):
        await ping.execute(n=1)
        del server.on["tools/call"]
        server.tools = ("search",)  # the new connection no longer hears of ping
        server.on["tools/list"] = signed_out_after_the_call
        out = await ping.execute(n=2)
    await client.disconnect()

    assert (out.is_error, out.content) == (True, "MCP server disconnected")
    assert server.calls == [{"n": 1}, {"n": 2}]


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["/mcp/", "https://tools.example/mcp/"])
async def test_a_server_that_sends_us_on_to_another_address_works(
    server: InProcessMCPServer, address: str
) -> None:
    """Many servers answer /mcp with a redirect to /mcp/."""

    async def moved(request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        if request.url.path == "/mcp":
            return httpx2.Response(307, headers={"location": address})
        return server.ordinary(message)

    for method in ("initialize", "notifications/initialized", "tools/list", "tools/call"):
        server.on[method] = moved
    client = _client()
    await client.connect()
    async with asyncio.timeout(_FOR_EVER):
        out = await client.get_tools()[0].execute()
    await client.disconnect()

    assert (out.is_error, out.content) == (False, "ping!")


@pytest.mark.asyncio
async def test_a_later_call_gets_a_new_connection(server: InProcessMCPServer) -> None:
    server.on["tools/call"] = refuse(500)
    client = _client()
    await client.connect()
    ping, _ = client.get_tools()
    async with asyncio.timeout(_FOR_EVER):
        first = await ping.execute(n=1)
        assert not client.is_connected
        del server.on["tools/call"]
        second = await ping.execute(n=2)
    assert first.is_error
    assert second.content == "ping!"
    assert server.calls == [{"n": 1}, {"n": 2}], "the call that failed is not sent again"

    await client.disconnect()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_every_call_that_waits_is_answered_when_the_connection_is_lost(
    server: InProcessMCPServer,
) -> None:
    async def only_the_last_fails(
        request: httpx2.Request, message: dict[str, Any]
    ) -> httpx2.Response:
        if message["params"]["arguments"] == {"n": 4}:
            raise httpx2.ReadError("the line dropped", request=request)
        return await never_answer(request, message)

    server.on["tools/call"] = only_the_last_fails
    client = _client()
    await client.connect()
    ping, _ = client.get_tools()
    async with asyncio.timeout(_FOR_EVER):
        answers = await asyncio.gather(*(ping.execute(n=n) for n in range(5)))
    await client.disconnect()

    assert {out.content for out in answers} == {"MCP server disconnected"}
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_closing_answers_a_call_that_still_waits_and_opens_nothing_again(
    server: InProcessMCPServer,
) -> None:
    server.on["tools/call"] = never_answer
    client = _client()
    await client.connect()
    ping, _ = client.get_tools()
    waiting = asyncio.create_task(ping.execute())
    await _until(lambda: server.calls)

    async with asyncio.timeout(_FOR_EVER):
        await client.disconnect()
        assert (await waiting).content == "MCP server disconnected"
        assert (await ping.execute()).content == "MCP server disconnected"
    assert server.open_sessions == set(), "the server was told that the session ended"
    assert len(server.sign_ins) == 1
    assert await _left_open(server) == (0, 0)


# Several servers, and many turns.


async def _load(_folder: Path) -> object:
    return await load_mcp_clients({"one": URL, "two": URL})


async def _build(folder: Path, **kwargs: Any) -> object:  # noqa: ANN401 - handed on
    """A persona's toolbox with an operator's server and one the person brought."""
    persona = Persona(
        persona_id="astrid",
        identity=PersonaIdentity(name="Astrid", role="assistant", background="A helper."),
    )
    config = PersonaCoreConfig(tools_sandbox_root=folder, mcp_servers=f"one={URL}")
    own = MCPClient(server_name="own", server_url=URL, enforce_ssrf=True)
    return await build_default_toolbox(config, persona, extra_mcp_clients=[own], **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("opening", [_load, _build])
async def test_a_stop_while_several_servers_are_opened_closes_those_that_are_open(
    server: InProcessMCPServer, tmp_path: Path, opening: Callable[[Path], Awaitable[object]]
) -> None:
    async def only_the_first(request: httpx2.Request, message: dict[str, Any]) -> httpx2.Response:
        if len(server.sign_ins) > 1:
            return await never_answer(request, message)
        return server.ordinary(message)

    server.on["initialize"] = only_the_first
    loading = asyncio.ensure_future(opening(tmp_path))
    await _until(lambda: len(server.sign_ins) == 2)
    assert len(server.open_sessions) == 1
    loading.cancel()
    async with asyncio.timeout(_FOR_EVER):
        await asyncio.wait({loading})

    assert loading.cancelled()
    assert server.open_sessions == set()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_a_toolbox_that_cannot_be_built_leaves_no_connection_open(
    server: InProcessMCPServer, tmp_path: Path
) -> None:
    """The caller never hears of these connections, so nobody else could close them."""

    def refused(_tools: object, *, allow_list: object) -> Any:  # noqa: ANN401, ARG001
        raise ValueError("no such policy")

    with pytest.raises(ValueError, match="no such policy"):
        await _build(tmp_path, toolbox_factory=refused)

    assert len(server.sign_ins) == 2, "both servers were connected"
    assert server.open_sessions == set()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("servers_know", [0, 2], ids=["at once", "while the servers are told"])
async def test_closing_goes_on_when_the_one_who_closes_is_cancelled(
    server: InProcessMCPServer, servers_know: int
) -> None:
    """The process ends while a finished turn closes its connections: the cancel goes on at
    once, and the servers are still told."""
    clients = await load_mcp_clients({"one": URL, "two": URL})
    told: list[str] = []

    async def slowly(request: httpx2.Request, _message: dict[str, Any]) -> httpx2.Response:
        session = request.headers["mcp-session-id"]
        told.append(session)
        await asyncio.sleep(0.1)
        server.open_sessions.discard(session)
        return httpx2.Response(200)

    server.on["DELETE"] = slowly
    closing = asyncio.create_task(disconnect_all(clients))
    await asyncio.sleep(0)  # it has begun, and nothing more than that
    await _until(lambda: len(told) == servers_know)
    closing.cancel()
    await asyncio.wait({closing})

    assert closing.cancelled()
    assert len(server.open_sessions) == 2, "it did not wait for the servers"
    await _until(lambda: server.open_clients == 0)
    assert server.open_sessions == set()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
async def test_one_connection_that_cannot_be_closed_does_not_keep_the_others_open(
    server: InProcessMCPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients = await load_mcp_clients({"one": URL, "two": URL, "three": URL})
    really_disconnect = MCPClient.disconnect

    async def disconnect(client: MCPClient, **kwargs: str) -> None:
        await really_disconnect(client, **kwargs)
        if client.server_name == "two":
            raise RuntimeError("the audit log is full")

    monkeypatch.setattr(MCPClient, "disconnect", disconnect)
    await disconnect_all(clients)

    assert server.open_sessions == set()
    assert await _left_open(server) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_limits")
async def test_many_good_and_bad_turns_leave_nothing_behind(server: InProcessMCPServer) -> None:
    """Sixty turns: a third good, the rest refused, dropped, stopped or unreachable."""

    async def a_stream_of_its_own(
        _request: httpx2.Request, _message: dict[str, Any]
    ) -> httpx2.Response:
        async def events() -> AsyncIterator[bytes]:
            yield b": hello\n\n"
            await asyncio.Event().wait()

        return stream(events())

    async def turn(kind: str) -> None:
        server.on = {"GET": a_stream_of_its_own}
        server.calls.clear()
        if kind == "refused":
            server.on["tools/call"] = refuse(429)
        elif kind == "dropped":
            server.on["tools/call"] = drop_the_line
        elif kind == "stopped":
            server.on["tools/call"] = never_answer
        elif kind == "unreachable":
            server.on["initialize"] = refuse(500)
        client = _client()
        clients.add(client)
        try:
            await client.connect(strict=False)
            for tool in client.get_tools()[:1]:
                call = asyncio.create_task(tool.execute())
                if kind == "stopped":
                    await _until(lambda: server.calls)
                    call.cancel()
                await asyncio.wait({call})
        finally:
            await disconnect_all([client])

    clients: weakref.WeakSet[MCPClient] = weakref.WeakSet()
    kinds = ["good", "refused", "good", "dropped", "stopped", "unreachable"]
    objects: list[int] = []
    async with asyncio.timeout(3 * _FOR_EVER):
        for _ in range(3):
            for kind in kinds * 4:
                await turn(kind)
            server.sign_ins.clear()
            gc.collect()
            objects.append(len(gc.get_objects()))

    assert await _left_open(server) == (0, 0)
    assert len(clients) == 0
    # A turn that stays behind is hundreds of objects. The first round fills caches.
    assert objects[2] - objects[1] < 100, objects
