"""What a cell write may silently get wrong, and does not: dates, merged ranges, a sheet
renamed under a formula of the same edit, and a signed workbook."""

from __future__ import annotations

import io
import re
from typing import Any

import openpyxl
import pytest
from persona.files.engines import engine_for
from persona.files.engines.xlsxfile import LIMITS
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.reads import XlsxRead
from persona.files.windows import CellWindow

from ._helpers import edit
from ._xlsx import Book, parts, sheet

XLSX = engine_for("xlsx")
SHEET1 = "xl/worksheets/sheet1.xml"
EPOCH_1904 = '<workbookPr date1904="1"/>'


def _set(sheet_name: str, *cells: dict[str, Any]) -> dict[str, Any]:
    return {"op": "set_cells", "sheet": sheet_name, "cells": list(cells)}


def _apply(data: bytes, *ops: dict[str, Any]) -> bytes:
    return bytes(XLSX.apply(data, edit("xlsx", *ops)).data)


def _read(data: bytes, window: CellWindow | None = None) -> XlsxRead:
    read = XLSX.inspect(data, window)
    assert isinstance(read, XlsxRead)
    return read


def _value(data: bytes, ref: str) -> Any:  # noqa: ANN401
    return next(c.value for c in _read(data).cells if c.ref == ref)


def _notes(data: bytes) -> tuple[str, ...]:
    """What a read says about this workbook, past what every read says."""
    read = _read(data)
    assert read.limits[: len(LIMITS)] == LIMITS
    return read.limits[len(LIMITS) :]


def _book(rows: str, *, after: str = "", workbook_pr: str = "") -> bytes:
    return Book([("S", sheet(rows, after=after))], workbook_pr=workbook_pr).build()


def _cell(style: int, number: float | str) -> str:
    return f'<row r="1"><c r="A1" s="{style}"><v>{number}</v></c></row>'


# ----- dates ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("style", "text", "serial"),
    [
        (1, "2024-02-15", "45337"),
        (1, "1900-01-01", "1"),
        (1, "1900-02-28", "59"),
        (1, "1900-03-01", "61"),
        (2, "2024-02-15T06:00:00", "45337.25"),
        (2, "2024-02-15", "45337"),
        (3, "18:00:00", "0.75"),
        (3, "00:00:00", "0"),
    ],
)
def test_a_date_written_as_a_read_shows_it_is_stored_as_a_date(
    style: int, text: str, serial: str
) -> None:
    out = _apply(_book(_cell(style, 45000)), _set("S", {"ref": "A1", "value": text}))
    assert f'<c r="A1" s="{style}"><v>{serial}</v></c>'.encode() in parts(out)[SHEET1]
    assert _value(out, "A1") == text
    assert _notes(out) == ()
    assert openpyxl.load_workbook(io.BytesIO(out))["S"]["A1"].data_type in ("d", "n")


def test_a_date_is_stored_in_the_workbooks_own_epoch() -> None:
    data = _book(_cell(1, 0), workbook_pr=EPOCH_1904)
    out = _apply(data, _set("S", {"ref": "A1", "value": "1904-01-03"}))
    assert b'<c r="A1" s="1"><v>2</v></c>' in parts(out)[SHEET1]
    assert _value(out, "A1") == "1904-01-03"


@pytest.mark.parametrize("epoch", ["", EPOCH_1904])
@pytest.mark.parametrize("style", [1, 2, 3])
def test_every_date_a_read_shows_writes_back_as_the_same_moment(style: int, epoch: str) -> None:
    numbers = [1, 58.5, 61, 45306.4, 45306.123456, 0.4, 0.9999, 2950000]
    for number in numbers:
        data = _book(_cell(style, number), workbook_pr=epoch)
        shown = _value(data, "A1")
        assert isinstance(shown, str)
        out = _apply(data, _set("S", {"ref": "A1", "value": shown}))
        written = re.search(rb'<c r="A1" s="\d"><v>([^<]+)</v>', parts(out)[SHEET1])
        assert written is not None, (number, shown)
        assert float(written.group(1)) == pytest.approx(number, abs=1e-8)
        assert _value(out, "A1") == shown


def test_a_time_cell_that_also_holds_a_day_shows_the_day() -> None:
    assert _value(_book(_cell(3, 45337.25)), "A1") == "2024-02-15T06:00:00"
    assert _value(_book(_cell(3, 0.25)), "A1") == "06:00:00"


@pytest.mark.parametrize(
    ("style", "text"),
    [
        (0, "2024-02-15"),  # no date format
        (4, "2024-02-15"),  # a percentage
        (1, "2024-02-30"),  # no such day
        (1, "2024-02-15 06:00"),  # not the form a read shows
        (1, "0001-01-01"),  # before the epoch
        (3, "6:00"),
    ],
)
def test_text_that_only_looks_like_a_date_stays_text_and_the_read_says_so(
    style: int, text: str
) -> None:
    out = _apply(_book(_cell(style, 7)), _set("S", {"ref": "A1", "value": text}))
    assert b't="inlineStr"' in parts(out)[SHEET1]
    assert _value(out, "A1") == text
    (note,) = _notes(out)
    assert "text" in note
    assert note.endswith(": A1.")
    assert f"A1: {text}  (text, not a date)\n" in XLSX.render(out, None).text


def test_a_new_cell_has_no_format_so_a_date_in_it_is_listed_as_text() -> None:
    out = _apply(_book(_cell(1, 7)), _set("S", {"ref": "B1", "value": "2024-02-15"}))
    assert _notes(out)[0].endswith(": B1.")


def test_ordinary_text_in_a_date_cell_needs_no_note() -> None:
    out = _apply(_book(_cell(1, 7)), _set("S", {"ref": "A1", "value": "later"}))
    assert _value(out, "A1") == "later"
    assert _notes(out) == ()


def test_the_list_of_text_dates_is_bounded() -> None:
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>2024-02-15</t></is></c></row>'
        for n in range(1, 101)
    )
    (note,) = _notes(_book(rows))
    assert note.endswith("A20 and 80 more.")


# ----- merged ranges --------------------------------------------------------------------

MERGED = '<mergeCells count="2"><mergeCell ref="A1:C1"/><mergeCell ref="B3:B5"/></mergeCells>'


@pytest.mark.parametrize(
    ("ref", "written"), [("B1", {"value": "x"}), ("C1", {"formula": "=1"}), ("B5", {"value": 0})]
)
def test_a_write_under_a_merged_cell_is_refused_and_names_the_cell_to_write(
    ref: str, written: dict[str, Any]
) -> None:
    data = _book(_cell(0, 7), after=MERGED)
    with pytest.raises(UnsupportedFileOperationError) as caught:
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": ref, **written})))
    assert caught.value.operation_number == 1
    top_left = "B3" if ref == "B5" else "A1"
    assert caught.value.context["detail"].endswith(f"write {top_left} instead")


@pytest.mark.parametrize("ref", ["A1", "B3", "D1", "A3", "B6"])
def test_a_merged_ranges_first_cell_and_the_cells_around_it_are_written(ref: str) -> None:
    out = _apply(_book(_cell(0, 7), after=MERGED), _set("S", {"ref": ref, "value": "x"}))
    assert _value(out, ref) == "x"


def test_a_hidden_value_under_a_merged_cell_can_be_emptied() -> None:
    rows = '<row r="1"><c r="A1"><v>1</v></c><c r="B1"><v>2</v></c></row>'
    out = _apply(_book(rows, after=MERGED), _set("S", {"ref": "B1", "value": None}))
    assert [c.ref for c in _read(out).cells] == ["A1"]


def test_a_read_names_the_merged_ranges_in_its_window() -> None:
    data = _book(_cell(0, 7), after=MERGED)
    read = _read(data, CellWindow(cell_range="A1:B2"))
    (note,) = read.limits[len(LIMITS) :]
    assert note.endswith(": A1:C1.")
    assert _read(data, CellWindow(cell_range="D7:E9")).limits == LIMITS


# ----- a rename in the same edit --------------------------------------------------------


def _two_sheets() -> bytes:
    return Book([("Data", sheet(_cell(0, 7))), ("Sum", sheet(""))]).build()


@pytest.mark.parametrize("formula", ["=Data!A1", "=SUM('data'!A1:A9)"])
def test_a_sheet_a_formula_of_the_same_edit_names_is_not_renamed(formula: str) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _apply(
            _two_sheets(),
            _set("Sum", {"ref": "A1", "formula": formula}),
            {"op": "rename_sheet", "sheet": "Data", "new_name": "Budget"},
        )
    assert (caught.value.reason, caught.value.operation_number) == ("sheet_referenced", 2)


def test_a_formula_written_after_the_rename_names_the_new_sheet() -> None:
    out = _apply(
        _two_sheets(),
        _set("Sum", {"ref": "B1", "value": "=Data!A1"}, {"ref": "C1", "formula": "=Sum!B1"}),
        {"op": "rename_sheet", "sheet": "Data", "new_name": "Budget"},
        _set("Sum", {"ref": "A1", "formula": "=Budget!A1"}),
    )
    assert [s.name for s in _read(out).sheets] == ["Budget", "Sum"]


# ----- a signed workbook ----------------------------------------------------------------


@pytest.mark.parametrize("marker", ["part", "relationship"])
def test_a_signed_workbook_is_read_but_not_edited(marker: str) -> None:
    book = Book([("S", sheet(_cell(0, 7)))])
    if marker == "part":
        book.parts["_xmlsignatures/sig1.xml"] = (None, b"<Signature/>")
        data = book.build()
    else:
        import zipfile

        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            for name, content in parts(book.build()).items():
                if name == "_rels/.rels":
                    content = content.replace(
                        b"</Relationships>",
                        b'<Relationship Id="rIdSig" Type="http://schemas.openxmlformats.org/'
                        b'package/2006/relationships/digital-signature/origin" '
                        b'Target="sigs/origin.sigs"/></Relationships>',
                    )
                archive.writestr(name, content)
        data = out.getvalue()
    read = _read(data)
    assert (read.editable, read.not_editable_reason) == (False, "signed")
    assert _value(data, "A1") == 7
    with pytest.raises(FileEditWouldDamageError) as caught:
        XLSX.apply(data, edit("xlsx", _set("S", {"ref": "A1", "value": 1})))
    assert caught.value.reason == "signed"


# ----- dates as a person writes them ------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("27.12.2026", "2026-12-27"),
        ("12/27/2026", "2026-12-27"),
        ("27-12-2026", "2026-12-27"),
        ("5.5.2026", "2026-05-05"),
        ("2026/1/5", "2026-01-05"),
        ("27.12.2026 14:30", "2026-12-27T14:30:00"),
        ("12/27/2026 2:30 PM", "2026-12-27T14:30:00"),
        ("27.12.2026 00:00", "2026-12-27"),
    ],
)
def test_a_dotted_or_slashed_date_with_one_reading_is_stored_as_that_date(
    text: str, shown: str
) -> None:
    out = _apply(_book(_cell(1, 7)), _set("S", {"ref": "A1", "value": text}))
    assert b't="inlineStr"' not in parts(out)[SHEET1]
    assert _value(out, "A1") == shown
    assert _notes(out) == ()


@pytest.mark.parametrize(
    ("text", "first", "second"),
    [
        ("05.01.2026", "2026-01-05", "2026-05-01"),
        ("5/1/2026", "2026-01-05", "2026-05-01"),
        ("27.12.26", "2026-12-27", "1926-12-27"),
    ],
)
def test_a_date_with_two_readings_is_refused_in_a_date_cell_and_names_both(
    text: str, first: str, second: str
) -> None:
    ops = [_set("S", {"ref": "B1", "value": 1}), _set("S", {"ref": "A1", "value": text})]
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _apply(_book(_cell(1, 7)), *ops)
    assert (caught.value.reason, caught.value.operation_number) == ("ambiguous_date", 2)
    detail = caught.value.context["detail"]
    assert "A1" in detail
    assert first in detail
    assert second in detail


@pytest.mark.parametrize(
    ("style", "text"), [(0, "05.01.2026"), (0, "27/12/2026"), (1, "31.02.2026")]
)
def test_a_written_date_that_stays_text_is_named(style: int, text: str) -> None:
    out = _apply(_book(_cell(style, 7)), _set("S", {"ref": "A1", "value": text}))
    assert _value(out, "A1") == text
    (note,) = _notes(out)
    assert note.endswith(": A1.")


@pytest.mark.parametrize("text", ["1.2.3", "10.0.0.1", "1/2", "12.50", "27.12/2026"])
def test_numbers_with_points_are_not_taken_for_a_date(text: str) -> None:
    out = _apply(_book(_cell(1, 7)), _set("S", {"ref": "A1", "value": text}))
    assert _value(out, "A1") == text
    assert _notes(out) == ()


# ----- newer functions --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("formula", "stored"),
    [
        ("=XLOOKUP(1,A:A,B:B)", "_xlfn.XLOOKUP(1,A:A,B:B)"),
        ("=sum(xlookup(1,A:A,B:B))", "sum(_xlfn.XLOOKUP(1,A:A,B:B))"),
        ("=FILTER(A:A,B:B)", "_xlfn._xlws.FILTER(A:A,B:B)"),
        ("=STDEV.S(A:A)+STDEV(A:A)", "_xlfn.STDEV.S(A:A)+STDEV(A:A)"),
        ("=_xlfn.XLOOKUP(1,A:A,B:B)", "_xlfn.XLOOKUP(1,A:A,B:B)"),
        ("=_xlfn._xlws.SORT(A:A)", "_xlfn._xlws.SORT(A:A)"),
        ("=IF(A1,\"IFS(1)\",'IFS('!B1)", "IF(A1,\"IFS(1)\",'IFS('!B1)"),
        ("=SUM(T[[IFS(]:[b]])", "SUM(T[[IFS(]:[b]])"),
        ("=MYIFS(1)+My.IFS(2)", "MYIFS(1)+My.IFS(2)"),
    ],
)
def test_a_newer_function_is_stored_under_the_name_the_file_format_gives_it(
    formula: str, stored: str
) -> None:
    out = _apply(_book(_cell(0, 7)), _set("S", {"ref": "C1", "formula": formula}))
    cell = openpyxl.load_workbook(io.BytesIO(out))["S"]["C1"]
    assert cell.value == "=" + stored
    again = next(c.formula for c in _read(out).cells if c.ref == "C1")
    assert _apply(out, _set("S", {"ref": "C1", "formula": again})) == out


def test_the_limits_say_what_to_do_for_functions_that_name_variables() -> None:
    assert any("_xlpm." in limit for limit in LIMITS)
