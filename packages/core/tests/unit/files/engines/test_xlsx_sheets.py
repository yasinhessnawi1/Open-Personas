"""The xlsx engine (FV0 T4b): protection, encrypted files, adding and renaming sheets.

Adding a sheet changes workbook.xml, its relationships and the content types, and adds
one part; renaming changes one attribute. Every other part keeps its bytes, and every
other byte of a changed part too (asserted by equality, per part).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for
from persona.files.engines.xlsxfile import APP_PROPERTIES_LIMIT, names_sheet
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.reads import XlsxRead
from persona.files.windows import CellWindow

from ._helpers import edit
from ._xlsx import MAIN, REL, Book, entries, parts, sheet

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
    '<c r="D1" s="4"><v>3</v></c><c r="E1" s="7"><v>4</v></c></row>'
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
        ("E1", False),  # a protection that only hides: locked is its default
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


# ----- a character reference that is not a character ----------------------------------


@pytest.mark.parametrize("reference", ["&#99999999999;", "&#x110000;"])
def test_a_reference_past_unicode_is_corrupt_on_every_path(reference: str) -> None:
    other = f'<row r="1"><c r="A1"><f>Data!A1&amp;"{reference}"</f></c></row>'
    data = Book([("Data", sheet("")), ("Other", sheet(other))]).build()
    with pytest.raises(CorruptDocumentError):
        XLSX.apply(data, edit("xlsx", _rename("Data", "Renamed")))
    with pytest.raises(CorruptDocumentError):
        XLSX.inspect(data, CellWindow(sheet="Other", cell_range="A1"))
    with pytest.raises(CorruptDocumentError):
        XLSX.apply(data, edit("xlsx", _set("Other", {"ref": "B1", "value": 1})))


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


# ----- adding a sheet -------------------------------------------------------------------


def _two() -> bytes:
    return Book([("S", sheet('<row r="1"><c r="A1"><v>1</v></c></row>')), ("T", sheet(""))]).build()


def test_adding_a_sheet_at_the_end_changes_exactly_what_it_must() -> None:
    data = _two()
    out = _apply(data, _add("New & <1>"))
    assert _changed(data, out) == {WORKBOOK, RELS, TYPES, "xl/worksheets/sheet3.xml"}
    before, after = parts(data), parts(out)
    new_sheet = (
        f'<sheet xmlns:r="{REL}" name="New &amp; &lt;1&gt;" sheetId="3" r:id="rId3"/>'.encode()
    )
    assert after[WORKBOOK] == before[WORKBOOK].replace(b"</sheets>", new_sheet + b"</sheets>")
    assert after[RELS] == before[RELS].replace(
        b"</Relationships>",
        f'<Relationship Id="rId3" Type="{REL}/worksheet" '
        'Target="worksheets/sheet3.xml"/></Relationships>'.encode(),
    )
    assert after[TYPES] == before[TYPES].replace(
        b"</Types>",
        b'<Override PartName="/xl/worksheets/sheet3.xml" '
        b'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        b"</Types>",
    )
    assert [(s.name, s.number) for s in _read(out).sheets] == [("S", 1), ("T", 2), ("New & <1>", 3)]


def test_a_sheet_goes_in_at_its_position_and_sheet_local_names_follow_their_sheets() -> None:
    names = (
        '<definedNames><definedName name="a" localSheetId="0">S!$A$1</definedName>'
        '<definedName name="b" localSheetId="1">T!$A$1</definedName>'
        '<definedName name="g">S!$A$1</definedName></definedNames>'
    )
    views = '<bookViews><workbookView activeTab="1" firstSheet="1"/></bookViews>'
    data = Book(
        [("S", sheet("")), ("T", sheet(""))],
        workbook_pr=views,
        workbook_children=names + '<calcPr calcId="1"/>',
    ).build()
    out = parts(_apply(data, _add("Mid", 2)))[WORKBOOK]
    expected = (
        parts(data)[WORKBOOK]
        .replace(b'localSheetId="1"', b'localSheetId="2"')
        .replace(b'activeTab="1"', b'activeTab="2"')
        .replace(
            b'<sheet name="T"',
            f'<sheet xmlns:r="{REL}" name="Mid" sheetId="3" r:id="rId3"/><sheet name="T"'.encode(),
        )
    )
    assert out == expected  # localSheetId 0 and the global name stay; firstSheet stays 1
    first = parts(_apply(data, _add("First", 1)))[WORKBOOK]
    assert b'localSheetId="1">S!' in first
    assert b'localSheetId="2">T!' in first
    assert b'activeTab="2" firstSheet="2"' in first


def test_a_new_sheet_can_be_written_in_the_same_edit() -> None:
    out = _apply(_two(), _add("New"), _set("New", {"ref": "B2", "value": "hi"}))
    read = _read(out, CellWindow(sheet="New"))
    assert [(c.ref, c.value) for c in read.cells] == [("B2", "hi")]


def test_the_read_states_that_app_properties_are_not_updated() -> None:
    assert APP_PROPERTIES_LIMIT in _read(_two()).limits
    out = _apply((FIXTURES / "xlsxwriter_comments.xlsx").read_bytes(), _add("New"))
    assert (
        parts(out)["docProps/app.xml"]
        == parts((FIXTURES / "xlsxwriter_comments.xlsx").read_bytes())["docProps/app.xml"]
    )


def test_adding_a_sheet_clears_no_cached_value() -> None:
    rows = '<row r="1"><c r="A1"><f>1+1</f><v>2</v></c></row>'
    data = Book([("S", sheet(rows))]).build()
    out = _apply(data, _add("New"))
    assert parts(out)["xl/worksheets/sheet1.xml"] == parts(data)["xl/worksheets/sheet1.xml"]


@pytest.mark.parametrize(
    ("op", "reason"),
    [
        (_add("s"), "sheet_exists"),  # names compare ignoring case
        (_add("X", 4), "out_of_range"),  # two sheets: positions 1 to 3
    ],
)
def test_a_sheet_that_cannot_be_added_is_refused(op: dict[str, Any], reason: str) -> None:
    refused = _refused(_two(), _set("S", {"ref": "A1", "value": 2}), op)
    assert (refused.reason, refused.operation_number) == (reason, 2)


def test_a_locked_structure_refuses_adding_and_renaming() -> None:
    data = (FIXTURES / "xlsxwriter_locked_structure.xlsx").read_bytes()
    assert _refused(data, _add("New")).reason == "workbook_protected"
    assert _refused(data, _rename("Data", "Other")).reason == "workbook_protected"
    assert _read(
        _apply(data, _set("Data", {"ref": "B1", "value": 1})), CellWindow(sheet="Data")
    ).cells


# ----- renaming a sheet -----------------------------------------------------------------


def test_renaming_changes_one_attribute() -> None:
    data = _two()
    out = _apply(data, _rename("T", "Total's 2026"))
    assert _changed(data, out) == {WORKBOOK}
    assert parts(out)[WORKBOOK] == parts(data)[WORKBOOK].replace(
        b'name="T"', b'name="Total\'s 2026"'
    )
    assert [s.name for s in _read(out).sheets] == ["S", "Total's 2026"]


def test_a_rename_to_its_own_name_changes_nothing_and_a_change_of_case_is_allowed() -> None:
    data = Book([("Data", sheet('<row r="1"><c r="A1"><f>Data!B1</f></c></row>'))]).build()
    same = XLSX.apply(data, edit("xlsx", _rename("Data", "Data")))
    assert (same.changed, same.data) == (False, data)
    out = _apply(data, _rename("Data", "DATA"))  # references compare ignoring case: still good
    assert [s.name for s in _read(out).sheets] == ["DATA"]


TABLE = (
    f'<table xmlns="{MAIN}" id="1" name="T1" displayName="T1" ref="A1:B3"><tableColumns count="2">'
    '<tableColumn id="1" name="a"/><tableColumn id="2" name="b">'
    "<calculatedColumnFormula>Data!A1*2</calculatedColumnFormula></tableColumn></tableColumns></table>"
)
CACHE = (
    f'<pivotCacheDefinition xmlns="{MAIN}" xmlns:r="{REL}" r:id="rId1">'
    '<cacheSource type="worksheet">'
    '<worksheetSource ref="A1:B3" sheet="data"/></cacheSource><cacheFields count="0"/>'
    "</pivotCacheDefinition>"
)


def _referring(where: str) -> bytes:
    """A workbook where ``Data`` is named in one place."""
    data_rows, other_rows, other_after, children, extra, rels = "", "", "", "", {}, {}
    if where == "formula":
        other_rows = '<row r="1"><c r="A1"><f>SUM(Data!A1:A3)</f></c></row>'
    elif where == "own formula":
        data_rows = '<row r="1"><c r="A1"><f>\'Data\'!B1</f></c></row>'
    elif where == "3d":
        other_rows = '<row r="1"><c r="A1"><f>SUM(Data:Other!A1)</f></c></row>'
    elif where == "defined name":
        children = '<definedNames><definedName name="x">data!$A$1</definedName></definedNames>'
    elif where == "validation":
        other_after = (
            '<dataValidations count="1"><dataValidation type="list" sqref="A1">'
            "<formula1>Data!$A$1:$A$3</formula1></dataValidation></dataValidations>"
        )
    elif where == "conditional":
        other_after = (
            '<conditionalFormatting sqref="A1"><cfRule type="expression" priority="1">'
            "<formula>Data!A1&gt;0</formula></cfRule></conditionalFormatting>"
        )
    elif where == "hyperlink":
        other_after = '<hyperlinks><hyperlink ref="A1" location="\'Data\'!A1"/></hyperlinks>'
    elif where == "table":
        extra = {
            "xl/tables/table1.xml": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.table+xml",
                TABLE.encode(),
            )
        }
        rels = {2: [("table", "../tables/table1.xml")]}
    elif where == "pivot cache":
        extra = {
            "xl/pivotCache/pivotCacheDefinition1.xml": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.pivotCacheDefinition+xml",
                CACHE.encode(),
            )
        }
    return Book(
        [("Data", sheet(data_rows)), ("Other", sheet(other_rows, after=other_after))],
        workbook_children=children + '<calcPr calcId="1"/>',
        parts=extra,
        sheet_rels=rels,
    ).build()


@pytest.mark.parametrize(
    "where",
    [
        "formula",
        "own formula",
        "3d",
        "defined name",
        "validation",
        "conditional",
        "hyperlink",
        "table",
        "pivot cache",
    ],
)
def test_a_sheet_anything_names_is_not_renamed(where: str) -> None:
    refused = _refused(_referring(where), _rename("Data", "Renamed"))
    assert (refused.reason, refused.operation_number) == ("sheet_referenced", 1)


def test_a_sheet_nothing_names_is_renamed_even_when_it_names_others() -> None:
    data = _referring("formula")  # Other names Data; nothing names Other
    out = _apply(data, _rename("Other", "Renamed"))
    assert [s.name for s in _read(out).sheets] == ["Data", "Renamed"]


@pytest.mark.parametrize(
    ("op", "reason"),
    [
        (_rename("Nope", "X"), "no_such_sheet"),
        (_rename("S", "t"), "sheet_exists"),
    ],
)
def test_a_rename_that_cannot_be_done_is_refused(op: dict[str, Any], reason: str) -> None:
    assert _refused(_two(), op).reason == reason


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("=Data!A1", True),
        ("='Data'!A1", True),
        ("=data!a1", True),
        ("=[1]Data!A1", True),
        ("=SUM(Jan:Data!A1)", True),
        ("=SUM(Data:Mar!A1)", True),
        ("=MyData!A1", False),
        ("=Data", False),
        ("=Data_2!A1", False),
    ],
)
def test_names_sheet_finds_a_sheet_before_a_bang(text: str, named: bool) -> None:
    assert names_sheet(text, "Data") is named


def test_a_name_with_an_apostrophe_is_found_doubled() -> None:
    assert names_sheet("='O''Brien'!A1", "O'Brien")
    assert not names_sheet("='O''Briens'!A1", "O'Brien")


# ----- real files: an add or a rename changes only what it names -------------------------

NEW_RELATIONSHIP = (
    rb'<Relationship Id="[^"]*" Type="[^"]*/worksheet" Target="worksheets/sheet\d+\.xml"/>'
    rb"(?=</Relationships>)"
)
REAL = [
    "xlsxwriter_table.xlsx",
    "xlsxwriter_sparkline.xlsx",
    "xlsxwriter_comments.xlsx",
    "libreoffice_pivot.xlsx",
    "libreoffice_names_comment.xlsx",
    "libreoffice_data_bars.xlsx",
]


@pytest.mark.parametrize("fixture", REAL)
def test_adding_a_sheet_to_a_real_file_changes_only_what_it_names(fixture: str) -> None:
    data = (FIXTURES / fixture).read_bytes()
    out = _apply(data, _add("Added"))
    new_part = next(n for n in parts(out) if n not in parts(data))
    assert _changed(data, out) == {WORKBOOK, RELS, TYPES, new_part}
    before, after = parts(data), parts(out)
    assert (
        re.sub(rb'<sheet xmlns:r="[^"]*" name="Added"[^>]*/>', b"", after[WORKBOOK])
        == before[WORKBOOK]
    )
    assert (
        re.sub(
            NEW_RELATIONSHIP,
            b"",
            after[RELS],
        )
        == before[RELS]
    )
    assert (
        re.sub(
            rb'<Override PartName="/xl/worksheets/sheet\d+\.xml" ContentType="[^"]*"/>(?=</Types>)',
            b"",
            after[TYPES],
        )
        == before[TYPES]
    )
    assert _read(out).sheets[-1].name == "Added"


@pytest.mark.parametrize("fixture", REAL)
def test_renaming_a_real_sheet_changes_one_attribute_or_is_refused_for_a_reason(
    fixture: str,
) -> None:
    data = (FIXTURES / fixture).read_bytes()
    last = _read(data).sheets[-1].name
    try:
        out = _apply(data, _rename(last, "Renamed"))
        reason = None
    except UnsupportedFileOperationError as refused:
        out, reason = data, refused.reason
    if reason is not None:
        assert reason == "sheet_referenced"
        named = [
            n
            for n, b in parts(data).items()
            if names_sheet(b.decode("utf-8", "replace").replace("&apos;", "'"), last)
            or f'sheet="{last}"'.encode() in b
        ]
        assert named, "a refusal must have a reference behind it"
        return
    assert _changed(data, out) == {WORKBOOK}
    escaped = last.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
    assert parts(out)[WORKBOOK] == parts(data)[WORKBOOK].replace(
        f'name="{escaped}"'.encode(), b'name="Renamed"', 1
    )


def test_a_malformed_part_is_refused_never_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last check before bytes leave the engine: every small part it changed is parsed."""
    from persona.files.engines import xlsxfile

    monkeypatch.setattr(xlsxfile, "_NEW_SHEET", b"<worksheet><sheetData></worksheet>")
    with pytest.raises(CorruptDocumentError):
        XLSX.apply(_two(), edit("xlsx", _add("New")))


# ----- a password to modify (fileSharing) -------------------------------------------------


@pytest.mark.parametrize(
    ("file_sharing", "protected"),
    [
        ('<fileSharing userName="Ada" reservationPassword="CBEB"/>', True),  # Excel's legacy hash
        (
            '<fileSharing userName="Ada" algorithmName="SHA-512" hashValue="AA==" '
            'saltValue="AA==" spinCount="100000"/>',
            True,
        ),
        ('<fileSharing readOnlyRecommended="1"/>', False),  # only a suggestion
        ('<fileSharing readOnlyRecommended="1" userName="Ada"/>', False),
    ],
)
def test_a_password_to_modify_refuses_the_workbook(file_sharing: str, protected: bool) -> None:
    data = Book(
        [("S", sheet('<row r="1"><c r="A1"><v>1</v></c></row>'))], workbook_pr=file_sharing
    ).build()
    read = _read(data)
    if not protected:
        assert read.editable
        assert _apply(data, _set("S", {"ref": "A1", "value": 2}))
        return
    assert (read.editable, read.not_editable_reason) == (False, "document_protected")
    for op in (_set("S", {"ref": "A1", "value": 2}), _add("New"), _rename("S", "T")):
        with pytest.raises(FileEditWouldDamageError) as caught:
            XLSX.apply(data, edit("xlsx", op))
        assert caught.value.reason == "document_protected"


def test_real_workbooks_with_a_recommendation_and_with_a_password_to_modify() -> None:
    recommended = (FIXTURES / "xlsxwriter_read_only_recommended.xlsx").read_bytes()
    assert _read(recommended).editable
    assert _apply(recommended, _set("Data", {"ref": "A1", "value": "changed"}))
    guarded = (FIXTURES / "handmade_file_sharing_password.xlsx").read_bytes()
    read = _read(guarded)
    assert (read.editable, read.not_editable_reason) == (False, "document_protected")
    assert [c.value for c in read.cells] == ["suggested"]
