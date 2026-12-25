"""FV0 T6a: the pptx engine runs in the real worker, through the real pool.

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
from persona.files.reads import PptxRead
from persona.files.windows import SlideWindow
from persona_api.document_worker.pool import ProcessDocumentParser
from pydantic import TypeAdapter

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURES = Path(__file__).resolve().parents[4] / "core" / "tests" / "fixtures" / "pptx"
_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)


def _edit(*ops: dict[str, Any]) -> Any:  # noqa: ANN401
    return _EDIT.validate_python({"kind": "pptx", "base_version": 1, "operations": list(ops)})


def _op(slide: int, shape: int, p: int, r: int, text: str) -> dict[str, Any]:
    return {
        "op": "replace_run_text",
        "slide": slide,
        "shape_id": shape,
        "paragraph": p,
        "run": r,
        "text": text,
    }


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


def test_an_edit_through_the_real_pool_is_the_engines() -> None:
    data = _fixture("libreoffice_combined.pptx")
    edit = _edit(_op(1, 14, 1, 1, "Words changed through the pool "))
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1"))
    assert outcome.changed
    assert outcome.data == engine_for("pptx").apply(data, edit).data


def test_adding_and_moving_slides_through_the_real_pool_is_the_engines() -> None:
    data = _fixture("libreoffice_custom_show.pptx")
    edit = _edit(
        {"op": "add_slide", "layout": 1, "title": "Added through the pool"},
        {"op": "move_slide", "slide": 3, "to_position": 1},
    )
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1"))
    assert outcome.changed
    assert outcome.data == engine_for("pptx").apply(data, edit).data
    read = engine_for("pptx").inspect(outcome.data, SlideWindow())
    assert isinstance(read, PptxRead)
    assert read.slides[0].shapes[0].paragraphs[0].runs[0].text == "Added through the pool"


def test_an_edit_asked_for_its_text_still_stands_with_no_text() -> None:
    """The text parsers do not read pptx yet (D-14-X-pptx-deferral)."""
    data = _fixture("python_pptx_minimal.pptx")
    edit = _edit(_op(1, 2, 1, 1, "Renamed"))
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1", extract_text=True))
    assert outcome.changed
    assert outcome.parse_result is None


def test_a_read_and_a_render_through_the_real_pool() -> None:
    data = _fixture("python_pptx_features.pptx")

    async def _both(pool: ProcessDocumentParser) -> tuple[Any, Any]:
        read = await pool.inspect_file(
            data, kind="pptx", window=SlideWindow(count=3), owner_id="u1"
        )
        rendered = await pool.render_file(data, kind="pptx", window=None, owner_id="u1")
        return read, rendered

    read, rendered = _run(_both)
    assert isinstance(read, PptxRead)
    assert read.total_slides == 11
    assert read.slides[1].notes == "Speaker notes on the content slide"
    assert [s.number for s in read.slides if s.hidden] == [3]
    assert len(read.layouts) == 11
    assert "Layout 2: Title and Content" in rendered.text


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("handmade_macros.pptm", "has_macros"),
        ("handmade_signed.pptx", "signed"),
        ("handmade_strict.pptx", "strict_ooxml"),
        ("handmade_modify_verifier.pptx", "document_protected"),
        ("libreoffice_password.pptx", "encrypted"),
    ],
)
def test_each_deck_refusal_crosses_the_pipe(fixture: str, reason: str) -> None:
    data = _fixture(fixture)
    with pytest.raises(FileEditWouldDamageError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(_op(1, 2, 1, 1, "x")), owner_id="u1"))
    assert caught.value.reason == reason


@pytest.mark.parametrize(
    ("fixture", "op", "reason"),
    [
        ("libreoffice_fields.pptx", _op(1, 9, 1, 2, "x"), "in_field"),
        ("libreoffice_table.pptx", _op(2, 11, 1, 1, "x"), "unsupported_layout"),
        ("libreoffice_plain.pptx", _op(3, 7, 1, 1, "x"), "out_of_range"),
        ("libreoffice_plain.pptx", {"op": "add_slide", "layout": 2}, "out_of_range"),
        (
            "python_pptx_minimal.pptx",
            {"op": "add_slide", "layout": 7, "title": "x"},
            "layout_has_no_title",
        ),
        (
            "handmade_sections.pptx",
            {"op": "move_slide", "slide": 2, "to_position": 1},
            "deck_has_sections",
        ),
        (
            "libreoffice_plain.pptx",
            {"op": "move_slide", "slide": 3, "to_position": 1},
            "out_of_range",
        ),
    ],
)
def test_each_run_refusal_crosses_the_pipe(fixture: str, op: dict[str, Any], reason: str) -> None:
    data = _fixture(fixture)
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(op), owner_id="u1"))
    assert caught.value.reason == reason


def test_a_password_protected_deck_cannot_be_read_through_the_pool() -> None:
    data = _fixture("libreoffice_password.pptx")
    with pytest.raises(FileEditWouldDamageError) as caught:
        _run(lambda pool: pool.inspect_file(data, kind="pptx", window=None, owner_id="u1"))
    assert caught.value.reason == "encrypted"


def test_a_deck_nested_past_the_parsers_limit_is_corrupt_through_the_pool() -> None:
    source = zipfile.ZipFile(io.BytesIO(_fixture("python_pptx_minimal.pptx")))
    group = (
        b'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="99" name="g"/><p:cNvGrpSpPr/><p:nvPr/>'
        b"</p:nvGrpSpPr><p:grpSpPr/>"
    )
    deep = group * 300 + b"</p:grpSp>" * 300
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == "ppt/slides/slide1.xml":
                body = body.replace(b"<p:grpSpPr/>", b"<p:grpSpPr/>" + deep, 1)
            archive.writestr(name, body)
    data = out.getvalue()
    with pytest.raises(CorruptDocumentError) as caught:
        _run(lambda pool: pool.inspect_file(data, kind="pptx", window=None, owner_id="u1"))
    assert caught.value.context["reason"] == "malformed_xml"  # the engine's, not a crash


def test_a_deck_past_the_edit_size_never_reaches_a_worker() -> None:
    data = b"PK" + b"\0" * MAX_EDIT_BYTES_OFFICE

    async def _go(pool: ProcessDocumentParser) -> tuple[int, ...]:
        with pytest.raises(FileTooLargeError) as caught:
            await pool.edit_file(data, edit=_edit(_op(1, 2, 1, 1, "x")), owner_id="u1")
        assert caught.value.max_bytes == MAX_EDIT_BYTES_OFFICE
        return pool.worker_pids

    assert _run(_go) == ()


# ----- Review A, A-1: a slide in another encoding -------------------------------------------


def _shape_texts(read: PptxRead) -> dict[int, list[list[str]]]:
    return {
        shape.shape_id: [[str(run.text) for run in p.runs] for p in shape.paragraphs]
        for shape in read.slides[0].shapes
    }


@pytest.mark.parametrize("fixture", ["handmade_iso_8859_1.pptx", "handmade_utf_16.pptx"])
def test_a_slide_in_another_encoding_keeps_every_character_through_the_real_pool(
    fixture: str,
) -> None:
    """Review A's A-1, end to end: a read, an edit, then a read, all through the worker."""
    data = _fixture(fixture)

    async def _go(pool: ProcessDocumentParser) -> tuple[Any, Any, Any, Any]:
        window = SlideWindow(start=1, count=1)
        before = await pool.inspect_file(data, kind="pptx", window=window, owner_id="u1")
        shape = next(s.shape_id for s in before.slides[0].shapes if s.paragraphs)
        edit = _edit(_op(1, shape, 1, 1, "edited"))
        outcome = await pool.edit_file(data, edit=edit, owner_id="u1")
        after = await pool.inspect_file(outcome.data, kind="pptx", window=window, owner_id="u1")
        return before, edit, outcome, after

    before, edit, outcome, after = _run(_go)
    assert outcome.data == engine_for("pptx").apply(data, edit).data
    old, new = _shape_texts(before), _shape_texts(after)
    shape = next(k for k, paragraphs in old.items() if paragraphs)
    assert new[shape][0][0] == "edited"
    assert new[shape][1:] == old[shape][1:]
    assert {k: v for k, v in new.items() if k != shape} == {
        k: v for k, v in old.items() if k != shape
    }
    assert any("Ærøskøbing" in "".join(runs) for p in new.values() for runs in p)
    part = zipfile.ZipFile(io.BytesIO(outcome.data)).read("ppt/slides/slide1.xml")
    assert part.startswith(b'<?xml version="1.0" encoding="UTF-8"')


# ----- Review A, B-2: a declaration longer than 4,096 bytes ---------------------------------


def test_a_slide_with_a_long_declaration_is_edited_through_the_real_pool() -> None:
    source, out = zipfile.ZipFile(io.BytesIO(_fixture("handmade_iso_8859_1.pptx"))), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == "ppt/slides/slide1.xml":
                body = body.replace(b'<?xml version="1.0"', b'<?xml version="1.0"' + b" " * 5000, 1)
            archive.writestr(name, body)
    data = out.getvalue()

    async def _go(pool: ProcessDocumentParser) -> tuple[Any, Any]:
        read = await pool.inspect_file(data, kind="pptx", window=SlideWindow(), owner_id="u1")
        shape = next(s.shape_id for s in read.slides[0].shapes if s.paragraphs)
        edit = _edit(_op(1, shape, 1, 1, "edited"))
        return edit, await pool.edit_file(data, edit=edit, owner_id="u1")

    edit, outcome = _run(_go)
    assert outcome.data == engine_for("pptx").apply(data, edit).data
    part = zipfile.ZipFile(io.BytesIO(outcome.data)).read("ppt/slides/slide1.xml")
    assert part.startswith(b'<?xml version="1.0"' + b" " * 5000)
    assert b'encoding="UTF-8"' in part[: part.index(b"?>")]
