"""FV0 T4a: the xlsx engine runs in the real worker, through the real pool.

Every job crosses the pipe to a real worker subprocess: an edit, a read and a render, and
each refusal comes back as the contract's error, after T0's archive guard has run.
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
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.operations import FileEdit
from persona.files.reads import XlsxRead
from persona.files.windows import CellWindow
from persona_api.document_worker.pool import ProcessDocumentParser
from pydantic import TypeAdapter

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURES = Path(__file__).resolve().parents[4] / "core" / "tests" / "fixtures" / "xlsx"
_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)


def _edit(*ops: dict[str, Any]) -> Any:  # noqa: ANN401
    return _EDIT.validate_python({"kind": "xlsx", "base_version": 1, "operations": list(ops)})


def _set(sheet: str, ref: str, **cell: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"op": "set_cells", "sheet": sheet, "cells": [{"ref": ref, **cell}]}


def _run(work: Callable[[ProcessDocumentParser], Any]) -> Any:  # noqa: ANN401
    async def _go() -> Any:  # noqa: ANN401
        pool = ProcessDocumentParser(workers=1, spare_worker=False)
        try:
            return await work(pool)
        finally:
            await pool.aclose()

    return asyncio.run(_go())


def test_an_edit_through_the_real_pool_is_the_engines_and_brings_back_the_text() -> None:
    data = (FIXTURES / "libreoffice_pivot.xlsx").read_bytes()
    edit = _edit(
        _set("Data", "B7", value="lease twelve months"), _set("Data", "C7", formula="=C2*2")
    )
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1", extract_text=True))
    assert outcome.changed
    assert outcome.data == engine_for("xlsx").apply(data, edit).data
    assert outcome.parse_result is not None
    assert "lease twelve months" in " ".join(s.text for s in outcome.parse_result.sections)


def test_a_read_and_a_render_through_the_real_pool() -> None:
    data = (FIXTURES / "xlsxwriter_table.xlsx").read_bytes()

    async def _both(pool: ProcessDocumentParser) -> tuple[Any, Any]:
        read = await pool.inspect_file(
            data, kind="xlsx", window=CellWindow(sheet="Data", cell_range="A1:D2"), owner_id="u1"
        )
        rendered = await pool.render_file(data, kind="xlsx", window=None, owner_id="u1")
        return read, rendered

    read, rendered = _run(_both)
    assert isinstance(read, XlsxRead)
    assert [s.name for s in read.sheets] == ["Data", "T"]
    assert {c.ref: (c.value, c.formula, c.cached_value) for c in read.cells}["D1"] == (
        None,
        "=SUM(B1:B6)",
        150,
    )
    assert "D1: =SUM(B1:B6)" in rendered.text


def test_a_workbook_that_is_not_editable_still_reads_through_the_pool() -> None:
    data = (FIXTURES / "xlsxwriter_chart.xlsx").read_bytes()
    read = _run(lambda pool: pool.inspect_file(data, kind="xlsx", window=None, owner_id="u1"))
    assert (read.editable, read.not_editable_reason) == (False, "workbook_has_drawings")


@pytest.mark.parametrize(
    ("fixture", "op", "error", "reason"),
    [
        (
            "xlsxwriter_chart.xlsx",
            _set("Data", "A1", value=1),
            FileEditWouldDamageError,
            "workbook_has_drawings",
        ),
        (
            "xlsxwriter_macros.xlsm",
            _set("Data", "A1", value=1),
            FileEditWouldDamageError,
            "workbook_has_macros",
        ),
        (
            "handmade_strict.xlsx",
            _set("S", "A1", value=1),
            FileEditWouldDamageError,
            "strict_ooxml",
        ),
        (
            "handmade_file_sharing_password.xlsx",
            _set("Data", "A1", value=1),
            FileEditWouldDamageError,
            "document_protected",
        ),
        (
            "handmade_refusals.xlsx",
            _set("S", "E2", value=1),
            UnsupportedFileOperationError,
            "in_array_formula",
        ),
        (
            "handmade_refusals.xlsx",
            _set("S", "B1", value=1),
            UnsupportedFileOperationError,
            "shared_formula_master",
        ),
        (
            "handmade_refusals.xlsx",
            _set("S", "B5", value=1),
            UnsupportedFileOperationError,
            "table_header",
        ),
        (
            "handmade_refusals.xlsx",
            _set("S", "I7", value=1),
            UnsupportedFileOperationError,
            "in_pivot_table",
        ),
        (
            "handmade_refusals.xlsx",
            _set("S", "XFE1", value=1),
            UnsupportedFileOperationError,
            "out_of_range",
        ),
        (
            "handmade_refusals.xlsx",
            _set("Nope", "A1", value=1),
            UnsupportedFileOperationError,
            "no_such_sheet",
        ),
        (
            "handmade_comment_in_sheet.xlsx",
            _set("S", "A1", value=1),
            UnsupportedFileOperationError,
            "unsupported_layout",
        ),
    ],
)
def test_each_refusal_crosses_the_pipe_as_the_contracts_error(
    fixture: str, op: dict[str, Any], error: type[Exception], reason: str
) -> None:
    data = (FIXTURES / fixture).read_bytes()
    with pytest.raises(error) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(op), owner_id="u1"))
    assert caught.value.reason == reason  # type: ignore[attr-defined]


def _ledger(rows: int) -> bytes:
    """A ledger-shaped workbook like T0's: twelve columns, a formula on every row."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    body = [
        '<row r="1">'
        + "".join(
            f'<c r="{chr(65 + c)}1" t="inlineStr"><is><t>col{c}</t></is></c>' for c in range(12)
        )
        + "</row>"
    ]
    for r in range(2, rows + 2):
        body.append(
            f'<row r="{r}"><c r="A{r}"><v>{r}</v></c><c r="B{r}"><v>{r * 1.25}</v></c>'
            f'<c r="C{r}" t="inlineStr"><is><t>to {r}</t></is></c>'
            f'<c r="D{r}"><f>B{r}*1.25</f><v>{r * 1.5625}</v></c>'
            + "".join(f'<c r="{chr(65 + c)}{r}"><v>{(r * c) % 99991}</v></c>' for c in range(4, 12))
            + "</row>"
        )
    sheet = f'<worksheet xmlns="{main}"><sheetData>{"".join(body)}</sheetData></worksheet>'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        office = "application/vnd.openxmlformats-officedocument.spreadsheetml"
        z.writestr(
            "[Content_Types].xml",
            (
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" '
                'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                f'<Override PartName="/xl/workbook.xml" ContentType="{office}.sheet.main+xml"/>'
                '<Override PartName="/xl/worksheets/sheet1.xml" '
                f'ContentType="{office}.worksheet+xml"/>'
                "</Types>"
            ),
        )
        z.writestr(
            "_rels/.rels",
            (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/>'
                "</Relationships>"
            ),
        )
        z.writestr(
            "xl/workbook.xml",
            (
                f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
                '<sheet name="Ledger" sheetId="1" r:id="rId1"/></sheets></workbook>'
            ),
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/>'
                "</Relationships>"
            ),
        )
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return out.getvalue()


def test_a_genuine_large_workbook_still_reads_and_edits_in_time() -> None:
    data = _ledger(40_000)
    edit = _edit(
        _set("Ledger", "B30000", value=7), _set("Ledger", "N40001", formula="=SUM(B2:B40001)")
    )

    async def _go(pool: ProcessDocumentParser) -> tuple[Any, Any]:
        read = await pool.inspect_file(
            data,
            kind="xlsx",
            window=CellWindow(sheet="Ledger", cell_range="A39990:N40001"),
            owner_id="u1",
        )
        return read, await pool.edit_file(data, edit=edit, owner_id="u1")

    read, outcome = _run(_go)
    assert read.sheets[0].used_range == "A1:L40001"
    assert outcome.changed
    assert outcome.data == engine_for("xlsx").apply(data, edit).data


# ----- T4b: protection, encrypted files, adding and renaming sheets ----------------------


def test_adding_a_sheet_and_writing_it_through_the_real_pool() -> None:
    data = (FIXTURES / "xlsxwriter_comments.xlsx").read_bytes()
    edit = _edit(
        {"op": "add_sheet", "name": "Notes", "position": 1}, _set("Notes", "A1", value="n")
    )
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1"))
    assert outcome.data == engine_for("xlsx").apply(data, edit).data
    read = engine_for("xlsx").inspect(outcome.data, None)
    assert isinstance(read, XlsxRead)
    assert [s.name for s in read.sheets] == ["Notes", "Data"]


@pytest.mark.parametrize(
    ("fixture", "op", "reason"),
    [
        ("xlsxwriter_protected.xlsx", _set("Form", "A1", value=1), "sheet_protected"),
        (
            "xlsxwriter_locked_structure.xlsx",
            {"op": "add_sheet", "name": "New"},
            "workbook_protected",
        ),
        (
            "xlsxwriter_sparkline.xlsx",
            {"op": "rename_sheet", "sheet": "Data", "new_name": "Renamed"},
            "sheet_referenced",
        ),
        ("xlsxwriter_table.xlsx", {"op": "add_sheet", "name": "data"}, "sheet_exists"),
    ],
)
def test_each_sheet_refusal_crosses_the_pipe(fixture: str, op: dict[str, Any], reason: str) -> None:
    data = (FIXTURES / fixture).read_bytes()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(op), owner_id="u1"))
    assert caught.value.reason == reason


def test_a_password_protected_workbook_is_encrypted_through_the_pool() -> None:
    data = (FIXTURES / "libreoffice_password.xlsx").read_bytes()
    with pytest.raises(FileEditWouldDamageError) as caught:
        _run(lambda pool: pool.inspect_file(data, kind="xlsx", window=None, owner_id="u1"))
    assert caught.value.reason == "encrypted"
    with pytest.raises(FileEditWouldDamageError) as caught:
        _run(
            lambda pool: pool.edit_file(
                data, edit=_edit(_set("Sheet1", "A1", value=1)), owner_id="u1"
            )
        )
    assert caught.value.reason == "encrypted"


def test_a_legacy_binary_workbook_is_still_corrupt_through_the_pool() -> None:
    data = (FIXTURES / "libreoffice_legacy.xls").read_bytes()
    with pytest.raises(CorruptDocumentError) as caught:
        _run(lambda pool: pool.inspect_file(data, kind="xlsx", window=None, owner_id="u1"))
    assert caught.value.context["reason"] == "not_a_zip"


# ----- Review A, A-1: a part in another encoding is refused, never spliced ------------------


def _reencoded(data: bytes, part: str, codec: str, declared: str | None) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == part:
                text = body.decode().replace('encoding="UTF-8"', f'encoding="{declared}"', 1)
                if declared is None:
                    text = text[text.index("?>") + 2 :].lstrip()
                body = text.encode(codec)
            archive.writestr(name, body)
    return out.getvalue()


@pytest.mark.parametrize(
    ("part", "codec", "declared", "op"),
    [
        ("xl/worksheets/sheet1.xml", "utf-16", "UTF-16", _set("Data", "B7", value="Straße")),
        ("xl/worksheets/sheet1.xml", "utf-16-le", None, _set("Data", "B7", value=1)),
        ("xl/worksheets/sheet1.xml", "latin-1", "ISO-8859-1", _set("Data", "B7", value=1)),
        ("xl/workbook.xml", "latin-1", "ISO-8859-1", _set("Data", "B7", value=1)),
        ("xl/workbook.xml", "utf-16", "UTF-16", {"op": "add_sheet", "name": "New"}),
        ("xl/workbook.xml", "utf-16-be", None, {"op": "add_sheet", "name": "New"}),
    ],
)
def test_a_part_in_another_encoding_is_refused_through_the_real_pool(
    part: str, codec: str, declared: str | None, op: dict[str, Any]
) -> None:
    data = _reencoded((FIXTURES / "libreoffice_pivot.xlsx").read_bytes(), part, codec, declared)
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(op), owner_id="u1"))
    assert caught.value.reason == "unsupported_layout"
