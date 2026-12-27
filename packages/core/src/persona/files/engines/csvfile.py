"""The csv engine (D-FV0-13).

A csv file is held as its records, each as the raw text of its fields exactly as written
(quotes included) and the exact record terminator. An edit rewrites only the field or
record it names; every other byte, in that record too, stays as it was: the delimiter, the
quoting of untouched cells, ``\\r\\n`` against ``\\n``, a byte order mark, and the presence
or absence of a final line ending.

- **Rows and columns count from 1.** Row 1 is the file's first record, the header if it
  has one.
- **A written value is quoted only when it must be** (it holds the file's delimiter, any
  other of ``,``, ``;``, tab or ``|``, the quote character or a line break), with an inner
  quote doubled. A spreadsheet opening the file splits on its locale's delimiter, which
  need not be the file's (Review A, A-2).
- **Formula injection is refused** (``formula_injection``): a value starting with ``=``,
  ``+``, ``-``, ``@``, a tab or a carriage return would run as a formula when the file is
  opened in a spreadsheet, unless the whole value is a plain number. So ``-1``, ``-12.5``,
  ``+3`` and ``1e5`` are written as typed; ``-1+2`` and ``=SUM(A1)`` are refused. The rule
  holds for every segment of the value cut on ``,``, ``;``, tab, ``|`` and line breaks,
  leading spaces dropped, so a reader on another delimiter, or one that ignores quotes,
  never meets a formula: ``10,=1+1`` is refused, ``1,-2`` is written (quoted).
- **A position past the file, or a column past a row's cells, is** ``out_of_range``: a
  row is never widened silently.
- **A file that is not UTF-8 is never edited** (``not_utf8``).
- **Deleting a row removes exactly its bytes**, as in a text file: the row before keeps its
  own terminator.
- **An empty value alone in a row is written** ``""``, since an empty line is a row with no
  cells.

The delimiter is the one of ``,``, ``;``, tab or ``|`` that splits the first records most
consistently (comma when none does), judged on the first 64 KiB; the quote character is ``"``.
"""

from __future__ import annotations

import functools
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from persona.files.engines._text import BOM, cut, line_ending_name, within_read_budget
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_RENDER_BYTES
from persona.files.operations import (
    AppendRow,
    DeleteRow,
    InsertRow,
    SetCell,
    is_formula_injection,
)
from persona.files.ports import EngineOutput
from persona.files.reads import CsvRead, CsvRow, RenderedText
from persona.files.windows import RowWindow

if TYPE_CHECKING:
    from persona.files.operations import FileEdit
    from persona.files.reads import FileRead
    from persona.files.windows import ReadWindow

__all__ = ["ENGINE", "CsvEngine", "CsvFile", "Record"]

QUOTE = '"'
_DELIMITERS = (",", ";", "\t", "|")
_SNIFF_RECORDS = 20
_SNIFF_CHARS = 65_536
_NUMBER = re.compile(r"^\s*[+-]?(\d+([.,]\d*)?|[.,]\d+)([eE][+-]?\d+)?\s*$")
#: A comma that is not part of a number: no digit before it, or none after it. The dash of
#: a price in whole units (``100,-``) stands for the digits after it.
_PLAIN_COMMA = re.compile(r"(?<![0-9]),|,(?![0-9]|-(?![0-9]))")
#: The same, but a comma with a space after it may be one inside a sentence.
_BARE_COMMA = re.compile(r"(?<![0-9]),(?! )|,(?![0-9 ]|-(?![0-9]))")
_QUOTED_FIELD = re.compile(r'"(?:[^"]++|"")*+"')

_CSV_LIMIT = (
    "Rows and columns count from 1. The delimiter is worked out from the first rows, and "
    "whether the first row is a header is a guess; an edit never changes a cell it does not "
    "name."
)


@dataclass
class Record:
    """One record: its fields' raw text (quotes and all) and its exact terminator."""

    raw_fields: list[str]
    terminator: str

    @property
    def blank(self) -> bool:
        return self.raw_fields == [""]


@functools.lru_cache(maxsize=len(_DELIMITERS))
def _field_pattern(delimiter: str) -> re.Pattern[str]:
    d = re.escape(delimiter)
    quoted = rf'"(?:[^"]++|"")*+(?:"[^{d}\r\n]*+)?'
    plain = rf'(?!")[^{d}\r\n]*+'
    return re.compile(rf"({quoted}|{plain})({d}|\r\n|\r|\n|\Z)")


def split_records(text: str, delimiter: str) -> list[Record]:
    """Split ``text`` into records the way the csv module reads them (non-strict).

    A quote opens a quoted field only as a field's first character; inside it, a doubled
    quote is a quote and line breaks are data, and text after its closing quote belongs to
    the field. A quoted field still open at the end of the file runs to the end. Records
    end at an unquoted ``\\r\\n``, ``\\r`` or ``\\n``.
    """
    if not text:
        return []
    pattern = _field_pattern(delimiter)
    records: list[Record] = []
    fields: list[str] = []
    pos, n = 0, len(text)
    while True:
        match = pattern.match(text, pos)
        if match is None:  # pragma: no cover - every position matches
            msg = "unreadable csv"
            raise ValueError(msg)
        fields.append(match.group(1))
        separator = match.group(2)
        pos = match.end()
        if separator == delimiter:
            continue
        records.append(Record(raw_fields=fields, terminator=separator))
        fields = []
        if pos >= n:
            return records


def _unterminated(raw: str) -> bool:
    """Whether a field is a quoted field the file ended inside."""
    return raw.startswith(QUOTE) and re.fullmatch(r'"(?:[^"]|"")*', raw) is not None


def decode_field(raw: str) -> str:
    """A field's value from its raw text, as the csv module reads it."""
    if not raw.startswith(QUOTE):
        return raw
    out: list[str] = []
    i = 1
    while i < len(raw):
        c = raw[i]
        if c == QUOTE:
            if raw[i + 1 : i + 2] == QUOTE:
                out.append(QUOTE)
                i += 2
                continue
            out.append(raw[i + 1 :])
            break
        out.append(c)
        i += 1
    return "".join(out)


def encode_field(value: str, delimiter: str) -> str:
    """A value as written: quoted when it holds the file's delimiter, any other delimiter a
    reader might split on (Review A, A-2: a spreadsheet splits on its locale's), a quote or
    a line break; inner quotes doubled."""
    if any(c in value for c in (delimiter, *_DELIMITERS, QUOTE, "\r", "\n")):
        return QUOTE + value.replace(QUOTE, QUOTE * 2) + QUOTE
    return value


def sniff_delimiter(text: str) -> str:
    """The delimiter that splits the first records into the same number of cells.

    A comma gives way to a delimiter that also splits every record alike and leaves only
    the commas of numbers (``1,50``, ``100,-``) in its cells: a comma file would show commas
    elsewhere. Where the two split equally well, a comma before a space (``Price, net``)
    is one inside a cell too.
    """
    best, best_score = ",", 0
    scores: dict[str, int] = {}
    text = text[:_SNIFF_CHARS]
    for candidate in _DELIMITERS:
        counts = [
            len(r.raw_fields)
            for r in split_records(text, candidate)[:_SNIFF_RECORDS]
            if not r.blank
        ]
        if not counts or max(counts) < 2:
            continue
        common, frequency = Counter(counts).most_common(1)[0]
        score = scores[candidate] = frequency * 1000 + common
        if score > best_score:
            best, best_score = candidate, score
    if best == ",":
        for candidate in _DELIMITERS[1:]:
            tie = scores.get(candidate) == best_score
            if _leaves_no_comma(text, candidate, _BARE_COMMA if tie else _PLAIN_COMMA):
                return candidate
    return best


def _leaves_no_comma(text: str, delimiter: str, comma: re.Pattern[str]) -> bool:
    """Whether ``delimiter`` splits every sampled record of ``text`` into the same number of
    cells (two or more), with no ``comma`` in a cell that is not quoted."""
    records = split_records(text, delimiter)
    if len(text) >= _SNIFF_CHARS and len(records) > 1:
        records = records[:-1]  # the sample may end inside its last record
    records = [r for r in records[:_SNIFF_RECORDS] if not r.blank]
    widths = {len(r.raw_fields) for r in records}
    if len(widths) != 1 or min(widths) < 2:
        return False
    return not any(
        comma.search(raw)
        for record in records
        for raw in record.raw_fields
        if _QUOTED_FIELD.fullmatch(raw) is None
    )


def _guess_header(rows: list[list[str]]) -> bool:
    if len(rows) < 2 or not rows[0] or any(not v or _NUMBER.match(v) for v in rows[0]):
        return False
    if len(set(rows[0])) != len(rows[0]):
        return False
    numeric_below = any(_NUMBER.match(v) for row in rows[1:_SNIFF_RECORDS] for v in row)
    return numeric_below or len(rows[0]) > 1


@dataclass
class CsvFile:
    """A csv file as records, with its delimiter and byte order mark."""

    bom: bool
    delimiter: str
    records: list[Record] = field(default_factory=list)
    decodable: bool = True
    #: The terminator a new row takes: the file's most common one (``\\r\\n`` if none).
    terminator: str = "\r\n"

    @classmethod
    def parse(cls, data: bytes) -> CsvFile:
        bom = data.startswith(BOM)
        body = data[len(BOM) :] if bom else data
        try:
            text = body.decode("utf-8")
            decodable = True
        except UnicodeDecodeError:
            text = body.decode("utf-8", errors="replace")
            decodable = False
        delimiter = sniff_delimiter(text)
        records = split_records(text, delimiter)
        endings = Counter(r.terminator for r in records if r.terminator)
        return cls(
            bom=bom,
            delimiter=delimiter,
            records=records,
            decodable=decodable,
            terminator=endings.most_common(1)[0][0] if endings else "\r\n",
        )

    def cells(self, record: Record) -> list[str]:
        return [] if record.blank else [decode_field(f) for f in record.raw_fields]

    def to_bytes(self) -> bytes:
        text = "".join(self.delimiter.join(r.raw_fields) + r.terminator for r in self.records)
        return (BOM if self.bom else b"") + text.encode("utf-8")

    # ----- editing ----------------------------------------------------------------------

    def _out_of_range(self, op: str, number: int, detail: str) -> UnsupportedFileOperationError:
        return UnsupportedFileOperationError(
            kind="csv", reason="out_of_range", op=op, operation_number=number, detail=detail
        )

    def _written(self, value: str, op: str, number: int, *, alone: bool = False) -> str:
        if is_formula_injection(value):
            raise UnsupportedFileOperationError(
                kind="csv", reason="formula_injection", op=op, operation_number=number
            )
        if alone and not value:
            return QUOTE * 2  # an empty line would be a row with no cells
        return encode_field(value, self.delimiter)

    def set_cell(self, row: int, column: int, value: str, *, number: int) -> None:
        if row > len(self.records):
            raise self._out_of_range("set_cell", number, f"the file has {len(self.records)} rows")
        record = self.records[row - 1]
        width = 0 if record.blank else len(record.raw_fields)
        if column > width:
            raise self._out_of_range("set_cell", number, f"row {row} has {width} cells")
        record.raw_fields[column - 1] = self._written(value, "set_cell", number, alone=width == 1)

    def insert_row(self, before: int, cells: tuple[str, ...], *, op: str, number: int) -> None:
        if before > len(self.records) + 1:
            raise self._out_of_range(op, number, f"the file has {len(self.records)} rows")
        raw = [self._written(c, op, number, alone=len(cells) == 1) for c in cells]
        new = Record(raw_fields=raw, terminator=self.terminator)
        index = before - 1
        if index == len(self.records) and self.records and not self.records[-1].terminator:
            # Appending after a last row without a terminator: it gets one now, and the new
            # last row has none, as the file had none. A quoted field the file ended inside
            # is closed first, or it would swallow the new row (its value is unchanged).
            last = self.records[-1]
            if _unterminated(last.raw_fields[-1]):
                last.raw_fields[-1] += QUOTE
            last.terminator = self.terminator
            new.terminator = ""
        elif index < len(self.records):
            after = self.records[index]
            if new.terminator == "\r" and after.blank and after.terminator.startswith("\n"):
                new.terminator = "\r\n"  # or the two would read back as one \r\n
        self.records.insert(index, new)

    def delete_row(self, row: int, *, number: int) -> None:
        if row > len(self.records):
            raise self._out_of_range("delete_row", number, f"the file has {len(self.records)} rows")
        index = row - 1
        del self.records[index]
        # As in a text file, the row before keeps its terminator; only when that would read
        # back wrong (a \\r against a following empty line's \\n, which read as one
        # \\r\\n) does it gain the \\n.
        if 0 < index < len(self.records):
            before, after = self.records[index - 1], self.records[index]
            if before.terminator == "\r" and after.blank and after.terminator.startswith("\n"):
                before.terminator = "\r\n"


def _window(window: ReadWindow | None) -> RowWindow:
    return window if isinstance(window, RowWindow) else RowWindow()


class CsvEngine:
    kind: Literal["csv"] = "csv"

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        csv_file = CsvFile.parse(data)
        chosen = _window(window)
        first = chosen.start_row - 1
        picked = csv_file.records[first : first + chosen.row_count]
        rows: list[CsvRow] = []
        spent = 0
        truncated = first + len(picked) < len(csv_file.records)
        for offset, record in enumerate(picked):
            values = [cut(v) for v in csv_file.cells(record)]
            row_cut = any(was_cut for _, was_cut in values)
            fits = True
            spent += 48
            for value, _ in values:
                spent, fits = within_read_budget(spent, value, 0.8)
                if not fits:
                    break
            if not fits:
                truncated = True
                break
            rows.append(
                CsvRow(
                    number=first + offset + 1,
                    cells=tuple(v for v, _ in values),
                    truncated=row_cut,
                )
            )
            truncated = truncated or row_cut
        sample = [csv_file.cells(r) for r in csv_file.records[:_SNIFF_RECORDS]]
        has_header = _guess_header(sample)
        header = tuple(cut(v)[0] for v in sample[0]) if has_header else None
        extra: dict[str, object] = {}
        if not csv_file.decodable:
            extra = {"editable": False, "not_editable_reason": "not_utf8"}
        return CsvRead(
            delimiter=csv_file.delimiter,
            quotechar=QUOTE,
            has_header=has_header,
            header=header,
            total_rows=len(csv_file.records),
            window=chosen,
            rows=tuple(rows),
            truncated=truncated,
            limits=(_CSV_LIMIT,),
            **extra,  # type: ignore[arg-type]
        )

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        csv_file = CsvFile.parse(data)
        chosen = _window(window)
        first = chosen.start_row - 1
        picked = csv_file.records[first : first + chosen.row_count]
        delimiter = "tab" if csv_file.delimiter == "\t" else repr(csv_file.delimiter)
        endings = line_ending_name([r.terminator for r in csv_file.records])
        parts = [f"{len(csv_file.records)} rows, delimiter {delimiter}, {endings} endings\n"]
        size = len(parts[0].encode("utf-8"))
        used = 0
        for offset, record in enumerate(picked):
            cells = [cut(v)[0] for v in csv_file.cells(record)]
            line = f"{first + offset + 1:>6}| " + " | ".join(cells) + "\n"
            size += len(line.encode("utf-8"))
            if size > MAX_RENDER_BYTES:
                break
            parts.append(line)
            used += 1
        shown_to = first + used
        more = shown_to < len(csv_file.records)
        return RenderedText(
            kind="csv",
            text="".join(parts),
            truncated=more,
            next_window=RowWindow(start_row=shown_to + 1, row_count=chosen.row_count)
            if more
            else None,
        )

    def apply(self, data: bytes, edit: FileEdit) -> EngineOutput:
        operations = getattr(edit, "operations", ())
        if not operations:
            return EngineOutput(data=data, changed=False)
        csv_file = CsvFile.parse(data)
        if not csv_file.decodable:
            raise FileEditWouldDamageError(kind="csv", reason="not_utf8")
        for number, op in enumerate(operations, start=1):
            if isinstance(op, SetCell):
                csv_file.set_cell(op.row, op.column, op.value, number=number)
            elif isinstance(op, InsertRow):
                csv_file.insert_row(op.before_row, op.cells, op="insert_row", number=number)
            elif isinstance(op, AppendRow):
                csv_file.insert_row(
                    len(csv_file.records) + 1, op.cells, op="append_row", number=number
                )
            elif isinstance(op, DeleteRow):
                csv_file.delete_row(op.row, number=number)
            else:  # pragma: no cover - the edit's union admits nothing else
                msg = "not a csv operation"
                raise TypeError(msg)
        out = csv_file.to_bytes()
        return EngineOutput(data=out, changed=out != data)


ENGINE = CsvEngine()
