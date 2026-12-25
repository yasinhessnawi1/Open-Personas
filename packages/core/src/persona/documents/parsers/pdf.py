"""PDF parser — text-extraction path only (spec 14 T10).

Uses ``pypdf>=7.4,<8`` (D-14-2; R-14-1 lean: BSD-3, 0 transitives). Gated
behind the ``[documents]`` extra (D-14-X-documents-extra); lazy-imported
inside :func:`parse_pdf` so the package imports cleanly without the extra.

**Pages without text** (D-14-2). A scan is a picture of a page, with no text in
it to read. A page counts as one when it has no text at all, or fewer characters
than a threshold beside a picture: the stamp of a scanner, a page number, the
title of a chart. The threshold is 50 characters, and
``PERSONA_DOC_PDF_NO_TEXT_LAYER_THRESHOLD`` changes it. A few words without a
picture are a short page, and count as text.

- All pages are without text: the PDF is a scan and is refused.
- Some are: the text of the others is read, and
  :attr:`~persona.documents.parsers.ParseResult.pages_without_text` names them, so
  that nobody takes that text for the whole document.

Fail-safe handling, always as a
:class:`~persona.documents.errors.CorruptDocumentError`:

- Genuinely-corrupt PDFs (``PyPdfError`` / ``EmptyFileError``).
- Encrypted PDFs without a passphrase, with ``reason="encrypted"``.
- PDFs without a page that can be read, with ``reason="unreadable"``.
- Scans, with ``reason="scan"``.

A ``MemoryError`` is passed on: the file takes too much to read, and is not damaged.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from persona.documents.errors import (
    CorruptDocumentError,
    MissingDependencyError,
)
from persona.documents.parsers import FLAG_PARTIAL_EXTRACTION, ParseResult
from persona.schema.documents import DocumentSection

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "DEFAULT_NO_TEXT_LAYER_THRESHOLD",
    "NO_TEXT_LAYER_THRESHOLD_ENV_VAR",
    "parse_pdf",
    "resolve_no_text_layer_threshold",
]

#: The most characters a page has beside a picture and still counts as one without
#: text (D-14-2).
DEFAULT_NO_TEXT_LAYER_THRESHOLD: int = 50

#: Operator env override for the threshold.
NO_TEXT_LAYER_THRESHOLD_ENV_VAR: str = "PERSONA_DOC_PDF_NO_TEXT_LAYER_THRESHOLD"

#: Minimum sensible value (then only an empty page counts as one without text).
_THRESHOLD_MIN: int = 1
#: Maximum sensible value (above this, we'd false-positive on real text PDFs).
_THRESHOLD_MAX: int = 5000

#: The most ranges of pages that :attr:`ParseResult.pages_without_text` names.
MAX_PAGE_RANGES: int = 20


def _import_pypdf() -> Any:  # noqa: ANN401
    """Lazy-import ``pypdf`` with a clear MissingDependencyError on failure."""
    try:
        import pypdf  # noqa: PLC0415 — deliberate lazy import
    except ImportError as exc:
        raise MissingDependencyError(
            "pypdf is not installed",
            context={
                "format": "pdf",
                "install_hint": "pip install persona-core[documents]",
            },
        ) from exc
    return pypdf


def resolve_no_text_layer_threshold() -> int:
    """Resolve the no-text-layer threshold from env override + clamp the range.

    Fail-safe — malformed/out-of-range env values fall back to the default.
    """
    raw = os.environ.get(NO_TEXT_LAYER_THRESHOLD_ENV_VAR)
    if not raw:
        return DEFAULT_NO_TEXT_LAYER_THRESHOLD
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_NO_TEXT_LAYER_THRESHOLD
    if parsed < _THRESHOLD_MIN or parsed > _THRESHOLD_MAX:
        return DEFAULT_NO_TEXT_LAYER_THRESHOLD
    return parsed


def parse_pdf(path: Path) -> ParseResult:
    """Parse a ``.pdf`` file via text-extraction.

    Args:
        path: Path to the ``.pdf`` file.

    Returns:
        :class:`ParseResult` carrying one :class:`DocumentSection` per page
        (with the page number stamped via :attr:`DocumentSection.page`).
        :attr:`ParseResult.page_count` is the total page count, and
        :attr:`ParseResult.pages_without_text` says which of them are not
        in the sections.

    Raises:
        MissingDependencyError: ``pypdf`` is not installed.
        CorruptDocumentError: The file isn't a valid PDF, is encrypted
            without a passphrase, is a scan, or is otherwise unreadable.
    """
    pypdf = _import_pypdf()
    size_bytes = path.stat().st_size
    filename = path.name

    if size_bytes == 0:
        raise CorruptDocumentError(
            "file is empty",
            context={"format": "pdf", "reason": "empty_file", "filename": filename},
        )

    try:
        reader = pypdf.PdfReader(str(path))
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 — adapter-boundary catch
        reason = _classify_open_failure(exc)
        raise CorruptDocumentError(
            "could not open PDF",
            context={"format": "pdf", "reason": reason, "filename": filename},
        ) from exc

    if getattr(reader, "is_encrypted", False):
        # Try empty-passphrase decrypt (a common case for "decrypt-just-
        # to-read" PDFs); on failure, surface as encrypted.
        try:
            decrypted_ok = reader.decrypt("") not in (0,)  # 0 = failure
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001
            decrypted_ok = False
        if not decrypted_ok:
            raise CorruptDocumentError(
                "PDF is encrypted",
                context={
                    "format": "pdf",
                    "reason": "encrypted",
                    "filename": filename,
                },
            )

    try:
        page_count = len(reader.pages)
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CorruptDocumentError(
            "could not read the pages of the PDF",
            context={"format": "pdf", "reason": "unreadable", "filename": filename},
        ) from exc
    if page_count == 0:
        raise CorruptDocumentError(
            "PDF has no pages",
            context={"format": "pdf", "reason": "no_pages", "filename": filename},
        )

    sections, without_text, page_errors = _extract_pages(reader)
    if page_errors == page_count:
        raise CorruptDocumentError(
            "no page of the PDF could be read",
            context={"format": "pdf", "reason": "unreadable", "filename": filename},
        )
    if len(without_text) == page_count:
        raise CorruptDocumentError(
            "This PDF is a scan, so there is no text in it to read. Attach a version with "
            "text, or pictures of the pages you need.",
            context={"format": "pdf", "reason": "scan", "filename": filename},
        )

    return ParseResult(
        sections=tuple(sections),
        flags=(FLAG_PARTIAL_EXTRACTION,) if page_errors > 0 else (),
        page_count=page_count,
        size_bytes=size_bytes,
        pages_without_text=_page_ranges(without_text) or None,
    )


def _classify_open_failure(exc: BaseException) -> str:
    """Map a pypdf open failure to a stable ``reason`` discriminator."""
    name = type(exc).__name__
    if "Empty" in name:
        return "empty_file"
    if "PdfRead" in name or "PdfStream" in name:
        return "not_a_pdf"
    return "unknown"


def _storable(text: str) -> str:
    """``text`` as UTF-8 and Postgres can store it.

    The fonts of a PDF say which characters its glyphs are. They can name NUL, and one half
    of a character that has two; halves that belong together become their character.
    """
    joined = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return joined.replace("\x00", "")


def _extract_pages(reader: Any) -> tuple[list[DocumentSection], list[int], int]:  # noqa: ANN401
    """Extract text from each page.

    Returns ``(sections, without_text, error_count)``: ``sections`` is one
    :class:`DocumentSection` per non-empty page; ``without_text`` has the
    numbers of the pages without text, as the module describes them;
    ``error_count`` is the number of pages that raised during extraction
    (each treated as zero text contribution; not a crash).
    """
    threshold = resolve_no_text_layer_threshold()
    sections: list[DocumentSection] = []
    without_text: list[int] = []
    error_count = 0

    for page_index, page in enumerate(reader.pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 — adapter-boundary catch
            page_text = ""
            error_count += 1
        cleaned = _storable(page_text).strip()
        if cleaned:
            sections.append(DocumentSection(text=cleaned, page=page_index))
        if not cleaned or (len(cleaned) < threshold and _has_picture(page)):
            without_text.append(page_index)

    return sections, without_text, error_count


def _has_picture(page: Any) -> bool:  # noqa: ANN401
    """Whether ``page`` has a picture on it, or cannot say. No picture is decoded."""
    try:
        return len(page.images) > 0
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001
        return True


def _page_ranges(numbers: list[int]) -> str:
    """``[2, 5, 6, 7]`` as ``2, 5-7``. After :data:`MAX_PAGE_RANGES` it ends in ``...``."""
    ranges: list[list[int]] = []
    for number in numbers:
        if ranges and ranges[-1][-1] == number - 1:
            ranges[-1][1:] = [number]
        else:
            ranges.append([number])
    shown = ["-".join(map(str, ends)) for ends in ranges[:MAX_PAGE_RANGES]]
    return ", ".join([*shown, "..."] if len(ranges) > MAX_PAGE_RANGES else shown)
