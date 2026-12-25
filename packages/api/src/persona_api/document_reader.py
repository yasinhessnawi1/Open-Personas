"""Reads an uploaded document in a process of its own.

A document comes from outside, and the libraries that read it are large. In the api's own
process a broken or hostile file could take the memory or the time of everybody. So a child
process reads it (:mod:`persona_api.document_reader_child`): it has a limit on memory and on
processor time, none of the api's secrets in its environment, and on every system it is
stopped after :data:`READ_SECONDS`.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from persona.child_env import build_child_env
from persona.documents.errors import (
    CorruptDocumentError,
    DocumentError,
    DocumentTooLongError,
    MissingDependencyError,
    UnsupportedFormatError,
)
from persona.documents.parsers import ParseResult
from persona.documents.parsers.csv import ROW_CAP_ENV_VAR
from persona.documents.parsers.pdf import NO_TEXT_LAYER_THRESHOLD_ENV_VAR
from persona.logging import get_logger

from persona_api.document_reader_child import (
    ERROR_NAME,
    MAX_PAGES_BYTES,
    PAGE_PATTERN,
    RASTER_DPI_ENV_VAR,
    RESULT_NAME,
    TOO_MUCH_WORK,
)

__all__ = ["DocumentReading", "read_document"]

_log = get_logger("api.documents")

#: How long the child may take, its start included.
READ_SECONDS: float = 90.0

#: The most that is taken of what the child writes beside the page pictures: room for
#: :data:`persona.documents.parsers.MAX_DOCUMENT_CHARS` in any script.
MAX_RESULT_BYTES: int = 16 * 1024 * 1024

#: ``-P`` keeps the current folder out of the import path.
_CHILD: tuple[str, ...] = ("-P", "-m", "persona_api.document_reader_child")

_ERRORS: dict[str, type[DocumentError]] = {
    error.__name__: error
    for error in (
        CorruptDocumentError,
        DocumentTooLongError,
        MissingDependencyError,
        UnsupportedFormatError,
    )
}


class DocumentReading(NamedTuple):
    """What a document holds."""

    result: ParseResult

    pages: tuple[Path, ...]
    """A picture of each page of a scanned PDF, in order. Gone when the context ends."""


@contextmanager
def read_document(data: bytes, *, extension: str, filename: str) -> Iterator[DocumentReading]:
    """Read ``data`` in a child process and yield what it holds.

    Blocks until the document is read, so an event loop calls it in a thread.

    Args:
        data: The bytes of the document.
        extension: Its format, as a lower-case file extension with the dot.
        filename: Its name, for the context of an error.

    Raises:
        UnsupportedFormatError: There is no parser for ``extension``.
        MissingDependencyError: The library for this format is not installed.
        CorruptDocumentError: The document cannot be read.
        DocumentTooLongError: It holds more than is read of one document, or takes too much
            time or memory to read.
    """
    # On Windows a stopped process can hold its files a moment longer: then they stay.
    with tempfile.TemporaryDirectory(prefix="persona-doc-", ignore_cleanup_errors=True) as name:
        document = Path(name, f"document{extension}")
        document.write_bytes(data)
        folder = Path(name, "read")
        folder.mkdir()
        try:
            _run_child(document, folder)
            reading = _reading_in(folder)
        except DocumentError as exc:
            exc.context["filename"] = filename  # the child knows it by another name
            raise
        yield reading


def _run_child(document: Path, folder: Path) -> None:
    """Let a child process read ``document`` into ``folder``.

    Raises:
        DocumentTooLongError: It took too much time or memory. Any other bad end shows in
            ``folder``: there is no answer.
    """
    settings = frozenset({NO_TEXT_LAYER_THRESHOLD_ENV_VAR, RASTER_DPI_ENV_VAR, ROW_CAP_ENV_VAR})
    # openpyxl loads numpy, which otherwise takes memory for a thread per processor.
    environment = build_child_env(settings, os.environ, {"OPENBLAS_NUM_THREADS": "1"})
    code: int | None = None
    try:
        code = subprocess.run(
            [sys.executable, *_CHILD, str(document), str(folder)],
            cwd=folder,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=READ_SECONDS,
            check=False,
        ).returncode
    except subprocess.TimeoutExpired:
        too_much = True
    else:
        # How the kernel ends a process at its limit, and when all memory is taken.
        too_much = sys.platform != "win32" and code in (-signal.SIGXCPU, -signal.SIGKILL)
    if code != 0:
        _log.warning("reading a document ended early", exit_code=code, format=document.suffix)
    if too_much:
        raise DocumentTooLongError(TOO_MUCH_WORK, context={"reason": "effort"})


def _reading_in(folder: Path) -> DocumentReading:
    """What the child wrote to ``folder``.

    Raises:
        DocumentError: The error the child wrote there, or :class:`CorruptDocumentError` when
            it wrote no answer or too much, of which nothing is used.
    """
    try:
        if (folder / ERROR_NAME).exists():
            answer = json.loads(_bounded_bytes(folder / ERROR_NAME))
            raise _ERRORS[answer["error"]](answer["message"], context=answer["context"])
        pages = tuple(sorted(folder.glob(PAGE_PATTERN)))
        if sum(page.stat().st_size for page in pages) > MAX_PAGES_BYTES:
            raise ValueError("the pictures are too large")
        result = ParseResult.model_validate_json(_bounded_bytes(folder / RESULT_NAME))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CorruptDocumentError(
            "the document could not be read", context={"reason": "unreadable"}
        ) from exc
    return DocumentReading(result, pages)


def _bounded_bytes(path: Path) -> bytes:
    if path.stat().st_size > MAX_RESULT_BYTES:
        raise ValueError("the answer is too large")
    return path.read_bytes()
