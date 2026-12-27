"""A worksheet part read and changed as bytes, never as a tree (FV0 T4).

A sheet part can hold 70 MiB of XML (the T0 ledger), so it is never parsed into a tree:
compiled patterns find the ``<row>`` and ``<c>`` elements an operation needs, and the
change is a byte splice. Every other byte of the part stays as it was.

- **Any namespace prefix** (``<x:c>`` as well as ``<c>``); attributes in either quote.
- **A row or cell without ``r``** is numbered as the spec numbers it: one after the one
  before it (the first is 1).
- **Rows and cells must be in order**, with nothing but whitespace between them; a part
  that is not (or that holds a comment, CDATA or a processing instruction) is
  ``unsupported_layout`` for an edit. A read of such a part takes the slow, exact path.
- **A new row or cell goes in at its sorted place**; ``<dimension>`` grows to cover it,
  and a row's ``spans`` hint too.
"""

from __future__ import annotations

import bisect
import io
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from xml.etree import ElementTree

from persona.files.engines._ooxml import (
    MAX_COLUMNS,
    MAX_ROWS,
    QNAME_PREFIX,
    a1,
    attributes,
    column_letters,
    column_number,
    local,
    parse_range,
    splice,
    tags,
    xml_escape,
    xml_unescape,
    xstring_escape,
    xstring_unescape,
)
from persona.files.errors import UnsupportedFileOperationError

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["CellXml", "NewValue", "RawCell", "SheetXml"]

_ATTRIBUTE = rb"""[^\s=/<>"']+\s*=\s*(?:"[^"]*"|'[^']*')"""


def _open(name: bytes) -> re.Pattern[bytes]:
    return re.compile(rb"<(" + QNAME_PREFIX + name + rb")((?:\s+" + _ATTRIBUTE + rb")*)\s*(/?)>")


_ROW = _open(rb"row")
_CELL = _open(rb"c")
_FORMULA = _open(rb"f")
_VALUE = _open(rb"v")
_INLINE = _open(rb"is")
_EXT = _open(rb"extLst")
_DIMENSION = _open(rb"dimension")
_T_ATTRIBUTE = re.compile(rb"""\s+t\s*=\s*(?:"[^"]*"|'[^']*')""")
_SPANS = re.compile(rb"""(\s+spans\s*=\s*)(?:"([0-9]+):([0-9]+)"|'([0-9]+):([0-9]+)')""")
_REF_ATTRIBUTE = re.compile(rb"""(\s+ref\s*=\s*)(?:"([^"]*)"|'([^']*)')""")
_PHONETIC = re.compile(rb"<(" + QNAME_PREFIX + rb"rPh)\b.*?</\1\s*>", re.DOTALL)
_TEXT = re.compile(rb"<(" + QNAME_PREFIX + rb"t)(?:\s[^>]*)?(?:/>|>(.*?)</\1\s*>)", re.DOTALL)
_CELL_REF = re.compile(r"([A-Z]{1,3})([0-9]{1,7})")
#: The ``r`` attribute alone, read without decoding the others (a sheet can hold millions).
_R = re.compile(rb"""\sr\s*=\s*(?:"([^"]*)"|'([^']*)')""")
#: Every cell tag, and the column letters of every cell's ``r``: the used range in one pass.
_ANY_CELL = re.compile(rb"<" + QNAME_PREFIX + rb"c[\s/>]")
_CELL_COLUMN = re.compile(rb"<" + QNAME_PREFIX + rb"c\s(?:[^>]*?\s)?r\s*=\s*[\"']([A-Z]{1,3})[0-9]")
_CLOSERS: dict[bytes, re.Pattern[bytes]] = {}


def _layout(detail: str) -> UnsupportedFileOperationError:
    return UnsupportedFileOperationError(kind="xlsx", reason="unsupported_layout", detail=detail)


def _r(attrs: bytes) -> str | None:
    match = _R.search(attrs)
    if match is None:
        return None
    raw = match.group(1) if match.group(1) is not None else match.group(2)
    return raw.decode("utf-8", "replace")


def _close(data: bytes, qname: bytes, start: int, end: int) -> tuple[int, int]:
    """Where ``</qname>`` starts and ends in ``data[start:end]``."""
    closer = _CLOSERS.get(qname)
    if closer is None:
        closer = _CLOSERS[qname] = re.compile(rb"</" + re.escape(qname) + rb"\s*>")
    match = closer.search(data, start, end)
    if match is None:
        raise _layout(f"no closing tag for {qname.decode('utf-8', 'replace')}")
    return match.start(), match.end()


@dataclass(slots=True)
class Row:
    number: int
    start: int
    open_end: int
    close_start: int  # == open_end for <row/>
    end: int
    qname: bytes
    attrs: bytes
    empty: bool


@dataclass(slots=True)
class CellXml:
    """One ``<c>`` element's place in the part."""

    row: int
    column: int
    start: int
    open_end: int
    close_start: int
    end: int
    qname: bytes
    attrs: bytes
    empty: bool

    def attribute(self, name: str) -> str | None:
        return attributes(self.attrs).get(name)


@dataclass(frozen=True, slots=True)
class RawCell:
    """What a cell holds, as written: its type, style, value text, formula and inline text."""

    row: int
    column: int
    type: str | None
    style: int
    value: str | None
    formula: str | None
    formula_attrs: dict[str, str] = field(default_factory=dict)
    inline: str | None = None


@dataclass(frozen=True, slots=True)
class NewValue:
    """What a write puts in a cell: a value (text, number, true or false), a formula, or
    nothing (None empties it, keeping its style)."""

    value: str | int | float | bool | None
    formula: str | None = None


def _cell_position(attrs: bytes, row: int, previous: int) -> int:
    ref = _r(attrs)
    if ref is None:
        return previous + 1
    match = _CELL_REF.fullmatch(ref)
    if match is None or int(match.group(2)) != row:
        raise _layout(f"cell reference {ref!r} in row {row}")
    return column_number(match.group(1))


class SheetXml:
    """One worksheet part's bytes, with an index of its rows built on first use."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.prefix = b""
        self._rows: list[Row] | None = None
        self._numbers: list[int] = []
        self.dimension: tuple[int, int, bytes, bytes] | None = None  # start, end, qname, attrs
        self._row_starts: list[int] = []
        self._find_sheet_data()

    # ----- structure --------------------------------------------------------------------

    def _find_sheet_data(self) -> None:
        depth = 0
        for tag in tags(self.data):
            if tag.closing:
                depth -= 1
                continue
            if depth == 1 and tag.local == b"dimension":
                self.dimension = (tag.start, tag.end, tag.qname, tag.attrs)
            if depth == 1 and tag.local == b"sheetData":
                self.prefix = tag.prefix
                self.sheet_data = tag
                if tag.empty:
                    self.rows_start = self.rows_end = self.after_sheet_data = tag.end
                else:
                    self.rows_start = tag.end
                    self.rows_end, self.after_sheet_data = _close(
                        self.data, tag.qname, tag.end, len(self.data)
                    )
                return
            if not tag.empty:
                depth += 1
        raise _layout("no sheetData")

    @property
    def rows(self) -> list[Row]:
        if self._rows is None:
            self._rows = self._index_rows()
            self._numbers = [row.number for row in self._rows]
            self._row_starts = [row.start for row in self._rows]
        return self._rows

    def _index_rows(self) -> list[Row]:
        rows: list[Row] = []
        data, position, end, number = self.data, self.rows_start, self.rows_end, 0
        while True:
            match = _ROW.search(data, position, end)
            if match is None:
                if data[position:end].strip():
                    raise _layout("text between rows")
                return rows
            if data[position : match.start()].strip():
                raise _layout("text between rows")
            qname, attrs, empty = match.group(1), match.group(2), bool(match.group(3))
            given = _r(attrs)
            ascii_digits = given is not None and given.isascii() and given.isdigit()
            row_number = number + 1 if given is None else int(given) if ascii_digits else -1
            if not number < row_number <= MAX_ROWS:
                raise _layout(f"row {given!r} out of order")
            if empty:
                close_start = close_end = match.end()
            else:
                close_start, close_end = _close(data, qname, match.end(), end)
            rows.append(
                Row(
                    row_number,
                    match.start(),
                    match.end(),
                    close_start,
                    close_end,
                    qname,
                    attrs,
                    empty,
                )
            )
            number, position = row_number, close_end

    def find_row(self, number: int) -> int:
        """The index of the first row numbered ``number`` or more."""
        _ = self.rows
        return bisect.bisect_left(self._numbers, number)

    def cells(self, row: Row) -> list[CellXml]:
        found: list[CellXml] = []
        data, position, column = self.data, row.open_end, 0
        while position < row.close_start:
            match = _CELL.search(data, position, row.close_start)
            gap_end = match.start() if match else row.close_start
            gap = data[position:gap_end]
            if gap.strip():
                if _EXT.match(gap.lstrip()) and match is None:
                    return found
                raise _layout(f"text between cells in row {row.number}")
            if match is None:
                return found
            qname, attrs, empty = match.group(1), match.group(2), bool(match.group(3))
            new_column = _cell_position(attrs, row.number, column)
            if not column < new_column <= MAX_COLUMNS:
                raise _layout(f"cells out of order in row {row.number}")
            if empty:
                close_start = close_end = match.end()
            else:
                close_start, close_end = _close(data, qname, match.end(), row.close_start)
            found.append(
                CellXml(
                    row.number,
                    new_column,
                    match.start(),
                    match.end(),
                    close_start,
                    close_end,
                    qname,
                    attrs,
                    empty,
                )
            )
            column, position = new_column, close_end
        return found

    def used_range(self) -> str | None:
        """The ``<dimension>`` the part states, or the box its cells fill."""
        if self.dimension is not None:
            ref = attributes(self.dimension[3]).get("ref")
            if ref and parse_range(ref) is not None:
                return ref
        rows = [row for row in self.rows if not row.empty]
        if not rows:
            return None
        letters: set[bytes] = set()
        cells = 0
        for match in _CELL_COLUMN.finditer(self.data, self.rows_start, self.rows_end):
            letters.add(match.group(1))
            cells += 1
        tags = sum(1 for _ in _ANY_CELL.finditer(self.data, self.rows_start, self.rows_end))
        if tags == cells and letters:  # every cell names its column: no walk needed
            columns = [column_number(c.decode("ascii")) for c in letters]
            left, right = min(columns), max(columns)
        else:
            left, right = MAX_COLUMNS + 1, 0
            for row in rows:
                found = self.cells(row)
                if found:
                    left, right = min(left, found[0].column), max(right, found[-1].column)
            if not right:
                return None
        top, bottom = rows[0].number, rows[-1].number
        return f"{a1(top, left)}:{a1(bottom, right)}"

    def styles_in(self, row: int) -> dict[int, int]:
        """The style index of every cell in the row, by column; 0 when a cell names none."""
        index = self.find_row(row)
        rows = self.rows
        if index >= len(rows) or rows[index].number != row or rows[index].empty:
            return {}
        found = {}
        for cell in self.cells(rows[index]):
            style = attributes(cell.attrs).get("s", "0")
            found[cell.column] = int(style) if style.isascii() and style.isdigit() else 0
        return found

    def merged(self) -> list[tuple[int, int, int, int]]:
        """The merged ranges (``<mergeCell ref>``, after ``sheetData`` in the schema)."""
        found = []
        for tag in tags(self.data, self.after_sheet_data):
            if tag.local == b"mergeCell" and not tag.closing:
                box = parse_range(attributes(tag.attrs).get("ref", ""))
                if box is not None:
                    found.append(box)
            elif tag.local == b"mergeCells" and tag.closing:
                break
        return found

    def sheet_protected(self) -> bool:
        """Whether ``<sheetProtection sheet="1">`` (a child of the worksheet, after
        ``sheetData`` as the schema places it) protects this sheet."""
        depth = 1  # inside the worksheet, after sheetData
        for tag in tags(self.data, self.after_sheet_data):
            if tag.closing:
                depth -= 1
                if depth <= 0:
                    return False
                continue
            if depth == 1 and tag.local == b"sheetProtection":
                return attributes(tag.attrs).get("sheet", "").lower() in ("1", "true")
            if not tag.empty:
                depth += 1
        return False

    # ----- reading ----------------------------------------------------------------------

    def raw(self, cell: CellXml) -> RawCell:
        attrs = attributes(cell.attrs)
        content = self.data[cell.open_end : cell.close_start]
        formula: str | None = None
        formula_attrs: dict[str, str] = {}
        value: str | None = None
        inline: str | None = None
        match = _FORMULA.search(content)
        if match is not None:
            formula_attrs = attributes(match.group(2))
            if match.group(3):
                formula = ""
            else:
                close_start, _ = _close(content, match.group(1), match.end(), len(content))
                formula = xstring_unescape(
                    xml_unescape(content[match.end() : close_start].decode())
                )
        match = _VALUE.search(content)
        if match is not None and not match.group(3):
            close_start, _ = _close(content, match.group(1), match.end(), len(content))
            value = xml_unescape(content[match.end() : close_start].decode())
        match = _INLINE.search(content)
        if match is not None and not match.group(3):
            close_start, _ = _close(content, match.group(1), match.end(), len(content))
            inline = _inline_text(content[match.end() : close_start])
        style = attrs.get("s", "0")
        return RawCell(
            row=cell.row,
            column=cell.column,
            type=attrs.get("t"),
            style=int(style) if style.isdigit() else 0,
            value=value,
            formula=formula,
            formula_attrs=formula_attrs,
            inline=inline,
        )

    def window(self, top: int, left: int, bottom: int, right: int) -> Iterator[RawCell]:
        """The cells in the box, row by row, as written."""
        rows = self.rows
        for index in range(self.find_row(top), len(rows)):
            row = rows[index]
            if row.number > bottom:
                return
            if row.empty:
                continue
            for cell in self.cells(row):
                if left <= cell.column <= right:
                    yield self.raw(cell)

    def shared_formulas(self) -> dict[str, tuple[int, int, str]]:
        """Each shared formula group's master: ``si`` to (row, column, formula text)."""
        masters: dict[str, tuple[int, int, str]] = {}
        for match in _FORMULA.finditer(self.data, self.rows_start, self.rows_end):
            attrs = attributes(match.group(2))
            if attrs.get("t") != "shared" or "ref" not in attrs or match.group(3):
                continue
            cell = self._cell_of(match.start())
            raw = self.raw(cell)
            masters[attrs.get("si", "")] = (cell.row, cell.column, raw.formula or "")
        return masters

    def _cell_of(self, inner: int) -> CellXml:
        """The cell whose content holds the element starting at ``inner``."""
        start = self.data.rfind(b"<", self.rows_start, inner)
        match = _CELL.match(self.data, start) if start >= 0 else None
        if match is None or match.group(3) or self.data[match.end() : inner].strip():
            raise _layout("a formula outside a cell")
        ref = _CELL_REF.fullmatch(_r(match.group(2)) or "")
        if ref is not None:
            close_start, close_end = _close(self.data, match.group(1), match.end(), self.rows_end)
            return CellXml(
                int(ref.group(2)),
                column_number(ref.group(1)),
                start,
                match.end(),
                close_start,
                close_end,
                match.group(1),
                match.group(2),
                False,
            )
        rows = self.rows
        row = rows[bisect.bisect_right(self._row_starts, start) - 1]
        for cell in self.cells(row):
            if cell.start == start:
                return cell
        raise _layout("a formula outside a cell")

    # ----- editing ----------------------------------------------------------------------

    def protected(self) -> tuple[list[tuple[int, int, int, int]], set[tuple[int, int]]]:
        """Array (and data table) ranges, and shared formula masters, on this sheet."""
        ranges: list[tuple[int, int, int, int]] = []
        masters: set[tuple[int, int]] = set()
        for match in _FORMULA.finditer(self.data, self.rows_start, self.rows_end):
            attrs = attributes(match.group(2))
            kind = attrs.get("t")
            if kind not in ("array", "dataTable", "shared"):
                continue
            cell = self._cell_of(match.start())
            if kind == "shared":
                if "ref" in attrs:
                    masters.add((cell.row, cell.column))
                continue
            box = parse_range(attrs.get("ref", "")) or (
                cell.row,
                cell.column,
                cell.row,
                cell.column,
            )
            ranges.append(box)
        return ranges, masters

    def write(self, writes: dict[tuple[int, int], NewValue]) -> bytes:
        """The part with each cell written; untouched bytes stay as they were."""
        changes: list[tuple[int, int, bytes]] = []
        by_row: dict[int, dict[int, NewValue]] = {}
        for (row_number, column), value in writes.items():
            by_row.setdefault(row_number, {})[column] = value
        rows = self.rows
        written: list[tuple[int, int]] = []
        new_rows: dict[int, list[bytes]] = {}
        for number in sorted(by_row):
            index = self.find_row(number)
            row = rows[index] if index < len(rows) and rows[index].number == number else None
            targets = by_row[number]
            if row is None:
                cells = [
                    self._cell_bytes(self.prefix, number, column, value, None)
                    for column, value in sorted(targets.items())
                ]
                cells = [c for c in cells if c]
                if cells:
                    insert_at = rows[index].start if index < len(rows) else self.rows_end
                    new_rows.setdefault(insert_at, []).append(
                        b"<"
                        + self.prefix
                        + b'row r="'
                        + str(number).encode()
                        + b'">'
                        + b"".join(cells)
                        + b"</"
                        + self.prefix
                        + b"row>"
                    )
                    written.extend((number, c) for c, v in targets.items() if _keeps(v))
                continue
            changes.extend(self._write_row(row, targets))
            written.extend((number, c) for c, v in targets.items() if _keeps(v))
        if self.sheet_data.empty:
            if new_rows:  # <sheetData/> has no rows: it opens and closes around the new ones
                qname = self.sheet_data.qname
                body = b"".join(new_rows[self.rows_end])
                changes.append(
                    (
                        self.sheet_data.start,
                        self.sheet_data.end,
                        b"<" + qname + self.sheet_data.attrs + b">" + body + b"</" + qname + b">",
                    )
                )
        else:
            for position, pieces in new_rows.items():
                changes.append((position, position, b"".join(pieces)))
        if written and self.dimension is not None:
            changes.append(self._grown_dimension(written))
        return splice(self.data, changes)

    def _write_row(self, row: Row, targets: dict[int, NewValue]) -> list[tuple[int, int, bytes]]:
        changes: list[tuple[int, int, bytes]] = []
        prefix = row.qname[: len(row.qname) - 3]
        cells = [] if row.empty else self.cells(row)
        columns = [cell.column for cell in cells]
        inserts: dict[int, list[bytes]] = {}
        for column, value in sorted(targets.items()):
            at = bisect.bisect_left(columns, column)
            if at < len(cells) and cells[at].column == column:
                cell = cells[at]
                style = attributes(cell.attrs).get("s")
                changes.append(
                    (
                        cell.start,
                        cell.end,
                        self._cell_bytes(
                            cell.qname[: len(cell.qname) - 1], row.number, column, value, style
                        ),
                    )
                )
                continue
            new = self._cell_bytes(prefix, row.number, column, value, None)
            if new:
                position = (
                    cells[at].start
                    if at < len(cells)
                    else (cells[-1].end if cells else row.open_end)
                )
                inserts.setdefault(position, []).append(new)
        if row.empty and inserts:
            body = b"".join(b"".join(p) for _, p in sorted(inserts.items()))
            opened = b"<" + row.qname + self._spans(row.attrs, targets) + b">"
            return [(row.start, row.end, opened + body + b"</" + row.qname + b">")]
        for position, pieces in inserts.items():
            changes.append((position, position, b"".join(pieces)))
        spans = self._spans(row.attrs, targets)
        if spans != row.attrs:
            closing = b"/>" if row.empty else b">"
            changes.append((row.start, row.open_end, b"<" + row.qname + spans + closing))
        return changes

    @staticmethod
    def _spans(attrs: bytes, targets: dict[int, NewValue]) -> bytes:
        match = _SPANS.search(attrs)
        if match is None:
            return attrs
        low = int(match.group(2) or match.group(4))
        high = int(match.group(3) or match.group(5))
        columns = [c for c, v in targets.items() if _keeps(v)]
        if not columns:
            return attrs
        new_low, new_high = min([low, *columns]), max([high, *columns])
        if (new_low, new_high) == (low, high):
            return attrs
        replacement = match.group(1) + b'"' + f"{new_low}:{new_high}".encode() + b'"'
        return attrs[: match.start()] + replacement + attrs[match.end() :]

    def _grown_dimension(self, written: list[tuple[int, int]]) -> tuple[int, int, bytes]:
        assert self.dimension is not None
        start, end, qname, attrs = self.dimension
        rows = [r for r, _ in written]
        columns = [c for _, c in written]
        box = (min(rows), min(columns), max(rows), max(columns))
        match = _REF_ATTRIBUTE.search(attrs)
        old = None
        if match is not None:
            old = parse_range((match.group(2) or match.group(3) or b"").decode())
        if old is not None:
            box = (
                min(box[0], old[0]),
                min(box[1], old[1]),
                max(box[2], old[2]),
                max(box[3], old[3]),
            )
            if old == box:
                return (start, start, b"")
        ref = a1(box[0], box[1])
        if box[:2] != box[2:]:
            ref += ":" + a1(box[2], box[3])
        if match is not None:
            new_attrs = (
                attrs[: match.start()]
                + match.group(1)
                + b'"'
                + ref.encode()
                + b'"'
                + attrs[match.end() :]
            )
        else:
            new_attrs = attrs + b' ref="' + ref.encode() + b'"'
        return (start, end, b"<" + qname + new_attrs + b"/>")

    @staticmethod
    def _cell_bytes(
        prefix: bytes, row: int, column: int, new: NewValue, style: str | None
    ) -> bytes:
        ref = f"{column_letters(column)}{row}".encode()
        styled = (
            b"" if style is None else b' s="' + xml_escape(style, attribute=True).encode() + b'"'
        )
        head = b"<" + prefix + b'c r="' + ref + b'"' + styled
        close = b"</" + prefix + b"c>"
        if new.formula is not None:
            text = xml_escape(xstring_escape(new.formula[1:])).encode()
            return head + b"><" + prefix + b"f>" + text + b"</" + prefix + b"f>" + close
        value = new.value
        if value is None:
            return head + b"/>" if style is not None else b""
        if isinstance(value, bool):
            return (
                head
                + b' t="b"><'
                + prefix
                + b"v>"
                + (b"1" if value else b"0")
                + b"</"
                + prefix
                + b"v>"
                + close
            )
        if isinstance(value, (int, float)):
            number = repr(value).encode() if isinstance(value, float) else str(value).encode()
            return head + b"><" + prefix + b"v>" + number + b"</" + prefix + b"v>" + close
        text = xml_escape(xstring_escape(value)).encode()
        space = b' xml:space="preserve"' if text != text.strip() or b"\n" in text else b""
        return (
            head
            + b' t="inlineStr"><'
            + prefix
            + b"is><"
            + prefix
            + b"t"
            + space
            + b">"
            + text
            + b"</"
            + prefix
            + b"t></"
            + prefix
            + b"is>"
            + close
        )

    # ----- recalculation ----------------------------------------------------------------

    def clear_cached_values(self) -> bytes:
        """The part with no cached value left on a formula cell or inside an array range."""
        changes: list[tuple[int, int, bytes]] = []
        cleared: set[int] = set()
        arrays: list[tuple[int, int, int, int]] = []
        for match in _FORMULA.finditer(self.data, self.rows_start, self.rows_end):
            cell = self._cell_of(match.start())
            attrs = attributes(match.group(2))
            if attrs.get("t") in ("array", "dataTable"):
                box = parse_range(attrs.get("ref", ""))
                if box is not None:
                    arrays.append(box)
            change = self._without_value(cell)
            if change is not None:
                changes.append(change)
            cleared.add(cell.start)
        for top, left, bottom, right in arrays:
            for row in self.rows[self.find_row(top) :]:
                if row.number > bottom:
                    break
                if row.empty:
                    continue
                for cell in self.cells(row):
                    if left <= cell.column <= right and cell.start not in cleared:
                        change = self._without_value(cell)
                        if change is not None:
                            changes.append(change)
                        cleared.add(cell.start)
        try:
            return splice(self.data, changes)
        except ValueError as exc:
            raise _layout("overlapping cells") from exc

    def _without_value(self, cell: CellXml) -> tuple[int, int, bytes] | None:
        if cell.empty:
            return None
        content = self.data[cell.open_end : cell.close_start]
        kept = content
        for pattern in (_VALUE, _INLINE):
            match = pattern.search(kept)
            if match is None:
                continue
            end = (
                match.end()
                if match.group(3)
                else _close(kept, match.group(1), match.end(), len(kept))[1]
            )
            kept = kept[: match.start()] + kept[end:]
        attrs = _T_ATTRIBUTE.sub(b"", cell.attrs)
        if kept == content and attrs == cell.attrs:
            return None
        return (
            cell.start,
            cell.end,
            b"<" + cell.qname + attrs + b">" + kept + b"</" + cell.qname + b">",
        )


def _keeps(value: NewValue) -> bool:
    return value.formula is not None or value.value is not None


def _inline_text(content: bytes) -> str:
    content = _PHONETIC.sub(b"", content)
    parts = [m.group(2) or b"" for m in _TEXT.finditer(content)]
    return xstring_unescape(xml_unescape(b"".join(parts).decode()))


def slow_window(data: bytes, top: int, left: int, bottom: int, right: int) -> Iterator[RawCell]:
    """The exact path for a part the scanner must not trust: a streaming parse."""
    row_number = 0
    column = 0
    for event, element in ElementTree.iterparse(io.BytesIO(data), events=("start", "end")):
        name = local(element.tag)
        if event == "start" and name == "row":
            given = element.get("r")
            row_number = int(given) if given and given.isdigit() else row_number + 1
            column = 0
        elif event == "start" and name == "c":
            given = element.get("r")
            match = _CELL_REF.fullmatch(given or "")
            column = column_number(match.group(1)) if match else column + 1
        elif event == "end" and name == "c":
            if top <= row_number <= bottom and left <= column <= right:
                formula_element = next((e for e in element if local(e.tag) == "f"), None)
                value_element = next((e for e in element if local(e.tag) == "v"), None)
                inline_element = next((e for e in element if local(e.tag) == "is"), None)
                inline = None
                if inline_element is not None:
                    inline = xstring_unescape(
                        "".join(
                            (t.text or "")
                            for t in inline_element.iter()
                            if local(t.tag) == "t" and not _under_phonetic(inline_element, t)
                        )
                    )
                style = element.get("s", "0")
                yield RawCell(
                    row=row_number,
                    column=column,
                    type=element.get("t"),
                    style=int(style) if style.isdigit() else 0,
                    value=value_element.text if value_element is not None else None,
                    formula=xstring_unescape(formula_element.text or "")
                    if formula_element is not None
                    else None,
                    formula_attrs=dict(formula_element.attrib)
                    if formula_element is not None
                    else {},
                    inline=inline,
                )
            element.clear()
        elif event == "end" and name == "row":
            element.clear()
            if row_number > bottom:
                return


def _under_phonetic(root: ElementTree.Element, target: ElementTree.Element) -> bool:
    for phonetic in root.iter():
        if local(phonetic.tag) == "rPh" and any(e is target for e in phonetic.iter()):
            return True
    return False
