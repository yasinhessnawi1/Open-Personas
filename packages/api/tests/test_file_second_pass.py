"""Review B second pass: C-2 to C-5, through a community app's real chain.

- **C-2.** A persona's file is judged on the name its version path really ends in, after
  every cleaning step, at the registrar every persona write goes through: a name that
  cleans to a sidecar's is refused, and the other file's sidecar, the Files list and its
  edit stay sound.
- **C-3.** A persona's write never records a file at a path another file's version uses,
  and never rewrites an existing sidecar; on a shared path an upload resolves first.
- **C-4.** Another letter case of a version's path never deletes its bytes, on a disk that
  ignores case.
- **C-5.** A document's staged copy is never listed, and goes with the document or its
  conversation, so a deleted document cannot come back through resolve.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.files.errors import FileEditConsentRequiredError
from persona.files.paths import PROTECTED_PATH_SENTENCE
from persona.tools.builtin.file_write import make_file_write_tool
from persona_api.sandbox import (
    SandboxRequestContext,
    reset_sandbox_request_context,
    set_sandbox_request_context,
)
from persona_api.services import chat_service
from persona_api.services.artifact_metadata import WorkspaceArtifactMetadata, utcnow
from persona_api.services.artifact_storage import write_sidecar
from persona_api.services.file_registry import FileRegistrar, ProtectedNameError, version_path
from persona_api.services.file_version_store import PostgresFileVersionStore
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.services.workspace_persister import WorkspaceDirPersister
from persona_api.storage import LocalFileStorage
from test_file_edit_service import _app, _edit, _World
from test_file_model_write_guard import _code_execution

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.stores.embedder import Embedder

_CSV = b"name,amount\r\nada,10\r\n"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


def _at(world: _World, relative: str) -> Path:
    return world.workspace / world.owner / world.pid / relative


def _registrar(world: _World) -> FileRegistrar:
    return FileRegistrar(
        rls_engine=world.state.rls_engine,
        file_storage=world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
    )


# ----- C-2: the name a version is really stored under -------------------------------------


@pytest.mark.parametrize(
    "hostile",
    [
        "report.txt.f5.json ",  # surrounding whitespace is stripped
        " report.txt.f5.json",
        "report.txt.f5.json\x07",  # a control character is dropped
        "report.txt.f5.json.",  # a trailing dot, which Windows drops
        "Report.TXT.F5.JSON",  # another letter case
        "report.txt.F5.json . ",
    ],
)
def test_a_produced_name_that_cleans_to_a_sidecar_is_refused(world: _World, hostile: str) -> None:
    data = b"quarterly numbers\n"
    made = _code_execution(world, "report.txt", data)
    assert not made.is_error, made.content
    path = version_path(data, "report.txt")
    sidecar = _at(world, path + ".f5.json").read_bytes()

    second = _code_execution(world, hostile, data)

    assert second.is_error or not second.artifacts
    # Windows refuses a name ending in a dot, a space or a control character earlier.
    refused_by_name = sys.platform == "win32" and hostile[-1] in ". \x07"
    said = "its name is not allowed" if refused_by_name else PROTECTED_PATH_SENTENCE
    assert said in second.content
    assert _at(world, path + ".f5.json").read_bytes() == sidecar
    assert len(world.rows()) == 1
    listing = world.client.get(f"/v1/personas/{world.pid}/artifacts")
    assert listing.status_code == 200, listing.text
    assert [item["ref"] for item in listing.json()["items"]] == [path]
    (row,) = world.rows()
    edited = world.client.post(
        f"/v1/personas/{world.pid}/files/{row['id']}/edits",
        json={
            "kind": "txt",
            "base_version": 1,
            "operations": [{"op": "append_text", "text": "x\n"}],
        },
    )
    assert edited.status_code == 200, edited.text


def test_a_name_that_truncates_to_a_sidecar_is_refused_at_the_registrar(world: _World) -> None:
    """A name over 255 characters is cut, keeping a short suffix; the cut can end in a
    sidecar's suffix. Code execution's scratch copy refuses such a name first, so this
    pins the registrar, where every persona write is judged."""
    first = "R" * 247
    hostile = first + ".f5" + "X" * 20 + ".json"
    data = b"quarterly numbers\n"
    registrar = _registrar(world)
    registrar.register_new(
        data, name=first, origin="produced", source="persona_self", actor=world.pid
    )
    assert version_path(data, hostile).endswith(".f5.json")
    with pytest.raises(ProtectedNameError):
        registrar.register_new(
            data, name=hostile, origin="produced", source="persona_self", actor=world.pid
        )
    assert len(world.rows()) == 1


def test_a_sidecar_that_does_not_read_never_fails_the_files_list(world: _World) -> None:
    path = version_path(b"a\n", "a.txt")
    world.produce("a.txt", b"a\n")
    _at(world, path + ".f5.json").write_bytes(b"not json\n")
    listing = world.client.get(f"/v1/personas/{world.pid}/artifacts")
    assert listing.status_code == 200, listing.text
    assert [item["ref"] for item in listing.json()["items"]] == [path]


# ----- C-3: a persona's write never takes over another file's path -----------------------


def _attach(world: _World) -> str:
    r = world.client.post(
        f"/v1/personas/{world.pid}/uploads",
        files={"file": ("ledger.csv", _CSV, "text/csv")},
        data={"scope": "task"},
    )
    assert r.status_code == 201, r.text
    return next(v for v in r.json().values() if isinstance(v, str) and v.startswith("uploads/"))


def _persona_file_write(world: _World, path: str, content: str) -> Any:  # noqa: ANN401
    provider = RuntimeFactory._build_file_sandbox_root_provider(  # noqa: SLF001
        SimpleNamespace(_workspace_root=world.workspace), world.pid
    )
    persister = WorkspaceDirPersister(
        file_storage=world.state.file_storage,
        persona_id=world.pid,
        rls_engine=world.state.rls_engine,
    )
    tool = make_file_write_tool(sandbox_root=provider, persona_id=world.pid, persister=persister)
    token = set_sandbox_request_context(
        SandboxRequestContext(owner_id=world.owner, conversation_id=world.conv)
    )
    try:
        return asyncio.run(tool.execute(path=path, content=content))
    finally:
        reset_sandbox_request_context(token)


def test_a_persona_write_of_an_uploads_bytes_never_takes_over_its_ref(world: _World) -> None:
    base = f"/v1/personas/{world.pid}/files"
    ref = _attach(world)
    user_file = world.client.get(f"{base}/resolve", params={"ref": ref}).json()["file"]
    sidecar = _at(world, ref + ".f5.json").read_bytes()

    result = _persona_file_write(world, "out/ledger_copy.csv", _CSV.decode())

    assert not result.is_error, result.content
    assert [a.workspace_path for a in result.artifacts] == [ref]  # the path, unchanged
    assert _at(world, ref + ".f5.json").read_bytes() == sidecar  # not rewritten
    assert [row["id"] for row in world.rows()] == [user_file["file_id"]]  # nothing recorded
    now = world.client.get(f"{base}/resolve", params={"ref": ref}).json()["file"]
    assert (now["file_id"], now["origin"]) == (user_file["file_id"], "uploaded")
    with pytest.raises(FileEditConsentRequiredError):
        world.edit(
            ref,
            _edit("csv", {"op": "set_cell", "row": 2, "column": 2, "value": "0"}),
            source="persona_self",
        )
    assert _at(world, ref).read_bytes() == _CSV


def test_a_persona_write_of_its_own_bytes_again_shares_the_path(world: _World) -> None:
    """Review B third pass, D-4 (narrowing C-3): the persona's own earlier output may
    share a path. A second file is recorded there, and the first sidecar is kept."""
    first = _persona_file_write(world, "out/a.csv", "x,y\r\n")
    (path,) = [a.workspace_path for a in first.artifacts]
    sidecar = _at(world, path + ".f5.json").read_bytes()
    again = _persona_file_write(world, "out/b.csv", "x,y\r\n")
    assert [a.workspace_path for a in again.artifacts] == [path]
    assert len(world.rows()) == 2  # noqa: PLR2004
    assert _at(world, path + ".f5.json").read_bytes() == sidecar


def test_a_code_execution_copy_of_a_documents_version_records_nothing(world: _World) -> None:
    world.upload("notes.txt", b"the user's notes\n", "text/plain")
    (document,) = world.rows()
    path = version_path(b"the user's notes\n", "notes.txt")

    made = _code_execution(world, "notes.txt", b"the user's notes\n")

    assert [a.workspace_path for a in made.artifacts] == [path]
    assert [row["id"] for row in world.rows()] == [document["id"]]
    assert not _at(world, path + ".f5.json").exists()  # no sidecar written over it
    resolved = world.client.get(f"/v1/personas/{world.pid}/files/resolve", params={"ref": path})
    assert resolved.json()["file"]["file_id"] == document["id"]


def test_the_persister_never_rewrites_a_sidecar_without_an_engine(world: _World) -> None:
    ref = _attach(world)
    sidecar = _at(world, ref + ".f5.json").read_bytes()
    persister = WorkspaceDirPersister(file_storage=world.state.file_storage, persona_id=world.pid)
    token = set_sandbox_request_context(
        SandboxRequestContext(owner_id=world.owner, conversation_id=world.conv)
    )
    try:
        asyncio.run(
            persister.persist(_CSV, mime_type="text/csv", suggested_filename="ledger_copy.csv")
        )
    finally:
        reset_sandbox_request_context(token)
    assert _at(world, ref + ".f5.json").read_bytes() == sidecar


# ----- C-4: case-insensitive storage ------------------------------------------------------


class _CaseInsensitiveStorage(LocalFileStorage):
    """A case-insensitive, case-preserving disk, for the lower-case names here (the
    reviewer's emulation: this kernel cannot mount a case-folding filesystem)."""

    def _resolve(self, key: str) -> Path:
        return super()._resolve(key.lower())  # type: ignore[misc]


@pytest.mark.parametrize("variant", ["UPLOADS/{name}", "Uploads/{name}", "uploads/{upper}"])
def test_another_case_never_deletes_a_versions_bytes(world: _World, variant: str) -> None:
    world.state.file_storage = _CaseInsensitiveStorage(world.workspace)
    base = f"/v1/personas/{world.pid}/files"
    ref = _attach(world)
    file_id = world.client.get(f"{base}/resolve", params={"ref": ref}).json()["file"]["file_id"]
    name = ref.split("/", 1)[1]
    spelling = variant.format(name=name, upper=name.split(".")[0].upper() + ".csv")

    refused = world.client.delete(f"/v1/personas/{world.pid}/artifacts/{spelling}")

    assert refused.status_code == 404, refused.text
    assert refused.json()["error"] == "non_canonical_ref"
    assert world.client.get(f"{base}/{file_id}/versions/1/content").content == _CSV


def test_the_reference_check_folds_case_whoever_calls_it(world: _World) -> None:
    ref = _attach(world)
    removed: list[str] = []
    store = PostgresFileVersionStore(world.state.rls_engine, world.owner)
    for spelling in (ref.upper(), "UPLOADS/" + ref.split("/", 1)[1]):
        assert not store.remove_if_unreferenced(world.pid, spelling, lambda: removed.append("x"))
    assert removed == []


# ----- C-5: a document's staged copy ------------------------------------------------------


def _stage(world: _World, conversation: str | None = None) -> None:
    documents = chat_service._resolve_turn_documents(  # noqa: SLF001
        file_storage=world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
        conversation_id=conversation or world.conv,
    )
    chat_service._stage_documents_for_file_read(  # noqa: SLF001
        workspace_root=world.workspace,
        owner_id=world.owner,
        persona_id=world.pid,
        documents=documents,
    )


def _listed(world: _World) -> list[str]:
    r = world.client.get(f"/v1/personas/{world.pid}/artifacts")
    assert r.status_code == 200, r.text
    return [item["ref"] for item in r.json()["items"]]


def _resolve(world: _World, ref: str) -> Any:  # noqa: ANN401
    return world.client.get(f"/v1/personas/{world.pid}/files/resolve", params={"ref": ref})


def _copy(world: _World, conversation: str | None = None) -> str:
    """Where a turn stages ``contract.txt``: in its conversation's own folder."""
    return f"uploads/{conversation or world.conv}/contract.txt"


def test_a_staged_copy_is_never_listed_and_resolves_as_staged(world: _World) -> None:
    world.upload("contract.txt", b"confidential terms\n", "text/plain")
    _stage(world)
    assert _at(world, _copy(world)).is_file()
    assert _copy(world) not in _listed(world)
    r = _resolve(world, _copy(world))
    assert (r.status_code, r.json()["error"]) == (422, "staged_copy")


@pytest.mark.parametrize("delete", ["conversation", "document"])
def test_a_deleted_document_never_comes_back_through_its_staged_copy(
    world: _World, delete: str
) -> None:
    ref = world.upload("contract.txt", b"confidential terms\n", "text/plain")
    _stage(world)
    if delete == "conversation":
        gone = world.client.delete(f"/v1/conversations/{world.conv}")
    else:
        doc_ref = Path(ref).name.split(".", 1)[0]
        gone = world.client.delete(f"/v1/conversations/{world.conv}/documents/{doc_ref}")
    assert gone.status_code == 204, gone.text

    assert not _at(world, _copy(world)).exists()
    assert _resolve(world, _copy(world)).status_code == 404
    assert _listed(world) == []
    assert world.rows() == []


def test_a_copy_staged_before_an_edit_goes_too(world: _World) -> None:
    world.upload("contract.txt", b"confidential terms\n", "text/plain")
    _stage(world)  # the copy holds version 1
    (row,) = world.rows()
    edited = world.client.post(
        f"/v1/personas/{world.pid}/files/{row['id']}/edits",
        json={
            "kind": "txt",
            "base_version": 1,
            "operations": [{"op": "append_text", "text": "x\n"}],
        },
    )
    assert edited.status_code == 200, edited.text
    assert world.client.delete(f"/v1/conversations/{world.conv}").status_code == 204
    assert not _at(world, _copy(world)).exists()


def test_a_copy_of_another_conversation_stays(world: _World) -> None:
    world.upload("contract.txt", b"first conversation's terms\n", "text/plain")
    _stage(world)
    other = world.client.post(f"/v1/personas/{world.pid}/conversations", json={"title": ""}).json()[
        "id"
    ]
    r = world.client.post(
        f"/v1/personas/{world.pid}/uploads",
        files={"file": ("contract.txt", b"second conversation's terms\n", "text/plain")},
        data={"conversation_id": other},
    )
    assert r.status_code == 201, r.text
    _stage(world, other)
    assert world.client.delete(f"/v1/conversations/{world.conv}").status_code == 204
    assert not _at(world, _copy(world)).exists()
    assert _at(world, _copy(world, other)).is_file()
    assert _resolve(world, _copy(world, other)).json()["error"] == "staged_copy"


def test_a_persona_file_of_other_bytes_at_that_name_stays(world: _World) -> None:
    world.upload("contract.txt", b"confidential terms\n", "text/plain")
    _stage(world)
    _at(world, "uploads/contract.txt").write_bytes(b"the persona's own notes\n")
    write_sidecar(
        world.state.file_storage,
        f"{world.owner}/{world.pid}/uploads/contract.txt",
        WorkspaceArtifactMetadata(
            source="generated",
            type="doc",
            producing_spec="28",
            conversation_id=None,
            created_at=utcnow(),
            original_name="contract.txt",
        ),
    )
    assert world.client.delete(f"/v1/conversations/{world.conv}").status_code == 204
    assert _at(world, "uploads/contract.txt").read_bytes() == b"the persona's own notes\n"
