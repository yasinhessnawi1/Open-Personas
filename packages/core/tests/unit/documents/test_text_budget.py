"""How much of one document is read, and how much of it is indexed.

A document past the limit on text is refused (R9-401): what a person reads is then never a
silent part of it. What is accepted is indexed whole.
"""

from __future__ import annotations

import zlib
from typing import TYPE_CHECKING

import pytest
from persona.documents import ingest as ingest_module
from persona.documents.chunker import DEFAULT_CHUNK_SIZE_TOKENS
from persona.documents.errors import DocumentTooLongError
from persona.documents.ingest import (
    MAX_DOCUMENT_CHUNKS,
    MAX_DOCUMENT_TOKENS,
    IngestStrategy,
    decide_strategy,
    ingest_document,
)
from persona.documents.parsers import MAX_DOCUMENT_SECTIONS, ParseResult
from persona.schema.documents import DocumentSection

from tests.unit.documents._bounded_parse import bounded_parse

if TYPE_CHECKING:
    from pathlib import Path


def _shared_stream_pdf(path: Path, *, pages: int, text: bytes) -> Path:
    """The reviewer's text bomb: ``pages`` pages that all draw one content stream."""
    stream = zlib.compress(b"BT /F1 12 Tf 10 10 Td (" + text + b") Tj ET", 9)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    kids = []
    for _ in range(pages):
        kids.append(len(objects) + 1)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents 4 0 R >>"
        )
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % kid for kid in kids),
        pages,
    )
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    path.write_bytes(bytes(out))
    return path


_LOREM = b"lorem ipsum dolor sit amet "


def test_the_reviewers_text_bomb_is_refused(tmp_path: Path) -> None:
    """textbomb_60p_1MB.pdf: 12 KB of file, 60 million characters.

    In a memory-limited child, so a parser that reads all of it first fails this test only.
    """
    text = _LOREM * (1_000_000 // len(_LOREM))
    bomb = _shared_stream_pdf(tmp_path / "textbomb_60p_1MB.pdf", pages=60, text=text)
    assert bomb.stat().st_size < 20_000, "precondition: a tiny file"
    with pytest.raises(DocumentTooLongError) as caught:
        bounded_parse(bomb)
    assert caught.value.context["reason"] == "text"


class _Store:
    def __init__(self) -> None:
        self.written: list[object] = []

    def write(self, _conversation_id: str, chunks: list[object]) -> None:
        self.written.extend(chunks)


def _ingest(sections: int) -> tuple[object, _Store]:
    store = _Store()
    parse = ParseResult(
        sections=tuple(
            DocumentSection(text=f"Paragraph {i} of the lease.") for i in range(sections)
        )
    )
    result = ingest_document(
        parse_result=parse,
        conversation_id="c",
        doc_ref="d",
        title="t",
        document_format="txt",
        document_store=store,  # type: ignore[arg-type]
        threshold_tokens=1,
    )
    return result, store


def test_a_document_at_the_chunk_cap_writes_every_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest_module, "MAX_DOCUMENT_CHUNKS", 5)
    result, store = _ingest(5)
    assert result.strategy == IngestStrategy.RETRIEVAL  # type: ignore[attr-defined]
    assert result.chunk_count == 5  # type: ignore[attr-defined]
    assert result.chunks_truncated is False  # type: ignore[attr-defined]
    assert len(store.written) == 5


def test_a_document_one_chunk_past_the_cap_is_cut_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ingest_module, "MAX_DOCUMENT_CHUNKS", 5)
    result, store = _ingest(6)
    assert result.chunk_count == 5  # type: ignore[attr-defined]
    assert result.chunks_truncated is True  # type: ignore[attr-defined]
    assert len(store.written) == 5


def test_nothing_that_is_accepted_is_cut() -> None:
    """The most chunks an accepted document can make: one per section, and one for each
    window of tokens, which moves on by at least five eighths of its size."""
    windows = MAX_DOCUMENT_TOKENS // (DEFAULT_CHUNK_SIZE_TOKENS * 5 // 8)
    assert MAX_DOCUMENT_SECTIONS + windows < MAX_DOCUMENT_CHUNKS


def test_the_upload_decision_refuses_what_ingesting_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ingest_module, "MAX_DOCUMENT_TOKENS", 20)
    at_most = ParseResult(sections=(DocumentSection(text=" word" * 20),))
    past = ParseResult(sections=(DocumentSection(text=" word" * 21),))
    accepted = decide_strategy(at_most, doc_ref="d", threshold_tokens=1)
    assert (accepted.strategy, accepted.token_count) == (IngestStrategy.RETRIEVAL, 20)
    with pytest.raises(DocumentTooLongError):
        decide_strategy(past, doc_ref="d", threshold_tokens=1)
