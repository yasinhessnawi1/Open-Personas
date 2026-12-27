"""One connection to an MCP server, held by one task of its own (R9-408).

The MCP library binds a connection to the task that opens it and ends the two together. So
that task must have no other work: it opens the connection, runs the calls that are handed to
it, and closes the connection again. Everybody else only waits for a future, and that future is
always answered: with the result, or with what went wrong. Whatever a server does, it ends at
most its own connection.

Nothing here waits for ever: opening, listing the tools, a call and closing each have a limit
(the constants below), and a call whose answer can no longer come fails after a few seconds.
"""

from __future__ import annotations

import asyncio
import json
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Final

import httpx2

from persona.errors import MCPConnectionError
from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from mcp import ClientSession
    from mcp.shared._httpx_utils import McpHttpClientFactory
    from mcp.shared.message import SessionMessage
    from mcp.types import CallToolResult, RequestId, Tool

__all__ = ["DISCONNECTED", "MCPConnection"]

#: How long the server may take to open a session, and how long to list its tools. This is the
#: limit the library itself sets for an ordinary request (``MCP_DEFAULT_TIMEOUT``).
#: A person waits for their answer meanwhile, so it is not longer for a server that starts only
#: when it is asked and needs a minute: that one is left out of this answer. Being asked is what
#: starts it, and nothing here remembers that it was late, so the next message finds it running.
CONNECT_LIMIT_S: Final = 30.0
LIST_TOOLS_LIMIT_S: Final = 30.0

#: How long one tool call may take, however lively the server is meanwhile. A tool that works
#: for minutes must be able to finish, so this is twice as long as the library lets a server stay
#: silent (300 s, ``MCP_DEFAULT_SSE_READ_TIMEOUT``). It is there for a server that keeps the line
#: open and never answers, and stays far below the hour after which the slot of a turn is taken
#: for abandoned.
CALL_LIMIT_S: Final = 600.0

#: How long a server may take to confirm the end of the session, and how much longer whoever
#: closes the connection waits when the library does not keep to that. Short, because the end of
#: the process waits for the sum: the api holds three seconds back for it, and other things are
#: closed in the same three. The connection is closed either way.
CLOSE_LIMIT_S: Final = 1.0
CLOSE_GRACE_S: Final = 0.5

#: How many seconds in a row a call still waits once the library is done with its request.
#: Each second is checked on its own, so an event loop that is held up for a while counts for one
#: and an answer that is already here still reaches its call.
NO_ANSWER_CHECKS: Final = 5

#: What a caller is told about a connection that is gone (spec 03, section 7.3).
DISCONNECTED: Final = "MCP server disconnected"

#: How the library words it when a session takes no more calls: the server no longer knows the
#: session, or the line to it is closed.
_SESSION_OVER_TEXTS: Final = ("Session terminated", "Connection closed")
_SESSION_OVER_TYPES: Final = ("ClosedResourceError", "BrokenResourceError")

#: What a caller is told when the server is done with a call and gave no result.
_NO_RESULT: Final = "MCP server ended its answer without a result"

#: How the library's own errors begin when an answer ended without a result or cannot be read.
#: They are not passed on as they are worded: some quote what the server sent.
_NO_RESULT_TYPES: Final = ("MCPError", "ConnectionClosedError")
_NO_RESULT_TEXTS: Final = (
    "Redirect to",
    "SSE stream ended",
    "SSE stream failed",
    "Failed to parse",
    "Unexpected content type",
    "server answered a request with 202",
)

_logger = get_logger("tools.mcp.connection")


def _real_cause(exc: BaseException) -> Exception | None:
    """The failure underneath ``exc``, or ``None`` when it is nothing but a cancellation.

    The library raises what went wrong inside (nested) exception groups, next to the
    cancellations it caused itself on the way out.
    """
    if isinstance(exc, BaseExceptionGroup):
        causes = (_real_cause(sub) for sub in exc.exceptions)
        return next((cause for cause in causes if cause is not None), None)
    return exc if isinstance(exc, Exception) else None


def _cancel(task: asyncio.Task[None], _answer: object) -> None:
    """End a call whose caller has its answer or has left."""
    task.cancel()


def _session_is_over(exc: Exception) -> bool:
    """Whether the library says that this session takes no more calls."""
    return type(exc).__name__ in _SESSION_OVER_TYPES or str(exc) in _SESSION_OVER_TEXTS


def _has_no_result(exc: Exception) -> bool:
    """Whether the library says that the answer ended without a result it can read."""
    return type(exc).__name__ in _NO_RESULT_TYPES and str(exc).startswith(_NO_RESULT_TEXTS)


@dataclass(eq=False)
class _Call:
    """A tool call that was handed in, and the future its caller waits for."""

    name: str
    arguments: dict[str, Any]
    answer: asyncio.Future[CallToolResult]
    #: The number the library gave to the call's request, once it hands that over for sending.
    request_id: RequestId | None = None
    #: The library's task for that request, once it sends it.
    request: asyncio.Task[Any] | None = None
    #: The next look whether the answer is here, once the library is done with the request.
    check: asyncio.TimerHandle | None = None
    #: The tool was called, and the library now asks for something else on the call's behalf.
    is_carried_out: bool = False
    #: What went wrong with this call's own request, when that ended the connection.
    fault: Exception | None = None
    #: The server answered a request of this call with an HTTP error.
    is_refused: bool = False

    def is_sent_as(self, request_id: RequestId) -> None:
        """Note a new request for this call. The library may need more than one: to check a
        result it asks for the tools again when it does not know this one. What goes wrong then
        is not a refusal of the call, which must not be sent a second time."""
        self.is_carried_out = self.request_id is not None
        self.request_id, self.request = request_id, None
        self.stop_checking()

    def stop_checking(self) -> None:
        """Look for the answer no longer."""
        if self.check is not None:
            self.check.cancel()


#: The call that the current task runs.
_RUNNING: ContextVar[_Call] = ContextVar("mcp_running_call")


class _Outbox:
    """The library's stream of messages to the server, noting the number of each call's request.

    A session puts a request into it from the task that asked for the request.
    """

    def __init__(self, stream: Any) -> None:  # noqa: ANN401 - the library's own stream
        self._stream = stream

    async def __aenter__(self) -> _Outbox:
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._stream.__aexit__(*exc_info)

    async def send(self, item: SessionMessage) -> None:
        call = _RUNNING.get(None)
        request_id = getattr(item.message, "id", None)
        if call is not None and request_id is not None:
            call.is_sent_as(request_id)
        await self._stream.send(item)


class MCPConnection:
    """One connection, from :meth:`open` to :meth:`close` or to the fault that ends it.

    Used once: a new connection is a new object. All methods may be called from any task.

    Args:
        server_name: The server's name, for the log.
    """

    def __init__(self, server_name: str) -> None:
        self._server_name = server_name
        #: The tools the server listed when the connection was opened.
        self.tools: list[Tool] = []
        self._opened: asyncio.Future[list[Tool]] = asyncio.get_running_loop().create_future()
        self._calls: asyncio.Queue[_Call | None] = asyncio.Queue()
        self._waiting: set[_Call] = set()
        self._holder: asyncio.Task[None] | None = None
        #: The library's task for the latest request of opening, and the HTTP error it got.
        self._opening: asyncio.Task[Any] | None = None
        self._opening_fault: Exception | None = None
        #: No more calls are taken: closed, lost, or the session is over.
        self._over = False

    @property
    def is_open(self) -> bool:
        """Whether a call can be handed in."""
        return self._opened.done() and not self._over

    async def open(
        self,
        transport: AbstractAsyncContextManager[tuple[Any, Any]],
        session_class: Callable[..., AbstractAsyncContextManager[ClientSession]],
    ) -> None:
        """Open the connection in a task of its own and list the server's tools.

        Args:
            transport: The library's transport, not entered yet.
            session_class: The library's session class.

        Raises:
            Exception: What kept the connection from opening, as the library raised it, or
                ``TimeoutError`` past a limit. Nothing is left open then.
        """
        self._holder = asyncio.create_task(
            self._hold(transport, session_class), name=f"mcp-connection:{self._server_name}"
        )
        try:
            self.tools = await self._opened
        except asyncio.CancelledError:
            # The caller was cancelled while it waited: close first, then let the cancel go on.
            self._over = True
            self._holder.cancel()
            await self._until_closed()
            raise

    async def call_tool(self, name: str, *, arguments: dict[str, Any]) -> CallToolResult:
        """Hand in a tool call and wait for its answer.

        A caller that is cancelled while it waits ends the call with it.

        Raises:
            Exception: What went wrong with this call or with the connection. A caller is
                never cancelled by the server's side.
        """
        if self._over:
            raise MCPConnectionError(DISCONNECTED)
        call = _Call(name, arguments, asyncio.get_running_loop().create_future())
        self._waiting.add(call)
        call.answer.add_done_callback(lambda _: self._forget(call))
        self._calls.put_nowait(call)
        return await call.answer

    async def close(self) -> None:
        """End the connection and wait until it is closed. Safe to call more than once."""
        self._end()
        self._fail_waiting()
        await self._until_closed()

    def watch(self, make_client: McpHttpClientFactory) -> McpHttpClientFactory:
        """``make_client``, with a look at the requests the library has under way.

        The library does not tell every time an answer brings no result (an answer to another
        request is dropped), and the call would wait for its full limit. But it works on each
        request in a task of its own, and that task ends only when it is done with the request,
        its own attempts to pick up a dropped answer included. So when a call still waits and
        the task for its request has ended, no answer is coming.

        ``httpx2`` tells its request hook about every request, whichever of its methods the
        library uses. The hook for the answers is there because the library reduces an HTTP
        error to a text without its status, and a 401 has to be known as one.
        """

        def make(
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
        ) -> httpx2.AsyncClient:
            client = make_client(headers=headers, timeout=timeout, auth=auth)
            hooks = client.event_hooks
            client.event_hooks = {
                "request": [*hooks["request"], self._note_request],
                "response": [*hooks["response"], self._note_response],
            }
            return client

        return make

    # The connection's own task.

    async def _hold(
        self,
        transport: AbstractAsyncContextManager[tuple[Any, Any]],
        session_class: Callable[..., AbstractAsyncContextManager[ClientSession]],
    ) -> None:
        """Open the connection, run the calls, close it. The only task the library sees."""
        cause: Exception | None = None
        try:
            async with (
                asyncio.timeout(None) as closing,
                transport as (read, write),
                session_class(read, _Outbox(write)) as session,
            ):
                try:
                    async with asyncio.timeout(CONNECT_LIMIT_S):
                        await session.initialize()
                    async with asyncio.timeout(LIST_TOOLS_LIMIT_S):
                        listed = await session.list_tools()
                    if not self._opened.done():
                        self._opened.set_result(listed.tools)
                    await self._run_calls(session)
                finally:
                    # Whatever ends the connection, leaving the library's blocks is bounded.
                    closing.reschedule(asyncio.get_running_loop().time() + CLOSE_LIMIT_S)
        except BaseException as exc:
            cause = _real_cause(exc)
            if cause is None:
                raise  # this task itself was cancelled (the process ends)
        finally:
            self._answer_everybody(cause)

    async def _run_calls(self, session: ClientSession) -> None:
        """Run the calls that are handed in, side by side, until the connection is to end."""
        async with asyncio.TaskGroup() as running:
            while (call := await self._calls.get()) is not None:
                if call.answer.done():
                    continue  # its caller left before it was started
                task = running.create_task(self._run_call(session, call))
                call.answer.add_done_callback(partial(_cancel, task))

    async def _run_call(self, session: ClientSession, call: _Call) -> None:
        """Run one call and answer its caller."""
        _RUNNING.set(call)  # for this task only: it was made for the call
        try:
            async with asyncio.timeout(CALL_LIMIT_S):
                result = await session.call_tool(call.name, arguments=call.arguments)
        except Exception as exc:  # noqa: BLE001 - whatever it is, the caller gets it
            error = exc
            if call.is_refused or _session_is_over(exc):
                error = call.fault or MCPConnectionError(DISCONNECTED)
                self._end()
            elif _has_no_result(exc):
                error = MCPConnectionError(_NO_RESULT)
            if not call.answer.done():
                call.answer.set_exception(error)
        else:
            if not call.answer.done():
                call.answer.set_result(result)

    # How it ends.

    def _end(self) -> None:
        """Take no more calls and have the connection's task close the connection."""
        if not self._over:
            self._over = True
            self._calls.put_nowait(None)

    async def _until_closed(self) -> None:
        """Wait for the connection's task. Its own limits end it; this only guards them."""
        if self._holder is None:
            return
        _, pending = await asyncio.wait({self._holder}, timeout=CLOSE_LIMIT_S + CLOSE_GRACE_S)
        if pending:
            self._holder.cancel()
            _logger.warning("mcp connection did not close in time", server=self._server_name)

    def _answer_everybody(self, cause: Exception | None) -> None:
        """The connection is gone: nobody may be left waiting for it."""
        if self.is_open:
            _logger.warning(
                "mcp connection lost",
                server=self._server_name,
                error=type(cause).__name__ if cause is not None else "cancelled",
            )
        self._over = True
        if not self._opened.done():
            self._opened.set_exception(
                self._opening_fault or cause or MCPConnectionError(DISCONNECTED)
            )
        self._fail_waiting()

    def _fail_waiting(self) -> None:
        """Tell every call that waits that the connection is gone.

        Only the call whose own request ended it hears why. The server may have carried out the
        others, so they must not look like refused: a call refused with a 401 is sent again.
        """
        for call in self._waiting:
            if not call.answer.done():
                call.answer.set_exception(call.fault or MCPConnectionError(DISCONNECTED))

    def _forget(self, call: _Call) -> None:
        """``call`` has its answer, or its caller left."""
        self._waiting.discard(call)
        call.stop_checking()

    # Noticing that no answer is coming (see `watch`).

    async def _note_request(self, request: httpx2.Request) -> None:
        """Hear of a request that is about to be sent, in the task that sends it."""
        if request.method != "POST":  # the server's own stream, or the end of the session
            return
        # Not `request.content`: a request that follows a redirect has not been read yet.
        message = json.loads(await request.aread())
        if "method" not in message or "id" not in message:
            return  # nothing that is answered; the library has no task of its own for it
        task = asyncio.current_task()
        if not self._opened.done():  # no call is taken before that
            self._opening, self._opening_fault = task, None
            return
        call = next((c for c in self._waiting if c.request_id == message["id"]), None)
        if call is None or call.request is not None or task is None:
            return  # not for a call that still waits, or the same request after a redirect
        call.request = task
        task.add_done_callback(lambda task: self._request_ended(call, task))

    async def _note_response(self, response: httpx2.Response) -> None:
        """Hear of an HTTP error, in the task that sent the request.

        Only an answer to the call itself says that it was refused. The same task also asks for
        the rest of a dropped answer (a GET): the call was taken in then, and may be done.
        """
        if response.request.method != "POST":
            return
        task = asyncio.current_task()
        if task is None or not response.is_error:
            return
        try:
            response.raise_for_status()
        except httpx2.HTTPStatusError as error:
            fault = error
        if not self._opened.done():
            if task is self._opening:
                self._opening_fault = fault
            return
        call = next((c for c in self._waiting if c.request is task), None)
        if call is None:
            return
        call.is_refused = True
        if response.status_code == httpx2.codes.NOT_FOUND or call.is_carried_out:
            return  # the session is gone, or it was not the call that was refused
        call.fault = fault

    def _request_ended(self, call: _Call, request: asyncio.Task[Any]) -> None:
        """The library is done with ``request``, which it sent for ``call``."""
        if call.request is not request or request.cancelled():
            return  # another one followed, or the connection is closing
        error = request.exception()
        if error is None:
            self._look_for_answer(call, NO_ANSWER_CHECKS)
        elif not call.is_carried_out:
            call.fault = _real_cause(error)  # the library ends the connection over it

    def _look_for_answer(self, call: _Call, checks_left: int) -> None:
        """Look every second whether ``call`` has its answer, and give up at the last look."""
        if call.answer.done():
            return
        if not checks_left:
            call.answer.set_exception(MCPConnectionError(_NO_RESULT))
            return
        call.check = asyncio.get_running_loop().call_later(
            1.0, self._look_for_answer, call, checks_left - 1
        )
