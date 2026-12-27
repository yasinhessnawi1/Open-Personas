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
