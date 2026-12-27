"""The persona's file tools: ``file_inspect``, ``file_render`` and ``file_edit`` (Spec FV0).

D-FV0-13, D-FV0-17, D-FV0-20, D-FV0-24 and D-FV0-26. Each tool takes a file as a workspace
ref (the path a file card carries) or a file id, and goes through one
:class:`~persona.files.ports.FileEditGateway`. The api implements it on its
``FileEditService`` and worker pool, bound per dispatch to the request's owner, persona and
conversation, with the persona as the actor (``source='persona_self'``). A ref resolves by
the shared rule (an uploaded file first, then the conversation's, then the most recent), and
a ref no file names yet is registered on first use.

- ``file_inspect`` returns the kind's read through a window (the contract's read shape, cut
  to a size a turn can carry, with a sentence that names the next window:
  :mod:`persona.tools.builtin._inspect_view`), and the kind's operations, so the next edit
  can name them. With no file it lists the files the persona can see in this conversation
  (``scope="persona"`` for all of them).
- ``file_render`` returns the bounded text view (at most 64 KiB).
- ``file_edit`` takes ``base_version`` (the version the persona read) and the kind's
  operations. A stale base returns the head and asks for a re-read; a refusal carries its
  sentence and reason (consent, a protected path, damage, unsupported), so the persona can
  explain it. A committed edit emits one :class:`ToolAuditEvent` (``action="edit"``, the
  ``file_write`` precedent, D-FV0-20).

Admission (D-FV0-26): ``file_inspect`` and ``file_render`` are self-knowledge (auto-admitted
when composed); ``file_edit`` is admitted exactly when ``file_write`` is, by one rule beside
the allow-list (:func:`persona.tools._factory.admitted_by_rule`).

A gateway provider that returns ``None`` (no request scope) makes every tool fail closed.
"""

from __future__ import annotations

import typing
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, TypeAdapter, ValidationError

from persona.errors import PersonaError, PersonaNotFoundError
from persona.files.errors import (
    FileEditConsentRequiredError,
    FileEditWouldDamageError,
    FileTooLargeError,
    StaleFileVersionError,
    UnsupportedFileOperationError,
)
from persona.files.kinds import EDITABLE_KINDS
from persona.files.operations import (
    CsvEdit,
    DocxEdit,
    FileEdit,
    JsonEdit,
    MarkdownEdit,
    PdfEdit,
    PptxEdit,
    TextEdit,
    XlsxEdit,
)
from persona.files.ports import FileEditGateway
from persona.files.windows import WINDOW_TYPE_BY_KIND, ReadWindow
from persona.logging import get_logger
from persona.schema.tools import ToolResult
from persona.tools.audit import ToolAuditEvent, ToolAuditLogger
from persona.tools.builtin._inspect_view import SKIPS, fit_inspection
from persona.tools.builtin._inspect_view import compact as _compact
from persona.tools.protocol import AsyncTool, tool

if TYPE_CHECKING:
    from persona.files.model import FileRef

__all__ = [
    "FILE_EDIT_TOOL_NAME",
    "FILE_INSPECT_TOOL_NAME",
    "FILE_RENDER_TOOL_NAME",
    "FileGatewayProvider",
    "make_file_edit_tool",
    "make_file_inspect_tool",
    "make_file_render_tool",
    "operation_vocabulary",
]

FILE_INSPECT_TOOL_NAME = "file_inspect"
FILE_RENDER_TOOL_NAME = "file_render"
FILE_EDIT_TOOL_NAME = "file_edit"

#: The gateway for the current dispatch, or ``None`` off-request (the tools then refuse).
FileGatewayProvider = Callable[[], FileEditGateway | None]

_logger = get_logger("tools.file_tools")

_EDIT: TypeAdapter[FileEdit] = TypeAdapter(FileEdit)
_WINDOW: TypeAdapter[ReadWindow] = TypeAdapter(ReadWindow)
_EDIT_CLASS: dict[str, type[BaseModel]] = {
    "txt": TextEdit,
    "md": MarkdownEdit,
    "csv": CsvEdit,
    "json": JsonEdit,
    "xlsx": XlsxEdit,
    "docx": DocxEdit,
    "pptx": PptxEdit,
    "pdf": PdfEdit,
}

_NO_SCOPE = (
    "FileToolsUnavailable: the files of this conversation cannot be reached from here "
    "(no request scope). Nothing was read or changed."
)


def _models(annotation: object) -> list[type[BaseModel]]:
    """The operation models a contract annotation names, in order."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    found: list[type[BaseModel]] = []
    for arg in typing.get_args(annotation):
        found.extend(_models(arg))
    return found


def _fields(model: type[BaseModel], *, skip: str = "") -> str:
    """``field, field?`` for ``model``; a list of nested objects as ``field: [{...}]``."""
    parts: list[str] = []
    for name, info in model.model_fields.items():
        if name == skip:
            continue
        label = name if info.is_required() else f"{name}?"
        nested = _models(info.annotation)
        if nested:
            label = f"{label}: [{{{_fields(nested[0])}}}]"
        parts.append(label)
    return ", ".join(parts)


def operation_vocabulary(kind: str) -> list[str]:
    """The operations an edit of ``kind`` may use, as ``op(field, field?)`` lines, read
    from the contract itself (an optional field ends in ``?``; a list of objects shows its
    fields). Empty for a kind with no engine."""
    edit = _EDIT_CLASS.get(kind)
    if edit is None:
        return []
    return [
        f"{model.model_fields['op'].default}({_fields(model, skip='op')})"
        for model in _models(edit.model_fields["operations"].annotation)
    ]


def _file_view(file: FileRef) -> dict[str, Any]:
    return {
        "file_id": file.file_id,
        "name": file.display_name,
        "kind": file.kind,
        "head_version": file.head_version,
        "origin": file.origin,
        "editable": file.kind in EDITABLE_KINDS,
    }


def _reason(exc: PersonaError) -> str:
    """The refusal's reason code, for the persona to explain it."""
    if isinstance(exc, FileEditConsentRequiredError):
        return "consent_required"
    if isinstance(exc, StaleFileVersionError):
        return "stale"
    if isinstance(exc, FileTooLargeError):
        return "too_large"
    if isinstance(exc, UnsupportedFileOperationError | FileEditWouldDamageError):
        return exc.reason
    if isinstance(exc, PersonaNotFoundError):
        return "not_found"
    reason = exc.context.get("reason") if exc.context else None
    return str(reason) if reason else type(exc).__name__


def _refusal(tool_name: str, exc: PersonaError) -> ToolResult:
    """A refusal the persona can explain: its sentence and its reason, nothing changed."""
    reason = _reason(exc)
    detail = str(exc.context.get("detail", "")) if exc.context else ""
    data: dict[str, Any] = {"refused": True, "reason": reason}
    if isinstance(exc, FileEditConsentRequiredError):
        data["capability"] = exc.capability
    if isinstance(exc, UnsupportedFileOperationError) and exc.operation_number is not None:
        data["operation_number"] = exc.operation_number
    return ToolResult(
        tool_name=tool_name,
        content=f"Refused ({reason}): {exc.message}{f' ({detail})' if detail else ''} "
        "Nothing was changed.",
        is_error=True,
        data=data,
    )


def _window(kind: str, window: dict[str, Any] | None) -> ReadWindow | None:
    """The kind's window from the model's object (its ``type`` filled in when left out)."""
    if window is None:
        return None
    raw = dict(window)
    raw.setdefault("type", WINDOW_TYPE_BY_KIND.get(kind, ""))
    return _WINDOW.validate_python(raw)


def _invalid(tool_name: str, what: str, exc: ValidationError) -> ToolResult:
    first = exc.errors(include_input=False, include_url=False)[:1]
    detail = first[0].get("msg", "invalid") if first else "invalid"
    loc = "/".join(str(x) for x in first[0].get("loc", ())) if first else ""
    return ToolResult(
        tool_name=tool_name,
        content=f"Invalid {what}: {detail}{f' (at {loc})' if loc else ''}. Nothing was changed.",
        is_error=True,
    )


def _invalid_skip(kind: str, name: str) -> ToolResult:
    known = ", ".join(SKIPS.get(kind, ())) or "none"
    return ToolResult(
        tool_name=FILE_INSPECT_TOOL_NAME,
        content=f"Invalid skip: {name[:40]!r} is nothing a {kind} file can skip (it has: {known}).",
        is_error=True,
    )


def make_file_inspect_tool(*, gateway_provider: FileGatewayProvider) -> AsyncTool:
    """Build ``file_inspect`` (read-only; self-knowledge, D-FV0-26)."""

    @tool(
        name=FILE_INSPECT_TOOL_NAME,
        description=(
            "Read a file the user shared or you made, before editing it: give `file` (its "
            "path or file id) to get its version, its content through a window (optional "
            '`window`, e.g. {"start_line": 1, "line_count": 200}) and the operations '
            "`file_edit` accepts for it. A long file comes in parts: `more` says how to read "
            "on, and `skip` leaves out the first entries of a list that has no window, e.g. "
            '{"tables": 3}, or {"tables": 3, "table_rows": 40} inside a long table. '
            'With no `file`, list the files in this conversation (`scope`: "persona" for all '
            "of yours)."
        ),
    )
    async def file_inspect(
        file: str | None = None,
        window: dict[str, Any] | None = None,
        version: int | None = None,
        scope: Literal["conversation", "persona"] = "conversation",
        skip: dict[str, int] | None = None,
    ) -> ToolResult:
        gateway = gateway_provider()
        if gateway is None:
            return ToolResult(tool_name=FILE_INSPECT_TOOL_NAME, content=_NO_SCOPE, is_error=True)
        try:
            if file is None:
                listing = await gateway.list_files(scope=scope)
                payload: dict[str, Any] = {
                    "files": [_file_view(f) for f in listing.files],
                    "truncated": listing.truncated,
                }
                return ToolResult(
                    tool_name=FILE_INSPECT_TOOL_NAME, content=_compact(payload), data=payload
                )
            resolved = await gateway.resolve(file)
            unknown = set(skip or ()) - set(SKIPS.get(resolved.file.kind, ()))
            if unknown:
                return _invalid_skip(resolved.file.kind, sorted(unknown)[0])
            inspection = await gateway.inspect(
                resolved.file.file_id,
                window=_window(resolved.file.kind, window),
                version=version,
            )
        except ValidationError as exc:
            return _invalid(FILE_INSPECT_TOOL_NAME, "window", exc)
        except PersonaError as exc:
            return _refusal(FILE_INSPECT_TOOL_NAME, exc)
        payload = {
            "file": _file_view(inspection.file),
            "version": inspection.version,
            "edit_with": operation_vocabulary(inspection.file.kind),
        }
        shown = fit_inspection(
            payload, inspection.read, windowed=window is not None, skip=skip or {}
        )
        return ToolResult(
            tool_name=FILE_INSPECT_TOOL_NAME,
            content=_compact(shown),
            truncated=bool(shown["read"].get("truncated")),
            data=shown,
        )

    return file_inspect


def make_file_render_tool(*, gateway_provider: FileGatewayProvider) -> AsyncTool:
    """Build ``file_render`` (read-only; self-knowledge, D-FV0-26)."""

    @tool(
        name=FILE_RENDER_TOOL_NAME,
        description=(
            "Read a file as plain text (a table, an outline or numbered lines), at most "
            "64 KiB: give `file` (its path or file id), optionally a `window` or a `version`."
        ),
    )
    async def file_render(
        file: str,
        window: dict[str, Any] | None = None,
        version: int | None = None,
    ) -> ToolResult:
        gateway = gateway_provider()
        if gateway is None:
            return ToolResult(tool_name=FILE_RENDER_TOOL_NAME, content=_NO_SCOPE, is_error=True)
        try:
            resolved = await gateway.resolve(file)
            rendering = await gateway.render(
                resolved.file.file_id,
                window=_window(resolved.file.kind, window),
                version=version,
            )
        except ValidationError as exc:
            return _invalid(FILE_RENDER_TOOL_NAME, "window", exc)
        except PersonaError as exc:
            return _refusal(FILE_RENDER_TOOL_NAME, exc)
        head = rendering.file.head_version
        header = (
            f"{rendering.file.display_name} ({rendering.file.kind}), version "
            f"{rendering.version} of {head}"
        )
        more = rendering.rendered.next_window
        footer = f"\n[more: window {_compact(more.model_dump(mode='json'))}]" if more else ""
        return ToolResult(
            tool_name=FILE_RENDER_TOOL_NAME,
            content=f"{header}\n{rendering.rendered.text}{footer}",
            truncated=rendering.rendered.truncated,
            data={"file_id": rendering.file.file_id, "version": rendering.version},
        )

    return file_render


def make_file_edit_tool(
    *,
    gateway_provider: FileGatewayProvider,
    audit_logger: ToolAuditLogger | None = None,
    persona_id: str | None = None,
) -> AsyncTool:
    """Build ``file_edit`` (admitted exactly when ``file_write`` is, D-FV0-26)."""

    @tool(
        name=FILE_EDIT_TOOL_NAME,
        description=(
            "Change an existing file and keep its history: give `file` (its path or file "
            "id), `base_version` (the version you read with file_inspect) and `operations` "
            "(objects with an `op`, from the list file_inspect gives for that file). Each "
            "edit makes a new version; nothing is overwritten. If the file changed since "
            "you read it, read it again and redo the edit."
        ),
    )
    async def file_edit(
        file: str, base_version: int, operations: list[dict[str, Any]]
    ) -> ToolResult:
        gateway = gateway_provider()
        if gateway is None:
            return ToolResult(tool_name=FILE_EDIT_TOOL_NAME, content=_NO_SCOPE, is_error=True)
        try:
            resolved = await gateway.resolve(file)
            target = resolved.file
            if target.kind not in EDITABLE_KINDS:
                raise UnsupportedFileOperationError(kind=target.kind, reason="not_editable_kind")
            edit = _EDIT.validate_python(
                {"kind": target.kind, "base_version": base_version, "operations": operations}
            )
            result = await gateway.edit(target.file_id, edit)
        except ValidationError as exc:
            return _invalid(FILE_EDIT_TOOL_NAME, "operations", exc)
        except StaleFileVersionError as exc:
            return ToolResult(
                tool_name=FILE_EDIT_TOOL_NAME,
                content=(
                    f"Stale: the file changed since version {exc.base_version}; its head is "
                    f"now version {exc.head_version}. Read it again with file_inspect, then "
                    f"redo the edit from version {exc.head_version}. Nothing was changed."
                ),
                is_error=True,
                data={
                    "refused": True,
                    "reason": "stale",
                    "file_id": exc.file_id,
                    "head_version": exc.head_version,
                },
            )
        except PersonaError as exc:
            return _refusal(FILE_EDIT_TOOL_NAME, exc)
        payload = {
            "file_id": result.file.file_id,
            "changed": result.changed,
            "version": result.version.version,
            "head_version": result.file.head_version,
        }
        if not result.changed:
            return ToolResult(
                tool_name=FILE_EDIT_TOOL_NAME,
                content=f"No change: the edit left the file as it was (version "
                f"{result.version.version}).",
                data=payload,
            )
        if audit_logger is not None:
            try:
                audit_logger.emit(
                    ToolAuditEvent(
                        timestamp=datetime.now(UTC),
                        persona_id=persona_id,
                        tool_name=FILE_EDIT_TOOL_NAME,
                        action="edit",
                        resource=result.file.file_id,
                        metadata={
                            "version": str(result.version.version),
                            "operations": str(len(operations)),
                            "ref": file[:200],
                        },
                    )
                )
            except Exception:  # noqa: BLE001 - the version is committed; the audit is a record
                _logger.warning("file_edit audit failed", file_id=result.file.file_id)
        return ToolResult(
            tool_name=FILE_EDIT_TOOL_NAME,
            content=(
                f"Saved {result.file.display_name} as version {result.version.version}. "
                + _compact(payload)
            ),
            data=payload,
        )

    return file_edit
