"""XLSX parser (spec 14 T09).

Uses ``openpyxl==3.1.5`` (Spec 12 sandbox alignment per
:file:`packages/core/src/persona/sandbox/image/requirements.txt`). Gated
behind the ``[documents]`` extra (D-14-X-documents-extra); the import is
lazy inside :func:`parse_xlsx` so the package imports cleanly without the
extra. Missing-library failure surfaces as
:class:`~persona.documents.errors.MissingDependencyError`.

Extraction strategy:

- One :class:`DocumentSection` per **sheet**. The section's
  :attr:`DocumentSection.sheet` field carries the sheet name.
- Per-sheet text is a pipe-separated table (header row + data rows), with
  D-14-3's row cap applied per-sheet (default 1000; env override
  ``PERSONA_DOC_SPREADSHEET_ROW_CAP`` shared with the CSV parser), and
  :data:`MAX_WHOLE_TABLES_CHARS` for the sheets of one workbook together.
- Oversize sheets emit a summary + first/last 50 rows + the
  :data:`FLAG_ROW_CAP_TRUNCATED` flag (the §8 tabular-boundary signal).
- :attr:`ParseResult.sheet_names` is populated with every sheet's name for
  the T16 synopsis.

Fail-safe handling:

- ``openpyxl`` raises ``BadZipFile`` / ``KeyError`` / similar on corrupt
  files, when it opens them or while it reads their rows. Caught at the
  adapter boundary and re-raised as
  :class:`~persona.documents.errors.CorruptDocumentError`.
- A workbook with no sheets, or sheets that yield no text, raises
  ``CorruptDocumentError`` with ``reason="empty_after_decode"``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from persona.documents.archive_guard import check_archive
from persona.documents.errors import (
    CorruptDocumentError,
    DocumentError,
    DocumentTooLongError,
    MissingDependencyError,
)
from persona.documents.parsers import FLAG_ROW_CAP_TRUNCATED, ParseResult, check_text_size
from persona.documents.parsers.csv import SAMPLE_ROWS_PER_END, resolve_row_cap
from persona.schema.documents import DocumentSection

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["MAX_CELLS", "MAX_WHOLE_TABLES_CHARS", "parse_xlsx"]

#: The most cells of one workbook that are read. A row without any counts as one.
MAX_CELLS: int = 2_000_000

#: Sheets show all their rows as long as the tables together stay under this. A table of
#: numbers has about two characters per token, so this much still fits
#: :data:`persona.documents.ingest.MAX_DOCUMENT_TOKENS`.
MAX_WHOLE_TABLES_CHARS: int = 300_000

_CELL_SEPARATOR: str = " | "


def _import_openpyxl() -> Any:  # noqa: ANN401
    """Lazy-import ``openpyxl`` with a clear MissingDependencyError on failure."""
    try:
        import openpyxl  # noqa: PLC0415 — deliberate lazy import
    except ImportError as exc:
        raise MissingDependencyError(
            "openpyxl is not installed",
            context={
                "format": "xlsx",
                "install_hint": "pip install persona-core[documents]",
            },
        ) from exc
    return openpyxl


def parse_xlsx(path: Path) -> ParseResult:
    """Parse an ``.xlsx`` workbook to per-sheet text-table sections.

    Args:
        path: Path to the ``.xlsx`` file.

    Returns:
        :class:`ParseResult` with one :class:`DocumentSection` per sheet.
        :attr:`ParseResult.sheet_names` lists every sheet's name (used by
        the T16 synopsis). :attr:`ParseResult.flags` includes
        :data:`FLAG_ROW_CAP_TRUNCATED` when at least one sheet exceeded the
        row cap.

    Raises:
        MissingDependencyError: ``openpyxl`` is not installed.
        CorruptDocumentError: The file isn't a valid xlsx or extraction
            yielded no text (criterion #8).
        DocumentTooLongError: It unpacks to more than an ordinary workbook, or
            holds too many cells or too much text.
    """
    openpyxl = _import_openpyxl()
    size_bytes = path.stat().st_size
    filename = path.name

    if size_bytes == 0:
        raise CorruptDocumentError(
            "file is empty",
            context={"format": "xlsx", "reason": "empty_file", "filename": filename},
        )

    try:
        # An open file, not the path: in read-only mode openpyxl reads the rows from the file
        # later and keeps one it opened itself open, and Windows cannot delete an open file.
        with path.open("rb") as handle:
            check_archive(handle, document_format="xlsx", filename=filename)
            workbook = openpyxl.load_workbook(filename=handle, data_only=True, read_only=True)
            sheet_names = tuple(workbook.sheetnames)
            sections, truncated = _extract_sections(workbook)
    except (DocumentError, MemoryError):
        raise
    except Exception as exc:  # noqa: BLE001 — adapter-boundary catch
        reason = _classify_open_failure(exc)
        raise CorruptDocumentError(
            "could not read xlsx",
            context={"format": "xlsx", "reason": reason, "filename": filename},
        ) from exc

    if not sheet_names:
        raise CorruptDocumentError(
            "workbook has no sheets",
            context={
                "format": "xlsx",
                "reason": "no_sheets",
                "filename": filename,
            },
        )

    if not sections:
        raise CorruptDocumentError(
            "extraction yielded no text",
            context={
                "format": "xlsx",
                "reason": "empty_after_decode",
                "filename": filename,
            },
        )

    return ParseResult(
        sections=tuple(sections),
        flags=(FLAG_ROW_CAP_TRUNCATED,) if truncated else (),
        sheet_names=sheet_names,
        size_bytes=size_bytes,
    )


def _classify_open_failure(exc: BaseException) -> str:
    """Map an openpyxl open failure to a stable ``reason`` discriminator."""
    name = type(exc).__name__
    if "InvalidFile" in name:
        return "not_an_xlsx"
    if "Zip" in name or "BadZip" in name:
        return "not_a_zip"
    return "unknown"


def _extract_sections(workbook: Any) -> tuple[list[DocumentSection], bool]:  # noqa: ANN401
    """One text table per worksheet, and whether any of them shows only some of its rows.

    A sheet is shown whole up to the row cap and as long as the tables together stay under
    :data:`MAX_WHOLE_TABLES_CHARS`. A longer one shows its first and last rows. A chart sheet
    has no rows and is left out.

    Raises:
        DocumentTooLongError: More than :data:`MAX_CELLS` cells, or too much text.
    """
    row_cap = resolve_row_cap()
    sections: list[DocumentSection] = []
    truncated = False
    cells = 0
    chars = 0
    for sheet in workbook.worksheets:
        # The file states how large a sheet is, and openpyxl would fill it up to that size.
        sheet.reset_dimensions()
        rows: list[list[str]] = []
        for row in sheet.iter_rows(values_only=True):
            cells += len(row) or 1
            if cells > MAX_CELLS:
                raise DocumentTooLongError(
                    f"This workbook has more than {MAX_CELLS:,} cells. Split it into smaller "
                    "files and upload each one.",
                    context={"reason": "cells"},
                )
            rows.append(_filled_cells(row))
        while rows and not rows[-1]:
            rows.pop()
        if not rows:
            continue
        shown = rows
        if len(rows) > 2 * SAMPLE_ROWS_PER_END + 1 and (
            len(rows) > row_cap or chars + _table_chars(rows) > MAX_WHOLE_TABLES_CHARS
        ):
            shown = [*rows[: SAMPLE_ROWS_PER_END + 1], *rows[-SAMPLE_ROWS_PER_END:]]
            truncated = True
        chars += _table_chars(shown)
        # Before the text is built: many cells can share one long string.
        check_text_size(chars)
        sections.append(DocumentSection(text=_format_sheet_table(rows, shown), sheet=sheet.title))
    return sections, truncated


def _filled_cells(row: tuple[object, ...]) -> list[str]:
    """The cells of ``row`` as text, up to its last one that is not blank."""
    cells = ["" if cell is None else str(cell) for cell in row]
    while cells and not cells[-1].strip():
        cells.pop()
    return cells


def _table_chars(rows: list[list[str]]) -> int:
    """How long ``rows`` are as a pipe-separated text table."""
    return sum(len(cell) + len(_CELL_SEPARATOR) for row in rows for cell in row)


def _format_sheet_table(rows: list[list[str]], shown: list[list[str]]) -> str:
    """Render the ``shown`` ones of a sheet's ``rows`` as a pipe-separated text table.

    Mirrors the CSV parser's :func:`_format_table` so read-path output is
    consistent across the two tabular formats.
    """
    lines = [_CELL_SEPARATOR.join(row) for row in shown]
    if shown is not rows:
        columns = max(len(row) for row in rows)
        lines.insert(SAMPLE_ROWS_PER_END + 1, f"... {len(rows) - len(shown)} rows hidden ...")
        lines.insert(0, f"[Sheet summary: {columns} columns, {len(rows) - 1} data rows]")
        lines.append(
            "(Truncated for prompt budget. Use the code-execution sandbox for "
            "computation over the full data.)"
        )
    return "\n".join(lines)
