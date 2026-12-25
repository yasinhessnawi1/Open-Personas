"""Turns saved through the Claude connector in the episodic browser (no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from persona.audit import MemoryAuditLogger
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores.connector_chunks import CLAUDE_CONNECTOR_CHUNK_SOURCE
from persona_api.services import memory_service
from persona_api.services.claude_connector_service import fact_ids, turn_id_of

_NOW = datetime(2026, 12, 1, tzinfo=UTC)
_TURN = "p1::episodic::claude_" + "a" * 32
_OLDER = "p1::episodic::claude_" + "b" * 32


def _chunk(
    chunk_id: str, text: str, *, days_ago: int = 0, members: tuple[str, ...] = ()
) -> PersonaChunk:
    at = _NOW - timedelta(days=days_ago)
    return PersonaChunk(
        id=chunk_id,
        text=text,
        created_at=at,
        member_ids=members,
        distance=0.0,
        provenance=ChunkProvenance(
            source=WriteSource.SYSTEM, logical_id=chunk_id, version=1, written_at=at
        ),
    )


class _Backend:
    """Just the reads the browser makes."""

    def __init__(self, *saved: PersonaChunk) -> None:
        self.saved = list(saved)
        self.gist = _chunk("g1", "gist", days_ago=1, members=("m1",))

    def get_all(self, *, store_kind: str, **_: object) -> list[PersonaChunk]:
        return [self.gist] if store_kind == "episodic_gist" else []

    def recent_by_source(self, *, sources: set[str], limit: int, **_: object) -> list[PersonaChunk]:
        turns = CLAUDE_CONNECTOR_CHUNK_SOURCE in sources
        return [c for c in self.saved if (turn_id_of(c.id) == c.id) == turns][:limit]

    def get_by_ids(self, *, ids: list[str], **_: object) -> list[PersonaChunk]:
        return [c for c in self.saved if c.id in ids]

    def query(self, *, store_kind: str, **_: object) -> list[PersonaChunk]:
        return [_chunk("m1", "raw"), *self.saved] if store_kind == "episodic" else []


@pytest.fixture
def backend() -> _Backend:
    facts = fact_ids(_TURN)
    return _Backend(
        _chunk(facts[1], "second fact"),
        _chunk(facts[0], "first fact"),
        _chunk(_TURN, "the turn"),
        _chunk(_OLDER, "older turn", days_ago=2),
    )


def _window(backend: _Backend, q: str | None = None) -> list[tuple[str, list[str], str | None]]:
    found = memory_service.episodic_window(backend, MemoryAuditLogger(), "p1", q=q)  # type: ignore[arg-type]
    return [(e.text, e.member_ids, e.source) for e in found.gists]


def test_saved_turns_stand_among_the_gists_with_their_facts(backend: _Backend) -> None:
    assert _window(backend) == [
        ("the turn", fact_ids(_TURN)[:2], "claude_connector"),
        ("gist", ["m1"], None),
        ("older turn", [], "claude_connector"),
    ]


def test_a_search_hit_on_a_turn_or_a_fact_leads_to_the_turn_once(backend: _Backend) -> None:
    assert sorted(text for text, _, _ in _window(backend, "q")) == [
        "gist",
        "older turn",
        "the turn",
    ]


def test_the_facts_are_the_turns_members_in_order(backend: _Backend) -> None:
    found = memory_service.episodic_members(backend, MemoryAuditLogger(), "p1", _TURN)  # type: ignore[arg-type]
    assert [m.text for m in found.members] == ["first fact", "second fact"]


def test_facts_do_not_push_turns_out_of_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_service, "_CONNECTOR_WINDOW", 2)
    turns = [f"p1::episodic::claude_{n:032x}" for n in range(3)]
    # The middle turn has no facts, so the room for facts reaches those of the third.
    saved = [_chunk(f, "fact", days_ago=n + 2) for n in (0, 2) for f in fact_ids(turns[n])]
    saved += [_chunk(t, f"turn {n}", days_ago=n + 2) for n, t in enumerate(turns)]
    # The third turn is past the window, and none of its facts stands in for it.
    assert _window(_Backend(*saved)) == [
        ("gist", ["m1"], None),
        ("turn 0", fact_ids(turns[0]), "claude_connector"),
        ("turn 1", [], "claude_connector"),
    ]
