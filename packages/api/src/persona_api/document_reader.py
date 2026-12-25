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
from pathlib import Path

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
    MAX_RESULT_BYTES,
    RESULT_NAME,
    TOO_MUCH_WORK,
)

__all__ = ["read_document"]

_log = get_logger("api.documents")

#: How long the child may take, its start included.
READ_SECONDS: float = 90.0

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


def read_document(data: bytes, *, extension: str, filename: str) -> ParseResult:
    """Read ``data`` in a child process and return what it holds.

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
            return _result_in(folder)
        except DocumentError as exc:
            exc.context["filename"] = filename  # the child knows it by another name
            raise


def _run_child(document: Path, folder: Path) -> None:
    """Let a child process read ``document`` into ``folder``.

    Raises:
        DocumentTooLongError: It took too much time or memory. Any other bad end shows in
            ``folder``: there is no answer.
    """
    settings = frozenset({NO_TEXT_LAYER_THRESHOLD_ENV_VAR, ROW_CAP_ENV_VAR})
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


def _result_in(folder: Path) -> ParseResult:
    """What the child wrote to ``folder``.

    Raises:
        DocumentError: The error the child wrote there, or :class:`CorruptDocumentError` when
            it wrote no answer or too much, of which nothing is used.
    """
    try:
        if (folder / ERROR_NAME).exists():
            answer = json.loads(_bounded_bytes(folder / ERROR_NAME))
            raise _ERRORS[answer["error"]](answer["message"], context=answer["context"])
        return ParseResult.model_validate_json(_bounded_bytes(folder / RESULT_NAME))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CorruptDocumentError(
            "the document could not be read", context={"reason": "unreadable"}
        ) from exc


def _bounded_bytes(path: Path) -> bytes:
    if path.stat().st_size > MAX_RESULT_BYTES:
        raise ValueError("the answer is too large")
    return path.read_bytes()
