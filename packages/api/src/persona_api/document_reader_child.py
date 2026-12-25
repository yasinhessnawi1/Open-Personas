"""The process that reads one document. Started by :mod:`persona_api.document_reader`.

``python -m persona_api.document_reader_child DOCUMENT FOLDER`` writes what it read to FOLDER:
``result.json`` and one picture per page of a scanned PDF, or ``error.json``.

It limits itself before it loads a library or opens the document, so only the standard
library is imported at the top.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import sys
from pathlib import Path

__all__ = [
    "ERROR_NAME",
    "MAX_PAGES_BYTES",
    "MAX_SCANNED_PAGES",
    "PAGE_PATTERN",
    "RASTER_DPI_ENV_VAR",
    "RESULT_NAME",
    "TOO_MUCH_WORK",
    "limit_this_process",
    "read_into",
]

RESULT_NAME: str = "result.json"
ERROR_NAME: str = "error.json"
PAGE_PATTERN: str = "page-*.png"

#: The address space of the process. A report of 1,200 pages needs 600 MB.
MEMORY_BYTES: int = 1024 * 1024 * 1024

#: The processor time of the process. The same report needs 20 seconds.
CPU_SECONDS: int = 60

#: The most one file may have that the process writes.
MAX_FILE_BYTES: int = 64 * 1024 * 1024

#: Said to the person when a document takes more than the limits above.
TOO_MUCH_WORK: str = (
    "This document takes too long to read. Split it into smaller files, or save a simpler "
    "copy of it, and upload that."
)

#: T21: DPI for PDF page rasterisation (R-14-2 lean: 150, the sweet spot for
#: Anthropic + GPT-4o-class vision per the research; Spec 13's downscale
#: D-13-1 reduces effective post-downscale resolution to ~1568 px long edge).
#: Overridable via ``PERSONA_DOC_PDF_RASTER_DPI`` (R-14-2 + D-14-2 sub).
DEFAULT_RASTER_DPI: int = 150

#: Env var for operators tuning the rasterisation DPI (operates at the
#: rasterisation stage, NOT after Spec 13's downscale, see D-14-2 sub).
RASTER_DPI_ENV_VAR: str = "PERSONA_DOC_PDF_RASTER_DPI"

#: The most pages of a scanned PDF that are rendered; a longer one is refused before its
#: first page. An ordinary scan (a contract, a report, a slide deck) is well under it.
MAX_SCANNED_PAGES: int = 100

#: The most pixels one rendered page may have, and the most along one side. The file states
#: its own page size, so the size is not trusted: A4 at 300 DPI, the highest setting, is 8.7
#: million pixels and is rendered in full, and a larger page is rendered at a lower scale.
MAX_PAGE_PIXELS: int = 10_000_000
MAX_PAGE_SIDE_PX: int = 10_000

#: The most all rendered pages of one document may have together. A page of a colour scan
#: has 1 to 4 MB.
MAX_PAGES_BYTES: int = 400 * 1024 * 1024


def limit_this_process() -> None:
    """Limit the memory, the processor time and the files of this process, for good.

    Only on Linux. Windows has no such limits and macOS does not accept the one on memory:
    there the time the parent gives the process is the only limit.
    """
    if sys.platform != "linux":
        return
    import resource

    for kind, soft, hard in (
        (resource.RLIMIT_AS, MEMORY_BYTES, MEMORY_BYTES),
        # At the first number the kernel ends the process with SIGXCPU, which tells the
        # parent the reason. At the second it kills it.
        (resource.RLIMIT_CPU, CPU_SECONDS, CPU_SECONDS + 5),
        (resource.RLIMIT_FSIZE, MAX_FILE_BYTES, MAX_FILE_BYTES),
        (resource.RLIMIT_CORE, 0, 0),
    ):
        _, allowed = resource.getrlimit(kind)
        if allowed != resource.RLIM_INFINITY:
            soft, hard = min(soft, allowed), min(hard, allowed)
        resource.setrlimit(kind, (soft, hard))
    os.nice(10)
    # When the container runs out of memory, this process goes and not the api.
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")


def read_into(document: Path, folder: Path) -> None:
    """Read ``document`` and write what it holds, or why it cannot be read, to ``folder``."""
    from persona.documents.errors import DocumentError, DocumentTooLongError
    from persona.documents.parsers import parse_document

    error: DocumentError
    try:
        result = parse_document(document)
        if result.needs_vision_handoff:
            _render_pages(document, folder)
        (folder / RESULT_NAME).write_text(result.model_dump_json(), encoding="utf-8")
        return
    except DocumentError as exc:
        error = exc
    except MemoryError:
        error = DocumentTooLongError(TOO_MUCH_WORK, context={"reason": "effort"})
    (folder / ERROR_NAME).write_text(
        json.dumps(
            {
                "error": type(error).__name__,
                "message": error.message,
                "context": dict(error.context),
            }
        ),
        encoding="utf-8",
    )


def _resolve_raster_dpi() -> int:
    """Resolve the rasterisation DPI from env override (range 100 to 300)."""
    raw = os.environ.get(RASTER_DPI_ENV_VAR)
    if not raw:
        return DEFAULT_RASTER_DPI
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_RASTER_DPI
    if parsed < 100 or parsed > 300:
        return DEFAULT_RASTER_DPI
    return parsed


def _page_scale(width: float, height: float, dpi: int) -> float:
    """The scale a page of ``width`` by ``height`` points is rendered at.

    ``dpi`` unless that would pass :data:`MAX_PAGE_PIXELS` or :data:`MAX_PAGE_SIDE_PX`.
    """
    width, height = max(width, 1.0), max(height, 1.0)
    return min(
        dpi / 72.0,
        math.sqrt(MAX_PAGE_PIXELS / (width * height)),
        MAX_PAGE_SIDE_PX / max(width, height),
    )


def _render_pages(pdf_path: Path, folder: Path) -> None:
    """T21: write a PNG of each page of a scanned PDF to ``folder``.

    Uses ``pypdfium2`` (BSD-3 / Apache-2.0, license-stack-clean per
    D-14-X-pdf-library-license) for rendering.

    Raises:
        DocumentTooLongError: More than :data:`MAX_SCANNED_PAGES` pages, before any is
            rendered, or more than :data:`MAX_PAGES_BYTES`.
    """
    import pypdfium2
    from persona.documents.errors import DocumentTooLongError

    dpi = _resolve_raster_dpi()
    pdf = pypdfium2.PdfDocument(str(pdf_path))
    try:
        page_count = len(pdf)
        if page_count > MAX_SCANNED_PAGES:
            raise DocumentTooLongError(
                f"This scanned PDF has {page_count} pages. A scanned PDF can have at most "
                f"{MAX_SCANNED_PAGES}. Split it into smaller files and upload each one.",
                context={
                    "reason": "scanned_pages",
                    "pages": str(page_count),
                    "max_pages": str(MAX_SCANNED_PAGES),
                },
            )
        written = 0
        for page_index in range(page_count):
            page = pdf[page_index]
            try:
                width, height = page.get_size()
                image = page.render(scale=_page_scale(width, height, dpi)).to_pil()
            finally:
                page.close()
            target = folder / f"page-{page_index + 1:04d}.png"
            # The fastest compression: the default takes several times the processor time.
            image.save(target, format="PNG", compress_level=1)
            written += target.stat().st_size
            if written > MAX_PAGES_BYTES:
                raise DocumentTooLongError(TOO_MUCH_WORK, context={"reason": "effort"})
    finally:
        pdf.close()


if __name__ == "__main__":
    limit_this_process()
    read_into(Path(sys.argv[1]), Path(sys.argv[2]))
