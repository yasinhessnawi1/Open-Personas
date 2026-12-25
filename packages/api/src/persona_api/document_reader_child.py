"""The process that reads one document. Started by :mod:`persona_api.document_reader`.

``python -m persona_api.document_reader_child DOCUMENT FOLDER`` writes one file to FOLDER:
``result.json`` with what it read, or ``error.json``.

It limits itself before it loads a library or opens the document, so only the standard
library is imported at the top.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path

__all__ = [
    "ERROR_NAME",
    "MAX_RESULT_BYTES",
    "RESULT_NAME",
    "TOO_MUCH_WORK",
    "limit_this_process",
    "read_into",
]

RESULT_NAME: str = "result.json"
ERROR_NAME: str = "error.json"

#: The address space of the process. A report of 1,200 pages needs 600 MB.
MEMORY_BYTES: int = 1024 * 1024 * 1024

#: The processor time of the process. The same report needs 20 seconds.
CPU_SECONDS: int = 60

#: The most one file may have that the process writes: room for
#: :data:`persona.documents.parsers.MAX_DOCUMENT_CHARS` in any script.
MAX_RESULT_BYTES: int = 16 * 1024 * 1024

#: Said to the person when a document takes more than the limits above.
TOO_MUCH_WORK: str = (
    "This document takes too long to read. Split it into smaller files, or save a simpler "
    "copy of it, and upload that."
)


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
        (resource.RLIMIT_FSIZE, MAX_RESULT_BYTES, MAX_RESULT_BYTES),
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


if __name__ == "__main__":
    limit_this_process()
    read_into(Path(sys.argv[1]), Path(sys.argv[2]))
