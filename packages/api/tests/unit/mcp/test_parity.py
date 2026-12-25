"""Everything this API lets a person do has a stated place in MCP, and the list is true.

The operations come from the app itself, the persona's tools from the registry that decides what a
model can reach, and the MCP tools from the server the app runs. Nothing is compared with a file.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from fastapi.routing import APIRoute
from persona.tools._factory import SELF_KNOWLEDGE_TOOLS
from persona.tools.catalog import known_tool_names
from persona_api.app import create_app
from persona_api.config import APIConfig, Edition
from persona_api.mcp import parity
from persona_api.mcp.parity import AppOnly, LiveTool, NotForPeople, Planned
from persona_api.mcp.server import _build_server

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from fastapi import FastAPI
    from mcp.types import Tool

_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
_WHERE = "packages/api/src/persona_api/mcp/parity.py"


@pytest.fixture(scope="module")
def app() -> FastAPI:
    """The app before it starts, so without the webhooks of the chat platforms."""
    return create_app(APIConfig(edition=Edition.community))


@pytest.fixture(scope="module")
def operations(app: FastAPI) -> set[str]:
    """``METHOD /path`` of every operation the app has."""
    paths = app.openapi()["paths"]
    return {f"{m.upper()} {p}" for p, item in paths.items() for m in item if m in _HTTP_METHODS}


@pytest.fixture(scope="module")
def mcp_tools() -> list[Tool]:
    """The tools of the MCP server the app runs."""
    config = APIConfig(edition=Edition.community, mcp_server_url="https://api.example.test/mcp")
    server = _build_server(config, engine=MagicMock(), factory=MagicMock(), limiter=MagicMock())
    return asyncio.run(server.list_tools())


def _listing_problems(
    listed: Iterable[str], real: Collection[str], *, what: str, list_name: str
) -> list[str]:
    """What is wrong between the names in one list and the ones that really exist."""
    counts = Counter(listed)
    return [
        *(
            f"{name}: this {what} has no place in MCP. Add it to {list_name} in {_WHERE}: a live "
            "tool, planned, app only with a reason, or not for people."
            for name in sorted(set(real) - set(counts))
        ),
        *(
            f"{name}: this {what} does not exist any more. Remove it from {list_name} in {_WHERE}."
            for name in sorted(set(counts) - set(real))
        ),
        *(
            f"{name}: listed {n} times in {list_name}. Keep one."
            for name, n in sorted(counts.items())
            if n > 1
        ),
    ]


def _tool_problems(
    places: Iterable[tuple[str, parity.Place]],
    connector_tools: Iterable[parity.ConnectorTool],
    real: Collection[str],
) -> list[str]:
    """Which MCP tools the lists name and the server lacks, and the other way round."""
    named = [(name, place.tool) for name, place in places if isinstance(place, LiveTool)]
    named += [("CONNECTOR_TOOLS", entry.tool) for entry in connector_tools]
    return [
        *(
            f"{name}: names the MCP tool {tool!r}, which the server does not have."
            for name, tool in named
            if tool not in real
        ),
        *(
            f"{tool}: this MCP tool is in no entry of {_WHERE}. Name it in the operation it does, "
            "or in CONNECTOR_TOOLS."
            for tool in sorted(set(real) - {tool for _, tool in named})
        ),
    ]


def _reason_problems(
    places: Iterable[tuple[str, parity.Place]], connector_tools: Iterable[parity.ConnectorTool]
) -> list[str]:
    reasons = [(n, p.reason) for n, p in places if isinstance(p, AppOnly | NotForPeople)]
    reasons += [(entry.tool, entry.reason) for entry in connector_tools]
    return [f"{name}: say why, the reason is empty." for name, why in reasons if not why.strip()]


def _operation_places() -> list[tuple[str, parity.Place]]:
    return [(f"{o.method} {o.path}", o.place) for o in parity.OPERATIONS]


def _all_places() -> list[tuple[str, parity.Place]]:
    return _operation_places() + [(t.name, t.place) for t in parity.BUILTIN_TOOLS]


def _show(problems: list[str]) -> str:
    return "\n" + "\n".join(problems)


# --- the list against the real thing --------------------------------------------------------


def test_every_operation_of_the_app_has_exactly_one_place(operations: set[str]) -> None:
    assert operations, "the app gave no operations, so this test would prove nothing"
    problems = _listing_problems(
        [name for name, _ in _operation_places()],
        operations,
        what="operation",
        list_name="OPERATIONS",
    )
    assert not problems, _show(problems)


def test_no_operation_hides_from_the_list(app: FastAPI) -> None:
    """A route kept out of the OpenAPI document would pass the test above unseen."""
    routes = [r for r in app.routes if isinstance(r, APIRoute)]
    assert routes
    hidden = [
        f"{r.path}: is not in the OpenAPI document" for r in routes if not r.include_in_schema
    ]
    assert not hidden, _show(hidden)


def test_every_builtin_tool_of_a_persona_has_exactly_one_place() -> None:
    catalog = known_tool_names()
    assert catalog
    assert SELF_KNOWLEDGE_TOOLS
    problems = _listing_problems(
        [tool.name for tool in parity.BUILTIN_TOOLS],
        catalog | SELF_KNOWLEDGE_TOOLS,
        what="built-in tool",
        list_name="BUILTIN_TOOLS",
    )
    assert not problems, _show(problems)


def test_the_list_and_the_mcp_server_name_the_same_tools(mcp_tools: list[Tool]) -> None:
    assert mcp_tools, "the MCP server gave no tools, so this test would prove nothing"
    problems = _tool_problems(_all_places(), parity.CONNECTOR_TOOLS, {t.name for t in mcp_tools})
    assert not problems, _show(problems)


def test_every_reason_says_something() -> None:
    problems = _reason_problems(_all_places(), parity.CONNECTOR_TOOLS)
    assert not problems, _show(problems)


def test_every_mcp_tool_has_a_title_and_says_whether_it_changes_anything(
    mcp_tools: list[Tool],
) -> None:
    """A tool that writes must also say whether it destroys: the protocol assumes yes."""
    assert mcp_tools
    for tool in mcp_tools:
        assert tool.title, f"{tool.name} has no title"
        marks = tool.annotations
        assert marks is not None, f"{tool.name} has no annotations"
        assert marks.readOnlyHint is not None, f"{tool.name} does not say whether it only reads"
        assert marks.readOnlyHint or marks.destructiveHint is not None, (
            f"{tool.name} writes and does not say whether it destroys"
        )


# --- the checks themselves ------------------------------------------------------------------


def test_the_listing_check_names_what_is_missing_gone_and_double() -> None:
    problems = _listing_problems(
        ["GET /gone", "GET /twice", "GET /twice"],
        {"GET /new", "GET /twice"},
        what="operation",
        list_name="OPERATIONS",
    )
    assert [p.split(":")[0] for p in problems] == ["GET /new", "GET /gone", "GET /twice"]
    assert "has no place" in problems[0]
    assert "does not exist any more" in problems[1]
    assert "listed 2 times" in problems[2]


def test_the_tool_check_names_a_tool_only_one_side_has() -> None:
    problems = _tool_problems(
        [("GET /a", LiveTool("not_there")), ("GET /b", Planned("CL2"))],
        [parity.ConnectorTool("known", "why")],
        {"known", "forgotten"},
    )
    assert len(problems) == 2  # noqa: PLR2004
    assert "GET /a: names the MCP tool 'not_there'" in problems[0]
    assert "forgotten: this MCP tool is in no entry" in problems[1]


def test_the_reason_check_names_each_empty_reason() -> None:
    problems = _reason_problems(
        [("GET /a", AppOnly(" ")), ("GET /b", NotForPeople("")), ("GET /c", AppOnly("why"))],
        [parity.ConnectorTool("t", "")],
    )
    assert [p.split(":")[0] for p in problems] == ["GET /a", "GET /b", "t"]
