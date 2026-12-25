"""A write to Chroma of more chunks than Chroma takes in one call."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.schema.chunks import PersonaChunk
from persona.stores.chroma import ChromaBackend
from persona.stores.embedder import HashEmbedder

if TYPE_CHECKING:
    from pathlib import Path


def test_it_is_written_in_as_many_calls_as_it_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("chromadb")
    backend = ChromaBackend(persist_path=tmp_path / "chroma", embedder=HashEmbedder())
    monkeypatch.setattr(backend._client, "get_max_batch_size", lambda: 2)  # noqa: SLF001
    collection = backend._collection("conv", "document")  # noqa: SLF001
    calls: list[list[str]] = []
    real_upsert = type(collection).upsert

    def _upsert(self: object, **rows: list[object]) -> None:
        calls.append([str(chunk_id) for chunk_id in rows["ids"]])
        real_upsert(self, **rows)

    monkeypatch.setattr(type(collection), "upsert", _upsert)
    texts = {f"c{n}": f"paragraph {n}" for n in range(5)}

    backend.upsert(
        persona_id="conv",
        store_kind="document",
        chunks=[
            PersonaChunk(id=chunk_id, text=text, created_at=datetime(2026, 12, 25, tzinfo=UTC))
            for chunk_id, text in texts.items()
        ],
    )

    assert calls == [["c0", "c1"], ["c2", "c3"], ["c4"]]
    stored = backend.get_all(persona_id="conv", store_kind="document")
    assert {chunk.id: chunk.text for chunk in stored} == texts
    [nearest] = backend.query(persona_id="conv", store_kind="document", text="paragraph 4", top_k=1)
    assert nearest.id == "c4"
    backend.close()
