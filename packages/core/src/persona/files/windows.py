"""Read windows: which part of a file a read or a render returns (Spec FV0, D-FV0-13).

Each kind has one window type. A window past the end returns what there is, empty if
nothing.

**Positions count from 1 (ruling, 2026-10-10).** Every position a person or a persona
sees counts from 1: lines, csv rows and columns, pages, docx paragraphs, runs, tables,
table rows and cells, pptx slides and layouts, xlsx sheet positions. "Slide 3" means the
third slide everywhere. The one exception is a JSON Pointer's array index, which RFC 6901
defines from 0. Engines convert at their own boundary, inside the worker. Ids read from a
file (a pptx shape id, a docx comment id) are ids, not positions, and are kept as written.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from persona.files.limits import MAX_WINDOW_ITEMS

__all__ = [
    "WINDOW_TYPE_BY_KIND",
    "CellWindow",
    "JsonPointer",
    "JsonWindow",
    "LineWindow",
    "PageWindow",
    "ParagraphWindow",
    "ReadWindow",
    "RowWindow",
    "SlideWindow",
    "check_json_pointer",
]

#: An A1 cell or range: ``B2`` or ``A1:H200``. Columns up to ``XFD``, rows up to 1,048,576.
_A1_RANGE = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}(:[A-Z]{1,3}[1-9][0-9]{0,6})?$")


def check_json_pointer(pointer: str) -> str:
    """``pointer`` if it is an RFC 6901 JSON pointer, else ``ValueError``.

    ``""`` is the whole document; every other pointer starts with ``/``, and ``~`` appears
    only as ``~0`` or ``~1``.
    """
    if pointer and not pointer.startswith("/"):
        msg = "a JSON pointer is empty or starts with '/'"
        raise ValueError(msg)
    if re.search(r"~(?![01])", pointer):
        msg = "in a JSON pointer, '~' is written '~0' and '/' inside a key '~1'"
        raise ValueError(msg)
    return pointer


#: An RFC 6901 JSON pointer (:func:`check_json_pointer`).
JsonPointer = Annotated[str, AfterValidator(check_json_pointer)]


class _Window(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LineWindow(_Window):
    """txt and md: ``line_count`` lines from ``start_line``."""

    type: Literal["lines"] = "lines"
    start_line: int = Field(default=1, ge=1)
    line_count: int = Field(default=200, ge=1, le=MAX_WINDOW_ITEMS)


class RowWindow(_Window):
    """csv: ``row_count`` rows from ``start_row`` (row 1 is the first line, the header if any)."""

    type: Literal["rows"] = "rows"
    start_row: int = Field(default=1, ge=1)
    row_count: int = Field(default=200, ge=1, le=MAX_WINDOW_ITEMS)


class JsonWindow(_Window):
    """json: up to ``max_nodes`` nodes of the tree under ``pointer``, depth first."""

    type: Literal["json"] = "json"
    pointer: JsonPointer = ""
    max_nodes: int = Field(default=500, ge=1, le=MAX_WINDOW_ITEMS)


class CellWindow(_Window):
    """xlsx: the cells of ``cell_range`` on ``sheet`` (the first sheet, its used range, if unset).

    A window holds at most 2,000 cells; a larger range is cut and the read says so.
    """

    type: Literal["cells"] = "cells"
    sheet: str | None = Field(default=None, min_length=1, max_length=31)
    cell_range: str | None = None

    @field_validator("cell_range")
    @classmethod
    def _an_a1_range(cls, value: str | None) -> str | None:
        if value is not None and not _A1_RANGE.match(value):
            msg = "a cell range is written like 'B2' or 'A1:H200'"
            raise ValueError(msg)
        return value


class ParagraphWindow(_Window):
    """docx: ``count`` paragraphs from paragraph ``start``, and every table and comment."""

    type: Literal["paragraphs"] = "paragraphs"
    start: int = Field(default=1, ge=1)
    count: int = Field(default=200, ge=1, le=MAX_WINDOW_ITEMS)


class SlideWindow(_Window):
    """pptx: ``count`` slides from slide ``start``."""

    type: Literal["slides"] = "slides"
    start: int = Field(default=1, ge=1)
    count: int = Field(default=50, ge=1, le=MAX_WINDOW_ITEMS)


class PageWindow(_Window):
    """pdf: ``page_count`` pages of text from ``start_page``, and every form field."""

    type: Literal["pages"] = "pages"
    start_page: int = Field(default=1, ge=1)
    page_count: int = Field(default=20, ge=1, le=MAX_WINDOW_ITEMS)


ReadWindow = Annotated[
    LineWindow | RowWindow | JsonWindow | CellWindow | ParagraphWindow | SlideWindow | PageWindow,
    Field(discriminator="type"),
]

#: The one window type each editable kind takes.
WINDOW_TYPE_BY_KIND: dict[str, str] = {
    "txt": "lines",
    "md": "lines",
    "csv": "rows",
    "json": "json",
    "xlsx": "cells",
    "docx": "paragraphs",
    "pptx": "slides",
    "pdf": "pages",
}
