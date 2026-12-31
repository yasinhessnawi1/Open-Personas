"""A read that never looks at a vector can ask for the rows without it (R9-208).

``memory_chunks.embedding`` is 384 floats a row. ``get_all`` selected it on every call, and
``PostgresBackend._row_to_chunk`` then threw it away, because :class:`PersonaChunk` has no field
to put it in. Measured on 3,000 real rows, the same read was 216 ms with the column and 7 ms
without. ``include_embeddings=False`` leaves the column out of the SELECT.

It is safe for any caller, not only the ones switched here, for two reasons this file pins:
the record a caller gets back is the same object either way (there was never a vector on it),
and no write path takes a vector from a record (``upsert`` embeds the text again), so a row
read without its vector and saved again cannot lose it.

The default stays ``True`` so nothing changes for a caller that does not ask.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona.audit import MemoryAuditLogger
from persona.registry import PersonaRegistry
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.schema.documents import DOCUMENT_STORE_KIND, DocumentChunk, make_document_chunk_id
from persona.schema.persona import Persona
from persona.stores import postgres as pg
from persona.stores.backend import Backend
from persona.stores.base import TypedStore
from persona.stores.document_store import DocumentStore
from persona.stores.embedder import HashEmbedder
from persona.stores.episodic import EpisodicStore
from persona.stores.identity import IdentityStore
from persona.stores.protocol import MemoryStore
from persona.stores.pyramid import GIST_KIND, EpisodicPyramid
from persona.stores.self_facts import SelfFactsStore
from persona.stores.worldview import WorldviewStore
from pgvector.sqlalchemy import Vector
from tests.unit.stores.test_versioned_store_integrity import _IdKeyedBackend

if TYPE_CHECKING:
    from sqlalchemy.sql import Select

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
_PERSONA = "p1"
_CONV = "conv-1"
_KIND = "self_facts"
_LOGICAL = "p1::self_facts::0000"


# --- the recording fakes ------------------------------------------------------------------


class _AskingBackend(_IdKeyedBackend):
    """The id keyed fake, remembering what each ``get_all`` asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[tuple[str, bool]] = []

    def get_all(
        self, *, persona_id: str, store_kind: str, include_embeddings: bool = True
    ) -> list[PersonaChunk]:
        self.asked.append((store_kind, include_embeddings))
        return super().get_all(persona_id=persona_id, store_kind=store_kind)

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[PersonaChunk]:
        """The parent's, reading its rows directly so a write's chain read is not a ``get_all``."""
        wanted = set(logical_ids)
        return [
            c
            for c in self._bucket(persona_id, store_kind).values()
            if (c.provenance.logical_id if c.provenance is not None else c.id) in wanted
        ]


class _Rows:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _Rows:
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _Conn:
    """Answers a SELECT with the stored row, cut down to the columns the SELECT named."""

    def __init__(self, engine: _Engine) -> None:
        self._engine = engine

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, statement: Select[Any]) -> _Rows:
        self._engine.statements.append(statement)
        named = {c.name for c in statement.selected_columns}
        return _Rows([{k: v for k, v in self._engine.row.items() if k in named}])


class _Engine:
    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.statements: list[Select[Any]] = []

    def connect(self) -> _Conn:
        return _Conn(self)


def _stored_row() -> dict[str, Any]:
    """One ``memory_chunks`` row as Postgres hands it back, vector and all."""
    chunk = _v(1, superseded_by=None)
    row = pg.PostgresBackend(engine=None, embedder=HashEmbedder())._chunk_to_row(  # type: ignore[arg-type]  # noqa: SLF001
        _PERSONA, _KIND, chunk, [0.5] * pg.EMBEDDING_DIM
    )
    row.update(strength=1, last_recalled_at=None, fidelity_band=0, pinned=False, member_ids=None)
    return row


def _postgres(row: dict[str, Any]) -> tuple[pg.PostgresBackend, _Engine]:
    engine = _Engine(row)
    return pg.PostgresBackend(engine=engine, embedder=HashEmbedder()), engine  # type: ignore[arg-type]


def _v(version: int, *, superseded_by: str | None, chunk_id: str | None = None) -> PersonaChunk:
    return PersonaChunk(
        id=chunk_id or (_LOGICAL if version == 1 else f"{_LOGICAL}::v{version:04d}"),
        text=f"version {version}",
        created_at=_NOW,
        provenance=ChunkProvenance(
            source=WriteSource.USER,
            logical_id=_LOGICAL,
            version=version,
            superseded_by=superseded_by,
            written_at=_NOW,
        ),
    )


def _selected(statement: Select[Any]) -> set[str]:
    return {c.name for c in statement.selected_columns}


_ALL_COLUMNS = {c.name for c in pg._memory_chunks.c}  # noqa: SLF001
_VECTOR_COLUMNS = {
    c.name
    for c in pg._memory_chunks.c  # noqa: SLF001
    if isinstance(c.type, Vector)
}


# --- the Postgres transport ---------------------------------------------------------------


def test_the_default_still_selects_the_embedding() -> None:
    backend, engine = _postgres(_stored_row())

    backend.get_all(persona_id=_PERSONA, store_kind=_KIND)

    (statement,) = engine.statements
    # The wide vector is compared in the database and never read (R9-504).
    assert _selected(statement) == _ALL_COLUMNS - {"embedding_wide"}
    assert "embedding" in _selected(statement)


def test_without_embeddings_postgres_selects_no_vector_column() -> None:
    backend, engine = _postgres(_stored_row())

    backend.get_all(persona_id=_PERSONA, store_kind=_KIND, include_embeddings=False)

    (statement,) = engine.statements
    assert {"embedding", "embedding_wide"} == _VECTOR_COLUMNS, (
        "a new vector column must be left out here too"
    )
    assert _selected(statement) == _ALL_COLUMNS - _VECTOR_COLUMNS


def test_without_embeddings_postgres_returns_the_same_records() -> None:
    """The record never carried the vector, so leaving it in the database changes nothing."""
    backend, _ = _postgres(_stored_row())

    with_vectors = backend.get_all(persona_id=_PERSONA, store_kind=_KIND)
    without = backend.get_all(persona_id=_PERSONA, store_kind=_KIND, include_embeddings=False)

    assert without == with_vectors
    assert without == [_v(1, superseded_by=None)]


def test_without_embeddings_postgres_keeps_the_persona_and_kind_filter() -> None:
    backend, engine = _postgres(_stored_row())

    backend.get_all(persona_id=_PERSONA, store_kind=_KIND, include_embeddings=False)

    where = str(engine.statements[0].whereclause)
    assert "memory_chunks.persona_id = " in where
    assert "memory_chunks.kind = " in where


# --- every implementation takes the argument ----------------------------------------------


def _chroma_backend() -> type:
    from persona.stores.chroma import ChromaBackend  # noqa: PLC0415 - optional dependency

    return ChromaBackend


@pytest.mark.parametrize(
    "owner",
    [Backend, MemoryStore, pg.PostgresBackend, TypedStore, SelfFactsStore, "chroma"],
    ids=["Backend", "MemoryStore", "PostgresBackend", "TypedStore", "SelfFactsStore", "Chroma"],
)
def test_every_get_all_takes_include_embeddings_and_defaults_to_true(owner: object) -> None:
    if owner == "chroma":
        pytest.importorskip("chromadb")
        owner = _chroma_backend()
    parameter = inspect.signature(owner.get_all).parameters["include_embeddings"]  # type: ignore[attr-defined]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is True


def test_chroma_answers_the_same_without_embeddings(tmp_path: Path) -> None:
    """Chroma never returned vectors from ``get_all``; it accepts the flag and changes nothing."""
    pytest.importorskip("chromadb")
    backend = _chroma_backend()(persist_path=tmp_path / "chroma", embedder=HashEmbedder())
    backend.upsert(persona_id=_PERSONA, store_kind=_KIND, chunks=[_v(1, superseded_by=None)])

    with_vectors = backend.get_all(persona_id=_PERSONA, store_kind=_KIND)
    without = backend.get_all(persona_id=_PERSONA, store_kind=_KIND, include_embeddings=False)

    assert [c.id for c in without] == [c.id for c in with_vectors] == [_LOGICAL]
    assert without[0].text == with_vectors[0].text


# --- the typed store ----------------------------------------------------------------------


def _self_facts(backend: _AskingBackend) -> SelfFactsStore:
    return SelfFactsStore(backend=backend, audit_logger=MemoryAuditLogger())


def _seed_chain(backend: _AskingBackend) -> None:
    backend.upsert(
        persona_id=_PERSONA,
        store_kind=_KIND,
        chunks=[_v(1, superseded_by=f"{_LOGICAL}::v0002"), _v(2, superseded_by=None)],
    )


def test_typed_get_all_passes_the_default_on() -> None:
    backend = _AskingBackend()
    _seed_chain(backend)

    current = _self_facts(backend).get_all(_PERSONA)

    assert [c.id for c in current] == [f"{_LOGICAL}::v0002"]
    assert backend.asked == [(_KIND, True)]


def test_typed_get_all_passes_without_embeddings_through() -> None:
    backend = _AskingBackend()
    _seed_chain(backend)

    current = _self_facts(backend).get_all(_PERSONA, include_embeddings=False)

    assert [c.id for c in current] == [f"{_LOGICAL}::v0002"]
    assert backend.asked == [(_KIND, False)]


def test_a_store_delete_counts_without_embeddings() -> None:
    backend = _AskingBackend()
    _seed_chain(backend)

    assert _self_facts(backend).delete(_PERSONA) == 2
    assert backend.asked == [(_KIND, False)]


def test_diagnose_reads_its_chains_without_embeddings() -> None:
    backend = _AskingBackend()
    _seed_chain(backend)

    diagnosis = _self_facts(backend).diagnose(_PERSONA)

    assert diagnosis.chains_checked == 1
    assert diagnosis.findings == ()
    assert backend.asked == [(_KIND, False)]


def test_repair_reads_its_chains_without_embeddings() -> None:
    """Repair moves pointers only (``relink``), so the vector is never needed or written."""
    backend = _AskingBackend()
    # The crash shape: version 1 points at a version 2 that never landed.
    backend.upsert(
        persona_id=_PERSONA,
        store_kind=_KIND,
        chunks=[_v(1, superseded_by=f"{_LOGICAL}::v0002")],
    )

    repaired = _self_facts(backend).repair(_PERSONA)

    assert repaired == 1
    (head,) = backend.get_all(persona_id=_PERSONA, store_kind=_KIND)
    assert head.provenance is not None
    assert head.provenance.superseded_by is None
    assert backend.asked[0] == (_KIND, False)
    assert backend.upsert_batches == [[_v(1, superseded_by=f"{_LOGICAL}::v0002")]]


# --- the document store -------------------------------------------------------------------


def _doc(doc_ref: str, index: int) -> DocumentChunk:
    return DocumentChunk(
        id=make_document_chunk_id(_CONV, doc_ref, index),
        text=f"page {index} of {doc_ref}",
        doc_ref=doc_ref,
        format="pdf",
        title=doc_ref,
        page=index + 1,
        created_at=_NOW,
    )


def _documents() -> tuple[DocumentStore, _AskingBackend]:
    backend = _AskingBackend()
    store = DocumentStore(backend=backend)  # type: ignore[arg-type]
    store.write(_CONV, [_doc("a.pdf", 0), _doc("a.pdf", 1), _doc("b.pdf", 0)])
    return store, backend


def test_document_listing_reads_without_embeddings() -> None:
    store, backend = _documents()

    listed = store.get_all(_CONV)

    expected = [("a.pdf", 0), ("a.pdf", 1), ("b.pdf", 0)]
    assert sorted(c.id for c in listed) == sorted(
        make_document_chunk_id(_CONV, ref, i) for ref, i in expected
    )
    assert backend.asked == [(DOCUMENT_STORE_KIND, False)]


def test_document_delete_counts_without_embeddings() -> None:
    store, backend = _documents()

    assert store.delete(_CONV) == 3
    assert backend.asked == [(DOCUMENT_STORE_KIND, False)]


def test_deleting_one_document_reads_without_embeddings() -> None:
    store, backend = _documents()

    store.delete_document(_CONV, "a.pdf")

    left = backend.get_all(persona_id=_CONV, store_kind=DOCUMENT_STORE_KIND)
    assert [c.id for c in left] == [make_document_chunk_id(_CONV, "b.pdf", 0)]
    assert backend.asked[0] == (DOCUMENT_STORE_KIND, False)


# --- the gist pyramid ---------------------------------------------------------------------


def _gist(gist_id: str, members: tuple[str, ...]) -> PersonaChunk:
    return PersonaChunk(
        id=gist_id, text=f"gist {gist_id}", created_at=_NOW, member_ids=members, band=1
    )


def _pyramid() -> tuple[EpisodicPyramid, _AskingBackend]:
    backend = _AskingBackend()
    backend.upsert(
        persona_id=_PERSONA,
        store_kind=GIST_KIND,
        chunks=[_gist("g1", ("e1", "e2")), _gist("g2", ("e3",))],
    )
    return EpisodicPyramid(backend=backend, audit_logger=MemoryAuditLogger()), backend  # type: ignore[arg-type]


def test_gists_are_read_without_embeddings() -> None:
    pyramid, backend = _pyramid()

    assert sorted(g.id for g in pyramid.gists(_PERSONA)) == ["g1", "g2"]
    assert backend.asked == [(GIST_KIND, False)]


def test_the_forget_cascade_reads_gists_without_embeddings() -> None:
    pyramid, backend = _pyramid()

    assert pyramid.remove_gists_for_members(_PERSONA, ["e3"]) == 1
    assert [g.id for g in backend.get_all(persona_id=_PERSONA, store_kind=GIST_KIND)] == ["g1"]
    assert backend.asked[0] == (GIST_KIND, False)


def test_dropping_every_gist_counts_without_embeddings() -> None:
    pyramid, backend = _pyramid()

    assert pyramid.delete_all(_PERSONA) == 2
    assert backend.asked == [(GIST_KIND, False)]


# --- the persona registry -----------------------------------------------------------------

_YAML = (
    Path(__file__).parents[2] / "fixtures" / "personas" / "valid" / "03_legal_assistant_full.yaml"
)


def test_a_persona_load_compares_with_the_store_without_embeddings() -> None:
    """The registry reads to skip what is already there; it writes from the persona, not the rows.

    A second load of the same persona finds every chunk in place and writes nothing, as before.
    """
    backend = _AskingBackend()
    audit = MemoryAuditLogger()
    stores = {
        "identity": IdentityStore(backend=backend, audit_logger=audit),
        "self_facts": SelfFactsStore(backend=backend, audit_logger=audit),
        "worldview": WorldviewStore(backend=backend, audit_logger=audit),
        "episodic": EpisodicStore(backend=backend, audit_logger=audit),
    }
    registry = PersonaRegistry(stores=stores, audit_logger=audit)  # type: ignore[arg-type]
    persona = Persona.from_yaml(_YAML).model_copy(update={"persona_id": _PERSONA})

    registry.load_persona(persona)
    written = len(backend.upsert_batches)
    registry.load_persona(persona)

    assert written > 0
    assert len(backend.upsert_batches) == written, "a second load of the same persona wrote"
    assert backend.asked, "the registry no longer reads the store"
    assert {flag for _, flag in backend.asked} == {False}
