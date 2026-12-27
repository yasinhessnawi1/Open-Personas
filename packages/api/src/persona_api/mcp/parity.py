"""Where each thing a person can do in our app has its place in MCP.

Every operation of this API is here once, and every tool built into a persona. Not here:

* the voice service, which has an API of its own;
* the chat platforms' own routes (webhooks, sign-in callbacks, linking), which are mounted when the
  app starts; people link a chat app through ``/v1/me/connectors``;
* tools from MCP servers, the ones we run included: they come with the connected servers.

Each entry has one place:

* :class:`LiveTool`: an MCP tool does it today.
* :class:`Planned`: it will come, with the named part of the work (``CL2`` to ``CL7`` below).
* :class:`AppOnly`: it stays in our app, for the stated reason.
* :class:`NotForPeople`: no person does it: health checks, webhooks, callbacks.

A new route or tool gets a line here in the same change. ``tests/unit/mcp/test_parity.py`` compares
this list with the running app, the built-in tools and the MCP server, and fails when they differ.
Nothing reads the list at run time.

A place is a decision about who may do what, so choose it with care. The model that calls our
tools must never say yes for the person: whatever gives a persona a permission, a tool or more
freedom to act by itself, or raises a spending limit, belongs to ``CL3``, where only the person can
answer. Four operations do more than one thing, and part of what they do needs the same yes:

* A chat message (``CL2``) can decide a waiting approval or raise a persona's initiative in the app,
  because there the person typed it. A message that comes through MCP must never do either.
* Making or changing a persona (``CL6``): its definition names its tools, so a new tool in
  it needs the yes.
* Changing a connected server (``CL6``): a new address, or switching it on, acts at once on every
  persona that has it, so both need the yes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypeAlias

__all__ = [
    "BUILTIN_TOOLS",
    "CONNECTOR_TOOLS",
    "OPERATIONS",
    "AppOnly",
    "BuiltinTool",
    "ConnectorTool",
    "LiveTool",
    "NotForPeople",
    "Operation",
    "Place",
    "Planned",
]


@dataclass(frozen=True)
class LiveTool:
    """An MCP tool does this today."""

    tool: str


@dataclass(frozen=True)
class Planned:
    """This part of the work brings it."""

    spec: Literal["CL2", "CL3", "CL4", "CL5", "CL6", "CL7"]


@dataclass(frozen=True)
class AppOnly:
    """It stays in our app. ``reason`` is a plain sentence a person could read."""

    reason: str


@dataclass(frozen=True)
class NotForPeople:
    """A machine calls it. ``reason`` says which."""

    reason: str


Place: TypeAlias = LiveTool | Planned | AppOnly | NotForPeople


@dataclass(frozen=True)
class Operation:
    """One operation of the API, as its OpenAPI document names it."""

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str
    place: Place


@dataclass(frozen=True)
class BuiltinTool:
    """One tool a persona has of its own."""

    name: str
    place: Place


@dataclass(frozen=True)
class ConnectorTool:
    """An MCP tool that does what no single operation of the app does."""

    tool: str
    reason: str


#: The persona itself answers: messages, results, stop, retry.
_CL2 = Planned("CL2")
#: Yes or no: approvals, permissions, tools, freedom to act, spending limits, a persona's questions.
_CL3 = Planned("CL3")
#: Tasks, runs, routines, notifications and initiative.
_CL4 = Planned("CL4")
#: Memory, chats and files.
_CL5 = Planned("CL5")
#: Make and manage personas, their tools, connected servers and sharing, and the account's settings.
_CL6 = Planned("CL6")
#: What a person sees and hears.
_CL7 = Planned("CL7")

_PAYING = AppOnly("Paying and changing a plan happen in our app only.")
_ERASING = AppOnly("Erasing the account happens in our app only, so no other program can do it.")

#: In the order of the API's OpenAPI document.
OPERATIONS: tuple[Operation, ...] = (
    Operation("POST", "/v1/personas", _CL6),
    Operation("GET", "/v1/personas", LiveTool("list_personas")),
    Operation("POST", "/v1/personas/author", _CL6),
    Operation("POST", "/v1/personas/author/refine", _CL6),
    Operation("POST", "/v1/personas/recommend-tools", _CL6),
    Operation("POST", "/v1/personas/recommend-capabilities", _CL6),
    Operation("POST", "/v1/personas/{persona_id}/tools", _CL3),
    Operation("GET", "/v1/personas/{persona_id}", _CL6),
    Operation("PATCH", "/v1/personas/{persona_id}", _CL6),
    Operation("DELETE", "/v1/personas/{persona_id}", _CL6),
    Operation("GET", "/v1/personas/{persona_id}/memories", _CL5),
    Operation("POST", "/v1/personas/{persona_id}/avatar/regenerate", _CL6),
    Operation("POST", "/v1/personas/{persona_id}/hologram", _CL6),
    Operation("PATCH", "/v1/personas/{persona_id}/consent", _CL3),
    Operation("GET", "/v1/personas/{persona_id}/specialities", _CL6),
    Operation("POST", "/v1/personas/{persona_id}/skills/{skill_name}/consent", _CL3),
    Operation("POST", "/v1/personas/{persona_id}/conversations", _CL2),
    Operation("GET", "/v1/conversations", _CL5),
    Operation("GET", "/v1/conversations/{conversation_id}", _CL5),
    Operation("DELETE", "/v1/conversations/{conversation_id}", _CL5),
    Operation("GET", "/v1/conversations/{conversation_id}/forget-preview", _CL5),
    Operation("POST", "/v1/conversations/{conversation_id}/messages", _CL2),
    Operation(
        "POST",
        "/v1/conversations/{conversation_id}/messages/{assistant_message_id}/regenerate",
        _CL2,
    ),
    Operation("PATCH", "/v1/conversations/{conversation_id}/messages/{message_id}/edit", _CL2),
    Operation("GET", "/v1/conversations/{conversation_id}/active-turn", _CL2),
    Operation("GET", "/v1/conversations/{conversation_id}/active-turn/events", _CL2),
    Operation("POST", "/v1/conversations/{conversation_id}/active-turn/cancel", _CL2),
    Operation(
        "POST", "/v1/conversations/{conversation_id}/messages/{message_id}/turn-into-file", _CL5
    ),
    Operation("GET", "/v1/conversations/{conversation_id}/initiative-hold", _CL4),
    Operation("PUT", "/v1/conversations/{conversation_id}/initiative-hold", _CL3),
    Operation("GET", "/v1/calls", _CL5),
    Operation("POST", "/v1/personas/{persona_id}/runs", _CL4),
    Operation("GET", "/v1/runs", _CL4),
    Operation("GET", "/v1/runs/{run_id}", _CL4),
    Operation("GET", "/v1/runs/{run_id}/events", _CL4),
    Operation("POST", "/v1/runs/{run_id}/respond", _CL3),
    Operation("POST", "/v1/runs/{run_id}/cancel", _CL4),
    Operation("GET", "/v1/me/credits", _CL6),
    Operation("GET", "/v1/me/wallet", _CL6),
    Operation("PATCH", "/v1/me/billing/auto-topup", _PAYING),
    Operation("GET", "/v1/me/usage", _CL6),
    Operation("GET", "/v1/me/usage/ledger", _CL6),
    Operation("GET", "/v1/me/usage/month", _CL6),
    Operation("PATCH", "/v1/me/background-limit", _CL3),
    Operation(
        "GET",
        "/v1/me/nav-counts",
        AppOnly("These are the numbers beside our own menu, nothing to do or read by itself."),
    ),
    Operation("GET", "/v1/me/profile", _CL6),
    Operation("PATCH", "/v1/me/profile", _CL6),
    Operation(
        "PUT",
        "/v1/me/sensitive-data-consent",
        AppOnly("Consent to sensitive information is given by the person in our app only."),
    ),
    Operation("GET", "/v1/me/schedule/occurrences", _CL4),
    Operation("POST", "/v1/me/schedule/preview", _CL4),
    Operation("POST", "/v1/me/schedule", _CL4),
    Operation("POST", "/v1/me/schedule/{schedule_id}/reschedule/preview", _CL4),
    Operation("POST", "/v1/me/schedule/{schedule_id}/reschedule", _CL4),
    Operation("DELETE", "/v1/me/schedule/{schedule_id}", _CL4),
    Operation("GET", "/v1/me/notifications", _CL4),
    Operation("POST", "/v1/me/notifications/read-all", _CL4),
    Operation("POST", "/v1/me/notifications/{notification_id}/read", _CL4),
    Operation(
        "GET",
        "/v1/me/events",
        AppOnly("It keeps our own open page fresh. The news itself is in the notifications."),
    ),
    Operation("GET", "/v1/me/erase", _ERASING),
    Operation("POST", "/v1/me/erase", _ERASING),
    Operation("POST", "/v1/webhooks/clerk", NotForPeople("The sign-in service calls it.")),
    Operation(
        "GET", "/healthz", NotForPeople("The hosting platform checks whether the server is ready.")
    ),
    Operation(
        "GET", "/livez", NotForPeople("The hosting platform checks whether the server is alive.")
    ),
    Operation("GET", "/v1/tools", _CL6),
    Operation("GET", "/v1/skills", _CL6),
    Operation("GET", "/v1/specialities", _CL6),
    Operation("GET", "/v1/mcp-catalog", _CL6),
    Operation("GET", "/v1/conversations/{conversation_id}/documents", _CL5),
    Operation("DELETE", "/v1/conversations/{conversation_id}/documents/{doc_ref}", _CL5),
    Operation("POST", "/v1/personas/{persona_id}/uploads", _CL5),
    Operation("GET", "/v1/personas/{persona_id}/uploads/{ref}", _CL5),
    Operation("POST", "/v1/personas/{persona_id}/imagegen", _CL5),
    Operation("GET", "/v1/personas/{persona_id}/artifacts", _CL5),
    Operation("DELETE", "/v1/personas/{persona_id}/artifacts/{ref}", _CL5),
    Operation("GET", "/v1/personas/{persona_id}/files/resolve", _CL5),
    Operation("GET", "/v1/personas/{persona_id}/files/{file_id}", _CL5),
    Operation("GET", "/v1/personas/{persona_id}/files/{file_id}/versions", _CL5),
    Operation("GET", "/v1/personas/{persona_id}/files/{file_id}/versions/{version}/content", _CL5),
    Operation("POST", "/v1/personas/{persona_id}/files/{file_id}/edits", _CL5),
    Operation("POST", "/v1/personas/{persona_id}/files/{file_id}/rollback", _CL5),
    Operation("GET", "/v1/mcp-servers", _CL6),
    # To add or change a server is CL6; to give it to a persona is CL3.
    # Its key is typed in our app, never given to a tool.
    Operation("POST", "/v1/mcp-servers", _CL6),
    Operation(
        "POST",
        "/v1/mcp-servers/{server_id}/oauth/authorize",
        AppOnly("Signing in to another service starts and ends on a page of our app."),
    ),
    Operation(
        "POST",
        "/v1/mcp-servers/oauth/callback",
        NotForPeople("Our own page calls it when another service sends the person back."),
    ),
    Operation("GET", "/v1/mcp-servers/{server_id}", _CL6),
    Operation("PATCH", "/v1/mcp-servers/{server_id}", _CL6),
    Operation("DELETE", "/v1/mcp-servers/{server_id}", _CL6),
    Operation("POST", "/v1/mcp-servers/{server_id}/test", _CL6),
    Operation("GET", "/v1/personas/{persona_id}/mcp-servers", _CL6),
    Operation("GET", "/v1/personas/{persona_id}/mcp-connections", _CL6),
    Operation("PUT", "/v1/personas/{persona_id}/mcp-servers/{server_id}", _CL3),
    Operation("DELETE", "/v1/personas/{persona_id}/mcp-servers/{server_id}", _CL6),
    Operation("POST", "/v1/personas/{persona_id}/adopted-apps", _CL3),
    Operation("GET", "/v1/memory/graph", _CL5),
    Operation("GET", "/v1/memory/nodes/{node_id}", _CL5),
    Operation("PATCH", "/v1/memory/nodes/{node_id}", _CL5),
    Operation("DELETE", "/v1/memory/nodes/{node_id}", _CL5),
    Operation("POST", "/v1/memory/nodes/{node_id}/forget-preview", _CL5),
    Operation("POST", "/v1/memory/nodes/{node_id}/forget", _CL5),
    Operation("GET", "/v1/memory/search", _CL5),
    Operation("GET", "/v1/memory/episodic", _CL5),
    Operation("GET", "/v1/memory/episodic/{gist_id}/members", _CL5),
    Operation("DELETE", "/v1/memory/episodic/{chunk_id}", _CL5),
    Operation("GET", "/v1/me/connectors", _CL6),
    Operation("DELETE", "/v1/me/connectors/{platform}/{platform_identity}", _CL6),
    Operation("POST", "/v1/me/connectors/{platform}/link", _CL6),
    Operation("GET", "/v1/approvals", _CL3),
    Operation("GET", "/v1/approvals/handled", _CL3),
    Operation("GET", "/v1/approvals/{proposal_id}", _CL3),
    Operation("POST", "/v1/approvals/{proposal_id}/decision", _CL3),
    Operation("GET", "/v1/autonomy/review", _CL4),
    Operation("GET", "/v1/autonomy/state", _CL4),
    Operation("POST", "/v1/autonomy/pause", _CL4),
    Operation("POST", "/v1/autonomy/resume", _CL3),
    Operation("GET", "/v1/autonomy/personas/{persona_id}/state", _CL4),
    Operation("POST", "/v1/autonomy/personas/{persona_id}/suspend", _CL4),
    Operation("POST", "/v1/autonomy/personas/{persona_id}/resume", _CL3),
    Operation("GET", "/v1/autonomy/personas/{persona_id}/initiative", _CL4),
    Operation("PUT", "/v1/autonomy/personas/{persona_id}/initiative", _CL3),
    Operation("POST", "/v1/autonomy/initiatives/{notice_id}/decline", _CL4),
    Operation("GET", "/v1/tasks", _CL4),
    Operation("GET", "/v1/tasks/{task_id}", _CL4),
    Operation("GET", "/v1/tasks/{task_id}/audit", _CL4),
    Operation("POST", "/v1/tasks/{task_id}/pause", _CL4),
    Operation("POST", "/v1/tasks/{task_id}/resume", _CL3),
    Operation("POST", "/v1/tasks/{task_id}/cancel", _CL4),
    Operation("POST", "/v1/tasks/{task_id}/pickup", _CL3),
    Operation("POST", "/v1/tasks/{task_id}/reply", _CL3),
    Operation("POST", "/v1/tasks/{task_id}/retry", _CL4),
    Operation("POST", "/v1/tasks/{task_id}/budget/extend", _CL3),
    Operation("GET", "/v1/models", _CL6),
    Operation("POST", "/v1/personas/{persona_id}/tts", _CL7),
    Operation(
        "POST",
        "/v1/stt",
        AppOnly("It turns speech from our own microphone button into text. MCP clients send text."),
    ),
    Operation("GET", "/v1/personas/{persona_id}/share", _CL6),
    Operation("PUT", "/v1/personas/{persona_id}/share", _CL6),
    Operation("DELETE", "/v1/personas/{persona_id}/share", _CL6),
    Operation("POST", "/v1/personas/{persona_id}/share/invites", _CL6),
    Operation("DELETE", "/v1/personas/{persona_id}/share/invites/{invite_id}", _CL6),
    Operation("DELETE", "/v1/personas/{persona_id}/share/members/{membership_id}", _CL6),
    Operation("POST", "/v1/persona-invites/look", _CL6),
    Operation("POST", "/v1/persona-invites/accept", _CL6),
    Operation("GET", "/v1/shared-personas", _CL6),
    Operation("DELETE", "/v1/shared-personas/{persona_id}/membership", _CL6),
    Operation("GET", "/v1/billing/config", _PAYING),
    Operation("POST", "/v1/billing/checkout", _PAYING),
    Operation("POST", "/v1/billing/checkout/pack", _PAYING),
    Operation("POST", "/v1/billing/portal", _PAYING),
    Operation("GET", "/v1/billing/purchases", _PAYING),
    Operation("POST", "/v1/billing/purchases/{purchase_id}/withdraw", _PAYING),
    Operation("POST", "/v1/billing/webhook", NotForPeople("The payment service calls it.")),
)

#: Tools of the MCP server that no operation above names. In the app the persona answers; here
#: Claude answers in its place, so preparing and saving are two steps no route has.
CONNECTOR_TOOLS: tuple[ConnectorTool, ...] = (
    ConnectorTool("prepare_turn", "Claude gets the persona's character and memory, and answers."),
    ConnectorTool("save_turn", "The turn Claude answered goes into the persona's memory."),
)

#: A persona uses its tools while it answers, so they all come with the answer itself.
BUILTIN_TOOLS: tuple[BuiltinTool, ...] = (
    BuiltinTool("web_search", _CL2),
    BuiltinTool("web_fetch", _CL2),
    BuiltinTool("file_read", _CL2),
    BuiltinTool("file_write", _CL2),
    BuiltinTool("file_inspect", _CL2),
    BuiltinTool("file_edit", _CL2),
    BuiltinTool("file_render", _CL2),
    # A permission to change files the person uploaded, not a tool to call.
    BuiltinTool("file_edit_uploads", _CL3),
    BuiltinTool("code_execution", _CL2),
    BuiltinTool("calculator", _CL2),
    BuiltinTool("datetime", _CL2),
    BuiltinTool("regex_match", _CL2),
    BuiltinTool("text_diff", _CL2),
    BuiltinTool("text_summarize", _CL2),
    BuiltinTool("mcp_search", _CL2),
    BuiltinTool("json_query", _CL2),
    BuiltinTool("currency_convert", _CL2),
    BuiltinTool("generate_image", _CL2),
    BuiltinTool("render_diagram", _CL2),
    BuiltinTool("use_skill", _CL2),
    BuiltinTool("record_user_fact", _CL2),
    BuiltinTool("schedule_introspect", _CL2),
    BuiltinTool("schedule_book_once", _CL2),
    BuiltinTool("schedule_remove", _CL2),
    BuiltinTool("task_introspect", _CL2),
    BuiltinTool("task_pickup", _CL2),
)
