"""FV0 T5a: the docx engine runs in the real worker, through the real pool.

An edit, a read and a render cross the pipe to a real worker, after T0's archive guard;
each refusal comes back as the contract's error.
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for
from persona.files.errors import (
    FileEditWouldDamageError,
    FileTooLargeError,
    UnsupportedFileOperationError,
)
from persona.files.limits import MAX_EDIT_BYTES_OFFICE
from persona.files.operations import FileEdit
from persona.files.reads import DocxRead
from persona.files.windows import ParagraphWindow
from persona_api.document_worker.pool import ProcessDocumentParser
from pydantic import TypeAdapter

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURES = Path(__file__).resolve().parents[4] / "core" / "tests" / "fixtures" / "docx"
_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _edit(*ops: dict[str, Any]) -> Any:  # noqa: ANN401
    return _EDIT.validate_python({"kind": "docx", "base_version": 1, "operations": list(ops)})


def _run_op(p: int, r: int, text: str) -> dict[str, Any]:
    return {"op": "replace_run_text", "paragraph": p, "run": r, "text": text}


def _run(work: Callable[[ProcessDocumentParser], Any]) -> Any:  # noqa: ANN401
    async def _go() -> Any:  # noqa: ANN401
        pool = ProcessDocumentParser(workers=1, spare_worker=False)
        try:
            return await work(pool)
        finally:
            await pool.aclose()

    return asyncio.run(_go())


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_an_edit_through_the_real_pool_is_the_engines_and_brings_back_the_text() -> None:
    data = _fixture("libreoffice_combined.docx")
    edit = _edit(_run_op(1, 1, "The lease runs twelve months, "))
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1", extract_text=True))
    assert outcome.changed
    assert outcome.data == engine_for("docx").apply(data, edit).data
    assert outcome.parse_result is not None
    assert "twelve months" in " ".join(s.text for s in outcome.parse_result.sections)


def test_a_read_and_a_render_through_the_real_pool() -> None:
    data = _fixture("python_docx_features.docx")

    async def _both(pool: ProcessDocumentParser) -> tuple[Any, Any]:
        read = await pool.inspect_file(
            data, kind="docx", window=ParagraphWindow(count=3), owner_id="u1"
        )
        rendered = await pool.render_file(data, kind="docx", window=None, owner_id="u1")
        return read, rendered

    read, rendered = _run(_both)
    assert isinstance(read, DocxRead)
    assert read.paragraphs[0].runs[0].text == "A heading"
    assert [(c.comment_id, c.paragraph) for c in read.comments] == [(0, 2)]
    assert "A heading" in rendered.text


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("handmade_macros.docm", "has_macros"),
        ("handmade_signed.docx", "signed"),
        ("handmade_signed_parts_only.docx", "signed"),
        ("handmade_signed_origin_only.docx", "signed"),
        ("libreoffice_tracked.docx", "tracked_changes"),
        ("handmade_track_revisions.docx", "tracked_changes"),
        ("handmade_protection.docx", "document_protected"),
        ("libreoffice_password.docx", "encrypted"),
    ],
)
def test_each_document_refusal_crosses_the_pipe(fixture: str, reason: str) -> None:
    data = _fixture(fixture)
    with pytest.raises(FileEditWouldDamageError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(_run_op(1, 1, "x")), owner_id="u1"))
    assert caught.value.reason == reason


def _first_run_of(data: bytes, needle: str) -> tuple[int, int]:
    read = engine_for("docx").inspect(data, ParagraphWindow(count=1000))
    assert isinstance(read, DocxRead)
    for paragraph in read.paragraphs:
        for run in paragraph.runs:
            if needle in run.text:
                return paragraph.number, run.number
    raise AssertionError(needle)


def _field_run(data: bytes) -> tuple[int, int]:
    """A run inside a real complex field: the paragraph of the first fldChar, its run 2."""
    from lxml import etree

    root = etree.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    body = root.find(f"{{{W}}}body")
    paragraphs = [c for c in body if c.tag == f"{{{W}}}p"]
    number = next(
        n for n, p in enumerate(paragraphs, start=1) if p.find(f".//{{{W}}}fldChar") is not None
    )
    return number, 2


@pytest.mark.parametrize(
    ("fixture", "op", "reason"),
    [
        ("libreoffice_fields.docx", lambda d: _run_op(*_field_run(d), "x"), "in_field"),
        ("handmade_fldsimple.docx", lambda _d: _run_op(2, 2, "x"), "in_field"),
        ("libreoffice_notes.docx", lambda _d: _run_op(3, 1, "x"), "unsupported_layout"),
        (
            "libreoffice_plain.docx",
            lambda _d: {"op": "replace_text", "paragraph": 1, "find": "with bold", "replace": "x"},
            "match_spans_runs",
        ),
        ("libreoffice_plain.docx", lambda _d: _run_op(40, 1, "x"), "out_of_range"),
    ],
)
def test_each_run_refusal_crosses_the_pipe(fixture: str, op: Any, reason: str) -> None:  # noqa: ANN401
    data = _fixture(fixture)
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(op(data)), owner_id="u1"))
    assert caught.value.reason == reason


def test_a_password_protected_document_cannot_be_read_through_the_pool() -> None:
    data = _fixture("libreoffice_password.docx")
    with pytest.raises(FileEditWouldDamageError) as caught:
        _run(lambda pool: pool.inspect_file(data, kind="docx", window=None, owner_id="u1"))
    assert caught.value.reason == "encrypted"


def test_a_document_nested_past_the_parsers_limit_is_corrupt_through_the_pool() -> None:
    source = zipfile.ZipFile(io.BytesIO(_fixture("libreoffice_plain.docx")))
    deep = b"<w:sdt><w:sdtContent>" * 300 + b"<w:p/>" + b"</w:sdtContent></w:sdt>" * 300
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == "word/document.xml":
                body = body.replace(b"<w:body>", b"<w:body>" + deep, 1)
            archive.writestr(name, body)
    data = out.getvalue()
    with pytest.raises(CorruptDocumentError) as caught:
        _run(lambda pool: pool.inspect_file(data, kind="docx", window=None, owner_id="u1"))
    assert caught.value.context["reason"] == "malformed_xml"  # the engine's, not a crash


def test_a_macro_part_alone_is_refused_through_the_pool() -> None:
    source = zipfile.ZipFile(io.BytesIO(_fixture("libreoffice_plain.docx")))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            archive.writestr(name, source.read(name))
        archive.writestr("word/vbaProject.bin", b"\0" * 8)
    data = out.getvalue()
    with pytest.raises(FileEditWouldDamageError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(_run_op(1, 1, "x")), owner_id="u1"))
    assert caught.value.reason == "has_macros"


# ----- T5b: paragraphs, cells and rows ---------------------------------------------------


def _with_body(fixture: str, body: bytes) -> bytes:
    """``fixture`` with ``body`` put at the start of its main part's body."""
    source = zipfile.ZipFile(io.BytesIO(_fixture(fixture)))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            data = source.read(name)
            if name == "word/document.xml":
                data = data.replace(b"<w:body>", b"<w:body>" + body, 1)
            archive.writestr(name, data)
    return out.getvalue()


def test_structural_edits_through_the_real_pool_are_the_engines() -> None:
    data = _fixture("libreoffice_table.docx")
    edit = _edit(
        {"op": "insert_paragraph_after", "paragraph": 1, "text": "A new paragraph"},
        {"op": "set_table_cell", "table": 1, "row": 2, "column": 1, "text": "set"},
        {"op": "add_table_row", "table": 1, "cells": ["n0", "n1", "n2"]},
    )
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1", extract_text=True))
    assert outcome.changed
    assert outcome.data == engine_for("docx").apply(data, edit).data
    read = engine_for("docx").inspect(outcome.data, ParagraphWindow(count=100))
    assert isinstance(read, DocxRead)
    assert read.tables[0].rows[1][0] == "set"
    assert read.tables[0].rows[-1] == ("n0", "n1", "n2")
    assert any(r.text == "A new paragraph" for p in read.paragraphs for r in p.runs)


_FIELD_ACROSS = (
    b'<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> TOC </w:instrText>'
    b'</w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>entry</w:t></w:r></w:p>'
    b'<w:p><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
)


@pytest.mark.parametrize(
    ("data", "op", "reason"),
    [
        (
            lambda: _fixture("libreoffice_table.docx"),
            {"op": "set_table_cell", "table": 1, "row": 3, "column": 3, "text": "x"},
            "unsupported_layout",  # the continued part of a vertical merge
        ),
        (
            lambda: _fixture("libreoffice_table.docx"),
            {"op": "set_table_cell", "table": 1, "row": 2, "column": 3, "text": "x"},
            "unsupported_layout",  # two paragraphs
        ),
        (
            lambda: _fixture("libreoffice_table.docx"),
            {"op": "add_table_row", "table": 1, "cells": ["1", "2", "3", "4"]},
            "out_of_range",
        ),
        (
            lambda: _with_body("libreoffice_plain.docx", _FIELD_ACROSS),
            {"op": "insert_paragraph_after", "paragraph": 1, "text": "x"},
            "in_field",
        ),
        (
            lambda: _fixture("libreoffice_plain.docx"),
            {"op": "set_table_cell", "table": 1, "row": 1, "column": 1, "text": "x"},
            "out_of_range",
        ),
    ],
)
def test_each_structural_refusal_crosses_the_pipe(
    data: Callable[[], bytes], op: dict[str, Any], reason: str
) -> None:
    payload = data()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _run(lambda pool: pool.edit_file(payload, edit=_edit(op), owner_id="u1"))
    assert caught.value.reason == reason


def test_a_docx_past_the_edit_size_never_reaches_a_worker() -> None:
    data = b"PK" + b"\0" * MAX_EDIT_BYTES_OFFICE

    async def _go(pool: ProcessDocumentParser) -> tuple[int, ...]:
        with pytest.raises(FileTooLargeError) as caught:
            await pool.edit_file(data, edit=_edit(_run_op(1, 1, "x")), owner_id="u1")
        assert caught.value.max_bytes == MAX_EDIT_BYTES_OFFICE
        return pool.worker_pids

    assert _run(_go) == ()


# ----- Review A, A-1: a part in another encoding --------------------------------------------


def _paragraph_texts(read: DocxRead) -> list[list[str]]:
    return [[str(run.text) for run in p.runs] for p in read.paragraphs]


@pytest.mark.parametrize("fixture", ["handmade_iso_8859_1.docx", "handmade_utf_16.docx"])
def test_a_part_in_another_encoding_keeps_every_character_through_the_real_pool(
    fixture: str,
) -> None:
    """Review A's A-1, end to end: an edit, then a read, both through the worker."""
    data = _fixture(fixture)
    edit = _edit(_run_op(1, 1, "edited"))

    async def _go(pool: ProcessDocumentParser) -> tuple[Any, Any, Any]:
        before = await pool.inspect_file(data, kind="docx", window=None, owner_id="u1")
        outcome = await pool.edit_file(data, edit=edit, owner_id="u1")
        after = await pool.inspect_file(outcome.data, kind="docx", window=None, owner_id="u1")
        return before, outcome, after

    before, outcome, after = _run(_go)
    assert outcome.data == engine_for("docx").apply(data, edit).data
    old, new = _paragraph_texts(before), _paragraph_texts(after)
    assert new[0] == ["edited"]
    assert new[1:] == old[1:]
    assert any("Ærøskøbing" in "".join(runs) for runs in new)
    part = zipfile.ZipFile(io.BytesIO(outcome.data)).read("word/document.xml")
    assert part.startswith(b'<?xml version="1.0" encoding="UTF-8"')


# ----- Review A, B-1: replace_text keeps the run's other children ----------------------------

_SPECIAL = (
    "<w:p><w:r><w:t>co</w:t><w:noBreakHyphen/><w:t>op hy</w:t><w:softHyphen/><w:t>phen</w:t>"
    '<w:ptab w:relativeTo="margin" w:alignment="right" w:leader="dot"/><w:t>DRAFT</w:t></w:r></w:p>'
)


def _with_first_paragraph(data: bytes, paragraph: str) -> bytes:
    source, out = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == "word/document.xml":
                body = body.replace(b"<w:body>", b"<w:body>" + paragraph.encode(), 1)
            archive.writestr(name, body)
    return out.getvalue()


def test_replace_text_keeps_special_children_through_the_real_pool() -> None:
    data = _with_first_paragraph(_fixture("libreoffice_plain.docx"), _SPECIAL)
    edit = _edit({"op": "replace_text", "paragraph": 1, "find": "DRAFT", "replace": "FINAL"})
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1"))
    assert outcome.data == engine_for("docx").apply(data, edit).data
    part = zipfile.ZipFile(io.BytesIO(outcome.data)).read("word/document.xml")
    assert _SPECIAL.replace("DRAFT", "FINAL").encode() in part


@pytest.mark.parametrize("find", ["co-op", "-"])  # across, and exactly, the special hyphen
def test_a_match_taking_in_a_special_child_is_refused_through_the_real_pool(find: str) -> None:
    data = _with_first_paragraph(_fixture("libreoffice_plain.docx"), _SPECIAL)
    edit = _edit({"op": "replace_text", "paragraph": 1, "find": find, "replace": "x"})
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1"))
    assert (caught.value.reason, caught.value.operation_number) == ("unsupported_layout", 1)


# ----- Review A, B-2: a declaration longer than 4,096 bytes ---------------------------------


@pytest.mark.parametrize("codec", ["utf-8", "latin-1", "utf-16"])
def test_a_long_declaration_is_edited_through_the_real_pool(codec: str) -> None:
    """Review A's decl_pool case came back as an internal error; it is an edit now."""
    declared = {"utf-8": "UTF-8", "latin-1": "ISO-8859-1", "utf-16": "UTF-16"}[codec]
    source, out = zipfile.ZipFile(io.BytesIO(_fixture("libreoffice_plain.docx"))), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == "word/document.xml":
                text = body.decode()
                text = (
                    f'<?xml version="1.0"{" " * 5000}encoding="{declared}"?>'
                    + text[text.index("?>") + 2 :]
                )
                body = text.encode(codec)
            archive.writestr(name, body)
    data = out.getvalue()
    edit = _edit(_run_op(1, 1, "edited"))
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1"))
    assert outcome.data == engine_for("docx").apply(data, edit).data
    part = zipfile.ZipFile(io.BytesIO(outcome.data)).read("word/document.xml")
    assert part.startswith(f'<?xml version="1.0"{" " * 5000}encoding="UTF-8"?>'.encode())
