"""The copy of an attached document that the file tools read lives and goes with the document.

A turn stages each attached document under ``uploads/<conversation>/`` in the persona's
folder, because ``file_read`` cannot reach the conversation's own document store. These
tests hold what follows from that: the persona opens the file at the path the prompt names,
two conversations never share a copy, and removing the document or its conversation removes
the copy and nothing else.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from persona.stores.document_store import DocumentStore
from persona.tools.builtin.file_read import make_file_read_tool
from persona_api.services import document_service
from persona_api.services.chat_service import (
    _resolve_turn_documents,
    _stage_documents_for_file_read,
)
from persona_api.storage import LocalFileStorage

if TYPE_CHECKING:
    from pathlib import Path

_OWNER = "owner_1"
_PERSONA = "persona_f1f1f1f1f1f1f1f1f1f1f1f1f1f1f1f1"


class _Backend:
    """A memory transport that keeps nothing: these documents are small, so not chunked."""

    def get_all(self, **_kw: Any) -> list[Any]:  # noqa: ANN401
        return []

    def delete_documents(self, **_kw: Any) -> None: ...  # noqa: ANN401

    def delete_persona(self, *_a: Any, **_kw: Any) -> None: ...  # noqa: ANN401


_STORE = DocumentStore(backend=_Backend())  # type: ignore[arg-type]


def _scope(root: Path, conversation_id: str) -> dict[str, Any]:
    return {
        "file_storage": LocalFileStorage(root),
        "owner_id": _OWNER,
        "persona_id": _PERSONA,
        "conversation_id": conversation_id,
    }


def _attach_and_take_a_turn(root: Path, conversation_id: str, filename: str, body: bytes) -> str:
    """Upload a document and stage it as a turn does. Returns its doc_ref."""
    ref = document_service.upload(
        **_scope(root, conversation_id), file_bytes=body, filename=filename, document_store=_STORE
    )
    _stage_documents_for_file_read(
        workspace_root=root,
        owner_id=_OWNER,
        persona_id=_PERSONA,
        documents=_resolve_turn_documents(**_scope(root, conversation_id)),
    )
    return ref.doc_ref


async def _persona_reads(root: Path, conversation_id: str, filename: str) -> str | None:
    """What ``file_read`` returns at the folder the prompt names, or None on an error."""
    folder = document_service.build_document_context(
        **_scope(root, conversation_id), user_message="hi", document_store=None
    ).files_folder
    tool = make_file_read_tool(sandbox_root=root / _OWNER / _PERSONA)
    result = await tool.execute(path=f"{folder}/{filename}")
    return None if result.is_error else str(result.content)


def _persona_files(root: Path) -> set[str]:
    uploads = root / _OWNER / _PERSONA / "uploads"
    return {p.relative_to(uploads).as_posix() for p in uploads.rglob("*") if p.is_file()}


@pytest.mark.asyncio
async def test_each_conversation_reads_its_own_document_of_the_same_name(tmp_path: Path) -> None:
    _attach_and_take_a_turn(tmp_path, "conv_a", "cv.md", b"from a")
    _attach_and_take_a_turn(tmp_path, "conv_b", "cv.md", b"from b")

    assert await _persona_reads(tmp_path, "conv_a", "cv.md") == "from a"
    assert await _persona_reads(tmp_path, "conv_b", "cv.md") == "from b"


def test_removing_a_document_removes_its_copy_only(tmp_path: Path) -> None:
    gone = _attach_and_take_a_turn(tmp_path, "conv_a", "letter.md", b"private")
    _attach_and_take_a_turn(tmp_path, "conv_a", "other.md", b"kept")
    _attach_and_take_a_turn(tmp_path, "conv_b", "letter.md", b"kept too")

    document_service.remove_document(
        **_scope(tmp_path, "conv_a"),
        doc_ref=gone,
        document_store=_STORE,
        workspace_root=tmp_path,
    )

    assert _persona_files(tmp_path) == {"conv_a/other.md", "conv_b/letter.md"}


def test_removing_a_conversation_keeps_files_that_are_not_its_documents(tmp_path: Path) -> None:
    _attach_and_take_a_turn(tmp_path, "conv_a", "letter.md", b"private")
    _attach_and_take_a_turn(tmp_path, "conv_b", "letter.md", b"kept")
    uploads = tmp_path / _OWNER / _PERSONA / "uploads"
    (uploads / "letter.md").write_bytes(b"put here by the user")
    (uploads / "conv_a" / "notes.md").write_bytes(b"written by the persona")

    document_service.remove_all_for_conversation(
        **_scope(tmp_path, "conv_a"), document_store=_STORE, workspace_root=tmp_path
    )

    assert _persona_files(tmp_path) == {"letter.md", "conv_a/notes.md", "conv_b/letter.md"}


def test_removing_a_document_that_was_never_staged_is_fine(tmp_path: Path) -> None:
    ref = document_service.upload(
        **_scope(tmp_path, "conv_a"),
        file_bytes=b"x",
        filename="a.md",
        document_store=_STORE,
    )
    document_service.remove_document(
        **_scope(tmp_path, "conv_a"),
        doc_ref=ref.doc_ref,
        document_store=_STORE,
        workspace_root=tmp_path,
    )
    assert document_service.list_for_conversation(**_scope(tmp_path, "conv_a")) == []
