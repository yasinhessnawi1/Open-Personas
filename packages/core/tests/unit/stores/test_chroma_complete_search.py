"""A search returns every match when it was asked for more than there are.

Chroma's index is approximate: about one search in 300 over five rows skipped one of them. The
real store is used here, with an index that always skips.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores.chroma import ChromaBackend, _cosine_distance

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
    """A real collection whose search leaves rows out."""

    def __init__(self, real: Any, *skipped: str) -> None:  # noqa: ANN401
        self._real = real
        self._skipped = skipped

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._real, name)

    def query(self, **kwargs: Any) -> Any:  # noqa: ANN401
        raw = self._real.query(**kwargs)
        keep = [n for n, i in enumerate(raw["ids"][0]) if i not in self._skipped]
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


def test_two_skipped_rows_come_back_and_no_more_than_asked(
    backend: ChromaBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = backend._collection
    monkeypatch.setattr(backend, "_collection", lambda *a: _Skipping(real(*a), "near", "middle"))
    assert [i for i, _ in _search(backend, 10)] == ["near", "middle", "far"]
    assert [i for i, _ in _search(backend, 2)] == ["near", "middle"]


def test_a_row_read_directly_is_the_whole_row(
    backend: ChromaBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The stores above drop a replaced version by what stands here, so it may not get lost.
    old = PersonaChunk(
        id="old",
        text="middle",
        created_at=datetime.now(UTC),
        metadata={"side": "c"},
        provenance=ChunkProvenance(
            source=WriteSource.PERSONA_SELF,
            logical_id="fact",
            version=1,
            written_at=datetime.now(UTC),
            superseded_by="new",
        ),
    )
    backend.upsert(persona_id="p", store_kind="episodic", chunks=[old])

    def search() -> list[PersonaChunk]:
        found = backend.query(persona_id="p", store_kind="episodic", text="q", top_k=10)
        return [c.model_copy(update={"distance": round(c.distance or 0.0, 5)}) for c in found]

    everything = {c.id: c for c in search()}
    assert everything["old"].provenance is not None
    real = backend._collection
    monkeypatch.setattr(backend, "_collection", lambda *a: _Skipping(real(*a), "old", "near"))
    assert {c.id: c for c in search()} == everything


_OTHER_PROCESS = """
import sys
import chromadb
[made] = chromadb.PersistentClient(path=sys.argv[1]).list_collections()
now = "2026-01-01T00:00:00+00:00"
if sys.argv[2] == "write":
    made.upsert(ids=["theirs"], documents=["middle"], embeddings=[[1.0, 1.0]],
                metadatas=[{"content_hash": "", "created_at": now, "side": "a"}])
else:
    made.delete(ids=["near"])
"""


def _other_process(path: Path, what: str) -> None:
    """The connectors can run as their own process on the same folder."""
    command = [sys.executable, "-c", _OTHER_PROCESS, str(path), what]
    subprocess.run(command, check=True, timeout=120)  # noqa: S603


def test_rows_another_process_wrote_are_found_and_break_nothing(
    backend: ChromaBackend, tmp_path: Path
) -> None:
    before = _search(backend, 10)
    _other_process(tmp_path, "write")
    after = _search(backend, 10)
    assert set(after) == {*before, ("theirs", dict(before)["middle"])}
    assert [d for _, d in after] == sorted(d for _, d in after)


def test_a_row_another_process_deleted_is_gone_and_breaks_nothing(
    backend: ChromaBackend, tmp_path: Path
) -> None:
    before = _search(backend, 10)
    _other_process(tmp_path, "delete")
    assert _search(backend, 10) == [row for row in before if row[0] != "near"]


def test_a_full_answer_reads_nothing_more(
    backend: ChromaBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_: Any) -> None:  # noqa: ANN401
        pytest.fail("the search was already complete")

    monkeypatch.setattr(ChromaBackend, "_skipped_by_the_index", never)
    assert [i for i, _ in _search(backend, 2)] == ["near", "middle"]
    # Asked for more than one search may bring, the answer is full at that limit.
    monkeypatch.setattr("persona.stores.chroma.CHROMA_QUERY_BATCH_CAP", 2)
    assert [i for i, _ in _search(backend, 3)] == ["near", "middle"]


def test_a_vector_without_a_direction_is_near_to_nothing() -> None:
    assert _cosine_distance([0.0, 0.0], [1.0, 0.0]) == 1.0
