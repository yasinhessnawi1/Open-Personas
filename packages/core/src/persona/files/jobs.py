"""The document worker's jobs and replies (Spec FV0, re-plan 2(b); D-FV0-31's wire).

T0's worker parses untrusted documents in a separate process with a memory limit, a CPU
limit and a wall-clock kill. FV0 runs every file engine there too, so the worker takes four
jobs, discriminated by ``type``: ``parse`` (T0's), ``inspect``, ``render`` and ``edit``.

The wire is unchanged: framed JSON over pipes, at most ``MAX_FRAME_BYTES`` (48 MiB) per
message, plain data only. The job id rules are the parse job's:

- every job carries a fresh ``job_id`` (32 lowercase hex digits, a uuid4's hex);
- every reply echoes it; a reply with any other id is never taken as the job's, and the
  worker that sent it is killed;
- ``leaving`` true in a reply means the worker exits after it, and a fresh one is started.

Paths are absolute paths inside the job's scratch directory, which the api creates and
removes. An edit writes its output file into ``output_dir`` and replies with its path,
never its bytes; with ``extract_text`` it also re-extracts the new text, exactly as a parse
would (for the index, re-plan 2(c)).

This module imports only pydantic and persona-core, because the worker imports it.
"""

from __future__ import annotations

from pathlib import PurePath
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from persona.documents.parsers import ParseResult  # noqa: TC001 - pydantic reads it at runtime
from persona.files.kinds import EditableKind  # noqa: TC001 - pydantic reads it at runtime
from persona.files.model import ContentHash  # noqa: TC001 - pydantic reads it at runtime
from persona.files.operations import FileEdit  # noqa: TC001 - pydantic reads it at runtime
from persona.files.reads import FileRead, RenderedText  # noqa: TC001 - pydantic reads them
from persona.files.windows import WINDOW_TYPE_BY_KIND, ReadWindow

__all__ = [
    "JOB_ID_PATTERN",
    "EditJob",
    "EditReply",
    "InspectJob",
    "InspectReply",
    "ParseJob",
    "ParseReply",
    "RenderJob",
    "RenderReply",
    "WorkerError",
    "WorkerErrorCode",
    "WorkerJob",
    "WorkerReply",
]

#: A job id: a uuid4's 32 lowercase hex digits, fresh per job (the parse job's rule).
JOB_ID_PATTERN: str = r"^[0-9a-f]{32}$"

_JobId = Annotated[str, StringConstraints(pattern=JOB_ID_PATTERN)]


def _absolute(path: str) -> str:
    if "\x00" in path or not PurePath(path).is_absolute():
        msg = "a worker path is absolute and holds no NUL"
        raise ValueError(msg)
    return path


_Path = Annotated[str, StringConstraints(min_length=1, max_length=4096), AfterValidator(_absolute)]


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ----- jobs ---------------------------------------------------------------------------


class ParseJob(_Message):
    """T0's parse: text and, for a scanned PDF, page images rendered into ``render_dir``."""

    type: Literal["parse"] = "parse"
    job_id: _JobId
    path: _Path
    render_dir: _Path | None = None
    dpi: int = Field(ge=1, le=1200)


class _FileJob(_Message):
    job_id: _JobId
    path: _Path
    kind: EditableKind


class _WindowedJob(_FileJob):
    window: ReadWindow | None = None

    @model_validator(mode="after")
    def _the_kinds_window(self) -> _WindowedJob:
        if self.window is not None and self.window.type != WINDOW_TYPE_BY_KIND[self.kind]:
            msg = f"a {self.kind} file takes a {WINDOW_TYPE_BY_KIND[self.kind]} window"
            raise ValueError(msg)
        return self


class InspectJob(_WindowedJob):
    type: Literal["inspect"] = "inspect"


class RenderJob(_WindowedJob):
    type: Literal["render"] = "render"


class EditJob(_FileJob):
    type: Literal["edit"] = "edit"
    edit: FileEdit
    output_dir: _Path
    extract_text: bool = True

    @model_validator(mode="after")
    def _the_files_kind(self) -> EditJob:
        if self.edit.kind != self.kind:
            msg = "an edit's kind is the file's kind"
            raise ValueError(msg)
        return self


#: One job, discriminated by ``type``.
WorkerJob = Annotated[ParseJob | InspectJob | RenderJob | EditJob, Field(discriminator="type")]


# ----- replies ------------------------------------------------------------------------


class _Reply(_Message):
    job_id: _JobId
    leaving: bool = False


class ParseReply(_Reply):
    kind: Literal["ok"] = "ok"
    type: Literal["parse"] = "parse"
    parse_result: ParseResult
    page_images: tuple[_Path, ...] = ()


class InspectReply(_Reply):
    kind: Literal["ok"] = "ok"
    type: Literal["inspect"] = "inspect"
    read: FileRead


class RenderReply(_Reply):
    kind: Literal["ok"] = "ok"
    type: Literal["render"] = "render"
    rendered: RenderedText


class EditReply(_Reply):
    """An applied edit: the output file and its hash, and the new text when asked.

    When ``changed`` is false nothing was written: ``output_path`` is None and the hash and
    size are the input's.
    """

    kind: Literal["ok"] = "ok"
    type: Literal["edit"] = "edit"
    changed: bool
    output_path: _Path | None = None
    size_bytes: int = Field(ge=0)
    content_hash: ContentHash
    parse_result: ParseResult | None = None

    @model_validator(mode="after")
    def _output_only_when_changed(self) -> EditReply:
        if self.changed != (self.output_path is not None):
            msg = "an edit that changed the file names its output, and only then"
            raise ValueError(msg)
        return self


#: Why a job failed. T0's parse codes, plus the edit refusals and the size bound.
WorkerErrorCode = Literal[
    "unsupported",
    "corrupt",
    "missing_dependency",
    "memory_limit",
    "internal",
    "reply_too_large",
    "unsupported_operation",
    "would_damage",
    "too_large",
]


class WorkerError(_Reply):
    """A failed job. ``context`` carries the refusal's fields (its ``reason``, for example)."""

    kind: Literal["error"] = "error"
    error: WorkerErrorCode
    message: str
    context: dict[str, str] = Field(default_factory=dict)
    exception: str = ""


_OkReply = Annotated[
    ParseReply | InspectReply | RenderReply | EditReply, Field(discriminator="type")
]

#: One reply: ``kind`` ok (then ``type`` says which) or error.
WorkerReply = Annotated[_OkReply | WorkerError, Field(discriminator="kind")]
