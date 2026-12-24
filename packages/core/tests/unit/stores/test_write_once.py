"""``EpisodicStore.write_once``: the first write of a set of chunks wins, whole."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from persona.audit import MemoryAuditLogger
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores import EpisodicStore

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
