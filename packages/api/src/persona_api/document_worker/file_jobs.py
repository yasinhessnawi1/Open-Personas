"""The worker side of the file jobs: inspect, render and edit (Spec FV0 T2, re-plan 2(b)).

Runs inside the document worker process, under its memory, CPU and wall-clock limits, like
the parse job. Each job names a file in its scratch directory; the engine for its kind reads
the bytes, and an edit writes its output beside the input and replies with the output's
path and hash, never its bytes.

Before any engine opens the bytes:

- the file must be at most the edit size for its kind (5 MiB for text kinds, 25 MiB for
  the rest), else ``too_large``;
- an Office file (xlsx, docx, pptx) must pass the files' archive guard, which is stricter
  than the one a parse uses: an edit writes the archive back.

Every reply is built as its contract model, so a read past its bounds is refused here
instead of being sent.

Imported by the worker process only: it imports the contract, the engines' registry and
the parsers, never an api service (a test pins it).
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from persona.documents.errors import (
    CorruptDocumentError,
    DocumentTooLongError,
    MissingDependencyError,
    UnsupportedFormatError,
)
from persona.documents.parsers import SUPPORTED_EXTENSIONS, parse_document
from persona.files.archive_guard import check_ooxml_archive, is_encrypted_office_file
from persona.files.engines import engine_for
from persona.files.errors import (
    FileEditWouldDamageError,
    FileTooLargeError,
    UnsupportedFileOperationError,
)
from persona.files.jobs import (
    EditJob,
    EditReply,
    InspectJob,
    InspectReply,
    RenderJob,
    RenderReply,
    WorkerJob,
)
from persona.files.limits import edit_byte_cap
from pydantic import TypeAdapter

__all__ = ["OUTPUT_SUFFIX_BY_KIND", "content_hash", "run_file_job"]

#: The extension an edit's output file is written with, per kind (the parsers dispatch on it).
OUTPUT_SUFFIX_BY_KIND: dict[str, str] = {
    "txt": ".txt",
    "md": ".md",
    "csv": ".csv",
    "json": ".json",
    "xlsx": ".xlsx",
    "docx": ".docx",
    "pptx": ".pptx",
    "pdf": ".pdf",
}

_OOXML_KINDS = frozenset({"xlsx", "docx", "pptx"})
_JOB: TypeAdapter[Any] = TypeAdapter(WorkerJob)


def content_hash(data: bytes) -> str:
    """``blake2b(data, digest_size=16)`` as 32 lowercase hex digits: a version's hash."""
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def _error(code: str, exc: BaseException) -> dict[str, Any]:
    context = getattr(exc, "context", None)
    return {
        "kind": "error",
        "error": code,
        "message": getattr(exc, "message", None) or str(exc)[:500],
        "context": {str(k): str(v) for k, v in context.items()}
        if isinstance(context, dict)
        else {},
        "exception": type(exc).__name__,
    }


def _write_output(output_dir: Path, kind: str, data: bytes) -> Path:
    """Write the edit's output as a new file in ``output_dir``; never follow a link."""
    path = output_dir / f"out{OUTPUT_SUFFIX_BY_KIND[kind]}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return path


def _run(job: InspectJob | RenderJob | EditJob) -> dict[str, Any]:
    path = Path(job.path)
    size = path.stat().st_size
    if size > edit_byte_cap(job.kind):
        raise FileTooLargeError(kind=job.kind, size_bytes=size)
    data = path.read_bytes()
    if job.kind in _OOXML_KINDS:
        if is_encrypted_office_file(data):
            # A password-protected Office file is an OLE container, not a zip: say so,
            # instead of letting the archive guard call it corrupt.
            raise FileEditWouldDamageError(kind=job.kind, reason="encrypted")
        check_ooxml_archive(path, document_format=job.kind)
    engine = engine_for(job.kind)
    if isinstance(job, InspectJob):
        return InspectReply(job_id=job.job_id, read=engine.inspect(data, job.window)).model_dump(
            mode="json"
        )
    if isinstance(job, RenderJob):
        rendered = engine.render(data, job.window)
        return RenderReply(job_id=job.job_id, rendered=rendered).model_dump(mode="json")
    output = engine.apply(data, job.edit)
    if not output.changed:
        return EditReply(
            job_id=job.job_id,
            changed=False,
            size_bytes=size,
            content_hash=content_hash(data),
        ).model_dump(mode="json")
    if len(output.data) > edit_byte_cap(job.kind):
        raise FileTooLargeError(kind=job.kind, size_bytes=len(output.data))
    out_path = _write_output(Path(job.output_dir), job.kind, output.data)
    # A kind the parsers do not read (pptx, deferred by D-14-X-pptx-deferral) has no
    # text to re-extract: the edit still stands, with no parse result.
    parse_result = (
        parse_document(out_path)
        if job.extract_text and out_path.suffix in SUPPORTED_EXTENSIONS
        else None
    )
    return EditReply(
        job_id=job.job_id,
        changed=True,
        output_path=str(out_path),
        size_bytes=len(output.data),
        content_hash=content_hash(output.data),
        parse_result=parse_result,
    ).model_dump(mode="json")


def run_file_job(raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Run one inspect, render or edit job. Returns the reply and whether to exit after it."""
    try:
        job = _JOB.validate_python(raw)
        if not isinstance(job, InspectJob | RenderJob | EditJob):
            msg = "not a file job"
            raise TypeError(msg)  # noqa: TRY301 (answered below like any malformed job)
    except Exception as exc:  # noqa: BLE001 (a job the api built wrong is answered, not raised)
        return _error("internal", exc), False
    try:
        return _run(job), False
    except FileTooLargeError as exc:
        return _error("too_large", exc), False
    except UnsupportedFileOperationError as exc:
        return _error("unsupported_operation", exc), False
    except FileEditWouldDamageError as exc:
        return _error("would_damage", exc), False
    except UnsupportedFormatError as exc:
        return _error("unsupported", exc), False
    except CorruptDocumentError as exc:
        return _error("corrupt", exc), False
    except DocumentTooLongError as exc:
        # The edit made the document longer than one the api reads: it would not be found.
        return _error("too_long", exc), False
    except MissingDependencyError as exc:
        return _error("missing_dependency", exc), False
    except MemoryError as exc:
        # The address-space limit held; the heap may be in any state, so answer and leave.
        return _error("memory_limit", exc), True
    except Exception as exc:  # noqa: BLE001 (answered as a typed failure, never raised)
        return _error("internal", exc), True
