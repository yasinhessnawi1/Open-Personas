"""The xlsx engine (FV0 T4b): protected sheets and encrypted files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.reads import XlsxRead
from persona.files.windows import CellWindow

from ._helpers import edit
from ._xlsx import Book, entries, parts, sheet

XLSX = engine_for("xlsx")
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "xlsx"
WORKBOOK = "xl/workbook.xml"
RELS = "xl/_rels/workbook.xml.rels"
TYPES = "[Content_Types].xml"


def _set(sheet_name: str, *cells: dict[str, Any]) -> dict[str, Any]:
    return {"op": "set_cells", "sheet": sheet_name, "cells": list(cells)}


def _add(name: str, position: int | None = None) -> dict[str, Any]:
    return {"op": "add_sheet", "name": name, "position": position}


def _rename(old: str, new: str) -> dict[str, Any]:
    return {"op": "rename_sheet", "sheet": old, "new_name": new}


def _apply(data: bytes, *ops: dict[str, Any]) -> bytes:
    return bytes(XLSX.apply(data, edit("xlsx", *ops)).data)


def _refused(data: bytes, *ops: dict[str, Any]) -> UnsupportedFileOperationError:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(data, edit("xlsx", *ops))
    return caught.value


def _read(data: bytes, window: CellWindow | None = None) -> XlsxRead:
    read = XLSX.inspect(data, window)
    assert isinstance(read, XlsxRead)
    return read


def _changed(before: bytes, after: bytes) -> set[str]:
    old, new = parts(before), parts(after)
    kept = [e for e in entries(before) if e[0] in new]
    assert entries(after)[: len(kept)] == kept  # order and compression kept
    return {n for n in new if old.get(n) != new[n]}


# ----- protected sheets -----------------------------------------------------------------

PROTECTION = '<sheetProtection sheet="1" objects="1" scenarios="1"/>'
FORM = (
    '<row r="1"><c r="A1"><v>1</v></c><c r="B1" s="5"><v>2</v></c><c r="C1" s="6"/>'
    '<c r="D1" s="4"><v>3</v></c></row>'
)


def _form(protection: str = PROTECTION) -> bytes:
    return Book([("Form", sheet(FORM, after=protection)), ("Open", sheet(FORM))]).build()


@pytest.mark.parametrize(
    ("ref", "allowed"),
    [
        ("A1", False),  # no style: style 0, locked by default
        ("D1", False),  # a percentage style, locked by default
        ("B1", True),  # its format says locked="0"
        ("C1", True),  # its format inherits locked="0" from the named style it uses
        ("E9", False),  # a new cell has no style: locked, as in Excel
    ],
)
def test_a_protected_sheet_takes_writes_only_in_unlocked_cells(ref: str, allowed: bool) -> None:
    op = _set("Form", {"ref": ref, "value": 7})
    if allowed:
        out = _apply(_form(), op)
        assert {
            c.ref: c.value for c in _read(out, CellWindow(sheet="Form", cell_range=ref)).cells
        } == {ref: 7}
    else:
        refused = _refused(_form(), _set("Open", {"ref": "A1", "value": 0}), op)
        assert (refused.reason, refused.operation_number) == ("sheet_protected", 2)


def test_emptying_a_locked_cell_is_refused_too() -> None:
    assert _refused(_form(), _set("Form", {"ref": "A1", "value": None})).reason == "sheet_protected"


@pytest.mark.parametrize("protection", ['<sheetProtection sheet="0"/>', "<sheetProtection/>", ""])
def test_a_sheet_that_is_not_protected_takes_any_write(protection: str) -> None:
    out = _apply(_form(protection), _set("Form", {"ref": "A1", "value": 9}))
    assert _read(out, CellWindow(sheet="Form", cell_range="A1")).cells[0].value == 9


def test_the_read_says_which_sheets_are_protected() -> None:
    assert [(s.name, s.protected) for s in _read(_form()).sheets] == [
        ("Form", True),
        ("Open", False),
    ]


def test_a_real_protected_sheet_keeps_its_author_s_rule() -> None:
    data = (FIXTURES / "xlsxwriter_protected.xlsx").read_bytes()
    assert [(s.name, s.protected) for s in _read(data).sheets] == [("Form", True), ("Open", False)]
    out = _apply(
        data, _set("Form", {"ref": "B1", "value": "Ada"}), _set("Open", {"ref": "A1", "value": 2})
    )
    assert _read(out, CellWindow(sheet="Form", cell_range="B1")).cells[0].value == "Ada"
    for ref in ("A1", "B2", "C3"):
        assert _refused(data, _set("Form", {"ref": ref, "value": 1})).reason == "sheet_protected"


# ----- encrypted files ------------------------------------------------------------------


def test_a_password_protected_workbook_is_encrypted_not_corrupt() -> None:
    data = (FIXTURES / "libreoffice_password.xlsx").read_bytes()
    for call in (
        lambda: XLSX.inspect(data, None),
        lambda: XLSX.apply(data, edit("xlsx", _set("Sheet1", {"ref": "A1", "value": 1}))),
    ):
        with pytest.raises(FileEditWouldDamageError) as caught:
            call()
        assert caught.value.reason == "encrypted"
        assert "PDF" not in caught.value.message


def test_a_legacy_binary_workbook_is_not_called_encrypted() -> None:
    """An .xls is an OLE file too, but has no encrypted package: it is simply not an xlsx."""
    data = (FIXTURES / "libreoffice_legacy.xls").read_bytes()
    with pytest.raises(CorruptDocumentError) as caught:
        XLSX.inspect(data, None)
    assert caught.value.context["reason"] == "not_a_zip"
