"""A search returns every match when it was asked for more than there are.

Chroma's index is approximate: about one search in 300 over five rows skipped one of them. The
real store is used here, with an index that always skips.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona.schema.chunks import PersonaChunk
from persona.stores.chroma import ChromaBackend

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

_VECTORS = {"q": [1.0, 0.0], "near": [1.0, 0.1], "middle": [1.0, 1.0], "far": [0.0, 1.0]}


class _Embedder:
    model_name = "test"
    dimension = 2

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        return [_VECTORS[t] for t in texts]


class _Skipping:
    """A real collection whose search leaves one row out."""

    def __init__(self, real: Any, skipped: str) -> None:  # noqa: ANN401
        self._real = real
        self._skipped = skipped

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._real, name)

    def query(self, **kwargs: Any) -> Any:  # noqa: ANN401
        raw = self._real.query(**kwargs)
        keep = [n for n, i in enumerate(raw["ids"][0]) if i != self._skipped]
        fields = ("ids", "documents", "metadatas", "distances")
        return {f: [[raw[f][0][n] for n in keep]] for f in fields}


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[ChromaBackend]:
    made = ChromaBackend(persist_path=tmp_path, embedder=_Embedder())
    chunks = [
        PersonaChunk(id=t, text=t, created_at=datetime.now(UTC), metadata={"side": side})
        for t, side in (("near", "a"), ("middle", "a"), ("far", "b"))
    ]
    made.upsert(persona_id="p", store_kind="episodic", chunks=chunks)
    yield made
    made.close()


def _search(backend: ChromaBackend, top_k: int, **where: str) -> list[tuple[str, float]]:
    found = backend.query(
        persona_id="p", store_kind="episodic", text="q", top_k=top_k, where=where or None
    )
    return [(c.id, round(c.distance or 0.0, 5)) for c in found]


@pytest.mark.parametrize("skipped", ["near", "middle", "far"])
def test_a_row_the_index_skips_is_found_and_in_its_place(
    backend: ChromaBackend, monkeypatch: pytest.MonkeyPatch, skipped: str
) -> None:
    everything, one_side = _search(backend, 10), _search(backend, 10, side="a")
    assert [i for i, _ in everything] == ["near", "middle", "far"]
    assert [i for i, _ in one_side] == ["near", "middle"]

    real = backend._collection
    monkeypatch.setattr(backend, "_collection", lambda *a: _Skipping(real(*a), skipped))
    assert _search(backend, 10) == everything
    assert _search(backend, 10, side="a") == one_side


def test_a_full_answer_reads_nothing_more(
    backend: ChromaBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_: Any) -> None:  # noqa: ANN401
        pytest.fail("the search was already complete")

    monkeypatch.setattr("persona.stores.chroma._skipped_by_the_index", never)
    assert [i for i, _ in _search(backend, 2)] == ["near", "middle"]
