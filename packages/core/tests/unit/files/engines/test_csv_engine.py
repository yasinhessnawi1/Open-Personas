"""The csv engine (FV0 T3): an edit rewrites only the field or row it names.

The delimiter, the quoting of every cell not named, ``\\r\\n`` against ``\\n``, a byte order
mark and a final terminator or its absence all survive. A value that would run as a formula
in a spreadsheet is refused, a plain number is not.
"""

from __future__ import annotations

import csv
import io
import random

import pytest
from persona.files.engines import engine_for
from persona.files.engines.csvfile import CsvFile, decode_field, split_records
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_READ_JSON_BYTES, MAX_RENDER_BYTES, MAX_VALUE_CHARS
from persona.files.reads import CsvRead
from persona.files.windows import RowWindow

from ._helpers import edit, no_ops

CSV = engine_for("csv")


def _set(row: int, column: int, value: str) -> dict[str, object]:
    return {"op": "set_cell", "row": row, "column": column, "value": value}


def _rows(data: bytes, delimiter: str, *, strict: bool = True) -> list[list[str]]:
    text = data.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
    return list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=strict))


def _strict(data: bytes, delimiter: str) -> bool:
    try:
        _rows(data, delimiter)
    except csv.Error:
        return False
    return True


# ----- fidelity -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"a,b\r\n1,2\r\n", b"a,b\r\n1,X\r\n"),  # CRLF
        (b"a,b\n1,2", b"a,b\n1,X"),  # LF, no final terminator: still none
        (b"\xef\xbb\xbfa,b\n1,2\n", b"\xef\xbb\xbfa,b\n1,X\n"),  # BOM kept
        (b"a;b\n1;2\n", b"a;b\n1;X\n"),  # semicolon dialect
        (b"a\tb\n1\t2\n", b"a\tb\n1\tX\n"),  # tab dialect
        (b'"a","b"\n"1","2"\n', b'"a","b"\n"1",X\n'),  # other quoted cells keep their quotes
        (b'"x\r\ny",b\n1,2\n', b'"x\r\ny",b\n1,X\n'),  # a line break inside a quoted cell
        (b"a, b ,c\n1, 2 ,3\n", b"a, b ,c\n1,X,3\n"),  # spaces stay where they were
    ],
)
def test_setting_a_cell_touches_no_other_byte(data: bytes, expected: bytes) -> None:
    assert CSV.apply(data, edit("csv", _set(2, 2, "X"))).data == expected


@pytest.mark.parametrize(
    ("value", "written"),
    [
        ("plain", b"plain"),
        ("a,b", b'"a,b"'),
        ('say "hi"', b'"say ""hi"""'),
        ("two\nlines", b'"two\nlines"'),
        (" lead", b" lead"),  # a leading space needs no quotes
        ("", b""),
    ],
)
def test_a_value_is_quoted_only_when_it_must_be(value: str, written: bytes) -> None:
    out = CSV.apply(b"a,b\n1,2\n", edit("csv", _set(2, 1, value))).data
    assert out == b"a,b\n" + written + b",2\n"
    assert _rows(out, ",")[1] == [value, "2"]


def test_an_empty_value_alone_in_a_row_is_written_as_two_quotes() -> None:
    """An empty line is a row with no cells; ``""`` is a row with one empty cell."""
    out = CSV.apply(
        b"a\nb\n", edit("csv", _set(2, 1, ""), {"op": "append_row", "cells": [""]})
    ).data
    assert out == b'a\n""\n""\n'
    assert _rows(out, ",") == [["a"], [""], [""]]


def test_rows_go_in_with_the_files_terminator() -> None:
    data = b"h1,h2\r\nx,y\r\n"
    out = CSV.apply(
        data,
        edit(
            "csv",
            {"op": "insert_row", "before_row": 2, "cells": ["1", "2"]},
            {"op": "append_row", "cells": ["3", "4"]},
        ),
    ).data
    assert out == b"h1,h2\r\n1,2\r\nx,y\r\n3,4\r\n"


def test_appending_after_a_last_row_without_a_terminator() -> None:
    out = CSV.apply(b"a,b\r\n1,2", edit("csv", {"op": "append_row", "cells": ["3", "4"]})).data
    assert out == b"a,b\r\n1,2\r\n3,4"


def test_appending_after_a_quote_the_file_ended_inside_closes_it_first() -> None:
    """``"open`` at the end reads as ``open``; a terminator after it would be data."""
    data = b'a,b\n1,"open'
    out = CSV.apply(data, edit("csv", {"op": "append_row", "cells": ["3", "4"]})).data
    assert out == b'a,b\n1,"open"\n3,4'
    assert _rows(out, ",") == [["a", "b"], ["1", "open"], ["3", "4"]]


def test_deleting_a_row_removes_exactly_its_bytes() -> None:
    assert CSV.apply(b"a\r\nb\r\nc", edit("csv", {"op": "delete_row", "row": 3})).data == (
        b"a\r\nb\r\n"
    )
    assert CSV.apply(b"a\nb\r\nc\n", edit("csv", {"op": "delete_row", "row": 2})).data == (
        b"a\nc\n"
    )


def test_a_delete_never_lets_two_terminators_read_back_as_one() -> None:
    out = CSV.apply(b"a\rx\n\nz\n", edit("csv", {"op": "delete_row", "row": 2})).data
    assert out == b"a\r\n\nz\n"
    assert _rows(out, ",") == [["a"], [], ["z"]]


def test_an_inserted_row_never_swallows_an_empty_row_after_it() -> None:
    """CR is this file's most common terminator, so a new row takes it; before an empty
    row ending in LF, it would read back as one CRLF and the empty row would be lost."""
    data = b"a\rx\n\nb\rc\r"
    out = CSV.apply(data, edit("csv", {"op": "insert_row", "before_row": 3, "cells": ["n"]})).data
    assert out == b"a\rx\nn\r\n\nb\rc\r"
    assert _rows(out, ",") == [["a"], ["x"], ["n"], [], ["b"], ["c"]]


def test_no_operations_and_a_no_op_leave_the_bytes_identical() -> None:
    data = b'\xef\xbb\xbf"a";b\r\n1;"2"'
    assert CSV.apply(data, no_ops("csv")).data == data
    same = CSV.apply(data, edit("csv", _set(2, 1, "1")))
    assert (same.data, same.changed) == (data, False)


# ----- refusals -------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["=SUM(A1)", "+1+1", "-1+2", "@cmd", "\tx", "\rx", "-1\n"])
@pytest.mark.parametrize(
    "op",
    [
        lambda v: _set(1, 1, v),
        lambda v: {"op": "insert_row", "before_row": 1, "cells": ["ok", v]},
        lambda v: {"op": "append_row", "cells": [v]},
    ],
)
def test_a_value_that_would_run_as_a_formula_is_refused(value: str, op: object) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        CSV.apply(b"a,b\n1,2\n", edit("csv", {"op": "append_row", "cells": ["x"]}, op(value)))  # type: ignore[operator]
    assert (caught.value.reason, caught.value.operation_number) == ("formula_injection", 2)


@pytest.mark.parametrize("value", ["-1", "-12.5", "+3", "1e5", "-.5"])
def test_a_plain_number_with_a_sign_is_written_as_typed(value: str) -> None:
    """``-1`` is a negative number, not a formula: it goes in exactly as the user typed it."""
    out = CSV.apply(b"a,b\n1,2\n", edit("csv", _set(2, 2, value))).data
    assert out == b"a,b\n1," + value.encode() + b"\n"


def test_a_file_that_is_not_utf8_is_read_but_never_edited() -> None:
    data = b"name\ncaf\xe9\n"
    read = CSV.inspect(data, None)
    assert isinstance(read, CsvRead)
    assert (read.editable, read.not_editable_reason) == (False, "not_utf8")
    with pytest.raises(FileEditWouldDamageError) as caught:
        CSV.apply(data, edit("csv", _set(1, 1, "x")))
    assert caught.value.reason == "not_utf8"


@pytest.mark.parametrize(
    "op",
    [
        _set(4, 1, "x"),  # no row 4
        _set(2, 3, "x"),  # row 2 has two cells: never widened silently
        _set(3, 1, "x"),  # row 3 is empty: no cells
        {"op": "insert_row", "before_row": 5, "cells": ["x"]},
        {"op": "delete_row", "row": 4},
    ],
)
def test_a_position_past_the_file_or_the_row_is_out_of_range(op: dict[str, object]) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        CSV.apply(b"a,b\n1,2\n\n", edit("csv", op))
    assert (caught.value.reason, caught.value.operation_number) == ("out_of_range", 1)


# ----- reading --------------------------------------------------------------------------


def test_a_read_counts_rows_from_1_and_names_the_dialect() -> None:
    read = CSV.inspect(b"name;age\r\nada;36\r\nbob;41\r\n", RowWindow(start_row=2, row_count=1))
    assert isinstance(read, CsvRead)
    assert [(r.number, r.cells) for r in read.rows] == [(2, ("ada", "36"))]
    assert (read.delimiter, read.quotechar, read.has_header, read.header) == (
        ";",
        '"',
        True,
        ("name", "age"),
    )
    assert (read.total_rows, read.truncated) == (3, True)


def test_a_file_of_numbers_has_no_header() -> None:
    read = CSV.inspect(b"1,2\n3,4\n", None)
    assert isinstance(read, CsvRead)
    assert (read.has_header, read.header) == (False, None)


def test_a_long_value_is_cut_and_marked() -> None:
    read = CSV.inspect(b"a,b\n" + b"x" * (MAX_VALUE_CHARS + 5) + b",y\n", None)
    assert isinstance(read, CsvRead)
    assert len(read.rows[1].cells[0]) == MAX_VALUE_CHARS
    assert read.rows[1].truncated
    assert read.truncated


def test_a_window_of_long_values_stays_within_the_read_bound() -> None:
    row = ",".join(["\x01" * MAX_VALUE_CHARS] * 4) + "\n"
    read = CSV.inspect(row.encode() * 300, RowWindow(row_count=300))
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES
    assert read.truncated
    assert isinstance(read, CsvRead)
    assert 0 < len(read.rows) < 300


def test_a_render_is_bounded_and_says_where_to_go_on() -> None:
    rendered = CSV.render(("y" * 100 + ",z\n").encode() * 2_000, RowWindow(row_count=1_000))
    assert len(rendered.text.encode()) <= MAX_RENDER_BYTES
    assert rendered.truncated
    assert rendered.next_window is not None
    assert rendered.next_window.start_row > 1


# ----- the reader agrees with the csv module ---------------------------------------------


def test_records_split_as_the_csv_module_reads_them() -> None:
    rng = random.Random(5)
    alphabet = ["a", ",", ";", '"', "\r", "\n", "\r\n", " ", "\t", "|", "é", '""']
    for _ in range(3_000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 14)))
        for delimiter in ",;\t|":
            expected = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
            got = [
                [] if r.blank else [decode_field(f) for f in r.raw_fields]
                for r in split_records(text, delimiter)
            ]
            assert got == expected, (text, delimiter)


# ----- fuzz: every edit leaves a csv that parses and matches a plain model ----------------

_VALUES = [
    "",
    "a",
    "b c",
    "1",
    "-1",
    "-12.5",
    "x,y",
    "x;y",
    'q"q',
    "two\nlines",
    "cr\rx",
    "tab\there",
    " é ",
    "p|p",
]


def _random_csv(rng: random.Random) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(
        buffer,
        delimiter=rng.choice(",;\t|"),
        lineterminator=rng.choice(["\r\n", "\n", "\r"]),
        quoting=rng.choice([csv.QUOTE_MINIMAL, csv.QUOTE_ALL]),
    )
    width = rng.randint(1, 4)
    for _ in range(rng.randint(0, 7)):
        writer.writerow([] if rng.random() < 0.1 else [rng.choice(_VALUES) for _ in range(width)])
    text = buffer.getvalue()
    if text and rng.random() < 0.3 and not text.endswith(("\n\n", "\r\r", "\r\n\r\n")):
        text = text.removesuffix("\r\n").removesuffix("\n").removesuffix("\r")
    return (b"\xef\xbb\xbf" if rng.random() < 0.2 else b"") + text.encode()


def _random_ops(rng: random.Random, model: list[list[str]]) -> list[dict[str, object]]:
    ops: list[dict[str, object]] = []
    for _ in range(rng.randint(1, 4)):
        choice = rng.random()
        filled = [n for n, row in enumerate(model, start=1) if row]
        if choice < 0.4 and filled:
            row = rng.choice(filled)
            column = rng.randint(1, len(model[row - 1]))
            value = rng.choice(_VALUES)
            ops.append(_set(row, column, value))
            model[row - 1][column - 1] = value
        elif choice < 0.6 and model:
            row = rng.randint(1, len(model))
            ops.append({"op": "delete_row", "row": row})
            del model[row - 1]
        else:
            cells = [rng.choice(_VALUES) for _ in range(rng.randint(1, 3))]
            at = rng.randint(1, len(model) + 1)
            if rng.random() < 0.5:
                ops.append({"op": "insert_row", "before_row": at, "cells": cells})
            else:
                at = len(model) + 1
                ops.append({"op": "append_row", "cells": cells})
            model.insert(at - 1, cells)
    return ops


def test_random_edits_leave_a_csv_that_parses_to_the_model() -> None:
    rng = random.Random(11)
    strict_files = 0
    for _ in range(1_500):
        data = _random_csv(rng)
        delimiter = CsvFile.parse(data).delimiter  # the sniffed one; the writer's may differ
        model = _rows(data, delimiter, strict=False)
        strict = _strict(data, delimiter)
        assert CSV.apply(data, no_ops("csv")).data == data
        ops = _random_ops(rng, model)
        out = CSV.apply(data, edit("csv", *ops)).data
        assert out.startswith(b"\xef\xbb\xbf") == data.startswith(b"\xef\xbb\xbf")
        # The output parses, strictly whenever the input did: the engine adds nothing loose.
        assert _rows(out, delimiter, strict=strict) == model, (data, ops, out)
        strict_files += strict
    assert strict_files > 1_000


# ----- Review A, A-2: a reader that splits on another delimiter -----------------------------

CANDIDATES = (",", ";", "\t", "|")
#: Review A's three cases (a file, and the delimiter its reader splits on), and a pipe one.
CROSSING = [
    (b"name;amount\r\nAda;10\r\n", ","),
    (b"name,amount\r\nAda,10\r\n", ";"),
    (b"name\tamount\r\nAda\t10\r\n", ","),
    (b"name,amount\r\nAda,10\r\n", "|"),
]
WRITES = [
    lambda v: _set(2, 2, v),
    lambda v: _set(1, 2, v),  # the header row
    lambda v: {"op": "insert_row", "before_row": 2, "cells": ["Bo", v]},
    lambda v: {"op": "append_row", "cells": ["Bo", v]},
]


@pytest.mark.parametrize(("data", "reader"), CROSSING)
@pytest.mark.parametrize("write", WRITES)
def test_a_formula_behind_another_delimiter_is_refused(
    data: bytes, reader: str, write: object
) -> None:
    value = "10" + reader + "=1+1"
    with pytest.raises(UnsupportedFileOperationError) as caught:
        CSV.apply(data, edit("csv", {"op": "append_row", "cells": ["x"]}, write(value)))  # type: ignore[operator]
    assert (caught.value.reason, caught.value.operation_number) == ("formula_injection", 2)


@pytest.mark.parametrize(
    "value", ["a\n=1", "a\r=1", "x, =1", "1;+A3|ok", "ok|@cmd", "a\t-b", "a,b;-c+d"]
)
@pytest.mark.parametrize("write", WRITES)
def test_every_segment_is_held_to_the_rule(value: str, write: object) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        CSV.apply(b"name,amount\r\nAda,10\r\n", edit("csv", write(value)))  # type: ignore[operator]
    assert caught.value.reason == "formula_injection"


@pytest.mark.parametrize("data", [data for data, _ in CROSSING])
@pytest.mark.parametrize("value", ["1,-2", "a; -12.5", "x=1, y-2", "1|2\t3"])
def test_a_value_with_other_delimiters_is_quoted_and_reads_back_whole(
    data: bytes, value: str
) -> None:
    """Quoted, the value is one cell to a reader on any delimiter that honours quotes."""
    out = CSV.apply(data, edit("csv", _set(2, 2, value))).data
    own = CsvFile.parse(data).delimiter
    assert out.endswith(own.encode() + b'"' + value.encode() + b'"\r\n')
    assert _rows(out, own)[1] == ["Ada", value]
    for delimiter in CANDIDATES:
        cells = [c for row in _rows(out, delimiter, strict=False) for c in row]
        assert not any(c[:1] in ("=", "@") for c in cells)


@pytest.mark.parametrize("value", ["10;20", "1,5", "a|b", "a\tb"])
@pytest.mark.parametrize("write", WRITES)
def test_any_candidate_delimiter_in_a_value_quotes_it(value: str, write: object) -> None:
    out = CSV.apply(b"name,amount\r\nAda,10\r\n", edit("csv", write(value))).data  # type: ignore[operator]
    assert b'"' + value.encode() + b'"' in out
    assert value in [c for row in _rows(out, ",") for c in row]


def test_a_value_with_no_delimiter_is_still_written_bare() -> None:
    out = CSV.apply(b"name;amount\r\nAda;10\r\n", edit("csv", _set(2, 2, "-12.5"))).data
    assert out == b"name;amount\r\nAda;-12.5\r\n"


# ----- decimal commas -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "delimiter", "first"),
    [
        (b"A;1,50\nB;2,50\n", ";", ("A", "1,50")),
        (b"1,5;2,5;3,5\n4,5;5,5;6,5\n", ";", ("1,5", "2,5", "3,5")),
        (b"1,5\t2,5\n4,5\t5,5\n", "\t", ("1,5", "2,5")),
        (b"1,5|2,5\n", "|", ("1,5", "2,5")),
        (b'"Hansen, Ola";1,50\n"Berg, Kari";2,50\n', ";", ("Hansen, Ola", "1,50")),
        (b"1,2,3\n4,5,6\n", ",", ("1", "2", "3")),  # plain comma file
        (b"a;b,c\nd;e,f\n", ",", ("a;b", "c")),  # these commas are no decimals
        (b"1;2,3\n4,5\n", ",", ("1;2", "3")),  # the semicolon is not in every row
        (b'"a","b;c"\n"d","e;f"\n', ",", ("a", "b;c")),
    ],
)
def test_a_decimal_comma_is_not_taken_for_the_delimiter(
    data: bytes, delimiter: str, first: tuple[str, ...]
) -> None:
    read = CSV.inspect(data, None)
    assert isinstance(read, CsvRead)
    assert (read.delimiter, read.rows[0].cells) == (delimiter, first)
    assert not read.has_header or delimiter == ","


def test_a_new_row_takes_the_semicolon_of_a_file_with_decimal_commas() -> None:
    op = edit("csv", {"op": "append_row", "cells": ["C", "3,50"]}, _set(1, 2, "9"))
    assert CSV.apply(b"A;1,50\nB;2,50\n", op).data == b'A;9\nB;2,50\nC;"3,50"\n'


def test_a_long_file_with_decimal_commas_is_read_by_its_whole_records() -> None:
    row = b"x" * 9_000 + b";1,5\n"
    read = CSV.inspect(row * 12, None)
    assert isinstance(read, CsvRead)
    assert read.delimiter == ";"


@pytest.mark.parametrize(
    ("data", "delimiter", "first"),
    [
        (
            "Dato;Beløp, inkl. mva\n01.02.2024;200,50\n02.02.2024;99,00\n".encode(),
            ";",
            ("Dato", "Beløp, inkl. mva"),
        ),
        (b"Kaffe;100,-\nTe;50,-\n", ";", ("Kaffe", "100,-")),
        (b"1,5;2,5;100,-\n2,5;3,5;50,-\n", ";", ("1,5", "2,5", "100,-")),
        (b"a\tb, c\nd\te, f\n", "\t", ("a", "b, c")),
        (b'"a, b";c\n"d, e";f\n', ";", ("a, b", "c")),
        # still comma files
        (b'"a","b;c"\n"d","e;f"\n', ",", ("a", "b;c")),
        (b'x,"b;c"\ny,"e;f"\n', ",", ("x", "b;c")),
        (b"id,tags\n1,a;b\n2,c;d\n", ",", ("id", "tags")),
        (b"1,-2,a;b\n3,-4,c;d\n", ",", ("1", "-2", "a;b")),
        (b"a, b, c;d\ne, f, g;h\n", ",", ("a", " b", " c;d")),
    ],
)
def test_a_comma_inside_the_cells_of_a_semicolon_file_is_not_its_delimiter(
    data: bytes, delimiter: str, first: tuple[str, ...]
) -> None:
    read = CSV.inspect(data, None)
    assert isinstance(read, CsvRead)
    assert (read.delimiter, read.rows[0].cells) == (delimiter, first)
