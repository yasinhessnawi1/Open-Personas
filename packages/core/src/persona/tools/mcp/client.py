"""MCP client wrapper — Streamable HTTP transport (D-03-19).

Connects to an MCP server using the current spec-mandated transport
(``mcp.client.streamable_http``); the legacy HTTP+SSE transport
(``mcp.client.sse``) is NOT used (research §3.3–§3.4).

Callers write ordinary procedural code: ``await client.connect()`` then
``get_tools()`` then eventually ``await client.disconnect()``, each from whatever
task they are in. The connection itself lives in a task of its own
(:mod:`persona.tools.mcp.connection`), so what a server does never reaches the
tasks that use it (R9-408).

Graceful degradation per D-03-20:
- ``connect(strict=True)`` (default) raises :class:`MCPServerUnavailableError`
  on transport failure. Explicit-callers use this.
- ``connect(strict=False)`` logs WARNING + records the failure on the
  injected :class:`ToolAuditLogger` (D-03-21 lifecycle audit), then leaves
  ``get_tools()`` returning ``[]``. ``build_default_toolbox`` (T12) uses
  this default per spec §7.3.

Per-call dispatch audits are skipped (D-03-21). Only connect /
disconnect / server_unavailable lifecycle events emit audit lines.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from persona.errors import MCPConnectionError, MCPServerUnavailableError
from persona.logging import get_logger
from persona.tools.audit import ToolAuditEvent
from persona.tools.mcp.adapter import MCPToolAdapter
from persona.tools.mcp.connection import DISCONNECTED, MCPConnection

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable

    from mcp.types import CallToolResult

    from persona.tools.audit import ToolAuditLogger
    from persona.tools.protocol import AsyncTool

    # Spec R8 (R8-D-5): given fresh auth headers on a mid-session 401, the api-provided
    # callback refreshes+rotates the OAuth token and returns the new bearer header (or
    # ``None`` to fail closed). Persona-core stays api-agnostic — it only holds the hook.
    ReauthCallback = Callable[[], Awaitable[dict[str, str] | None]]

__all__ = ["MCPClient", "disconnect_all", "load_mcp_clients"]

_logger = get_logger("tools.mcp.client")

_USED_OF_A_TOOL = ("name", "description", "inputSchema", "outputSchema")
#: How much of a tool's name goes into the log when the tool cannot be read.
_NAME_IN_LOG = 100


def _object_schema(schema: Any) -> Any:  # noqa: ANN401 - whatever the server sent
    """``schema`` with what a server left out or wrote oddly, where only one thing can be meant.

    No ``type``, or one that also allows null, is an object: arguments always are. An empty list
    as ``properties`` is how PHP writes an empty object. Anything else stays as it is.
    """
    if not isinstance(schema, dict):
        return schema
    kind = schema.get("type")
    if kind is None or (isinstance(kind, list) and "object" in kind):
        schema = {**schema, "type": "object"}
    if schema.get("properties") == []:
        schema = {**schema, "properties": {}}
    return schema


def _is_readable(tool: dict[str, Any]) -> bool:
    """Whether the library takes a list with this tool in it."""
    from mcp.types import ListToolsResult
    from mcp_types.methods import validate_server_result
    from mcp_types.version import LATEST_HANDSHAKE_VERSION

    listed = {"tools": [tool]}
    try:
        validate_server_result("tools/list", LATEST_HANDSHAKE_VERSION, listed)
        ListToolsResult.model_validate(listed)
    except ValidationError:
        return False
    return True


async def _keep_good_tools(
    server_name: str,
    message: Any,  # noqa: ANN401 - the library's own
    call_next: Callable[[Any], Awaitable[Any]],
) -> Any:  # noqa: ANN401
    """Middleware of the library: leave out a tool that cannot be read, not the whole server.

    The library refuses the whole list when one tool in it is odd. Its version 1 took nearly
    everything, so servers like that are in use. A tool whose arguments we would have to guess
    is left out: the model would call it wrongly.
    """
    result = await call_next(message)
    if message.method != "tools/list" or not isinstance(result.get("tools"), list):
        return result
    kept: list[dict[str, Any]] = []
    for sent in result["tools"]:
        # What we use of a tool. An odd icon or title is no reason to lose it.
        tool = {k: sent[k] for k in _USED_OF_A_TOOL if k in sent} if isinstance(sent, dict) else {}
        for key in ("inputSchema", "outputSchema"):
            if key in tool:
                tool[key] = _object_schema(tool[key])
        name = str(tool.get("name"))[:_NAME_IN_LOG]
        if not _is_readable(tool) and "outputSchema" in tool:
            # Only for checking results, and the model never sees it.
            del tool["outputSchema"]
            if _is_readable(tool):
                _logger.warning("mcp tool results go unchecked", server=server_name, tool=name)
        if _is_readable(tool):
            kept.append(tool)
        else:
            _logger.warning("mcp tool left out: unreadable", server=server_name, tool=name)
    return {**result, "tools": kept}


class MCPClient:
    """MCP client over Streamable HTTP, for one turn, run, step or voice call.

    Whoever connects it disconnects it when that work ends; nothing is kept for the next one.

    Args:
        server_name: Identifier (the key in ``PERSONA_MCP_SERVERS`` config);
            becomes the ``mcp:<server>:`` prefix on discovered tools.
        server_url: HTTP URL of the MCP server endpoint.
        audit_logger: Optional :class:`ToolAuditLogger` for lifecycle events.
        persona_id: Persona identifier for audit records.
        enforce_ssrf: Spec 30 (D-30-4) — when True, connect through the
            SSRF-pinned httpx2 client (:func:`persona.tools.mcp.ssrf.pinned_mcp_client_factory`)
            so the user-supplied URL is resolve-then-pinned + re-validated on
            every request. Set True for **bring-your-own** servers (untrusted
            user URLs). Left False (default) for built-in / operator-configured
            servers, which bind loopback and are trusted — pinning would block
            them. The guard rides the LIVE connect path either way it's set, not
            just test-connection.
    """

    def __init__(
        self,
        *,
        server_name: str,
        server_url: str,
        audit_logger: ToolAuditLogger | None = None,
        persona_id: str | None = None,
        enforce_ssrf: bool = False,
        headers: dict[str, str] | None = None,
        reauth: ReauthCallback | None = None,
    ) -> None:
        self._server_name = server_name
        self._server_url = server_url
        self._audit_logger = audit_logger
        self._persona_id = persona_id
        self._enforce_ssrf = enforce_ssrf
        # Spec 30 (D-30-3): auth headers for a bring-your-own server (e.g.
        # ``{"Authorization": "Bearer <token>"}``). Held only in memory for the
        # connection — never logged. None for built-in / operator servers.
        self._headers = headers
        # Spec R8 (R8-D-5): reconnect-on-401. When a mid-session request 401s (the
        # static header outlived the OAuth access token), this callback refreshes +
        # rotates the token and yields a fresh bearer header; the client then rebuilds
        # the transport transparently and the adapter retries ONCE. Fail-closed backstop:
        # a single reauth per connection lifetime (``_reauthed_once``) — never a loop.
        self._reauth = reauth
        self._reauthed_once = False
        self._reopen_lock = asyncio.Lock()

        self._session: MCPConnection | None = None  # the current connection, open or lost
        self._tools: list[AsyncTool] = []
        self._connected = False
        #: No new connection may be opened: the client was closed, or its sign-in ran out.
        self._closed = False

    @property
    def server_name(self) -> str:
        return self._server_name

    @property
    def is_connected(self) -> bool:
        return self._connected and self._session is not None and self._session.is_open

    async def connect(self, *, strict: bool = True) -> None:
        """Open the transport, initialize the session, discover tools.

        Args:
            strict: If True (default), transport failures raise
                :class:`MCPServerUnavailableError`. If False, failures log a
                warning and leave ``get_tools()`` returning ``[]``.

        Raises:
            MCPServerUnavailableError: when ``strict=True`` and the
                server cannot be reached.
        """
        self._closed = False
        try:
            connection = await self._open()
        except ImportError as e:
            self._emit_audit(action="server_unavailable", error=type(e).__name__)
            if strict:
                msg = "mcp SDK not installed; pip install mcp"
                raise MCPServerUnavailableError(
                    msg,
                    context={
                        "server": self._server_name,
                        "url": self._server_url,
                        "error": type(e).__name__,
                    },
                ) from e
            _logger.warning(
                "mcp SDK not installed; omitting server tools",
                server=self._server_name,
            )
            return
        except Exception as e:  # noqa: BLE001 - wrap into domain exception
            self._fail_connect(e, strict=strict)
            return

        self._tools = [
            MCPToolAdapter(
                server_name=self._server_name,
                # The client, not the connection: a call made after a lost connection or a
                # renewed sign-in goes to the new one.
                session=self,
                tool_def=t,
                # Spec R8 (R8-D-5): a mid-session 401 triggers a single transparent
                # reauth+reconnect; None when no reauth callback was supplied.
                on_auth_error=self._reauth_and_reconnect if self._reauth is not None else None,
            )
            for t in connection.tools
        ]
        self._connected = True
        _logger.info(
            "mcp connected",
            server=self._server_name,
            url=self._server_url,
            tool_count=len(self._tools),
        )
        self._emit_audit(action="connect")

    def _fail_connect(self, error: BaseException, *, strict: bool) -> None:
        """Shared strict/non-strict handling for a failed connect, any real cause.

        ``strict=True`` raises :class:`MCPServerUnavailableError`. ``strict=False`` logs a
        WARNING + audits + leaves the client not-connected (``get_tools()`` stays ``[]``).
        """
        self._emit_audit(action="server_unavailable", error=type(error).__name__)
        if strict:
            _logger.warning(
                "mcp connect failed (strict)",
                server=self._server_name,
                url=self._server_url,
                error=type(error).__name__,
            )
            msg = f"cannot reach MCP server {self._server_name}"
            raise MCPServerUnavailableError(
                msg,
                context={
                    "server": self._server_name,
                    "url": self._server_url,
                    "error": type(error).__name__,
                },
            ) from error
        _logger.warning(
            "mcp server unavailable; omitting from toolbox",
            server=self._server_name,
            url=self._server_url,
            error=type(error).__name__,
        )

    async def _open(self) -> MCPConnection:
        """Open a connection with the CURRENT headers and make it the client's own.

        The one place that opens one, so the SSRF-pinned / header wiring (D-30-4) is
        identical on the first connect and on every later one. A connection that is
        still there is closed first, which also ends the calls that still run in it. Today a
        client's calls come one after another; run them side by side only with that in mind.

        Raises:
            ImportError: The SDK is not installed.
            Exception: What kept the connection from opening (see
                :meth:`MCPConnection.open`).
        """
        # Import locally so unit tests can patch `mcp.client.streamable_http`
        # without forcing every import of this module to materialise the SDK.
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import (
            MCP_DEFAULT_SSE_READ_TIMEOUT,
            MCP_DEFAULT_TIMEOUT,
            create_mcp_http_client,
        )

        old, self._session = self._session, None
        if old is not None:
            await old.close()
        connection = MCPConnection(self._server_name)
        # Spec 30 (D-30-4): bring-your-own servers connect through the SSRF-pinned httpx2
        # client so the untrusted user URL is resolve-then-pinned + re-validated on every
        # request. Built-in / operator servers (loopback, trusted) use the SDK default.
        make_client = create_mcp_http_client
        if self._enforce_ssrf:
            from persona.tools.mcp.ssrf import pinned_mcp_client_factory

            make_client = pinned_mcp_client_factory

        @asynccontextmanager
        async def transport() -> AsyncIterator[tuple[Any, Any]]:
            """The library's transport over a client of our own, closed with it."""
            async with (
                connection.watch(make_client)(
                    headers=self._headers,
                    timeout=httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT),
                ) as http_client,
                # No limit for one event: a tool may send back a large picture, and an answer
                # that is plain JSON has no limit either.
                streamable_http_client(
                    self._server_url, http_client=http_client, max_sse_event_size=None
                ) as streams,
            ):
                yield streams

        await connection.open(
            transport(),
            partial(ClientSession, middleware=[partial(_keep_good_tools, self._server_name)]),
        )
        if self._closed:
            # Closed while this connection was being opened (another task's call reopened it).
            await connection.close()
            raise MCPConnectionError(DISCONNECTED)
        self._session = connection
        return connection

    async def call_tool(self, name: str, *, arguments: dict[str, Any]) -> CallToolResult:
        """Call one of the server's tools (what the tools of :meth:`get_tools` do).

        When an earlier call ended the connection, a new one is opened first: a server that
        was busy or restarting for a moment is not gone for the rest of a long run or a voice
        call. The call that failed is never sent again, because it may have done its work.

        Raises:
            Exception: What went wrong with this call or with the connection.
        """
        async with self._reopen_lock:
            session = self._session
            if session is None or not session.is_open:
                if self._closed:
                    raise MCPConnectionError(DISCONNECTED)
                session = await self._open()
                _logger.info("mcp reconnected", server=self._server_name)
        return await session.call_tool(name, arguments=arguments)

    async def _reauth_and_reconnect(self) -> MCPConnection | None:
        """Reconnect-on-401 (R8-D-5): refresh the token + rebuild the transport ONCE.

        Called by an adapter when a request 401s mid-session. Fail-closed backstop:
        at most one reauth per connection lifetime (``_reauthed_once``) — a repeated
        401 after the retry propagates and the server is left not-connected, never a
        retry loop. Returns the fresh live session for the adapter to retry on, or
        ``None`` (reauth declined / rebuild failed) so the adapter fails closed.
        """
        if self._reauth is None:
            return None
        async with self._reopen_lock:
            # Another adapter may have already reauthed under the lock — reuse its result.
            if self._reauthed_once:
                return self._session if self._connected else None
            self._reauthed_once = True
            new_headers = await self._reauth()
            if not new_headers:
                _logger.warning(
                    "mcp reauth declined; server not reconnected", server=self._server_name
                )
                self._closed = True
                return None
            self._headers = new_headers
            return await self._reopen()

    async def _reopen(self) -> MCPConnection | None:
        """Open a new connection with the current headers, in place of the old one.

        Returns ``None`` when that fails, and the client stays not-connected; a real cancel
        of the caller goes on.
        """
        if self._closed:
            return None
        try:
            connection = await self._open()
        except Exception as e:  # noqa: BLE001 - a failed reconnect is fail-closed
            _logger.warning(
                "mcp reconnect failed", server=self._server_name, error=type(e).__name__
            )
            return None
        self._connected = True
        _logger.info("mcp reconnected", server=self._server_name)
        return connection

    def get_tools(self) -> list[AsyncTool]:
        """Return adapter-wrapped tools discovered at connect time.

        Empty list if the client is not connected (e.g., ``strict=False``
        connect that failed). Callers MUST NOT mutate the returned list.
        """
        return list(self._tools)

    async def disconnect(self, *, reason: str = "user_close") -> None:
        """Close the MCP session and underlying transport.

        Takes a few seconds at most, whatever the server does. Safe to call multiple
        times; second call is a no-op.
        """
        self._closed = True
        self._tools = []
        was_connected, self._connected = self._connected, False
        try:
            if self._session is not None:
                await self._session.close()
        finally:
            if was_connected:
                _logger.info("mcp disconnected", server=self._server_name, reason=reason)
                self._emit_audit(action="disconnect", reason=reason)

    def _emit_audit(
        self,
        *,
        action: str,
        reason: str | None = None,
        error: str | None = None,
    ) -> None:
        if self._audit_logger is None:
            return
        metadata: dict[str, str] = {
            "url": self._server_url,
            "transport": "streamable_http",
        }
        if reason is not None:
            metadata["reason"] = reason
        if error is not None:
            metadata["error"] = error
        # ToolAuditAction is a Literal — cast through the runtime check.
        # Valid values: write, connect, disconnect, server_unavailable.
        from typing import cast

        from persona.tools.audit import ToolAuditAction

        self._audit_logger.emit(
            ToolAuditEvent(
                timestamp=datetime.now(UTC),
                persona_id=self._persona_id,
                tool_name=f"mcp:{self._server_name}",
                action=cast("ToolAuditAction", action),
                resource=self._server_name,
                is_error=action == "server_unavailable",
                metadata=metadata,
            )
        )


async def load_mcp_clients(
    servers: dict[str, str],
    *,
    audit_logger: ToolAuditLogger | None = None,
    persona_id: str | None = None,
    strict: bool = False,
) -> list[MCPClient]:
    """Connect to every server in the ``servers`` dict.

    Used by ``build_default_toolbox`` (T12) to wire MCP servers from
    ``PersonaCoreConfig.mcp_servers``. Per D-03-20, ``strict=False`` is
    the default — unreachable servers are logged + audit-trailed and
    their tools are omitted.

    Args:
        servers: ``{server_name: server_url}`` mapping (the parsed
            ``PERSONA_MCP_SERVERS`` env var; see D-03-22).
        audit_logger: Optional :class:`ToolAuditLogger` for lifecycle events.
        persona_id: Persona identifier for audit records.
        strict: If True, the first unreachable server raises
            :class:`MCPServerUnavailableError`. Default False.

    Returns:
        One :class:`MCPClient` per entry. Disconnected clients are still
        returned so the caller can ``await client.disconnect()`` on each. When this
        raises instead, the connections opened so far are closed.
    """
    clients: list[MCPClient] = []
    try:
        for server_name, url in servers.items():
            client = MCPClient(
                server_name=server_name,
                server_url=url,
                audit_logger=audit_logger,
                persona_id=persona_id,
            )
            clients.append(client)
            await client.connect(strict=strict)
    except BaseException:
        await disconnect_all(clients)
        raise
    return clients


async def disconnect_all(clients: Iterable[MCPClient]) -> None:
    """Disconnect ``clients`` side by side, so one slow server does not hold up the others.

    A failure is logged, not raised. When the caller is cancelled meanwhile, the cancel goes
    on at once and every connection still closes.
    """
    closing = list(clients)
    results = await asyncio.shield(
        asyncio.gather(*(client.disconnect() for client in closing), return_exceptions=True)
    )
    for client, result in zip(closing, results, strict=True):
        if isinstance(result, BaseException):
            _logger.warning(
                "mcp disconnect failed", server=client.server_name, error=type(result).__name__
            )


def _collect_tools(clients: Iterable[MCPClient]) -> list[AsyncTool]:
    """Flatten the tools across a set of MCP clients."""
    result: list[AsyncTool] = []
    for c in clients:
        result.extend(c.get_tools())
    return result
