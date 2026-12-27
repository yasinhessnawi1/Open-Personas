"""Spec FV0 T15: ``file_inspect``, ``file_render`` and ``file_edit`` over a scripted gateway.

The tools' own behaviour: how a ref is resolved before any read or edit, the window type
filled in from the kind, the operation vocabulary read from the contract, a stale edit
returning the head, each refusal surfacing its sentence and reason, one audit event per
committed edit (none for a stale, refused or no-op edit), and the tools failing closed with
no gateway. The api's gateway and the real chat turn are in
``packages/api/tests/test_file_tools_turn.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from persona.errors import PersonaNotFoundError
from persona.files import model, reads, windows
from persona.files.errors import (
    FileEditConsentRequiredError,
    FileEditWouldDamageError,
    FileTooLargeError,
    StaleFileVersionError,
    UnsupportedFileOperationError,
)
from persona.files.ports import FileInspection, FileRendering
from persona.tools.builtin.file_tools import (
    make_file_edit_tool,
    make_file_inspect_tool,
    make_file_render_tool,
    operation_vocabulary,
)

from ...files._examples import NOW, VERSION

if TYPE_CHECKING:
    from persona.tools.audit import ToolAuditEvent

_TXT = model.FileRef(
    file_id="f_txt",
    persona_id="astrid",
    conversation_id="conv_1",
    origin="produced",
    kind="txt",
    display_name="notes.txt",
    media_type="text/plain",
    head_version=3,
    created_at=NOW,
    updated_at=NOW,
)
_PNG = _TXT.model_copy(
    update={"file_id": "f_png", "kind": "other", "display_name": "a.png", "media_type": "image/png"}
)
_READ = reads.TextRead(
    encoding="utf-8",
    line_ending="lf",
    total_lines=1,
    window=windows.LineWindow(start_line=2, line_count=5),
    lines=(reads.NumberedLine(number=2, text="two"),),
)


class _Gateway:
    """A scripted gateway: records what it was asked, raises or answers as told."""

    def __init__(self, file: model.FileRef = _TXT, *, fail: Exception | None = None) -> None:
        self.file = file
        self.fail = fail
        self.calls: list[tuple[str, Any]] = []
        self.changed = True

    async def list_files(self, *, scope: str = "conversation") -> model.FileListing:
        self.calls.append(("list", scope))
        return model.FileListing(files=(self.file,), truncated=True)

    async def resolve(self, ref: str) -> model.ResolvedRef:
        self.calls.append(("resolve", ref))
        return model.ResolvedRef(file=self.file, version=self.file.head_version)

    async def inspect(
        self,
        file_id: str,
        *,
        window: object = None,
        version: int | None = None,
    ) -> FileInspection:
        self.calls.append(("inspect", (file_id, window, version)))
        if self.fail:
            raise self.fail
        return FileInspection(file=self.file, version=self.file.head_version, read=_READ)

    async def render(
        self,
        file_id: str,
        *,
        window: object = None,
        version: int | None = None,
    ) -> FileRendering:
        self.calls.append(("render", (file_id, window, version)))
        if self.fail:
            raise self.fail
        return FileRendering(
            file=self.file,
            version=2,
            rendered=reads.RenderedText(
                kind="txt",
                text="2 | two",
                truncated=True,
                next_window=windows.LineWindow(start_line=3, line_count=5),
            ),
        )

    async def edit(self, file_id: str, edit: Any) -> model.EditResult:  # noqa: ANN401
        self.calls.append(("edit", (file_id, edit)))
        if self.fail:
            raise self.fail
        head = self.file.head_version + (1 if self.changed else 0)
        return model.EditResult(
            file=self.file.model_copy(update={"head_version": head}),
            version=VERSION.model_copy(update={"file_id": file_id, "version": head}),
            changed=self.changed,
        )


class _Audit:
    def __init__(self) -> None:
        self.events: list[ToolAuditEvent] = []

    def emit(self, event: ToolAuditEvent) -> None:
        self.events.append(event)


def _edit_tool(gateway: _Gateway | None, audit: _Audit | None = None) -> Any:  # noqa: ANN401
    return make_file_edit_tool(
        gateway_provider=lambda: gateway, audit_logger=audit, persona_id="astrid"
    )


_APPEND = [{"op": "append_text", "text": "three"}]


# The vocabulary, from the contract.


def test_the_vocabulary_names_every_operation_of_a_kind_with_its_fields() -> None:
    assert "append_text(text)" in operation_vocabulary("txt")
    assert "replace_lines(start_line, end_line, lines?)" in operation_vocabulary("txt")
    assert any(
        line.startswith("set_cells(sheet, cells: [{ref, ") for line in operation_vocabulary("xlsx")
    )
    assert operation_vocabulary("other") == []


# Resolution before any read or edit.


@pytest.mark.asyncio
async def test_inspect_resolves_the_ref_and_reads_the_resolved_file() -> None:
    gateway = _Gateway()
    tool = make_file_inspect_tool(gateway_provider=lambda: gateway)

    result = await tool.execute(file="conversations/c/notes.txt", window={"start_line": 2})

    assert gateway.calls[0] == ("resolve", "conversations/c/notes.txt")
    _, (file_id, window, version) = gateway.calls[1]
    assert (file_id, version) == ("f_txt", None)
    assert window == windows.LineWindow(start_line=2)
    assert not result.is_error
    assert '"head_version":3' in result.content
    assert "append_text(text)" in result.content
    assert result.data is not None
    assert result.data["edit_with"] == operation_vocabulary("txt")


@pytest.mark.asyncio
async def test_inspect_with_no_file_lists_by_scope() -> None:
    gateway = _Gateway()
    tool = make_file_inspect_tool(gateway_provider=lambda: gateway)

    result = await tool.execute(scope="persona")

    assert gateway.calls == [("list", "persona")]
    assert '"truncated":true' in result.content
    assert '"name":"notes.txt"' in result.content


@pytest.mark.asyncio
async def test_a_window_of_the_wrong_kind_is_invalid_and_reads_nothing() -> None:
    gateway = _Gateway()
    tool = make_file_inspect_tool(gateway_provider=lambda: gateway)

    result = await tool.execute(file="notes.txt", window={"start_line": "first"})

    assert result.is_error
    assert result.content.startswith("Invalid window:")
    assert [c[0] for c in gateway.calls] == ["resolve"]


@pytest.mark.asyncio
async def test_render_resolves_and_shows_the_version_and_where_to_continue() -> None:
    gateway = _Gateway()
    tool = make_file_render_tool(gateway_provider=lambda: gateway)

    result = await tool.execute(file="notes.txt", version=2)

    assert [c[0] for c in gateway.calls] == ["resolve", "render"]
    assert gateway.calls[1][1][0] == "f_txt"
    assert result.content.splitlines()[0] == "notes.txt (txt), version 2 of 3"
    assert "2 | two" in result.content
    assert '[more: window {"type":"lines","start_line":3,"line_count":5}]' in result.content
    assert result.truncated


@pytest.mark.asyncio
async def test_edit_edits_the_resolved_file_from_its_base_version() -> None:
    gateway = _Gateway()

    result = await _edit_tool(gateway).execute(file="notes.txt", base_version=3, operations=_APPEND)

    assert gateway.calls[0] == ("resolve", "notes.txt")
    _, (file_id, edit) = gateway.calls[1]
    assert (file_id, edit.kind, edit.base_version) == ("f_txt", "txt", 3)
    assert not result.is_error
    assert result.content.startswith("Saved notes.txt as version 4.")


@pytest.mark.asyncio
async def test_a_kind_with_no_engine_is_refused_before_any_edit() -> None:
    gateway = _Gateway(_PNG)

    result = await _edit_tool(gateway).execute(file="a.png", base_version=3, operations=_APPEND)

    assert result.is_error
    assert result.content.startswith("Refused (not_editable_kind):")
    assert [c[0] for c in gateway.calls] == ["resolve"]


@pytest.mark.asyncio
async def test_operations_the_kind_does_not_have_are_invalid_and_change_nothing() -> None:
    gateway = _Gateway()

    result = await _edit_tool(gateway).execute(
        file="notes.txt", base_version=3, operations=[{"op": "set_cells", "sheet": "A"}]
    )

    assert result.is_error
    assert result.content.startswith("Invalid operations:")
    assert result.content.endswith("Nothing was changed.")
    assert [c[0] for c in gateway.calls] == ["resolve"]


# A stale edit, and each refusal.


@pytest.mark.asyncio
async def test_a_stale_edit_returns_the_head_and_asks_for_a_re_read() -> None:
    audit = _Audit()
    gateway = _Gateway(fail=StaleFileVersionError(file_id="f_txt", base_version=1, head_version=3))

    result = await _edit_tool(gateway, audit).execute(
        file="notes.txt", base_version=1, operations=_APPEND
    )

    assert result.is_error
    assert result.content == (
        "Stale: the file changed since version 1; its head is now version 3. Read it again "
        "with file_inspect, then redo the edit from version 3. Nothing was changed."
    )
    assert result.data == {
        "refused": True,
        "reason": "stale",
        "file_id": "f_txt",
        "head_version": 3,
    }
    assert audit.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (FileEditConsentRequiredError(persona_id="astrid", file_id="f_txt"), "consent_required"),
        (FileEditWouldDamageError(kind="docx", reason="tracked_changes"), "tracked_changes"),
        (UnsupportedFileOperationError(kind="xlsx", reason="sheet_protected"), "sheet_protected"),
        (
            UnsupportedFileOperationError(kind="csv", reason="formula_injection"),
            "formula_injection",
        ),
        (FileTooLargeError(kind="txt", size_bytes=10**9), "too_large"),
        (PersonaNotFoundError("No such file."), "not_found"),
    ],
)
async def test_each_refusal_surfaces_its_sentence_and_reason(error: Any, reason: str) -> None:  # noqa: ANN401
    audit = _Audit()

    result = await _edit_tool(_Gateway(fail=error), audit).execute(
        file="notes.txt", base_version=3, operations=_APPEND
    )

    assert result.is_error
    assert result.content == f"Refused ({reason}): {error.message} Nothing was changed."
    assert result.data is not None
    assert (result.data["refused"], result.data["reason"]) == (True, reason)
    assert audit.events == []


@pytest.mark.asyncio
async def test_a_refusal_carries_its_detail_so_the_persona_can_correct_the_edit() -> None:
    error = UnsupportedFileOperationError(
        kind="xlsx", reason="merged_cell", detail="B1 is hidden; write A1 instead"
    )
    result = await _edit_tool(_Gateway(fail=error)).execute(
        file="notes.txt", base_version=3, operations=_APPEND
    )
    assert "(B1 is hidden; write A1 instead)" in result.content
    assert result.content.endswith("Nothing was changed.")


@pytest.mark.asyncio
async def test_the_consent_refusal_names_the_grant() -> None:
    error = FileEditConsentRequiredError(persona_id="astrid", file_id="f_txt")

    result = await _edit_tool(_Gateway(fail=error)).execute(
        file="notes.txt", base_version=3, operations=_APPEND
    )

    assert result.data is not None
    assert result.data["capability"] == "file_edit_uploads"
    assert "file_edit_uploads" in result.content


@pytest.mark.asyncio
async def test_a_read_refusal_surfaces_the_same_way() -> None:
    error = FileTooLargeError(kind="txt", size_bytes=10**9)
    tool = make_file_render_tool(gateway_provider=lambda: _Gateway(fail=error))

    result = await tool.execute(file="notes.txt")

    assert result.is_error
    assert result.content.startswith("Refused (too_large): This file is too large")


# The audit.


@pytest.mark.asyncio
async def test_a_committed_edit_emits_one_edit_event() -> None:
    audit = _Audit()

    await _edit_tool(_Gateway(), audit).execute(
        file="notes.txt", base_version=3, operations=_APPEND
    )

    (event,) = audit.events
    assert (event.action, event.tool_name, event.persona_id, event.resource) == (
        "edit",
        "file_edit",
        "astrid",
        "f_txt",
    )
    assert event.metadata == {"version": "4", "operations": "1", "ref": "notes.txt"}


@pytest.mark.asyncio
async def test_a_no_op_edit_emits_nothing() -> None:
    audit = _Audit()
    gateway = _Gateway()
    gateway.changed = False

    result = await _edit_tool(gateway, audit).execute(
        file="notes.txt", base_version=3, operations=_APPEND
    )

    assert result.content.startswith("No change:")
    assert audit.events == []


@pytest.mark.asyncio
async def test_an_audit_that_fails_does_not_undo_the_saved_version() -> None:
    class _Broken:
        def emit(self, event: ToolAuditEvent) -> None:  # noqa: ARG002
            raise OSError

    tool = make_file_edit_tool(
        gateway_provider=lambda: _Gateway(), audit_logger=_Broken(), persona_id="astrid"
    )

    result = await tool.execute(file="notes.txt", base_version=3, operations=_APPEND)

    assert not result.is_error
    assert result.content.startswith("Saved notes.txt as version 4.")


# No request scope.


@pytest.mark.asyncio
async def test_every_tool_fails_closed_with_no_gateway() -> None:
    tools = [
        (make_file_inspect_tool(gateway_provider=lambda: None), {"file": "notes.txt"}),
        (make_file_render_tool(gateway_provider=lambda: None), {"file": "notes.txt"}),
        (_edit_tool(None), {"file": "notes.txt", "base_version": 1, "operations": _APPEND}),
    ]
    for tool, args in tools:
        result = await tool.execute(**args)
        assert result.is_error
        assert result.content.startswith("FileToolsUnavailable:")
