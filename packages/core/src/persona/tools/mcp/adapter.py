"""MCP tool adapter — wraps an MCP server tool as an :class:`AsyncTool`.

Per spec §7.2 and D-03-19, each MCP-discovered tool becomes an
:class:`AsyncTool` named ``mcp:{server_name}:{tool_name}`` so the
Toolbox's literal allow-list (Phase 1 refinement #4) handles it
unambiguously.

The adapter calls ``call_tool(name, arguments=kwargs)`` on the session it
was given (in production the :class:`~persona.tools.mcp.client.MCPClient`,
which hands the call to the connection's own task) and maps the result to
:class:`ToolResult`. If the server refuses the call, drops the line or does
not answer in time, the adapter returns ``ToolResult(is_error=True, ...)``
with a sentence the persona can use (spec §7.3): no exception escapes.

Per-call dispatch audits are skipped per D-03-21. The lifecycle
events (connect / disconnect / server_unavailable) are emitted by
:class:`persona.tools.mcp.client.MCPClient`, not the adapter.

Inside a task leg, each call that reached the server is reported to the leg's
ledger under the ``EXTERNAL`` spend kind (:func:`persona.tasks.report_leg_spend`)
at the value Spec M3 rules for it, :data:`~persona.tasks.SUBSUMED_EXTERNAL_CALL_CENTS`.
The adapter is the one dispatch point every MCP tool passes through, which is
what makes it the writer for that column; outside a leg the report is dropped.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

import httpx2
from pydantic import ValidationError

from persona.errors import MCPConnectionError
from persona.logging import get_logger
from persona.schema.tools import ToolResult
from persona.tasks.ledger import SpendKind
from persona.tasks.leg_spend import SUBSUMED_EXTERNAL_CALL_CENTS, report_leg_spend
from persona.tools.mcp.connection import DISCONNECTED

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.types import CallToolResult
    from mcp.types import Tool as MCPToolDef

__all__ = ["MCPToolAdapter"]

_logger = get_logger("tools.mcp.adapter")


def _is_auth_error(exc: BaseException) -> bool:
    """True iff ``exc`` (or its cause/context chain) is an HTTP 401 (Spec R8, R8-D-5).

    The MCP SDK surfaces a transport 401 wrapped in its own error types, so walk the
    ``__cause__``/``__context__`` chain and check for a ``response.status_code == 401``,
    a ``status_code == 401`` attribute, or a ``401``/``Unauthorized`` marker in the text.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        response = getattr(cur, "response", None)
        if response is not None and getattr(response, "status_code", None) == 401:
            return True
        if getattr(cur, "status_code", None) == 401:
            return True
        text = str(cur)
        if "401" in text or "Unauthorized" in text:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _plain_text(exc: BaseException) -> str:
    """What the persona is told about a call that failed.

    An ``httpx2`` error is never passed on as it is worded: it holds the full address of the
    server, and people's servers often carry their key in the address.
    """
    if isinstance(exc, MCPConnectionError):
        return str(exc)
    if isinstance(exc, httpx2.HTTPStatusError):
        status = f"{exc.response.status_code} {exc.response.reason_phrase}".strip()
        return f"MCP server answered {status}"
    if isinstance(exc, httpx2.TimeoutException | TimeoutError):
        return "MCP server did not answer in time"
    if isinstance(exc, ValidationError):
        return "MCP server sent an answer that could not be read"
    err_type = type(exc).__name__
    # Disconnection-like errors get the canonical message.
    disconnect_markers = ("ClosedResource", "BrokenResource", "EndOfStream", "Disconnect")
    if isinstance(exc, httpx2.HTTPError) or any(
        marker in err_type for marker in disconnect_markers
    ):
        return DISCONNECTED
    return f"{err_type}: {exc}"


class ToolCaller(Protocol):
    """What the adapter needs of a session: one call, answered or raised."""

    async def call_tool(self, name: str, *, arguments: dict[str, Any]) -> CallToolResult: ...


class MCPToolAdapter:
    """Wraps a single MCP server tool as an :class:`AsyncTool`.

    Attributes are class-stamped (not properties) so the structural
    Protocol check (``isinstance(obj, AsyncTool)``) sees them.

    Args:
        server_name: The MCP server identifier (config key); the
            ``mcp:<server>:`` prefix in the resulting tool name.
        session: What carries the calls to the server. Lifecycle is
            managed by :class:`MCPClient`; the adapter only holds a
            reference and never opens/closes anything.
        tool_def: The :class:`mcp.types.Tool` returned by ``list_tools``.
    """

    def __init__(
        self,
        *,
        server_name: str,
        session: ToolCaller,
        tool_def: MCPToolDef,
        on_auth_error: Callable[[], Awaitable[ToolCaller | None]] | None = None,
    ) -> None:
        self._server_name = server_name
        self._session = session
        self._mcp_tool_name = tool_def.name
        # Spec R8 (R8-D-5): reconnect-on-401 hook. On a mid-session 401 the adapter asks
        # the owning client to refresh+rotate the token and rebuild the transport; the
        # callback returns the fresh live session to retry on (or None → fail closed).
        # Default None keeps the pre-R8 adapter behaviour byte-identical.
        self._on_auth_error = on_auth_error

        # Stamp the AsyncTool surface as instance attributes — Protocols
        # accept either properties or plain attributes.
        self.name = f"mcp:{server_name}:{tool_def.name}"
        self.description = tool_def.description or ""
        # MCP gives us a JSON-Schema dict (``inputSchema`` on the wire). Anthropic + OpenAI
        # accept this dialect directly (research §3.5 / §4.2).
        self.parameters_schema: dict[str, Any] = dict(tool_def.input_schema or {})

    async def execute(self, **kwargs: Any) -> ToolResult:  # noqa: ANN401
        try:
            result = await self._session.call_tool(self._mcp_tool_name, arguments=kwargs)
        except Exception as e:  # noqa: BLE001 — broad envelope; tool never raises
            # Spec R8 (R8-D-5): a mid-session 401 means the static OAuth header outlived
            # the access token. Ask the client to refresh+rotate + rebuild the transport
            # ONCE, then retry on the fresh session. A retry that still fails (or a
            # declined reauth) falls through to the graceful error path — no loop.
            if self._on_auth_error is not None and _is_auth_error(e):
                new_session = await self._on_auth_error()
                if new_session is not None:
                    try:
                        result = await new_session.call_tool(self._mcp_tool_name, arguments=kwargs)
                    except Exception as retry_exc:  # noqa: BLE001 — one retry, then fail closed
                        return self._error_result(retry_exc)
                    return self._settle(result)
            # Whatever it was, it becomes a graceful ToolResult per spec §7.3.
            return self._error_result(e)
        return self._settle(result)

    def _settle(self, result: Any) -> ToolResult:  # noqa: ANN401
        """Account a call that reached the server to the enclosing leg, then map it.

        The value is M3's ruled cost for an external call made inside a billed op:
        zero, because its infra is subsumed by that op's credit floor (T7). It is
        still written, by this real writer, so a leg's ``external`` column is a
        measurement rather than a default; a ruling that prices these calls changes
        the constant and nothing here. A transport failure never gets here, so it
        records nothing: the call cost nothing because it never happened.
        """
        report_leg_spend(SpendKind.EXTERNAL, SUBSUMED_EXTERNAL_CALL_CENTS)
        return self._to_result(result)

    def _error_result(self, e: BaseException) -> ToolResult:
        """Map a call exception to a graceful error :class:`ToolResult` (spec §7.3)."""
        _logger.warning(
            "mcp tool call failed",
            server=self._server_name,
            tool=self._mcp_tool_name,
            error=type(e).__name__,
        )
        return ToolResult(tool_name=self.name, content=_plain_text(e), is_error=True)

    def _to_result(self, result: Any) -> ToolResult:  # noqa: ANN401
        """Aggregate an MCP ``CallToolResult`` into a :class:`ToolResult`.

        MCP returns a list of content blocks (TextContent, ImageContent, etc.); we
        concatenate the text content for ``content`` and surface structured content via
        ``data`` when present.
        """
        text_parts: list[str] = []
        for block in result.content or []:
            text = getattr(block, "text", None)
            if isinstance(text, str):
                text_parts.append(text)

        content = "\n".join(text_parts) if text_parts else ""
        data: dict[str, Any] | None = None
        structured = getattr(result, "structured_content", None)
        if structured:
            data = dict(structured) if isinstance(structured, dict) else {"value": structured}

        return ToolResult(
            tool_name=self.name,
            content=content,
            data=data,
            is_error=bool(getattr(result, "is_error", False)),
        )
