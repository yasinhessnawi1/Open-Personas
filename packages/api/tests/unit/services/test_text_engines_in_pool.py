"""FV0 T3: the txt, md, csv and json engines run in the real worker, through the real pool.

Every job here crosses the pipe to a real worker subprocess and comes back as the
contract's models or errors: an edit of each kind, its read and render, each refusal, and
a genuine file just under its kind's edit cap that must still pass in time.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_EDIT_BYTES_TEXT
from persona.files.operations import FileEdit
from persona.files.reads import CsvRead, JsonRead, MarkdownRead, TextRead
from persona.files.windows import JsonWindow, LineWindow, RowWindow
from persona_api.document_worker.pool import ProcessDocumentParser
from pydantic import TypeAdapter

if TYPE_CHECKING:
    from collections.abc import Callable

_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)

#: A genuine file this size must still pass: just under the 5 MiB text edit cap.
LARGE_BYTES = int(4.9 * 1024 * 1024)


def _edit(kind: str, *ops: dict[str, Any]) -> Any:  # noqa: ANN401
    return _EDIT.validate_python({"kind": kind, "base_version": 1, "operations": list(ops)})


def _run(work: Callable[[ProcessDocumentParser], Any]) -> Any:  # noqa: ANN401
    async def _go() -> Any:  # noqa: ANN401
        pool = ProcessDocumentParser(workers=1, spare_worker=False)
        try:
            return await work(pool)
        finally:
            await pool.aclose()

    return asyncio.run(_go())


# ----- one edit of each kind, and its read ---------------------------------------------


@pytest.mark.parametrize(
    ("kind", "data", "op", "expected"),
    [
        (
            "txt",
            b"\xef\xbb\xbfport: 8080\r\nhost: a\r\n",
            {"op": "replace_lines", "start_line": 1, "end_line": 1, "lines": ["port: 9090"]},
            b"\xef\xbb\xbfport: 9090\r\nhost: a\r\n",
        ),
        (
            "md",
            b"# Title\n\nbody",
            {"op": "insert_lines", "before_line": 3, "lines": ["## Part"]},
            b"# Title\n\n## Part\nbody",
        ),
        (
            "csv",
            b'name;note\r\nada;"a; b"\r\n',
            {"op": "set_cell", "row": 2, "column": 1, "value": "-1"},
            b'name;note\r\n-1;"a; b"\r\n',
        ),
        (
            "json",
            b'{\n  "n": 123456789012345678901234567890,\n  "p": 12.50\n}',
            {"op": "set", "pointer": "/q", "value": "0.10"},
            b'{\n  "n": 123456789012345678901234567890,\n  "p": 12.50,\n  "q": 0.10\n}',
        ),
    ],
)
def test_an_edit_of_each_kind_through_the_real_pool(
    kind: str, data: bytes, op: dict[str, Any], expected: bytes
) -> None:
    outcome = _run(lambda pool: pool.edit_file(data, edit=_edit(kind, op), owner_id="u1"))
    assert outcome.changed
    assert outcome.data == expected
    assert outcome.size_bytes == len(expected)


def test_an_edit_can_bring_back_the_new_text() -> None:
    edit = _edit("md", {"op": "append_text", "text": "\nThe lease runs twelve months.\n"})
    outcome = _run(
        lambda pool: pool.edit_file(b"# Lease\n", edit=edit, owner_id="u1", extract_text=True)
    )
    assert outcome.parse_result is not None
    assert "twelve months" in " ".join(s.text for s in outcome.parse_result.sections)


def test_an_edit_that_changes_nothing_returns_no_bytes() -> None:
    edit = _edit("json", {"op": "set", "pointer": "/a", "value": "1.0"})
    outcome = _run(lambda pool: pool.edit_file(b'{"a": 1.0}', edit=edit, owner_id="u1"))
    assert (outcome.changed, outcome.data) == (False, None)


def test_each_kind_reads_through_the_real_pool() -> None:
    async def _reads(pool: ProcessDocumentParser) -> list[Any]:
        return [
            await pool.inspect_file(
                b"a\r\nb\r\n", kind="txt", window=LineWindow(start_line=2), owner_id="u1"
            ),
            await pool.inspect_file(b"# T\n## U\n", kind="md", window=None, owner_id="u1"),
            await pool.inspect_file(b"h1,h2\n1,2\n", kind="csv", window=RowWindow(), owner_id="u1"),
            await pool.inspect_file(
                b'{"a": [1.50]}', kind="json", window=JsonWindow(), owner_id="u1"
            ),
            await pool.render_file(b"a\nb\n", kind="txt", window=None, owner_id="u1"),
        ]

    txt, md, csv_read, json_read, rendered = _run(_reads)
    assert isinstance(txt, TextRead)
    assert [(line.number, line.text) for line in txt.lines] == [(2, "b")]
    assert txt.line_ending == "crlf"
    assert isinstance(md, MarkdownRead)
    assert [h.text for h in md.outline] == ["T", "U"]
    assert isinstance(csv_read, CsvRead)
    assert csv_read.header == ("h1", "h2")
    assert isinstance(json_read, JsonRead)
    assert [n.literal for n in json_read.nodes][-1] == "1.50"
    assert "2| b" in rendered.text


# ----- refusals cross the pipe as the contract's errors ---------------------------------


@pytest.mark.parametrize(
    ("kind", "data", "op", "error", "reason"),
    [
        (
            "txt",
            b"caf\xe9\n",
            {"op": "append_text", "text": "x"},
            FileEditWouldDamageError,
            "not_utf8",
        ),
        (
            "json",
            b'{"k": 1, "k": 2}',
            {"op": "set", "pointer": "/k", "value": "3"},
            FileEditWouldDamageError,
            "duplicate_keys",
        ),
        (
            "csv",
            b"a,b\n",
            {"op": "append_row", "cells": ["=HYPERLINK(1)"]},
            UnsupportedFileOperationError,
            "formula_injection",
        ),
        (
            "md",
            b"a\n",
            {"op": "replace_lines", "start_line": 2, "end_line": 2},
            UnsupportedFileOperationError,
            "out_of_range",
        ),
    ],
)
def test_a_refusal_comes_back_as_the_contracts_error(
    kind: str, data: bytes, op: dict[str, Any], error: type[Exception], reason: str
) -> None:
    with pytest.raises(error) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(kind, op), owner_id="u1"))
    assert caught.value.reason == reason  # type: ignore[attr-defined]


def test_invalid_json_comes_back_corrupt() -> None:
    with pytest.raises(CorruptDocumentError):
        _run(lambda pool: pool.inspect_file(b'{"a": NaN}', kind="json", window=None, owner_id="u1"))


# ----- a genuine large file still passes ----------------------------------------------


def _fill(unit: Callable[[int], str], head: str = "", tail: str = "") -> bytes:
    parts, size, n = [head], len(head) + len(tail), 0
    while True:
        piece = unit(n)
        if size + len(piece) > LARGE_BYTES:
            break
        parts.append(piece)
        size += len(piece)
        n += 1
    parts.append(tail)
    return "".join(parts).encode()


def _large_json() -> bytes:
    record = (
        '    {{\n      "id": {n},\n      "name": "user {n}",\n      "score": 0.{n:06d}50\n    }},\n'
    )
    data = _fill(lambda n: record.format(n=n), head='{\n  "records": [\n', tail="")
    return data.rstrip(b",\n") + b"\n  ]\n}\n"


_LARGE: dict[str, tuple[Callable[[], bytes], dict[str, Any], Callable[[], Any]]] = {
    "txt": (
        lambda: _fill(lambda n: f"2026-10-10T12:00:{n % 60:02d}Z INFO id={n} path=/items/{n}\n"),
        {"op": "replace_lines", "start_line": 40_000, "end_line": 40_000, "lines": ["edited"]},
        lambda: LineWindow(start_line=40_000, line_count=3),
    ),
    "md": (
        lambda: _fill(lambda n: f"## Part {n}\n\nThe text of part {n}, with `code` in it.\n\n"),
        {"op": "insert_lines", "before_line": 300_000, "lines": ["## Inserted"]},
        lambda: LineWindow(start_line=300_000, line_count=3),
    ),
    "csv": (
        lambda: _fill(
            lambda n: f'{n},user {n},{n}.50,"note, with ""quotes"" {n}"\r\n',
            head="id,name,amount,note\r\n",
        ),
        {"op": "set_cell", "row": 50_000, "column": 3, "value": "-12.50"},
        lambda: RowWindow(start_row=50_000, row_count=3),
    ),
    "json": (
        _large_json,
        {"op": "set", "pointer": "/records/30000/name", "value": '"edited"'},
        lambda: JsonWindow(pointer="/records/30000", max_nodes=4),
    ),
}


@pytest.mark.parametrize("kind", sorted(_LARGE))
def test_a_genuine_large_file_still_passes(kind: str) -> None:
    build, op, window = _LARGE[kind]
    data = build()
    assert LARGE_BYTES - 4_096 < len(data) <= MAX_EDIT_BYTES_TEXT
    edit = _edit(kind, op)

    async def _go(pool: ProcessDocumentParser) -> tuple[Any, Any]:
        read = await pool.inspect_file(data, kind=kind, window=window(), owner_id="u1")  # type: ignore[arg-type]
        outcome = await pool.edit_file(data, edit=edit, owner_id="u1")
        return read, outcome

    read, outcome = _run(_go)
    assert read.kind == kind
    assert outcome.changed
    # The worker's bytes are exactly the engine's, and only a few bytes in the middle moved.
    assert outcome.data == engine_for(kind).apply(data, edit).data
    head = _common_prefix(data, outcome.data)
    tail = _common_prefix(data[head:][::-1], outcome.data[head:][::-1])
    assert len(data) // 4 < head
    assert len(data) - head - tail < 64


def _common_prefix(a: bytes, b: bytes) -> int:
    low, high = 0, min(len(a), len(b))
    while low < high:
        middle = (low + high + 1) // 2
        if a[:middle] == b[:middle]:
            low = middle
        else:
            high = middle - 1
    return low


# ----- Review A, A-2: a reader that splits on another delimiter -----------------------------


@pytest.mark.parametrize(
    ("data", "value"),
    [
        (b"name;amount\r\nAda;10\r\n", "10,=1+1"),
        (b"name,amount\r\nAda,10\r\n", "10;=1+1"),
        (b"name\tamount\r\nAda\t10\r\n", "10,=1+1"),
    ],
)
@pytest.mark.parametrize(
    "write",
    [
        lambda v: {"op": "set_cell", "row": 2, "column": 2, "value": v},
        lambda v: {"op": "set_cell", "row": 1, "column": 2, "value": v},
        lambda v: {"op": "insert_row", "before_row": 2, "cells": ["Bo", v]},
        lambda v: {"op": "append_row", "cells": ["Bo", v]},
    ],
)
def test_a_formula_behind_another_delimiter_is_refused_through_the_real_pool(
    data: bytes, value: str, write: Callable[[str], dict[str, Any]]
) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit("csv", write(value)), owner_id="u1"))
    assert caught.value.reason == "formula_injection"


def test_a_value_with_another_delimiter_is_quoted_through_the_real_pool() -> None:
    data = b"name;amount\r\nAda;10\r\n"
    edit = _edit("csv", {"op": "set_cell", "row": 2, "column": 2, "value": "1,-2"})
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1"))
    assert outcome.data == b'name;amount\r\nAda;"1,-2"\r\n'
    assert outcome.data == engine_for("csv").apply(data, edit).data
