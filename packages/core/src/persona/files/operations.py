"""The operations that change a file, per kind: closed unions (Spec FV0, D-FV0-13 to 15).

An edit is one :data:`FileEdit`: the file's kind, the version it was based on, and at most
``MAX_OPERATIONS`` operations of that kind, applied in order, all or none. Each kind's
operations are a closed union discriminated by ``op``; anything else is refused before an
engine sees it. There is no annotation operation for any kind (D-FV0-15).

What an operation cannot do is refused by the engine with a reason
(:mod:`persona.files.refusals`), never done halfway: for example a docx ``replace_text``
whose match crosses runs, a csv value that would run as a formula, or a slide move in a
deck with sections. :func:`is_formula_injection` is the csv rule, here so every reader of
the contract applies the same one.

**Positions count from 1 (ruling, 2026-10-10).** Every position a person or a persona
sees counts from 1: lines, csv rows and columns, pages, docx paragraphs, runs, tables,
table rows and cells, pptx slides and layouts, xlsx sheet positions. "Slide 3" means the
third slide everywhere. The one exception is a JSON Pointer's array index, which RFC 6901
defines from 0. Engines convert at their own boundary, inside the worker. Ids read from a
file (a pptx shape id, a docx comment id) are ids, not positions, and are kept as written.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from persona.files.limits import MAX_CELL_WRITES, MAX_OPERATIONS, MAX_WRITE_CHARS
from persona.files.windows import JsonPointer  # noqa: TC001 - pydantic reads it at runtime

__all__ = [
    "AddSheet",
    "AddSlide",
    "AddTableRow",
    "AppendRow",
    "AppendText",
    "CellWrite",
    "CsvEdit",
    "DeleteRow",
    "DocxEdit",
    "DocxReplaceRunText",
    "FieldFill",
    "FileEdit",
    "FillFields",
    "InsertLines",
    "InsertParagraphAfter",
    "InsertRow",
    "JsonDelete",
    "JsonEdit",
    "JsonInsert",
    "JsonSet",
    "MarkdownEdit",
    "MoveSlide",
    "PdfEdit",
    "PptxEdit",
    "PptxReplaceRunText",
    "RenameSheet",
    "ReplaceLines",
    "ReplaceText",
    "Rollback",
    "SetCell",
    "SetCells",
    "SetTableCell",
    "TextEdit",
    "XlsxEdit",
    "cell_writes",
    "is_formula_injection",
    "json_problem",
]

#: A sheet name as Excel allows it: 1 to 31 characters, none of ``[ ] : * ? / \`` and no
#: control character (blank names and apostrophes at either end are checked in code).
_SHEET_NAME = re.compile(r"[^\[\]:*?/\\\x00-\x1f]{1,31}")
_A1_CELL = r"^[A-Z]{1,3}[1-9][0-9]{0,6}$"
#: A plain number: ASCII digits only, the whole value (no trailing line break).
_PLAIN_NUMBER = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")

#: Text one operation writes: at most ``MAX_WRITE_CHARS`` characters.
_Write = Annotated[str, Field(max_length=MAX_WRITE_CHARS)]


#: Where a reader might cut a csv value into cells: every delimiter a spreadsheet splits on
#: by locale (comma, semicolon, tab, pipe), whatever the file's own, and a line break.
_CSV_CUTS = re.compile(r"[,;\t|\r\n]")


def _starts_formula(text: str) -> bool:
    if not text or text[0] not in "=+-@\t\r":
        return False
    return _PLAIN_NUMBER.fullmatch(text) is None


def is_formula_injection(value: str) -> bool:
    """Whether a csv value would run as a formula when opened (research 4.6).

    A value starting with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return does,
    unless it is a plain number (``-12.5`` is fine). So does a value with such a segment
    (Review A, A-2): a spreadsheet opening the file may split on its locale's delimiter, not
    the file's, and a reader may ignore quotes, so the value is cut on every comma,
    semicolon, tab, pipe and line break, and each segment, its leading spaces dropped, is
    held to the same rule. The plain-number exception holds per segment: ``1,-2`` is fine.
    """
    if _starts_formula(value):
        return True
    return any(_starts_formula(segment.lstrip(" ")) for segment in _CSV_CUTS.split(value))


def _one_line(value: str) -> str:
    if "\n" in value or "\r" in value:
        msg = "a line holds no line break; send several lines instead"
        raise ValueError(msg)
    return value


def _not_json(name: str) -> object:
    msg = f"{name} is not JSON"
    raise ValueError(msg)


def json_problem(text: str) -> Literal["invalid_json", "duplicate_keys"] | None:
    """What stops ``text`` being JSON that can be written as is, or None.

    Stricter than :func:`json.loads`: ``NaN`` and ``Infinity`` are not JSON, and a key
    repeated in one object is a problem (one of its values would be lost). Numbers are
    never converted, so an integer of any length is fine.
    """
    duplicates = False

    def _pairs(pairs: list[tuple[str, object]]) -> None:
        nonlocal duplicates
        if len({key for key, _ in pairs}) != len(pairs):
            duplicates = True

    try:
        json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_int=str,
            parse_float=str,
            parse_constant=_not_json,
        )
    except (ValueError, RecursionError):
        return "invalid_json"
    return "duplicate_keys" if duplicates else None


def _json_text(value: str) -> str:
    problem = json_problem(value)
    if problem == "duplicate_keys":
        msg = "a JSON value sent repeats a key in one object"
        raise ValueError(msg)
    if problem is not None:
        msg = "a JSON value is sent as JSON text, for example '\"text\"', '12.50' or '{}'"
        raise ValueError(msg)
    return value


def _in_paragraph(value: str) -> str:
    if any(c in value for c in "\n\r\v\f"):
        msg = "text inside a paragraph holds no line break; insert a paragraph instead"
        raise ValueError(msg)
    return value


def _sheet_name(name: str) -> str:
    """Excel's rules: 1 to 31 characters, none of ``[ ] : * ? / \\``, not blank, not
    starting or ending with an apostrophe, and not ``History`` in any case.

    ``History`` is Excel's own rule (it reserves the name for its change history);
    XlsxWriter and LibreOffice accept it, but a workbook with it may not open in Excel.
    """
    if name.casefold() == "history":
        msg = "a sheet cannot be called History: Excel reserves that name"
        raise ValueError(msg)
    if not _SHEET_NAME.fullmatch(name) or not name.strip() or name[0] == "'" or name[-1] == "'":
        msg = (
            "a sheet name is 1 to 31 characters, not blank, with none of [ ] : * ? / \\ "
            "and no apostrophe at either end"
        )
        raise ValueError(msg)
    return name


#: The longest formula Excel opens, in characters.
_MAX_FORMULA_CHARS = 8_192
_CLOSES = {"(": ")", "{": "}"}
_CURLY_QUOTES = "\u201c\u201d\u201e"
#: A comma outside every bracket joins references, so a number after it is a decimal part
#: (``1:1``, a whole row, is a reference).
_DECIMAL_COMMA = re.compile(r",\s*[0-9]+(?![0-9:])")


def formula_problem(formula: str) -> str | None:
    """Why ``formula`` is not one a workbook file can hold, as a sentence that says how to
    write it, or None.

    A file stores every formula in one form, whatever language the spreadsheet application
    speaks: commas between arguments, a point in decimals. An application that meets
    another form reports the workbook as damaged and removes the formula. This checks the
    form alone: nothing is evaluated, and an unknown function name is not looked up.
    """
    if not formula.startswith("="):
        return "a formula starts with '='"
    if len(formula) > _MAX_FORMULA_CHARS:
        return f"a formula is at most {_MAX_FORMULA_CHARS} characters; split it over more cells"
    if not formula[1:].strip():
        return "a formula needs something after '=', for example =SUM(A1:A9)"
    open_brackets: list[str] = []
    outside: list[str] = []  # the formula outside every bracket, quoted text left out
    position = 1
    while position < len(formula):
        char = formula[position]
        position += 1
        if char in "\"'[":
            end = _quoted_end(formula, position, char)
            if end is None:
                return _UNCLOSED[char]
            position, char = end, "x"  # a value or a name stands here
        elif char in _CURLY_QUOTES:
            return _UNCLOSED['"']
        elif char in _CLOSES:
            open_brackets.append(_CLOSES[char])
            char = "x"
        elif char in ")}]":
            if not open_brackets or open_brackets.pop() != char:
                return _UNCLOSED["["]
            char = "x"
        elif char == ";" and "}" not in open_brackets:
            return "separate a formula's arguments with commas, for example =SUM(A1,A2)"
        if not open_brackets:
            outside.append(char)
    if open_brackets:
        return _UNCLOSED["["]
    plain = "".join(outside).strip()
    if _DECIMAL_COMMA.search(plain):
        return "write a decimal number in a formula with a point, for example =1.5*A1"
    if plain[0] in "=<>*/^&,%" or plain[-1] in "=<>*/^&,+-":
        return "a formula has a value on both sides of an operator, for example =A1+B1"
    return None


_UNCLOSED = {
    '"': 'text in a formula stands between straight double quotes, for example =A1="yes"',
    "'": "a sheet name with spaces stands between single quotes, for example ='My sheet'!A1",
    "[": "every opening bracket in a formula needs its closing bracket, for example =SUM(A1:A9)",
}


def _quoted_end(formula: str, position: int, opener: str) -> int | None:
    """Where the quoted text, quoted name or square brackets opened before ``position`` end.

    A doubled quote is a quote; inside square brackets an apostrophe escapes a character.
    """
    depth = 1
    while position < len(formula):
        char = formula[position]
        position += 1
        if opener == "[":
            if char == "'":
                position += 1
            elif char in "[]":
                depth += 1 if char == "[" else -1
                if not depth:
                    return position
        elif char == opener:
            if formula[position : position + 1] != opener:
                return position
            position += 1
    return None


#: One line of a text file (no line break in it).
_Line = Annotated[str, Field(max_length=MAX_WRITE_CHARS), AfterValidator(_one_line)]

#: A JSON value, as JSON text.
_JsonText = Annotated[str, Field(max_length=MAX_WRITE_CHARS), AfterValidator(_json_text)]

#: Text inside one paragraph, run or table cell (no line break in it).
_InParagraph = Annotated[str, Field(max_length=MAX_WRITE_CHARS), AfterValidator(_in_paragraph)]

#: A sheet name as Excel allows it.
_SheetName = Annotated[str, AfterValidator(_sheet_name)]

#: A value written into a cell: text, a number, true or false, or None to empty it.
_CellValue = (
    Annotated[StrictStr, Field(max_length=MAX_WRITE_CHARS)]
    | StrictBool
    | StrictInt
    | Annotated[StrictFloat, Field(allow_inf_nan=False)]
    | None
)


class _Op(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ----- txt and md: lines ----------------------------------------------------------------


class ReplaceLines(_Op):
    """Replace lines ``start_line`` to ``end_line`` (inclusive) with ``lines`` (none deletes)."""

    op: Literal["replace_lines"] = "replace_lines"
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    lines: tuple[_Line, ...] = Field(default=(), fail_fast=True)

    @model_validator(mode="after")
    def _in_order(self) -> ReplaceLines:
        if self.end_line < self.start_line:
            msg = "end_line is at or after start_line"
            raise ValueError(msg)
        return self


class InsertLines(_Op):
    """Insert ``lines`` before line ``before_line`` (one past the last line appends)."""

    op: Literal["insert_lines"] = "insert_lines"
    before_line: int = Field(ge=1)
    lines: tuple[_Line, ...] = Field(min_length=1, fail_fast=True)


class AppendText(_Op):
    """Append ``text`` at the end, as written (it may hold line breaks; the file's ending is used)."""  # noqa: E501

    op: Literal["append_text"] = "append_text"
    text: _Write = Field(min_length=1)


TextOperation = Annotated[ReplaceLines | InsertLines | AppendText, Field(discriminator="op")]


# ----- csv ----------------------------------------------------------------------------


class SetCell(_Op):
    """Set the cell at ``row`` and ``column`` (both from 1). Other cells keep their bytes."""

    op: Literal["set_cell"] = "set_cell"
    row: int = Field(ge=1)
    column: int = Field(ge=1)
    value: _Write


class InsertRow(_Op):
    """Insert a row before row ``before_row``."""

    op: Literal["insert_row"] = "insert_row"
    before_row: int = Field(ge=1)
    cells: tuple[_Write, ...] = Field(min_length=1, fail_fast=True)


class AppendRow(_Op):
    op: Literal["append_row"] = "append_row"
    cells: tuple[_Write, ...] = Field(min_length=1, fail_fast=True)


class DeleteRow(_Op):
    op: Literal["delete_row"] = "delete_row"
    row: int = Field(ge=1)


CsvOperation = Annotated[SetCell | InsertRow | AppendRow | DeleteRow, Field(discriminator="op")]


# ----- json ---------------------------------------------------------------------------


class JsonSet(_Op):
    """Set the value at ``pointer`` (an existing member, or a new key of an object).

    ``value`` is JSON text, so a number keeps exactly the digits it is sent with.
    """

    op: Literal["set"] = "set"
    pointer: JsonPointer
    value: _JsonText


class JsonDelete(_Op):
    op: Literal["delete"] = "delete"
    pointer: Annotated[JsonPointer, Field(min_length=1)]


class JsonInsert(_Op):
    """Insert into an array at ``pointer``: its last token is an index, or ``-`` for the end.

    The index counts from 0, as RFC 6901 defines it: the only 0-based position here.
    """

    op: Literal["insert"] = "insert"
    pointer: Annotated[JsonPointer, Field(min_length=2)]
    value: _JsonText

    @field_validator("pointer")
    @classmethod
    def _ends_in_an_index(cls, pointer: str) -> str:
        last = pointer.rsplit("/", 1)[-1]
        if last != "-" and not re.fullmatch(r"0|[1-9][0-9]*", last):
            msg = "an insert's pointer ends in an array index or '-'"
            raise ValueError(msg)
        return pointer


JsonOperation = Annotated[JsonSet | JsonDelete | JsonInsert, Field(discriminator="op")]


# ----- xlsx ---------------------------------------------------------------------------


class CellWrite(_Op):
    """One cell: a value (text, a number, true or false; None empties it) or a formula.

    A formula starts with ``=`` and is stored as text; nothing evaluates it (D-FV0-12).
    """

    ref: str = Field(pattern=_A1_CELL)
    value: _CellValue = None
    formula: _Write | None = None

    @model_validator(mode="after")
    def _a_value_or_a_formula(self) -> CellWrite:
        if self.formula is not None:
            if self.value is not None:
                msg = "a cell gets a value or a formula, not both"
                raise ValueError(msg)
            problem = formula_problem(self.formula)
            if problem is not None:
                raise ValueError(problem)
        return self


class SetCells(_Op):
    op: Literal["set_cells"] = "set_cells"
    sheet: str = Field(min_length=1, max_length=31)
    cells: tuple[CellWrite, ...] = Field(min_length=1, fail_fast=True)


class AddSheet(_Op):
    """Add a sheet called ``name``, as sheet number ``position`` (the last if unset)."""

    op: Literal["add_sheet"] = "add_sheet"
    name: _SheetName
    position: int | None = Field(default=None, ge=1)


class RenameSheet(_Op):
    op: Literal["rename_sheet"] = "rename_sheet"
    sheet: str = Field(min_length=1, max_length=31)
    new_name: _SheetName


XlsxOperation = Annotated[SetCells | AddSheet | RenameSheet, Field(discriminator="op")]


# ----- docx ---------------------------------------------------------------------------


class DocxReplaceRunText(_Op):
    """Replace one run's text; the run keeps its formatting."""

    op: Literal["replace_run_text"] = "replace_run_text"
    paragraph: int = Field(ge=1)
    run: int = Field(ge=1)
    text: _InParagraph


class ReplaceText(_Op):
    """Replace ``find`` with ``replace`` in a paragraph, only if the match lies in one run."""

    op: Literal["replace_text"] = "replace_text"
    paragraph: int = Field(ge=1)
    find: Annotated[_InParagraph, Field(min_length=1)]
    replace: _InParagraph


class InsertParagraphAfter(_Op):
    """Insert a paragraph after ``paragraph``, in that paragraph's style."""

    op: Literal["insert_paragraph_after"] = "insert_paragraph_after"
    paragraph: int = Field(ge=1)
    text: _InParagraph


class SetTableCell(_Op):
    op: Literal["set_table_cell"] = "set_table_cell"
    table: int = Field(ge=1)
    row: int = Field(ge=1)
    column: int = Field(ge=1)
    text: _InParagraph


class AddTableRow(_Op):
    """Add a row at the end of a table, shaped like its last row. Rows are never removed."""

    op: Literal["add_table_row"] = "add_table_row"
    table: int = Field(ge=1)
    cells: tuple[_InParagraph, ...] = Field(min_length=1, fail_fast=True)


DocxOperation = Annotated[
    DocxReplaceRunText | ReplaceText | InsertParagraphAfter | SetTableCell | AddTableRow,
    Field(discriminator="op"),
]


# ----- pptx ---------------------------------------------------------------------------


class PptxReplaceRunText(_Op):
    op: Literal["replace_run_text"] = "replace_run_text"
    slide: int = Field(ge=1)
    shape_id: int = Field(ge=0)  # the shape's id in the file, from the read; not a position
    paragraph: int = Field(ge=1)
    run: int = Field(ge=1)
    text: _InParagraph


class AddSlide(_Op):
    """Add a slide at the end, from layout number ``layout``, with an optional title."""

    op: Literal["add_slide"] = "add_slide"
    layout: int = Field(ge=1)
    title: _InParagraph | None = None


class MoveSlide(_Op):
    """Move slide ``slide`` so it becomes slide ``to_position``. Slides are never deleted."""

    op: Literal["move_slide"] = "move_slide"
    slide: int = Field(ge=1)
    to_position: int = Field(ge=1)


PptxOperation = Annotated[PptxReplaceRunText | AddSlide | MoveSlide, Field(discriminator="op")]


# ----- pdf ----------------------------------------------------------------------------


class FieldFill(_Op):
    """One field: text for a text field, true or false for a checkbox."""

    name: str = Field(min_length=1)
    value: Annotated[StrictStr, Field(max_length=MAX_WRITE_CHARS)] | StrictBool


class FillFields(_Op):
    """Fill form fields, saved incrementally so the original bytes are kept (D-FV0-14)."""

    op: Literal["fill_fields"] = "fill_fields"
    fields: tuple[FieldFill, ...] = Field(min_length=1, fail_fast=True)

    @model_validator(mode="after")
    def _each_field_once(self) -> FillFields:
        names = [f.name for f in self.fields]
        if len(names) != len(set(names)):
            msg = "each field is filled once per operation"
            raise ValueError(msg)
        return self


PdfOperation = Annotated[FillFields, Field(discriminator="op")]


# ----- the edit -----------------------------------------------------------------------


def cell_writes(operations: tuple[object, ...]) -> int:
    """How many cells (csv and xlsx) or form fields (pdf) ``operations`` write, for
    :data:`MAX_CELL_WRITES`."""
    total = 0
    for op in operations:
        if isinstance(op, SetCell):
            total += 1
        elif isinstance(op, InsertRow | AppendRow | SetCells):
            total += len(op.cells)
        elif isinstance(op, FillFields):
            total += len(op.fields)
    return total


class _Edit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base_version: int = Field(ge=1)

    @model_validator(mode="after")
    def _within_the_cell_bound(self) -> _Edit:
        if cell_writes(getattr(self, "operations", ())) > MAX_CELL_WRITES:
            msg = f"one edit writes at most {MAX_CELL_WRITES} cells"
            raise ValueError(msg)
        return self


#: Every list the contract validates stops at its first bad item (``fail_fast``, Review B
#: second pass, C-1): a bad list costs one error, never one per element.
_Ops = Field(min_length=1, max_length=MAX_OPERATIONS, fail_fast=True)


class TextEdit(_Edit):
    kind: Literal["txt"] = "txt"
    operations: tuple[TextOperation, ...] = _Ops


class MarkdownEdit(_Edit):
    kind: Literal["md"] = "md"
    operations: tuple[TextOperation, ...] = _Ops


class CsvEdit(_Edit):
    kind: Literal["csv"] = "csv"
    operations: tuple[CsvOperation, ...] = _Ops


class JsonEdit(_Edit):
    kind: Literal["json"] = "json"
    operations: tuple[JsonOperation, ...] = _Ops


class XlsxEdit(_Edit):
    kind: Literal["xlsx"] = "xlsx"
    operations: tuple[XlsxOperation, ...] = _Ops


class DocxEdit(_Edit):
    kind: Literal["docx"] = "docx"
    operations: tuple[DocxOperation, ...] = _Ops


class PptxEdit(_Edit):
    kind: Literal["pptx"] = "pptx"
    operations: tuple[PptxOperation, ...] = _Ops


class PdfEdit(_Edit):
    kind: Literal["pdf"] = "pdf"
    operations: tuple[PdfOperation, ...] = _Ops


#: An edit of any editable kind, discriminated by ``kind``.
FileEdit = Annotated[
    TextEdit | MarkdownEdit | CsvEdit | JsonEdit | XlsxEdit | DocxEdit | PptxEdit | PdfEdit,
    Field(discriminator="kind"),
]


class Rollback(BaseModel):
    """Make a new head whose bytes are version ``to_version``'s (D-FV0-19)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_version: int = Field(ge=1)
    to_version: int = Field(ge=1)

    @model_validator(mode="after")
    def _to_an_earlier_version(self) -> Rollback:
        if self.to_version >= self.base_version:
            msg = "a rollback goes back to an earlier version"
            raise ValueError(msg)
        return self
