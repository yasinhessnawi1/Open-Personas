"""The bounds of the file contract (Spec FV0, D-FV0-08 and D-FV0-13).

Every number a reader of the contract needs is here, in one place. An edit or read past a
bound is refused with a sentence; the file stays viewable and downloadable.
"""

from __future__ import annotations

__all__ = [
    "MAX_CELL_WRITES",
    "MAX_EDIT_BYTES_OFFICE",
    "MAX_EDIT_BYTES_TEXT",
    "MAX_LISTED_FILES",
    "MAX_OPERATIONS",
    "MAX_PDF_PAGES",
    "MAX_READ_JSON_BYTES",
    "MAX_RENDER_BYTES",
    "MAX_VALUE_CHARS",
    "MAX_WINDOW_CELLS",
    "MAX_WINDOW_ITEMS",
    "MAX_WRITE_CHARS",
    "edit_byte_cap",
]

#: The largest txt, md, csv or json file an edit opens (D-FV0-08).
MAX_EDIT_BYTES_TEXT: int = 5 * 1024 * 1024

#: The largest xlsx, docx, pptx or pdf file an edit opens (D-FV0-08).
MAX_EDIT_BYTES_OFFICE: int = 25 * 1024 * 1024

#: The most pages of a PDF an edit opens, checked against the declared count first, then
#: the real one. A thousand-page manual is ordinary; ten thousand pages is an attack.
MAX_PDF_PAGES: int = 10_000

#: The most operations in one edit (D-FV0-08).
MAX_OPERATIONS: int = 200

#: The most cells one edit writes, over every operation that writes cells (D-FV0-08).
MAX_CELL_WRITES: int = 2_000

#: The most cells one workbook read window returns (D-FV0-08).
MAX_WINDOW_CELLS: int = 2_000

#: The most lines, rows, nodes, paragraphs, slides or pages one read window returns.
MAX_WINDOW_ITEMS: int = 2_000

#: The most files one listing returns (D-FV0-08).
MAX_LISTED_FILES: int = 50

#: The most UTF-8 bytes of text one render returns (D-FV0-08: 64 KiB).
MAX_RENDER_BYTES: int = 64 * 1024

#: The longest single value a read returns (a line, a cell, a run's text, a page's text);
#: a longer one is cut and marked ``truncated``. Keeps one read inside its byte bound.
MAX_VALUE_CHARS: int = 4_096

#: The largest a read shape may be, as JSON. Far under the worker's 48 MiB frame, so a read
#: always crosses the pipe, and small enough for a model's context.
MAX_READ_JSON_BYTES: int = 1024 * 1024

#: The longest text one operation writes into one place (Excel's own cell limit).
MAX_WRITE_CHARS: int = 32_767


def edit_byte_cap(kind: str) -> int:
    """The largest file of ``kind`` an edit opens."""
    return MAX_EDIT_BYTES_TEXT if kind in ("txt", "md", "csv", "json") else MAX_EDIT_BYTES_OFFICE
