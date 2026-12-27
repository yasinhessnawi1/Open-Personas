"""What reading a file returns, per kind (Spec FV0, D-FV0-13).

Every read carries:

- ``kind``, which picks the shape;
- ``editable`` and, when false, ``not_editable_reason`` (a :data:`NotEditableReason`);
- ``limits``: what this kind does not show or keep, as plain sentences;
- ``truncated``: whether the window or a value was cut to stay inside the bounds.

A single value (a line, a cell, a run, a page's text) longer than ``MAX_VALUE_CHARS`` is cut
and marked. A whole read is at most ``MAX_READ_JSON_BYTES`` as JSON.

:class:`RenderedText` is the model's readable text view of the same window (``file_render``):
text tables and outlines, at most 64 KiB, never an image.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    model_validator,
)

from persona.files.limits import (
    MAX_READ_JSON_BYTES,
    MAX_RENDER_BYTES,
    MAX_VALUE_CHARS,
    MAX_WINDOW_CELLS,
    MAX_WINDOW_ITEMS,
)
from persona.files.refusals import NotEditableReason  # noqa: TC001 - pydantic reads it at runtime
from persona.files.windows import WINDOW_TYPE_BY_KIND, ReadWindow

__all__ = [
    "CELLS_LEFT_NOTE",
    "JSON_POINTER_LIMIT",
    "XLSX_FORMULA_LIMIT",
    "CellRead",
    "CellScalar",
    "CommentAnchor",
    "CsvRead",
    "CsvRow",
    "DocxRead",
    "FileRead",
    "FormField",
    "Heading",
    "JsonNode",
    "JsonRead",
    "LayoutRead",
    "MarkdownRead",
    "NumberedLine",
    "OtherRead",
    "PageText",
    "ParagraphRead",
    "PdfRead",
    "PptxRead",
    "RenderedText",
    "RunRead",
    "ShapeParagraph",
    "ShapeRead",
    "SheetInfo",
    "SlideRead",
    "TableRead",
    "TextRead",
    "XlsxRead",
]

#: The stated limit every workbook read carries (D-FV0-12).
XLSX_FORMULA_LIMIT: str = (
    "Formulas show no value in viewers that do not calculate, until the file is opened in a "
    "spreadsheet application."
)

#: The stated limit every json read carries: its pointers' array indexes count from 0.
JSON_POINTER_LIMIT: str = (
    "Array positions in JSON pointers count from 0, as RFC 6901 defines them; every other "
    "position counts from 1."
)

#: Starts the sentence in a workbook read's ``limits`` that names the ranges a cut read did
#: not reach (``A201:J401``, or two joined by "and then").
CELLS_LEFT_NOTE: str = (
    "This read stopped before the end of its range (cells that are empty but formatted count "
    "too); still to read: "
)

#: One value as a read returns it, at most ``MAX_VALUE_CHARS`` characters.
_Value = Annotated[str, Field(max_length=MAX_VALUE_CHARS)]

#: A cell's value: text, a number, true or false, or empty. Dates are ISO 8601 text.
CellScalar = StrictStr | StrictBool | StrictInt | StrictFloat | None


class _Part(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Read(_Part):
    editable: bool = True
    not_editable_reason: NotEditableReason | None = None
    limits: tuple[str, ...] = ()
    truncated: bool = False

    @model_validator(mode="after")
    def _bounded_and_honest(self) -> _Read:
        if self.editable == (self.not_editable_reason is not None):
            msg = "a read gives a reason exactly when the file is not editable"
            raise ValueError(msg)
        window = getattr(self, "window", None)
        kind = getattr(self, "kind", "")
        if window is not None and window.type != WINDOW_TYPE_BY_KIND.get(kind):
            msg = f"a {kind} read takes a {WINDOW_TYPE_BY_KIND.get(kind)} window"
            raise ValueError(msg)
        if len(self.model_dump_json().encode("utf-8")) > MAX_READ_JSON_BYTES:
            msg = "a read is larger than the contract allows"
            raise ValueError(msg)
        return self


# ----- txt and md ---------------------------------------------------------------------


class NumberedLine(_Part):
    number: int = Field(ge=1)
    text: _Value
    truncated: bool = False


class TextRead(_Read):
    """txt: numbered lines; the encoding and line ending, both preserved by every edit."""

    kind: Literal["txt"] = "txt"
    encoding: Literal["utf-8", "utf-8-sig", "undecodable"]
    line_ending: Literal["lf", "crlf", "cr", "mixed", "none"]
    total_lines: int = Field(ge=0)
    window: ReadWindow
    lines: tuple[NumberedLine, ...] = Field(max_length=MAX_WINDOW_ITEMS)


class Heading(_Part):
    level: int = Field(ge=1, le=6)
    text: _Value
    line: int = Field(ge=1)


class MarkdownRead(_Read):
    """md: as txt, plus the heading outline of the whole file."""

    kind: Literal["md"] = "md"
    encoding: Literal["utf-8", "utf-8-sig", "undecodable"]
    line_ending: Literal["lf", "crlf", "cr", "mixed", "none"]
    total_lines: int = Field(ge=0)
    window: ReadWindow
    lines: tuple[NumberedLine, ...] = Field(max_length=MAX_WINDOW_ITEMS)
    outline: tuple[Heading, ...] = Field(default=(), max_length=MAX_WINDOW_ITEMS)


# ----- csv ----------------------------------------------------------------------------


class CsvRow(_Part):
    number: int = Field(ge=1)
    cells: tuple[_Value, ...]
    truncated: bool = False


class CsvRead(_Read):
    """csv: the dialect (kept by every edit), the header and a window of rows."""

    kind: Literal["csv"] = "csv"
    delimiter: str = Field(min_length=1, max_length=1)
    quotechar: str = Field(min_length=1, max_length=1)
    has_header: bool
    header: tuple[_Value, ...] | None = None
    total_rows: int = Field(ge=0)
    window: ReadWindow
    rows: tuple[CsvRow, ...] = Field(max_length=MAX_WINDOW_ITEMS)


# ----- json ---------------------------------------------------------------------------


class JsonNode(_Part):
    """One node: its pointer, its type, and either its literal or its size.

    ``literal`` is a scalar exactly as written in the file (a number keeps its digits);
    ``size`` is an object's member count or an array's length.
    """

    pointer: str
    type: Literal["object", "array", "string", "number", "boolean", "null"]
    literal: _Value | None = None
    size: int | None = Field(default=None, ge=0)
    truncated: bool = False

    @model_validator(mode="after")
    def _a_literal_or_a_size(self) -> JsonNode:
        container = self.type in ("object", "array")
        if container != (self.size is not None) or container == (self.literal is not None):
            msg = "a container has a size and no literal; a scalar has a literal and no size"
            raise ValueError(msg)
        return self


class JsonRead(_Read):
    """json: the tree under the window's pointer, depth first, with RFC 6901 pointers."""

    kind: Literal["json"] = "json"
    indent: str = Field(max_length=16)
    window: ReadWindow
    nodes: tuple[JsonNode, ...] = Field(max_length=MAX_WINDOW_ITEMS)
    limits: tuple[str, ...] = (JSON_POINTER_LIMIT,)

    @model_validator(mode="after")
    def _says_how_pointers_count(self) -> JsonRead:
        if JSON_POINTER_LIMIT not in self.limits:
            msg = "a json read states that pointer array indexes count from 0"
            raise ValueError(msg)
        return self


# ----- xlsx ---------------------------------------------------------------------------


class SheetInfo(_Part):
    name: str = Field(min_length=1, max_length=31)
    number: int = Field(ge=1)
    used_range: str | None = None
    hidden: bool = False
    #: The sheet is protected: only the cells its author unlocked may be written.
    protected: bool = False


class CellRead(_Part):
    """One cell: its value (or its formula's text), and the value Excel last cached.

    A formula cell has ``formula`` (``=SUM(A1:A9)``) and ``value`` None; ``cached_value`` is
    what the file holds from its last calculation, absent after an FV0 edit (D-FV0-12).
    A date or time is shown as ISO 8601 text (``2026-10-10``, ``2026-10-10T09:30:00``,
    ``09:30:00``), counted from the workbook's own epoch (1900, or 1904 with ``date1904``).
    """

    ref: str = Field(pattern=r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
    value: CellScalar = None
    formula: _Value | None = None
    cached_value: CellScalar = None
    truncated: bool = False

    @model_validator(mode="after")
    def _a_value_or_a_formula(self) -> CellRead:
        if self.formula is not None and self.value is not None:
            msg = "a formula cell shows its formula, not a value"
            raise ValueError(msg)
        if isinstance(self.value, str) and len(self.value) > MAX_VALUE_CHARS:
            msg = "a cell's text is cut to the value bound"
            raise ValueError(msg)
        return self


class XlsxRead(_Read):
    """xlsx: every sheet, and a window of cells on one of them."""

    kind: Literal["xlsx"] = "xlsx"
    sheets: tuple[SheetInfo, ...] = Field(min_length=1)
    window: ReadWindow
    sheet: str = Field(min_length=1, max_length=31)
    cells: tuple[CellRead, ...] = Field(max_length=MAX_WINDOW_CELLS)


# ----- docx ---------------------------------------------------------------------------


class RunRead(_Part):
    number: int = Field(ge=1)
    text: _Value
    truncated: bool = False


class ParagraphRead(_Part):
    number: int = Field(ge=1)
    style: str | None = None
    runs: tuple[RunRead, ...]


class TableRead(_Part):
    number: int = Field(ge=1)
    rows: tuple[tuple[_Value, ...], ...]


class CommentAnchor(_Part):
    comment_id: int = Field(ge=0)  # the id in the file, not a position
    paragraph: int | None = Field(default=None, ge=1)
    author: str | None = None
    text: _Value


class DocxRead(_Read):
    """docx: a window of paragraphs (with their runs), every table, every comment anchor."""

    kind: Literal["docx"] = "docx"
    total_paragraphs: int = Field(ge=0)
    window: ReadWindow
    paragraphs: tuple[ParagraphRead, ...] = Field(max_length=MAX_WINDOW_ITEMS)
    tables: tuple[TableRead, ...] = ()
    comments: tuple[CommentAnchor, ...] = ()
    has_tracked_changes: bool = False


# ----- pptx ---------------------------------------------------------------------------


class ShapeParagraph(_Part):
    number: int = Field(ge=1)
    runs: tuple[RunRead, ...]


class ShapeRead(_Part):
    """A shape with text. ``table`` holds a table's cell text instead of paragraphs: a
    table is read, never edited (``editable`` false)."""

    shape_id: int = Field(ge=0)  # the id in the file, not a position
    name: str
    paragraphs: tuple[ShapeParagraph, ...]
    table: tuple[tuple[_Value, ...], ...] | None = None
    editable: bool = True


class SlideRead(_Part):
    """A slide; ``notes`` only when the slide has a notes slide (reading never makes one)."""

    number: int = Field(ge=1)
    layout: str | None = None
    hidden: bool = False
    shapes: tuple[ShapeRead, ...]
    notes: _Value | None = None


class LayoutRead(_Part):
    """A slide layout ``add_slide`` can use: numbered from 1 across the deck's masters."""

    number: int = Field(ge=1)
    name: str
    has_title: bool


class PptxRead(_Read):
    """pptx: a window of slides, their text shapes, the layouts, and whether the deck has
    sections."""

    kind: Literal["pptx"] = "pptx"
    total_slides: int = Field(ge=0)
    window: ReadWindow
    slides: tuple[SlideRead, ...] = Field(max_length=MAX_WINDOW_ITEMS)
    layouts: tuple[LayoutRead, ...] = Field(default=(), max_length=MAX_WINDOW_ITEMS)
    has_sections: bool = False


# ----- pdf ----------------------------------------------------------------------------


class PageText(_Part):
    number: int = Field(ge=1)
    text: _Value
    truncated: bool = False


class FormField(_Part):
    """A form field, by its fully qualified name. ``value`` is text, or true or false for
    a checkbox; ``page`` is where its first widget sits."""

    name: str = Field(min_length=1)
    field_type: Literal["text", "checkbox", "radio", "choice", "signature", "other"]
    value: _Value | StrictBool | None = None
    options: tuple[_Value, ...] = ()
    read_only: bool = False
    multiline: bool = False
    max_length: int | None = Field(default=None, ge=0)
    page: int | None = Field(default=None, ge=1)


class PdfRead(_Read):
    """pdf: a window of page text, every form field, and its annotation, encryption and signature state."""  # noqa: E501

    kind: Literal["pdf"] = "pdf"
    page_count: int = Field(ge=0)
    window: ReadWindow
    pages: tuple[PageText, ...] = Field(max_length=MAX_WINDOW_ITEMS)
    fields: tuple[FormField, ...] = ()
    annotation_count: int = Field(default=0, ge=0)
    encrypted: bool = False
    signed: bool = False
    #: An XFA form: ``hybrid`` keeps AcroForm fields beside it, ``full`` has only XFA.
    xfa: Literal["none", "hybrid", "full"] = "none"


# ----- other --------------------------------------------------------------------------


class OtherRead(_Read):
    """A file with no engine: what it is, never its content. Never editable."""

    kind: Literal["other"] = "other"
    media_type: str = Field(min_length=1)
    size_bytes: int = Field(ge=0)
    editable: Literal[False] = False
    not_editable_reason: NotEditableReason | None = "not_editable_kind"


FileRead = Annotated[
    TextRead
    | MarkdownRead
    | CsvRead
    | JsonRead
    | XlsxRead
    | DocxRead
    | PptxRead
    | PdfRead
    | OtherRead,
    Field(discriminator="kind"),
]


class RenderedText(_Part):
    """``file_render``: the window as readable text, at most 64 KiB of UTF-8.

    ``next_window`` is where the following call should start, when there is more.
    """

    kind: Literal["txt", "md", "csv", "json", "xlsx", "docx", "pptx", "pdf"]
    text: str
    truncated: bool = False
    next_window: ReadWindow | None = None

    @model_validator(mode="after")
    def _within_the_render_bound(self) -> RenderedText:
        if len(self.text.encode("utf-8")) > MAX_RENDER_BYTES:
            msg = "a render is at most 64 KiB of text"
            raise ValueError(msg)
        return self
