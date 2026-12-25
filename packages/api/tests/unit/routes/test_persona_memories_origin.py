"""The persona Memories route reports each memory's origin by its kind (R9-331).

The route used to call an origin a conversation when its id started with ``"conv"``.
These drive the real handler over a fake RLS connection to pin that it now answers with
the memory service's origin logic: a run is a run, a task leg is a task, and an id that
merely starts with ``conv`` is not a conversation unless its kind says so.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona_api.auth import AuthenticatedUser
from persona_api.routes import personas as personas_routes

if TYPE_CHECKING:
    from collections.abc import Iterator

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _row(node_id: str, **origin: object) -> dict[str, Any]:
    entry = {"source": "persona_self", "persona_id": "p1", "written_at": NOW.isoformat()}
    return {
        "id": node_id,
        "concept_name": node_id.title(),
        "content": f"about {node_id}",
        "created_at": NOW,
        "provenance": [{**entry, **origin}],
    }


def _mixed_row(node_id: str) -> dict[str, Any]:
    """A node another persona learned first, then this persona (p1) learned in a run."""
    other = _row(
        node_id,
        persona_id="p2",
        interaction_id="conv_other",
        interaction_kind="conversation",
        grounding="g",
    )
    mine = _row(node_id, interaction_id="run_mine", interaction_kind="agentic_run", grounding="g")
    return {**other, "provenance": other["provenance"] + mine["provenance"]}


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def first(self) -> SimpleNamespace:
        return SimpleNamespace(n=len(self._rows))

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _Conn:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def execute(self, *_args: object, **_kwargs: object) -> _Result:
        return _Result(self._rows)


@pytest.mark.asyncio
async def test_the_route_reports_each_origin_by_its_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _row("chat", interaction_id="conv_1", interaction_kind="conversation"),
        _row("run", interaction_id="run_7", interaction_kind="agentic_run"),
        _row("task", interaction_id="task_9", interaction_kind="task"),
        _row("lookalike", interaction_id="conv_x", interaction_kind="agentic_run"),
        _row("gist", conversation_ids=["conv_only"], grounding="gist"),
        _mixed_row("mixed"),
    ]

    @contextmanager
    def _fake_rls_connection(_engine: object, _user_id: str) -> Iterator[_Conn]:
        yield _Conn(rows)

    monkeypatch.setattr(personas_routes, "rls_connection", _fake_rls_connection)
    monkeypatch.setattr(personas_routes.persona_service, "get_persona", lambda **_kw: {})
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(rls_engine=object(), graph_store=object()))
    )

    resp = await personas_routes.list_persona_memories(
        "p1",
        request,  # type: ignore[arg-type]
        AuthenticatedUser(id="u1", email=None),
    )

    by_id = {item.id: item for item in resp.items}
    assert resp.available is True
    assert resp.total == len(rows)
    assert (by_id["chat"].conversation_id, by_id["chat"].interaction_kind) == (
        "conv_1",
        "conversation",
    )
    assert by_id["run"].conversation_id is None
    assert (by_id["run"].interaction_id, by_id["run"].interaction_kind) == ("run_7", "agentic_run")
    assert by_id["task"].conversation_id is None
    assert (by_id["task"].interaction_id, by_id["task"].interaction_kind) == ("task_9", "task")
    assert by_id["lookalike"].conversation_id is None
    assert by_id["gist"].conversation_id == "conv_only"
    # The route passes its own persona id: p1's list shows where p1 learned it, not p2's chat.
    assert by_id["mixed"].conversation_id is None
    assert (by_id["mixed"].interaction_id, by_id["mixed"].interaction_kind) == (
        "run_mine",
        "agentic_run",
    )
