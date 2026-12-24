"""``EpisodicStore.write_once``: the first write of a set of chunks wins, whole."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from persona.audit import MemoryAuditLogger
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores import EpisodicStore
from persona.stores.connector_chunks import (
    CLAUDE_CONNECTOR_CHUNK_SOURCE,
    CLAUDE_CONNECTOR_FACT_SOURCE,
)
from persona.stores.postgres import EMBEDDING_DIM, PostgresBackend
from sqlalchemy.dialects import postgresql

_NOW = datetime(2026, 12, 1, tzinfo=UTC)


class _Backend:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}

    def insert_once(self, *, persona_id: str, store_kind: str, chunks: list[PersonaChunk]) -> bool:
        assert (persona_id, store_kind) == ("p", "episodic")
        if chunks[0].id in self.rows:
            return False
        self.rows |= {c.id: c.text for c in chunks}
        return True


def _chunk(chunk_id: str, text: str, source: WriteSource | None) -> PersonaChunk:
    provenance = source and ChunkProvenance(
        source=source, logical_id=chunk_id, version=1, written_at=_NOW, written_by="test"
    )
    return PersonaChunk(id=chunk_id, text=text, created_at=_NOW, provenance=provenance)


def _store(backend: Any) -> tuple[EpisodicStore, MemoryAuditLogger]:  # noqa: ANN401
    audit = MemoryAuditLogger()
    return EpisodicStore(backend=backend, audit_logger=audit), audit


def test_the_second_write_changes_nothing_and_is_not_audited() -> None:
    backend = _Backend()
    store, audit = _store(backend)
    turn = _chunk("t", "turn", WriteSource.SYSTEM)
    fact = _chunk("t_0", "fact", WriteSource.PERSONA_SELF)

    assert store.write_once("p", [turn, fact]) is True
    assert [(e.source, e.chunk_ids) for e in audit.events] == [
        (WriteSource.SYSTEM, ["t"]),
        (WriteSource.PERSONA_SELF, ["t_0"]),
    ]

    changed = _chunk("t", "something else", WriteSource.SYSTEM)
    assert store.write_once("p", [changed, _chunk("t_1", "new", WriteSource.SYSTEM)]) is False
    assert backend.rows == {"t": "turn", "t_0": "fact"}
    assert len(audit.events) == 2  # noqa: PLR2004


def test_nothing_to_write_is_not_a_write() -> None:
    store, audit = _store(_Backend())
    assert store.write_once("p", []) is False
    assert not audit.events


def test_a_chunk_without_provenance_is_a_caller_error() -> None:
    store, _ = _store(_Backend())
    with pytest.raises(ValueError, match="provenance"):
        store.write_once("p", [_chunk("t", "turn", None)])


def test_a_backend_that_cannot_write_once_says_so() -> None:
    store, _ = _store(object())
    with pytest.raises(NotImplementedError):
        store.write_once("p", [_chunk("t", "turn", WriteSource.SYSTEM)])


# --- the Postgres claim, without Postgres ------------------------------------------------------


class _Embedder:
    model_name = "unit"
    dimension = EMBEDDING_DIM

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * EMBEDDING_DIM for _ in texts]


class _Engine:
    """One connection. An insert's ``rowcount`` is -1, as SQLAlchemy with psycopg really gives."""

    def __init__(self, *, taken: bool) -> None:
        self.taken = taken
        self.statements: list[str] = []
        self.sent: list[Any] = []

    def begin(self) -> _Engine:
        return self

    def __enter__(self) -> _Engine:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, stmt: Any, rows: Any) -> Any:  # noqa: ANN401
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        self.sent.append(rows)
        row = None if self.taken else ("t",)
        return SimpleNamespace(rowcount=-1, first=lambda: row)


def _insert_once(engine: _Engine) -> bool:
    chunks = [_chunk(i, "x", WriteSource.SYSTEM) for i in ("t", "t_0", "t_1")]
    return PostgresBackend(engine=engine, embedder=_Embedder()).insert_once(  # type: ignore[arg-type]
        persona_id="p", store_kind="episodic", chunks=chunks
    )


def test_a_free_id_is_claimed_and_the_rest_follows() -> None:
    engine = _Engine(taken=False)
    assert _insert_once(engine) is True
    claim, rest = engine.statements
    assert "ON CONFLICT (id) DO NOTHING RETURNING" in claim
    # A clash after the claim must fail the whole write, not be skipped.
    assert "ON CONFLICT" not in rest
    assert [row["id"] for row in engine.sent[1]] == ["t_0", "t_1"]


def test_a_taken_id_writes_nothing_more() -> None:
    engine = _Engine(taken=True)
    assert _insert_once(engine) is False
    assert len(engine.statements) == 1


def test_facts_take_no_place_among_the_newest_memories() -> None:
    asked: list[dict[str, Any]] = []

    class _Filtering:
        def recent_by_source(self, **kwargs: Any) -> list[PersonaChunk]:  # noqa: ANN401
            asked.append(kwargs)
            return []

    store, _ = _store(_Filtering())
    store.recent("p", 5)
    (ask,) = asked
    assert ask["exclude"] is True
    assert ask["limit"] == 5  # noqa: PLR2004
    assert CLAUDE_CONNECTOR_FACT_SOURCE in ask["sources"]
    assert CLAUDE_CONNECTOR_CHUNK_SOURCE not in ask["sources"]
