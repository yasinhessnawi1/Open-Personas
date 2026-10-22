"""Spec FV0 T11: an edited document's directory becomes its new head's.

``document_service.rewrite_after_edit`` on the real local storage backend: the working
copy, the text, the scanned pages (U4: invalidated), the index and the ``.meta.json``. The
real index path, Postgres and the races are in
``integration/test_document_edit_index.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from persona.documents.chunker import DocumentSection
from persona.documents.ingest import IngestStrategy
from persona.documents.parsers import ParseResult
from persona.schema.chunks import PersonaChunk
from persona.schema.content import ImageContent
from persona.schema.documents import DocumentChunk
from persona.stores.chroma import _chroma_where
from persona_api.services import document_service
from persona_api.services.document_service import DocumentRef, IndexProgress
from persona_api.storage import LocalFileStorage

if TYPE_CHECKING:
    from pathlib import Path

OWNER, PERSONA, CONV = "owner", "persona", "conv"
PREFIX = f"{OWNER}/{PERSONA}/conversations/{CONV}/documents"


class _Chunks:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, str]] = []

    def delete_document(self, conversation_id: str, doc_ref: str) -> None:
        self.deleted.append((conversation_id, doc_ref))


def _document(storage: LocalFileStorage, **values: Any) -> str:  # noqa: ANN401
    """A stored document ``scan-0123abcd.pdf``; returns its original's key."""
    key = f"{PREFIX}/scan-0123abcd.pdf"
    storage.put(key, b"%PDF-1.7 old")
    ref = DocumentRef.model_validate(
        {
            "doc_ref": "scan-0123abcd",
            "filename": "scan.pdf",
            "title": "scan.pdf",
            "format": "pdf",
            "workspace_path": key,
            "token_count": 0,
            "index_state": "not_needed",
            **values,
        }
    )
    storage.put(f"{key}.meta.json", ref.model_dump_json().encode())
    return key


def _rewrite(storage: LocalFileStorage, chunks: _Chunks, result: ParseResult | None) -> Any:  # noqa: ANN401
    return document_service.rewrite_after_edit(
        file_storage=storage,
        document_store=chunks,  # type: ignore[arg-type]
        owner_id=OWNER,
        persona_id=PERSONA,
        conversation_id=CONV,
        doc_ref="scan-0123abcd",
        file_id="f1",
        file_version=2,
        file_bytes=b"%PDF-1.7 new",
        media_type="application/pdf",
        parse_result=result,
    )


def test_an_edit_invalidates_a_scanned_documents_pages(tmp_path: Path) -> None:
    """U4: the pages of the old version are removed, never shown stale."""
    storage = LocalFileStorage(tmp_path)
    pages = tuple(
        ImageContent(
            workspace_path=f"{PREFIX}/scan-0123abcd.page-{n:04d}.png", media_type="image/png"
        )
        for n in (1, 2)
    )
    for page in pages:
        storage.put(page.workspace_path, b"\x89PNG old page")
    storage.put(f"{PREFIX}/scan-0123abcd0.page-0001.png", b"another document's page")
    key = _document(storage, strategy="vision_handoff", images=[p.model_dump() for p in pages])

    new, _ = _rewrite(
        storage, _Chunks(), ParseResult(sections=(), needs_vision_handoff=True, page_count=2)
    )

    assert (new.strategy, new.images, new.file_id, new.file_version) == (
        IngestStrategy.VISION_HANDOFF,
        (),
        "f1",
        2,
    )
    left = sorted(obj.key.rsplit("/", 1)[1] for obj in storage.list(PREFIX))
    assert left == [
        "scan-0123abcd.pdf",
        "scan-0123abcd.pdf.meta.json",
        "scan-0123abcd0.page-0001.png",
    ]
    assert storage.get(key) == b"%PDF-1.7 new"
    stored = DocumentRef.model_validate_json(storage.get(f"{key}.meta.json"))
    assert stored == new
    assert document_service.document_note(stored) == (
        '"scan.pdf" is a scanned document whose pages are images you cannot see here.'
    )


def test_a_retrieval_document_edited_into_a_whole_one_stops_indexing(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path)
    key = _document(storage, strategy="retrieval", index_state="ready", chunks_indexed=9)
    document_service.write_index_progress(
        storage, key, IndexProgress(state="ready", chunks_indexed=9)
    )
    chunks = _Chunks()

    new, written = _rewrite(
        storage, chunks, ParseResult(sections=(DocumentSection(text="Short now."),))
    )

    assert (new.strategy, new.index_state, new.chunks_indexed, new.chunks_total) == (
        IngestStrategy.WHOLE_INJECT,
        "not_needed",
        None,
        None,
    )
    assert chunks.deleted == [(CONV, "scan-0123abcd")]  # the old version's chunks
    assert not storage.exists(f"{key}.index.json")
    assert document_service.load_stored_sections(storage, key) == (
        DocumentSection(text="Short now."),
    )
    assert written == [key, f"{key}.text.json", f"{key}.meta.json"]


def test_with_no_text_back_the_old_text_is_not_kept(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path)
    key = _document(storage, strategy="whole_inject", text_stored=True)
    storage.put(f"{key}.text.json", b'{"version": 2, "sections": [{"text": "old"}]}')

    new, _ = _rewrite(storage, _Chunks(), None)

    assert not new.text_stored
    assert not storage.exists(f"{key}.text.json")


def test_a_deleted_document_is_not_rewritten(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path)
    assert _rewrite(storage, _Chunks(), None) is None
    assert list(storage.list(PREFIX)) == []


def test_a_chunk_carries_its_file_version_through_storage() -> None:
    chunk = DocumentChunk(
        id="c::document::d::0000",
        text="t",
        doc_ref="d",
        format="txt",
        title="t",
        created_at=datetime.now(UTC),
        file_version=3,
    )
    stored = chunk.to_persona_chunk()
    assert stored.metadata["file_version"] == "3"
    assert DocumentChunk.from_persona_chunk(stored).file_version == 3
    unversioned = PersonaChunk(
        id="x",
        text="t",
        metadata={"doc_ref": "d", "format": "f", "title": "t"},
        created_at=datetime.now(UTC),
    )
    assert DocumentChunk.from_persona_chunk(unversioned).file_version is None


def test_chroma_takes_several_equality_keys_as_one_and() -> None:
    assert _chroma_where({"doc_ref": "d"}) == {"doc_ref": "d"}
    assert _chroma_where({"doc_ref": "d", "file_version": "2"}) == {
        "$and": [{"doc_ref": "d"}, {"file_version": "2"}]
    }
    already = {"$or": [{"a": 1}, {"b": 2}]}
    assert _chroma_where(already) == already
