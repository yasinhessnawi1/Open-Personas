"""The xlsx engine (FV0 T4a): an edit changes the package directly, part by part.

Every part an operation does not name keeps its uncompressed bytes; the zip keeps its
entries' order and compression. A named part changes only where the operation said:
the written cells, ``<dimension>``, a row's ``spans`` hint, and (D-FV0-12) the cached
values of formulas, ``calcChain.xml`` and ``fullCalcOnLoad``.
"""

from __future__ import annotations

import datetime as dt
import io
import random
import re
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for
from persona.files.engines.xlsxfile import RECALCULATION_LIMIT
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_READ_JSON_BYTES, MAX_RENDER_BYTES, MAX_VALUE_CHARS
from persona.files.reads import XlsxRead
from persona.files.windows import CellWindow

from ._helpers import edit, no_ops
from ._xlsx import MAIN, STRICT_MAIN, Book, entries, parts, sheet

XLSX = engine_for("xlsx")
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "xlsx"
SHEET1 = "xl/worksheets/sheet1.xml"
SHEET2 = "xl/worksheets/sheet2.xml"


def _set(sheet_name: str, *cells: dict[str, Any]) -> dict[str, Any]:
    return {"op": "set_cells", "sheet": sheet_name, "cells": list(cells)}


def _apply(data: bytes, *ops: dict[str, Any]) -> bytes:
    return bytes(XLSX.apply(data, edit("xlsx", *ops)).data)


def _read(data: bytes, window: CellWindow | None = None) -> XlsxRead:
    read = XLSX.inspect(data, window)
    assert isinstance(read, XlsxRead)
    return read


def _cells(data: bytes, window: CellWindow | None = None) -> dict[str, tuple[Any, Any, Any]]:
    return {c.ref: (c.value, c.formula, c.cached_value) for c in _read(data, window).cells}


ROWS = (
    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" s="4"><v>0.5</v></c></row>'
    '<row r="3" spans="1:2"><c r="A3"><v>7</v></c></row>'
)


def _book(rows: str = ROWS, **kwargs: Any) -> bytes:  # noqa: ANN401
    return Book(
        [("S", sheet(rows, before='<dimension ref="A1:B3"/>'))], shared_strings=["x"], **kwargs
    ).build()


def _only_changed(before: bytes, after: bytes) -> dict[str, bytes]:
    """The parts whose bytes differ, asserting order and compression are kept."""
    old, new = parts(before), parts(after)
    kept = [e for e in entries(before) if e[0] in new]
    assert entries(after)[: len(kept)] == kept
    return {name: new[name] for name in new if old.get(name) != new[name]}


# ----- writing cells --------------------------------------------------------------------


def test_writing_a_cell_changes_its_bytes_and_nothing_else() -> None:
    data = _book()
    out = _apply(data, _set("S", {"ref": "B1", "value": 0.75}))
    changed = _only_changed(data, out)
    assert set(changed) == {SHEET1, "xl/workbook.xml"}
    assert changed[SHEET1] == parts(data)[SHEET1].replace(
        b'<c r="B1" s="4"><v>0.5</v></c>', b'<c r="B1" s="4"><v>0.75</v></c>'
    )
    assert changed["xl/workbook.xml"] == parts(data)["xl/workbook.xml"].replace(
        b'<calcPr calcId="191029"/>', b'<calcPr calcId="191029" fullCalcOnLoad="1"/>'
    )


def test_a_new_cell_goes_in_its_sorted_place_and_grows_spans_and_dimension() -> None:
    data = _book()
    out = parts(_apply(data, _set("S", {"ref": "C3", "value": "hi"})))[SHEET1]
    assert out == parts(data)[SHEET1].replace(
        b'<dimension ref="A1:B3"/>', b'<dimension ref="A1:C3"/>'
    ).replace(
        b'<row r="3" spans="1:2"><c r="A3"><v>7</v></c></row>',
        b'<row r="3" spans="1:3"><c r="A3"><v>7</v></c>'
        b'<c r="C3" t="inlineStr"><is><t>hi</t></is></c></row>',
    )


def test_a_new_row_goes_between_or_after_the_rows() -> None:
    data = _book()
    out = parts(_apply(data, _set("S", {"ref": "A2", "value": True}, {"ref": "A9", "value": 1})))
    assert out[SHEET1] == parts(data)[SHEET1].replace(
        b'<dimension ref="A1:B3"/>', b'<dimension ref="A1:B9"/>'
    ).replace(b'<row r="3"', b'<row r="2"><c r="A2" t="b"><v>1</v></c></row><row r="3"').replace(
        b"</row></sheetData>", b'</row><row r="9"><c r="A9"><v>1</v></c></row></sheetData>'
    )


def test_self_closing_sheet_data_rows_and_cells_open_to_take_a_value() -> None:
    empty = Book([("S", sheet("").replace("<sheetData></sheetData>", "<sheetData/>"))]).build()
    out = parts(_apply(empty, _set("S", {"ref": "B2", "value": 5})))[SHEET1]
    assert b'<sheetData><row r="2"><c r="B2"><v>5</v></c></row></sheetData>' in out
    rows = '<row r="2" spans="1:1" ht="20" customHeight="1"/><row r="3"><c r="A3" s="1"/></row>'
    data = Book([("S", sheet(rows))]).build()
    out = parts(_apply(data, _set("S", {"ref": "B2", "value": 5}, {"ref": "A3", "value": 3})))[
        SHEET1
    ]
    assert out == parts(data)[SHEET1].replace(
        b'<row r="2" spans="1:1" ht="20" customHeight="1"/>',
        b'<row r="2" spans="1:2" ht="20" customHeight="1"><c r="B2"><v>5</v></c></row>',
    ).replace(b'<c r="A3" s="1"/>', b'<c r="A3" s="1"><v>3</v></c>')


def test_any_namespace_prefix_is_kept_in_what_is_written() -> None:
    rows = (
        '<x:row r="1"><x:c r="A1"><x:v>1</x:v></x:c>'
        '<x:c r="C1"><x:f>A1</x:f><x:v>1</x:v></x:c></x:row>'
    )
    data = Book([("S", sheet(rows, prefix="x"))]).build()
    out = parts(_apply(data, _set("S", {"ref": "B1", "value": "t"}, {"ref": "A2", "value": 2})))
    assert out[SHEET1] == parts(data)[SHEET1].replace(
        b'<x:c r="C1"><x:f>A1</x:f><x:v>1</x:v></x:c></x:row>',
        b'<x:c r="B1" t="inlineStr"><x:is><x:t>t</x:t></x:is></x:c>'
        b'<x:c r="C1"><x:f>A1</x:f></x:c></x:row>'
        b'<x:row r="2"><x:c r="A2"><x:v>2</x:v></x:c></x:row>',
    )


def test_rows_and_cells_without_r_are_numbered_as_the_spec_numbers_them() -> None:
    rows = "<row><c><v>1</v></c><c><v>2</v></c></row><row><c><v>3</v></c></row>"
    data = Book([("S", sheet(rows))]).build()
    assert _cells(data) == {"A1": (1, None, None), "B1": (2, None, None), "A2": (3, None, None)}
    out = _apply(data, _set("S", {"ref": "B1", "value": 9}, {"ref": "C2", "value": 4}))
    assert parts(out)[SHEET1] == parts(data)[SHEET1].replace(
        b"<c><v>2</v></c>", b'<c r="B1"><v>9</v></c>'
    ).replace(b"<c><v>3</v></c></row>", b'<c><v>3</v></c><c r="C2"><v>4</v></c></row>')
    assert _cells(out) == {
        "A1": (1, None, None),
        "B1": (9, None, None),
        "A2": (3, None, None),
        "C2": (4, None, None),
    }


@pytest.mark.parametrize(
    ("value", "written"),
    [
        (12, b'<c r="A3"><v>12</v></c>'),
        (-0.1, b'<c r="A3"><v>-0.1</v></c>'),
        (1e20, b'<c r="A3"><v>1e+20</v></c>'),
        (False, b'<c r="A3" t="b"><v>0</v></c>'),
        ("=SUM(A1)", b'<c r="A3" t="inlineStr"><is><t>=SUM(A1)</t></is></c>'),
        ("a & <b>", b'<c r="A3" t="inlineStr"><is><t>a &amp; &lt;b&gt;</t></is></c>'),
        ("_x0041_", b'<c r="A3" t="inlineStr"><is><t>_x005F_x0041_</t></is></c>'),
        ("bell\x07", b'<c r="A3" t="inlineStr"><is><t>bell_x0007_</t></is></c>'),
        (" pad ", b'<c r="A3" t="inlineStr"><is><t xml:space="preserve"> pad </t></is></c>'),
        (None, b""),
    ],
)
def test_each_kind_of_value_is_written_and_reads_back(value: Any, written: bytes) -> None:  # noqa: ANN401
    data = _book()
    out = _apply(data, _set("S", {"ref": "A3", "value": value}))
    sheet_xml = parts(out)[SHEET1]
    assert sheet_xml == parts(data)[SHEET1].replace(b'<c r="A3"><v>7</v></c>', written)
    assert _cells(out).get("A3", (None,))[0] == value


def test_text_that_starts_with_equals_is_a_string_and_only_the_formula_field_writes_one() -> None:
    out = _apply(
        _book(), _set("S", {"ref": "C1", "value": "=1+1"}, {"ref": "D1", "formula": "=1+1"})
    )
    assert _cells(out)["C1"] == ("=1+1", None, None)
    assert _cells(out)["D1"] == (None, "=1+1", None)
    assert b'<c r="D1"><f>1+1</f></c>' in parts(out)[SHEET1]


def test_emptying_a_cell_keeps_its_style_and_an_unstyled_cell_goes() -> None:
    data = _book()
    out = parts(_apply(data, _set("S", {"ref": "B1", "value": None}, {"ref": "A3", "value": None})))
    assert out[SHEET1] == parts(data)[SHEET1].replace(
        b'<c r="B1" s="4"><v>0.5</v></c>', b'<c r="B1" s="4"/>'
    ).replace(b'<c r="A3"><v>7</v></c>', b"")


def test_a_later_write_to_the_same_cell_wins() -> None:
    out = _apply(
        _book(), _set("S", {"ref": "A3", "value": 1}), _set("S", {"ref": "A3", "value": 2})
    )
    assert _cells(out)["A3"] == (2, None, None)


def test_a_sheet_name_matches_ignoring_case() -> None:
    assert _cells(_apply(_book(), _set("s", {"ref": "A3", "value": 1})))["A3"] == (1, None, None)


def test_no_operations_leave_the_bytes_identical() -> None:
    data = _book()
    assert XLSX.apply(data, no_ops("xlsx")).data == data


def test_stored_entries_stay_stored() -> None:
    data = Book([("S", sheet(ROWS))], stored=True).build()
    out = _apply(data, _set("S", {"ref": "A3", "value": 1}))
    assert {method for _, method in entries(out)} == {zipfile.ZIP_STORED}


# ----- recalculation (D-FV0-12) ---------------------------------------------------------


def test_cached_values_go_from_every_formula_in_every_sheet() -> None:
    first = (
        '<row r="1"><c r="A1"><v>1</v></c><c r="B1" t="str"><f>"a"&amp;"b"</f><v>ab</v></c></row>'
    )
    second = '<row r="1"><c r="A1" s="1"><f>S!A1*2</f><v>2</v></c></row>'
    plain = '<row r="1"><c r="A1"><v>5</v></c></row>'
    data = Book([("S", sheet(first)), ("T", sheet(second)), ("U", sheet(plain))]).build()
    out = _apply(data, _set("S", {"ref": "A1", "value": 3}))
    changed = _only_changed(data, out)
    assert changed[SHEET1] == parts(data)[SHEET1].replace(
        b'<c r="A1"><v>1</v></c>', b'<c r="A1"><v>3</v></c>'
    ).replace(
        b'<c r="B1" t="str"><f>"a"&amp;"b"</f><v>ab</v></c>', b'<c r="B1"><f>"a"&amp;"b"</f></c>'
    )
    assert changed[SHEET2] == parts(data)[SHEET2].replace(b"<v>2</v>", b"")
    assert "xl/worksheets/sheet3.xml" not in changed  # no formula: not touched
    assert _cells(out, CellWindow(sheet="T"))["A1"] == (None, "=S!A1*2", None)


def test_an_array_formula_and_a_data_table_lose_every_cached_value_in_their_range() -> None:
    rows = (
        '<row r="1"><c r="A1"><v>1</v></c>'
        '<c r="E1"><f t="array" ref="E1:E2">A1:A2*2</f><v>2</v></c>'
        '<c r="G1"><f t="dataTable" ref="G1:G2" dt2D="0" dtr="0" r1="A1"/><v>9</v></c></row>'
        '<row r="2"><c r="A2"><v>2</v></c><c r="E2"><v>4</v></c>'
        '<c r="G2" t="e"><v>#N/A</v></c></row>'
    )
    data = Book([("S", sheet(rows))]).build()
    out = parts(_apply(data, _set("S", {"ref": "A1", "value": 5})))[SHEET1]
    assert out == parts(data)[SHEET1].replace(
        b'<c r="A1"><v>1</v></c>', b'<c r="A1"><v>5</v></c>'
    ).replace(b'ref="E1:E2">A1:A2*2</f><v>2</v>', b'ref="E1:E2">A1:A2*2</f>').replace(
        b'r1="A1"/><v>9</v>', b'r1="A1"/>'
    ).replace(b'<c r="E2"><v>4</v></c>', b'<c r="E2"></c>').replace(
        b'<c r="G2" t="e"><v>#N/A</v></c>', b'<c r="G2"></c>'
    )


def test_calc_chain_goes_with_its_relationship_and_content_type() -> None:
    data = _book(calc_chain=True)
    out = _apply(data, _set("S", {"ref": "A3", "value": 1}))
    after = parts(out)
    assert "xl/calcChain.xml" not in after
    before = parts(data)
    assert after["xl/_rels/workbook.xml.rels"] == re.sub(
        rb'<Relationship Id="rIdC"[^>]*/>', b"", before["xl/_rels/workbook.xml.rels"]
    )
    assert after["[Content_Types].xml"] == re.sub(
        rb'<Override PartName="/xl/calcChain.xml"[^>]*/>', b"", before["[Content_Types].xml"]
    )


@pytest.mark.parametrize(
    ("children", "expected"),
    [
        ('<calcPr calcId="1" fullCalcOnLoad="0"/>', '<calcPr calcId="1" fullCalcOnLoad="1"/>'),
        ('<calcPr fullCalcOnLoad="1"/>', '<calcPr fullCalcOnLoad="1"/>'),
        (
            "<definedNames/><extLst><ext uri='x'/></extLst>",
            "<definedNames/><calcPr fullCalcOnLoad=\"1\"/><extLst><ext uri='x'/></extLst>",
        ),
        ("", '<calcPr fullCalcOnLoad="1"/>'),
    ],
)
def test_full_calc_on_load_is_set_in_its_place(children: str, expected: str) -> None:
    pr = "<bookViews><workbookView><extLst><ext uri='v'/></extLst></workbookView></bookViews>"
    data = _book(workbook_children=children, workbook_pr=pr)
    out = parts(_apply(data, _set("S", {"ref": "A3", "value": 1})))["xl/workbook.xml"]
    before = parts(data)["xl/workbook.xml"]
    if children:
        assert out == before.replace(children.encode(), expected.encode())
    else:  # no calcPr and nothing after it: it goes last
        assert out == before.replace(b"</workbook>", expected.encode() + b"</workbook>")


def test_a_shared_formula_dependent_can_be_written_and_the_group_is_untouched() -> None:
    rows = (
        '<row r="1"><c r="A1"><v>1</v></c>'
        '<c r="B1"><f t="shared" ref="B1:B3" si="0">A1*2</f><v>2</v></c></row>'
        '<row r="2"><c r="A2"><v>2</v></c><c r="B2"><f t="shared" si="0"/><v>4</v></c></row>'
        '<row r="3"><c r="A3"><v>3</v></c><c r="B3"><f t="shared" si="0"/><v>6</v></c></row>'
    )
    data = Book([("S", sheet(rows))]).build()
    assert _cells(data)["B3"] == (None, "=A3*2", 6)
    out = _apply(data, _set("S", {"ref": "B2", "value": 0}))
    assert parts(out)[SHEET1] == parts(data)[SHEET1].replace(
        b'<c r="B2"><f t="shared" si="0"/><v>4</v></c>', b'<c r="B2"><v>0</v></c>'
    ).replace(b"A1*2</f><v>2</v>", b"A1*2</f>").replace(b'si="0"/><v>6</v>', b'si="0"/>')
    assert _cells(out)["B3"] == (None, "=A3*2", None)


# ----- refusals for a cell --------------------------------------------------------------

ARRAY_ROWS = (
    '<row r="1"><c r="A1"><v>1</v></c><c r="B1"><f t="shared" ref="B1:B2" si="0">A1</f></c>'
    '<c r="E1"><f t="array" ref="E1:E2">A1:A2</f></c></row>'
    '<row r="2"><c r="B2"><f t="shared" si="0"/></c><c r="E2"/></row>'
)
TABLE = (
    f'<table xmlns="{MAIN}" id="1" name="T" displayName="T" ref="A5:C8"><tableColumns count="3">'
    '<tableColumn id="1" name="a"/><tableColumn id="2" name="b"/><tableColumn id="3" name="c"/>'
    "</tableColumns></table>"
)
PIVOT = (
    f'<pivotTableDefinition xmlns="{MAIN}" name="P" cacheId="1" dataCaption="Values">'
    '<location ref="H5:I9" firstHeaderRow="1" firstDataRow="1" firstDataCol="1" rowPageCount="1" '
    'colPageCount="1"/></pivotTableDefinition>'
)


def _refusing_book() -> bytes:
    return Book(
        [("S", sheet(ARRAY_ROWS))],
        parts={
            "xl/tables/table1.xml": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.table+xml",
                TABLE.encode(),
            ),
            "xl/pivotTables/pivotTable1.xml": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.pivotTable+xml",
                PIVOT.encode(),
            ),
        },
        sheet_rels={
            1: [("table", "../tables/table1.xml"), ("pivotTable", "../pivotTables/pivotTable1.xml")]
        },
    ).build()


@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        ("E1", "in_array_formula"),
        ("E2", "in_array_formula"),
        ("B1", "shared_formula_master"),
        ("A5", "table_header"),
        ("C5", "table_header"),
        ("H5", "in_pivot_table"),
        ("I9", "in_pivot_table"),
        ("H3", "in_pivot_table"),  # the page field above the pivot
        ("XFE1", "out_of_range"),
        ("A1048577", "out_of_range"),
    ],
)
def test_a_cell_that_cannot_be_written_safely_is_refused(ref: str, reason: str) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(
            _refusing_book(),
            edit("xlsx", _set("S", {"ref": "A1", "value": 1}), _set("S", {"ref": ref, "value": 1})),
        )
    assert (caught.value.reason, caught.value.operation_number) == (reason, 2)


def test_a_write_inside_a_data_table_is_refused_too() -> None:
    rows = (
        '<row r="1"><c r="A1"><v>1</v></c><c r="G1"><f t="dataTable" ref="G1:G2" dt2D="0" '
        'dtr="0" r1="A1"/><v>9</v></c></row><row r="2"><c r="G2"><v>8</v></c></row>'
    )
    data = Book([("S", sheet(rows))]).build()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": "G2", "value": 1})))
    assert caught.value.reason == "in_array_formula"


@pytest.mark.parametrize("ref", ["B2", "A6", "C8", "G5", "J9", "H2", "XFD1048576"])
def test_the_cells_next_to_them_can_be_written(ref: str) -> None:
    out = _apply(_refusing_book(), _set("S", {"ref": ref, "value": 1}))
    assert _cells(out, CellWindow(sheet="S", cell_range=ref))[ref] == (1, None, None)


def test_no_such_sheet() -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(_book(), edit("xlsx", _set("Nope", {"ref": "A1", "value": 1})))
    assert caught.value.reason == "no_such_sheet"


@pytest.mark.parametrize(
    "rows",
    [
        '<row r="1"><c r="A1"><v>1</v></c></row><!-- <row r="2"> -->',
        '<row r="1"><c r="A1" t="inlineStr"><is><t><![CDATA[<c r="B1">]]></t></is></c></row>',
        '<row r="2"><c r="A2"><v>1</v></c></row><row r="1"><c r="A1"><v>1</v></c></row>',
        '<row r="1"><c r="B1"><v>1</v></c><c r="A1"><v>1</v></c></row>',
        '<row r="1">text<c r="A1"><v>1</v></c></row>',
        '<row r="\u0661"><c r="A1"><v>1</v></c></row>',  # an Arabic-Indic digit is not a row
    ],
)
def test_a_sheet_the_scanner_should_not_trust_is_refused(rows: str) -> None:
    data = Book([("S", sheet(rows))]).build()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": "C1", "value": 1})))
    assert caught.value.reason == "unsupported_layout"


def test_a_sheet_with_a_comment_still_reads_exactly() -> None:
    rows = '<row r="1"><c r="A1"><v>1</v></c></row><!-- <row r="2"><c r="A2"><v>9</v></c></row> -->'
    data = Book([("S", sheet(rows))]).build()
    assert _cells(data, CellWindow(sheet="S", cell_range="A1:B5")) == {"A1": (1, None, None)}


def test_a_part_with_a_doctype_is_corrupt() -> None:
    xml = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]>' + sheet('<row r="1"/>')
    data = Book([("S", xml)]).build()
    with pytest.raises(CorruptDocumentError):
        XLSX.inspect(data, None)
    with pytest.raises(CorruptDocumentError):
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": "A1", "value": 1})))


def test_a_comment_hiding_a_tag_in_a_small_part_is_refused_not_followed() -> None:
    """Without the refusal, the commented calcPr would be the one given fullCalcOnLoad."""
    data = _book(workbook_children='<!-- <calcPr calcId="1"/> -->')
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": "A1", "value": 1})))
    assert caught.value.reason == "unsupported_layout"


@pytest.mark.parametrize("part", ["xl/sharedStrings.xml", "xl/workbook.xml"])
def test_a_doctype_in_a_small_part_is_refused_before_it_is_parsed(part: str) -> None:
    """expat would expand an internal entity; the part is refused before it is parsed."""
    data = _book()
    original = parts(data)
    doctype = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]>'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in original.items():
            archive.writestr(name, doctype + body if name == part else body)
    with pytest.raises(CorruptDocumentError) as caught:
        XLSX.inspect(out.getvalue(), None)
    assert caught.value.context["reason"] == "xml_doctype"


# ----- refusals for the whole workbook --------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("xlsxwriter_macros.xlsm", "workbook_has_macros"),
        ("xlsxwriter_chart.xlsx", "workbook_has_drawings"),
        ("xlsxwriter_image.xlsx", "workbook_has_drawings"),
        ("xlsxwriter_textbox.xlsx", "workbook_has_drawings"),
    ],
)
def test_macros_and_drawings_are_read_but_never_edited(fixture: str, reason: str) -> None:
    data = (FIXTURES / fixture).read_bytes()
    read = _read(data)
    assert (read.editable, read.not_editable_reason) == (False, reason)
    assert read.cells
    with pytest.raises(FileEditWouldDamageError) as caught:
        XLSX.apply(data, edit("xlsx", _set(read.sheet, {"ref": "A1", "value": 1})))
    assert caught.value.reason == reason


@pytest.mark.parametrize(
    ("vml", "editable"),
    [
        (b'<xml><v:shape><x:ClientData ObjectType="Note"/></v:shape></xml>', True),
        (b'<xml><v:shape><x:ClientData ObjectType="Button"/></v:shape></xml>', False),
        (b'<xml><v:shape><v:imagedata o:relid="rId1"/></v:shape></xml>', False),
    ],
)
def test_vml_with_only_comment_boxes_is_not_a_drawing(vml: bytes, editable: bool) -> None:
    data = Book(
        [("S", sheet(ROWS))],
        parts={"xl/drawings/vmlDrawing1.vml": (None, vml)},
        defaults={"vml": "application/vnd.openxmlformats-officedocument.vmlDrawing"},
    ).build()
    assert _read(data).editable is editable


def test_strict_open_xml_is_read_but_not_edited() -> None:
    data = Book(
        [("S", sheet(ROWS).replace(MAIN, STRICT_MAIN))],
        shared_strings=["x"],
        main_namespace=STRICT_MAIN,
    ).build()
    read = _read(data)
    assert (read.editable, read.not_editable_reason) == (False, "strict_ooxml")
    assert _cells(data)["A3"] == (7, None, None)
    with pytest.raises(FileEditWouldDamageError) as caught:
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": "A1", "value": 1})))
    assert caught.value.reason == "strict_ooxml"


# ----- reading --------------------------------------------------------------------------


def _serial(day: dt.datetime, epoch: dt.datetime = dt.datetime(1899, 12, 30)) -> float:
    return (day - epoch).total_seconds() / 86400


def test_a_read_shows_each_kind_of_value() -> None:
    day = _serial(dt.datetime(2026, 10, 10))
    moment = _serial(dt.datetime(2026, 10, 10, 9, 30))
    rows = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c>'
        '<c r="B1" t="inlineStr"><is><r><t>rich </t></r><r><rPr><b/></rPr><t>text</t></r>'
        "<rPh><t>skip</t></rPh></is></c>"
        '<c r="C1" t="b"><v>1</v></c><c r="D1" t="e"><v>#DIV/0!</v></c>'
        '<c r="E1"><v>12</v></c><c r="F1"><v>1.5</v></c>'
        f'<c r="G1" s="1"><v>{day}</v></c><c r="H1" s="2"><v>{moment}</v></c>'
        '<c r="I1" s="3"><v>0.5</v></c><c r="J1" s="4"><v>0.25</v></c>'
        '<c r="K1" t="str"><f>A1&amp;"!"</f><v>x!</v></c><c r="L1"><f>1</f><v></v></c></row>'
    )
    data = Book([("S", sheet(rows))], shared_strings=["x"]).build()
    assert _cells(data) == {
        "A1": ("x", None, None),
        "B1": ("rich text", None, None),
        "C1": (True, None, None),
        "D1": ("#DIV/0!", None, None),
        "E1": (12, None, None),
        "F1": (1.5, None, None),
        "G1": ("2026-10-10", None, None),
        "H1": ("2026-10-10T09:30:00", None, None),
        "I1": ("12:00:00", None, None),
        "J1": (0.25, None, None),
        "K1": (None, '=A1&"!"', "x!"),
        "L1": (None, "=1", None),  # an empty cached value is no value
    }


def test_early_1900_serials_follow_excels_calendar() -> None:
    """Excel counts a 29 February 1900 that never was (serial 60): days before it are
    one off from a plain count, and serial 60 itself is shown as the number."""
    rows = "".join(
        f'<c r="{c}1" s="1"><v>{v}</v></c>' for c, v in zip("ABCD", (1, 59, 60, 61), strict=True)
    )
    data = Book([("S", sheet(f'<row r="1">{rows}</row>'))]).build()
    assert _cells(data) == {
        "A1": ("1900-01-01", None, None),
        "B1": ("1900-02-28", None, None),
        "C1": (60, None, None),
        "D1": ("1900-03-01", None, None),
    }


def test_dates_follow_the_workbooks_1904_epoch() -> None:
    rows = '<row r="1"><c r="A1" s="1"><v>0</v></c><c r="B1" s="1"><v>1</v></c></row>'
    data = Book([("S", sheet(rows))], workbook_pr='<workbookPr date1904="1"/>').build()
    assert _cells(data) == {"A1": ("1904-01-01", None, None), "B1": ("1904-01-02", None, None)}


def test_the_sheets_their_used_ranges_and_hidden_state() -> None:
    plain = (
        '<row r="2"><c r="B2"><v>1</v></c><c r="D2"><v>1</v></c></row>'
        '<row r="7"><c r="C7"><v>1</v></c></row>'
    )
    data = Book(
        [("S", sheet(ROWS, before='<dimension ref="A1:B3"/>')), ("H", sheet(plain))],
        sheet_states={"H": "hidden"},
    ).build()
    read = _read(data)
    assert [(s.name, s.number, s.used_range, s.hidden) for s in read.sheets] == [
        ("S", 1, "A1:B3", False),
        ("H", 2, "B2:D7", True),
    ]
    assert read.sheet == "S"
    assert read.window == CellWindow(sheet="S", cell_range="A1:B3")
    assert RECALCULATION_LIMIT in read.limits
    assert RECALCULATION_LIMIT == (
        "Formulas show no value in viewers that do not calculate, until the file is opened "
        "in a spreadsheet application."
    )


def test_a_read_of_a_sheet_that_is_not_there_is_refused() -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.inspect(_book(), CellWindow(sheet="Nope"))
    assert caught.value.reason == "no_such_sheet"


def test_a_long_value_is_cut_and_marked() -> None:
    long = "y" * (MAX_VALUE_CHARS + 10)
    rows = f'<row r="1"><c r="A1" t="inlineStr"><is><t>{long}</t></is></c></row>'
    read = _read(Book([("S", sheet(rows))]).build())
    assert len(str(read.cells[0].value)) == MAX_VALUE_CHARS
    assert read.cells[0].truncated
    assert read.truncated


def test_a_window_stops_at_its_cell_count_and_the_read_bound() -> None:
    many = "".join(
        f'<row r="{r}"><c r="A{r}"><v>{r}</v></c><c r="B{r}"><v>{r}</v></c></row>'
        for r in range(1, 1_502)
    )
    read = _read(Book([("S", sheet(many))]).build())
    assert len(read.cells) == 2_000
    assert read.truncated
    text = "\x01" * MAX_VALUE_CHARS
    wide = "".join(
        f'<row r="{r}"><c r="A{r}" t="inlineStr"><is><t>{text}</t></is></c></row>'
        for r in range(1, 400)
    )
    read = _read(Book([("S", sheet(wide))]).build())
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES
    assert read.truncated


def test_a_render_is_bounded_and_says_where_to_go_on() -> None:
    rows = "".join(
        f'<row r="{r}"><c r="A{r}" t="inlineStr"><is><t>{"z" * 200}</t></is></c></row>'
        for r in range(1, 1_000)
    )
    rendered = XLSX.render(Book([("S", sheet(rows))]).build(), None)
    assert len(rendered.text.encode()) <= MAX_RENDER_BYTES
    assert rendered.truncated
    assert isinstance(rendered.next_window, CellWindow)
    assert rendered.next_window.cell_range is not None
    assert rendered.next_window.cell_range.startswith("A")


# ----- real files: every part not named stays byte for byte ------------------------------

EDITABLE = [
    "xlsxwriter_table.xlsx",
    "xlsxwriter_arrays.xlsx",
    "xlsxwriter_sparkline.xlsx",
    "xlsxwriter_comments.xlsx",
    "xlsxwriter_validation.xlsx",
    "libreoffice_pivot.xlsx",
    "libreoffice_external_link.xlsx",
    "libreoffice_names_comment.xlsx",
    "libreoffice_data_bars.xlsx",
]


def _cell_map(xml: bytes) -> tuple[bytes, bytes, dict[str, ElementTree.Element]]:
    """The bytes before and after sheetData, and each cell by reference."""
    start = re.search(rb"<(?:\w+:)?sheetData[\s/>]", xml)
    assert start is not None
    end = xml.rfind(b"sheetData>") + len(b"sheetData>")
    root = ElementTree.fromstring(xml)
    cells = {c.get("r", ""): c for c in root.iter(f"{{{MAIN}}}c")}
    return xml[: start.start()], xml[end:], cells


def _without_cache(cell: ElementTree.Element) -> bytes:
    copy = ElementTree.fromstring(ElementTree.tostring(cell))
    copy.attrib.pop("t", None)
    for child in list(copy):
        if child.tag in (f"{{{MAIN}}}v", f"{{{MAIN}}}is"):
            copy.remove(child)
    return ElementTree.tostring(copy)


@pytest.mark.parametrize("fixture", EDITABLE)
def test_an_edit_of_a_real_file_changes_only_what_it_names(fixture: str) -> None:
    data = (FIXTURES / fixture).read_bytes()
    target = _read(data).sheet
    out = _apply(
        data, _set(target, {"ref": "K20", "value": "new"}, {"ref": "L20", "formula": "=1"})
    )
    changed = _only_changed(data, out)
    before, after = parts(data), parts(out)
    for name in set(changed) - {"xl/workbook.xml"}:
        assert name.startswith("xl/worksheets/sheet"), name
        head, tail, old_cells = _cell_map(before[name])
        new_head, new_tail, new_cells = _cell_map(after[name])
        assert re.sub(rb"<dimension[^>]*/>", b"", new_head) == re.sub(
            rb"<dimension[^>]*/>", b"", head
        )
        assert new_tail == tail
        written = {"K20", "L20"} if name == SHEET1 else set()
        assert set(new_cells) == set(old_cells) | written
        for ref, cell in old_cells.items():
            if ElementTree.tostring(new_cells[ref]) != ElementTree.tostring(cell):
                assert _without_cache(new_cells[ref]) == _without_cache(cell), (name, ref)
    if "xl/workbook.xml" in changed:
        old, new = before["xl/workbook.xml"], after["xl/workbook.xml"]
        tag = re.search(rb"<calcPr[^>]*>", old)
        if tag is not None:
            new_tag = re.search(rb"<calcPr[^>]*>", new)
            assert new_tag is not None
            assert new[: new_tag.start()] == old[: tag.start()]
            assert new[new_tag.end() :] == old[tag.end() :]
            assert b'fullCalcOnLoad="1"' in new_tag.group(0)
        else:
            assert re.sub(rb'<calcPr fullCalcOnLoad="1"/>', b"", new) == old
    assert _cells(out, CellWindow(sheet=target, cell_range="K20:L20")) == {
        "K20": ("new", None, None),
        "L20": (None, "=1", None),
    }


# ----- fuzz: random writes on random grids match a model, and openpyxl agrees ---------------


def _random_grid(rng: random.Random) -> tuple[bytes, dict[tuple[int, int], Any]]:
    """A grid with any prefix, rows and cells with or without ``r`` (where the spec's
    numbering allows it), shared and inline strings, styled empty cells and formulas."""
    prefix = rng.choice(["", "x"])
    p = prefix + ":" if prefix else ""
    strings = ["s0", "s1", "s2"]
    model: dict[tuple[int, int], Any] = {}
    rows_xml = []
    previous_row = 0
    for row in sorted(rng.sample(range(1, 12), rng.randint(0, 6))):
        cells = []
        previous_column = 0
        for column in sorted(rng.sample(range(1, 8), rng.randint(0, 4))):
            ref = f"{chr(64 + column)}{row}"
            named = f' r="{ref}"' if column != previous_column + 1 or rng.random() < 0.7 else ""
            previous_column = column
            roll = rng.random()
            if roll < 0.12:
                cells.append(f'<{p}c{named} s="4"/>')  # a percentage: numbers stay numbers
                continue
            if roll < 0.24:
                formula = f"A{rng.randint(1, 9)}*2"
                model[(row, column)] = ("formula", "=" + formula)
                cells.append(f"<{p}c{named}><{p}f>{formula}</{p}f><{p}v>3</{p}v></{p}c>")
                continue
            value = rng.choice([rng.randint(-5, 5), "t" + str(rng.randint(0, 9)), True, "shared"])
            if value == "shared":
                index = rng.randrange(len(strings))
                model[(row, column)] = strings[index]
                cells.append(f'<{p}c{named} t="s"><{p}v>{index}</{p}v></{p}c>')
            elif isinstance(value, bool):
                model[(row, column)] = value
                cells.append(f'<{p}c{named} t="b"><{p}v>1</{p}v></{p}c>')
            elif isinstance(value, int):
                model[(row, column)] = value
                cells.append(f"<{p}c{named}><{p}v>{value}</{p}v></{p}c>")
            else:
                model[(row, column)] = value
                cells.append(
                    f'<{p}c{named} t="inlineStr"><{p}is><{p}t>{value}</{p}t></{p}is></{p}c>'
                )
        if not cells and rng.random() < 0.5:
            continue
        row_named = f' r="{row}"' if row != previous_row + 1 or rng.random() < 0.7 else ""
        previous_row = row
        body = "".join(cells)
        rows_xml.append(f"<{p}row{row_named}>{body}</{p}row>" if cells else f"<{p}row{row_named}/>")
    xml = sheet(
        "".join(rows_xml),
        prefix=prefix,
        before=f'<{p}dimension ref="A1"/>' if rng.random() < 0.5 else "",
    )
    return Book([("S", xml)], shared_strings=strings).build(), model


def test_random_writes_match_a_model_of_the_grid() -> None:
    import openpyxl

    rng = random.Random(4)
    pool: list[Any] = [0, 7, -2.5, 1e-7, True, False, "a", " b ", "=x", "_x0041_", "a&b", None]
    for _ in range(300):
        data, model = _random_grid(rng)
        cells = []
        for _ in range(rng.randint(1, 8)):
            row, column = rng.randint(1, 14), rng.randint(1, 9)
            ref = f"{chr(64 + column)}{row}"
            if rng.random() < 0.15:
                formula = f"={chr(64 + rng.randint(1, 9))}{rng.randint(1, 9)}+1"
                cells.append({"ref": ref, "formula": formula})
                model[(row, column)] = ("formula", formula)
            else:
                value = rng.choice(pool)
                cells.append({"ref": ref, "value": value})
                if value is None:
                    model.pop((row, column), None)
                else:
                    model[(row, column)] = value
        out = _apply(data, _set("S", *cells))
        got = {}
        for ref, (value, formula, cached) in _cells(
            out, CellWindow(sheet="S", cell_range="A1:I14")
        ).items():
            assert cached is None  # D-FV0-12: no formula keeps a cached value after a write
            match = re.fullmatch(r"([A-Z])([0-9]+)", ref)
            assert match is not None
            key = (int(match.group(2)), ord(match.group(1)) - 64)
            got[key] = ("formula", formula) if formula is not None else value
        assert got == model, (data, cells)
        book = openpyxl.load_workbook(io.BytesIO(out))
        # openpyxl does not undo the spec's _x005F_ (an escaped underscore); Excel and
        # LibreOffice do, so the oracle's reading is normalised for that one rule.
        independent = {
            (c.row, c.column): ("formula", c.value)
            if c.data_type == "f"
            else c.value.replace("_x005F_", "_")
            if isinstance(c.value, str)
            else c.value
            for row in book["S"].iter_rows()
            for c in row
            if c.value is not None
        }
        assert independent == {k: v for k, v in model.items() if v not in ("",)}, (data, cells)


# ----- Review A, A-1: a part in another encoding is refused, never spliced ------------------

#: (codec, byte order mark, declared encoding); the BOM-less UTF-16 cases are ASCII text,
#: which would decode as UTF-8 but for its NUL bytes.
ENCODINGS = [
    ("utf-16-le", b"\xff\xfe", "UTF-16"),
    ("utf-16-be", b"\xfe\xff", "UTF-16"),
    ("utf-16-le", b"", "UTF-16"),
    ("utf-16-be", b"", "UTF-16"),
    ("utf-16-le", b"", None),
    ("utf-16-be", b"", None),
    ("latin-1", b"", "ISO-8859-1"),
    ("cp1252", b"", "windows-1252"),
]


def reencoded(data: bytes, part: str, codec: str, mark: bytes, declared: str | None) -> bytes:
    """``data`` with ``part`` rewritten in ``codec`` (other parts kept as they are)."""
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == part:
                head = f'<?xml version="1.0" encoding="{declared}"?>\n' if declared else ""
                body = mark + (head + body.decode()).encode(codec)
            archive.writestr(name, body)
    return out.getvalue()


def _latin_book() -> bytes:
    rows = '<row r="1"><c r="A1" t="inlineStr"><is><t>Ærøskøbing façade</t></is></c></row>'
    return Book([("S", sheet(rows))], shared_strings=["x"], calc_chain=True).build()


@pytest.mark.parametrize(("codec", "mark", "declared"), ENCODINGS)
@pytest.mark.parametrize("part", ["xl/worksheets/sheet1.xml", "xl/workbook.xml"])
def test_a_part_to_be_changed_in_another_encoding_is_refused(
    part: str, codec: str, mark: bytes, declared: str | None
) -> None:
    data = reencoded(_latin_book(), part, codec, mark, declared)
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": "B1", "value": "word"})))
    assert caught.value.reason == "unsupported_layout"
    assert caught.value.context["detail"] == f"part {part}"  # the encoding check, no other


@pytest.mark.parametrize(("codec", "mark", "declared"), ENCODINGS)
def test_adding_a_sheet_refuses_a_workbook_in_another_encoding(
    codec: str, mark: bytes, declared: str | None
) -> None:
    data = reencoded(_latin_book(), "xl/workbook.xml", codec, mark, declared)
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(data, edit("xlsx", {"op": "add_sheet", "name": "T", "position": 2}))
    assert caught.value.reason == "unsupported_layout"


@pytest.mark.parametrize(("codec", "mark", "declared"), ENCODINGS)
def test_a_part_the_edit_leaves_alone_may_be_in_any_encoding(
    codec: str, mark: bytes, declared: str | None
) -> None:
    """Only a part that is written must be UTF-8: another sheet stays byte for byte."""
    rows = '<row r="1"><c r="A1" t="inlineStr"><is><t>Straße</t></is></c></row>'
    book = Book([("S", sheet(rows)), ("T", sheet(rows))]).build()
    data = reencoded(book, "xl/worksheets/sheet2.xml", codec, mark, declared)
    out = _apply(data, _set("S", {"ref": "B1", "value": 1}))
    assert parts(out)["xl/worksheets/sheet2.xml"] == parts(data)["xl/worksheets/sheet2.xml"]


@pytest.mark.parametrize("part", ["xl/worksheets/sheet1.xml", "xl/workbook.xml"])
def test_a_utf32_part_is_never_written(part: str) -> None:
    """lxml cannot read an unmarked UTF-32 workbook (corrupt); a sheet is refused unread."""
    data = reencoded(_latin_book(), part, "utf-32-le", b"", None)
    with pytest.raises((UnsupportedFileOperationError, CorruptDocumentError)):
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": "B1", "value": "word"})))


def test_a_sheet_with_a_long_utf8_declaration_is_spliced() -> None:
    """Review A, B-2: whitespace inside a declaration is unbounded in XML."""
    head = f'<?xml version="1.0"{" " * 5000}encoding="UTF-8"?>\n'
    data = Book([("S", head + sheet('<row r="1"><c r="A1"><v>1</v></c></row>'))]).build()
    out = _apply(data, _set("S", {"ref": "B1", "value": 2}))
    assert parts(out)["xl/worksheets/sheet1.xml"].startswith(head.encode())
    assert _cells(out, CellWindow(sheet="S", cell_range="A1:B1"))["B1"] == (2, None, None)
