"""How much of a file one ``file_inspect`` puts into the turn, on the real engines' reads.

A tool's result is sent to the model again on every later round, so its size is a cost of
every round. Each kind is read here through its own engine, from a file far larger than one
result: the text stays within its bound, names the next call, and following those calls
reaches every part of the file.
"""

# ruff: noqa: ARG002
from __future__ import annotations

import io
import json
import re
from typing import TYPE_CHECKING, Any

import pytest
from persona.files import model, reads, windows
from persona.files.engines import engine_for
from persona.files.ports import FileInspection
from persona.tools.builtin._inspect_view import (
    DEFAULT_INSPECT_CELLS,
    DEFAULT_INSPECT_CHARS,
    MAX_INSPECT_CHARS,
)
from persona.tools.builtin.file_tools import make_file_inspect_tool

from ...files._examples import FILE, READS

if TYPE_CHECKING:
    from collections.abc import Callable


class _Gateway:
    """Reads one file's bytes through its engine, or answers with a given read."""

    def __init__(self, kind: str, data: bytes = b"", read: reads.FileRead | None = None) -> None:
        self.file = FILE.model_copy(update={"kind": kind, "display_name": f"file.{kind}"})
        self._data = data
        self._read = read

    async def resolve(self, ref: str) -> model.ResolvedRef:
        return model.ResolvedRef(file=self.file, version=self.file.head_version)

    async def inspect(
        self, file_id: str, *, window: windows.ReadWindow | None = None, version: int | None = None
    ) -> FileInspection:
        read = self._read or engine_for(self.file.kind).inspect(self._data, window)
        return FileInspection(file=self.file, version=self.file.head_version, read=read)


async def _inspect(gateway: _Gateway, **arguments: Any) -> tuple[str, dict[str, Any]]:  # noqa: ANN401
    tool = make_file_inspect_tool(gateway_provider=lambda: gateway)  # type: ignore[arg-type,return-value]
    result = await tool.execute(file="file", **arguments)
    assert not result.is_error, result.content
    shown = json.loads(result.content)
    assert result.data == shown
    assert result.truncated == shown["read"].get("truncated", False)
    return result.content, shown


def _next_windows(shown: dict[str, Any]) -> list[dict[str, Any]]:
    return [json.loads(found) for found in re.findall(r"\{[^{}]*\}", shown.get("more", ""))]


def _workbook(rows: int, columns: int) -> bytes:
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    for row in range(rows):
        book.active.append([f"r{row + 1} c{column + 1}" for column in range(columns)])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _document(paragraphs: int, tables: int) -> bytes:
    docx = pytest.importorskip("docx")
    document = docx.Document()
    for number in range(paragraphs):
        document.add_paragraph(f"Paragraph {number + 1}. " + "The lease runs on. " * 6)
    for number in range(tables):
        table = document.add_table(rows=20, cols=4)
        for row in table.rows:
            for cell in row.cells:
                cell.text = f"table {number + 1}"
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


@pytest.mark.asyncio
async def test_a_first_look_at_a_spreadsheet_is_small_and_names_the_next_range() -> None:
    content, shown = await _inspect(_Gateway("xlsx", _workbook(400, 10)))

    assert len(content) <= DEFAULT_INSPECT_CHARS
    cells = shown["read"]["cells"]
    assert 100 <= len(cells) <= DEFAULT_INSPECT_CELLS
    assert cells[0] == {"ref": "A1", "value": "r1 c1"}
    assert cells[-1]["ref"].startswith("J"), "whole rows"
    (window,) = _next_windows(shown)
    assert window == {"sheet": "Sheet", "cell_range": f"A{len(cells) // 10 + 1}:J400"}
    assert shown["read"]["truncated"] is True


def _lines(count: int) -> bytes:
    return "".join(f"line {n + 1} of a long note\n" for n in range(count)).encode()


def _rows(count: int) -> bytes:
    return "".join(f"{n + 1},name {n + 1},{n * 7}\n" for n in range(count)).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "make", "main", "key", "total"),
    [
        ("txt", lambda: _lines(3000), "lines", "number", 3000),
        ("md", lambda: _lines(3000), "lines", "number", 3000),
        ("csv", lambda: _rows(3000), "rows", "number", 3000),
        ("xlsx", lambda: _workbook(400, 10), "cells", "ref", 4000),
        ("xlsx", lambda: _workbook(3, 1500), "cells", "ref", 4500),
        ("docx", lambda: _document(400, 0), "paragraphs", "number", 400),
    ],
)
async def test_following_the_named_windows_reads_the_whole_file_once(
    kind: str, make: Callable[[], bytes], main: str, key: str, total: int
) -> None:
    gateway = _Gateway(kind, make())
    content, shown = await _inspect(gateway)
    assert len(content) <= DEFAULT_INSPECT_CHARS
    seen = [entry[key] for entry in shown["read"][main]]
    waiting = _next_windows(shown)
    assert waiting, "precondition: the file is longer than one result"
    for _ in range(200):
        if not waiting:
            break
        content, shown = await _inspect(gateway, window=waiting.pop(0))
        assert len(content) <= MAX_INSPECT_CHARS
        seen += [entry[key] for entry in shown["read"][main]]
        waiting = [*_next_windows(shown), *waiting]
    assert len(seen) == len(set(seen)) == total


@pytest.mark.asyncio
async def test_a_window_the_model_asked_for_is_bounded_too() -> None:
    content, shown = await _inspect(
        _Gateway("xlsx", _workbook(400, 10)), window={"cell_range": "A1:J200"}
    )
    assert DEFAULT_INSPECT_CHARS < len(content) <= MAX_INSPECT_CHARS
    (window,) = _next_windows(shown)
    assert window["cell_range"].endswith(":J200"), "only the rest of what was asked for"


@pytest.mark.asyncio
async def test_a_long_json_file_names_the_first_part_left_out() -> None:
    data = json.dumps({"items": [{"id": n, "text": "x" * 80} for n in range(500)]}).encode()
    content, shown = await _inspect(_Gateway("json", data))

    assert len(content) <= DEFAULT_INSPECT_CHARS
    (window,) = _next_windows(shown)
    assert window["pointer"].startswith("/items/")
    _, part = await _inspect(_Gateway("json", data), window=window)
    assert part["read"]["nodes"][0]["pointer"] == window["pointer"]


@pytest.mark.asyncio
async def test_every_table_of_a_document_is_reached_with_skip() -> None:
    gateway = _Gateway("docx", _document(60, 30))
    content, shown = await _inspect(gateway)
    assert len(content) <= DEFAULT_INSPECT_CHARS
    seen = [table["number"] for table in shown["read"]["tables"]]
    for _ in range(30):
        if seen and seen[-1] == 30:
            break
        assert f'{{"tables":{len(seen)}}}' in shown["more"]
        content, shown = await _inspect(
            gateway, window={"start": 1, "count": 1}, skip={"tables": len(seen)}
        )
        assert len(content) <= MAX_INSPECT_CHARS
        seen += [table["number"] for table in shown["read"]["tables"]]
    assert seen == list(range(1, 31))


@pytest.mark.asyncio
async def test_one_very_long_row_is_cut_and_the_next_call_gets_past_it() -> None:
    rows = b",".join([b"x" * 90] * 2000) + b"\n" + b"a,b\n"
    content, shown = await _inspect(_Gateway("csv", rows), window={"start_row": 1, "row_count": 2})

    assert len(content) <= MAX_INSPECT_CHARS
    row = shown["read"]["rows"][0]
    assert (row["truncated"], row["cells_total"]) == (True, 2000)
    assert len(row["cells"]) > 10


@pytest.mark.asyncio
async def test_text_that_grows_when_written_as_json_stays_within_the_bound() -> None:
    noise = "\x01" * 4096
    read = reads.XlsxRead(
        sheets=(reads.SheetInfo(name="S", number=1),),
        window=windows.CellWindow(sheet="S", cell_range="A1:A1"),
        sheet="S",
        cells=(reads.CellRead(ref="A1", formula=noise, cached_value=noise),),
    )
    content, shown = await _inspect(_Gateway("xlsx", read=read), window={"cell_range": "A1"})
    assert len(content) <= MAX_INSPECT_CHARS
    assert shown["read"]["cells"][0]["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("read", list(READS.values()), ids=lambda read: read.kind)
async def test_a_small_file_is_shown_whole(read: Any) -> None:  # noqa: ANN401
    """Every kind: nothing is left out, so nothing says there is more."""
    content, shown = await _inspect(_Gateway(read.kind, read=read))
    assert len(content) <= DEFAULT_INSPECT_CHARS
    whole = read.model_dump(mode="json")
    assert shown["read"].keys() == whole.keys()
    for name, value in whole.items():
        if isinstance(value, list):
            assert len(shown["read"][name]) == len(value), name


@pytest.mark.asyncio
async def test_skip_of_a_list_the_kind_does_not_have_says_which_it_has() -> None:
    tool = make_file_inspect_tool(gateway_provider=lambda: _Gateway("docx"))  # type: ignore[arg-type,return-value]
    result = await tool.execute(file="file", skip={"fields": 2})
    assert result.is_error
    assert "tables, comments" in result.content


# A long table, and an entry cut inside.


def _table(rows: list[list[str]], after: int = 0) -> bytes:
    """A document with one table of ``rows``, then ``after`` tables of one cell."""
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph("Price list")
    for texts in (rows, *([[f"later {n + 1}"]] for n in range(after))):
        table = document.add_table(rows=len(texts), cols=len(texts[0]))
        for row, cells in zip(table.rows, texts, strict=True):
            for cell, text in zip(row.cells, cells, strict=True):
                cell.text = text
        document.add_paragraph("")
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def _next_skip(shown: dict[str, Any]) -> dict[str, int] | None:
    found = re.findall(r"skip (\{[^{}]*\})", shown.get("more", ""))
    assert len(found) <= 1, "one list at a time"
    return json.loads(found[0]) if found else None


async def _all_tables(gateway: _Gateway) -> dict[int, list[list[str]]]:
    """Every table, read by following each call's own words from a first look."""
    tables: dict[int, list[list[str]]] = {}
    content, shown = await _inspect(gateway)
    for _ in range(100):
        assert len(content) <= MAX_INSPECT_CHARS
        for table in shown["read"]["tables"]:
            rows = [list(row) for row in table["rows"]]
            known = tables.setdefault(table["number"], [])
            if "first_cell" in table:
                known[-1] += rows.pop(0)
            assert table.get("first_row", 1) + ("first_cell" in table) == len(known) + 1
            known += rows
        skip = _next_skip(shown)
        assert shown["read"]["truncated"] is ("more" in shown)
        if skip is None:
            return tables
        content, shown = await _inspect(gateway, window={"start": 1, "count": 1}, skip=skip)
    pytest.fail("the named calls never end")


@pytest.mark.asyncio
async def test_a_long_table_is_read_to_its_last_row_by_the_named_calls() -> None:
    rows = [[f"row {r + 1} column {c + 1}" for c in range(5)] for r in range(400)]
    tables = await _all_tables(_Gateway("docx", _table(rows, after=2)))
    assert tables == {1: rows, 2: [["later 1"]], 3: [["later 2"]]}


@pytest.mark.asyncio
async def test_a_first_look_at_a_long_table_shows_its_first_rows_and_says_how_many() -> None:
    rows = [[f"row {r + 1} column {c + 1}" for c in range(5)] for r in range(400)]
    content, shown = await _inspect(_Gateway("docx", _table(rows)))
    assert len(content) <= DEFAULT_INSPECT_CHARS
    (table,) = shown["read"]["tables"]
    assert len(table["rows"]) > 10
    assert table["rows_total"] == 400
    assert f"Rows 1 to {len(table['rows'])} of the 400 in table 1" in shown["more"]


@pytest.mark.asyncio
async def test_a_table_row_too_long_for_one_call_is_read_in_parts() -> None:
    rows = [["head"] * 12, [f"{c}" * 4000 for c in "abcdefghijkl"], ["last"] * 12]
    assert await _all_tables(_Gateway("docx", _table(rows))) == {1: rows}


@pytest.mark.asyncio
async def test_a_table_larger_than_one_read_keeps_its_first_rows_and_says_so() -> None:
    rows = [["x" * 4000] * 5 for _ in range(20)]
    read = engine_for("docx").inspect(_table(rows, after=1), None)
    assert isinstance(read, reads.DocxRead)
    (table,) = read.tables
    assert 0 < len(table.rows) < 20
    assert read.truncated
    (note,) = [limit for limit in read.limits if "table 1" in limit]
    assert f"first {len(table.rows)} of its 20 rows" in note


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["csv", "docx"])
async def test_an_entry_cut_inside_is_named_with_the_call_that_shows_more(kind: str) -> None:
    if kind == "csv":
        data = b",".join([b"x" * 90] * 2000) + b"\n" + b"a,b\n"
        window, name = {"start_row": 1, "row_count": 2}, "Row 1"
    else:
        docx = pytest.importorskip("docx")
        document = docx.Document()
        paragraph = document.add_paragraph("")
        for number in range(900):
            paragraph.add_run(f"run {number} ").bold = bool(number % 2)
        out = io.BytesIO()
        document.save(out)
        data, window, name = out.getvalue(), {"start": 1, "count": 2}, "Paragraph 1"
    _, shown = await _inspect(_Gateway(kind, data), window=window)
    assert shown["read"]["truncated"] is True
    assert f"{name} is cut" in shown["more"]
    assert "file_render" in shown["more"]


@pytest.mark.asyncio
async def test_a_sheet_of_formatted_empty_cells_says_how_to_reach_its_data() -> None:
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    border = openpyxl.styles.Border(left=openpyxl.styles.Side("thin"))
    for row in book.active["A1:J401"]:
        for cell in row:
            cell.border = border
    book.active["A1"], book.active["B1"] = "Name", "Price"
    for number in range(300, 401):
        book.active.cell(number, 2, number)
    out = io.BytesIO()
    book.save(out)
    gateway = _Gateway("xlsx", out.getvalue())

    _, shown = await _inspect(gateway)
    assert [cell["ref"] for cell in shown["read"]["cells"]] == ["A1", "B1"]
    seen: list[str] = []
    for _ in range(10):
        waiting = _next_windows(shown)
        if not waiting:
            break
        assert waiting == [{"sheet": "Sheet", "cell_range": waiting[0]["cell_range"]}]
        _, shown = await _inspect(gateway, window=waiting[0])
        seen += [cell["ref"] for cell in shown["read"]["cells"]]
    assert seen == [f"B{number}" for number in range(300, 401)]


def test_a_render_of_formatted_empty_cells_moves_on() -> None:
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    for row in book.active["A1:J401"]:
        for cell in row:
            cell.number_format = "0.00"
    book.active["A1"] = "Name"
    out = io.BytesIO()
    book.save(out)
    rendered = engine_for("xlsx").render(out.getvalue(), None)
    assert rendered.next_window == windows.CellWindow(sheet="Sheet", cell_range="A201:J401")


@pytest.mark.asyncio
async def test_skip_of_table_rows_belongs_to_documents_only() -> None:
    tool = make_file_inspect_tool(gateway_provider=lambda: _Gateway("pdf"))  # type: ignore[arg-type,return-value]
    result = await tool.execute(file="file", skip={"table_rows": 2})
    assert result.is_error


@pytest.mark.asyncio
async def test_comments_beside_a_long_table_are_all_reached_by_the_named_calls() -> None:
    """A list the call goes on with is served first, so neither starves the other."""
    docx = pytest.importorskip("docx")
    document = docx.Document()
    run = document.add_paragraph("start").runs[0]
    for number in range(100):
        document.add_comment(run, text=f"comment {number} " + "c" * 300, author="A", initials="A")
    table = document.add_table(rows=0, cols=5)
    for number in range(400):
        for cell in table.add_row().cells:
            cell.text = f"row {number} " + "t" * 20
    out = io.BytesIO()
    document.save(out)
    gateway = _Gateway("docx", out.getvalue())
    _, shown = await _inspect(gateway)
    seen: list[str] = []
    for _ in range(20):
        found = re.search(r'skip (\{"comments":\d+\})', shown.get("more", ""))
        if found is None:
            break
        _, shown = await _inspect(
            gateway, window={"start": 1, "count": 1}, skip=json.loads(found[1])
        )
        got = [comment["text"] for comment in shown["read"]["comments"]]
        assert got, "a call that gets no further"
        seen += got
    assert [text.split(" c")[0] for text in seen] == [f"comment {n}" for n in range(100)]
