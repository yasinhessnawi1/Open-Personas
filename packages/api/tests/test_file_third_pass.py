"""Review B third pass: the class behind D-1, and D-3 and D-4, through the real chain.

- **Sidecars are write-once (D-1).** Every F5 sidecar write, by every writer, goes
  through ``artifact_storage.write_sidecar``, which only creates. From each writer a
  sidecar planted first is never rewritten: the persister, code execution's copy-out
  (saved files and charts), an edit's carried sidecar, lazy registration's copy, an image
  upload, a task attachment and image generation. A persona's edit never lands on a path
  an upload's version uses.
- **One fold (D-3).** ``fıles/``, ``FİLES/`` and ``ﬁles/`` are refused everywhere a ref is
  judged, and on a disk that upper-cases names nothing is deleted or written through them.
- **A persona's own outputs share a path (D-4).** The same output in two conversations is
  two files at one path, each conversation lists it, and deleting it from one keeps the
  other's card.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.files.paths import NonCanonicalRefError, canonical_ref
from persona.tools.builtin.file_write import make_file_write_tool
from persona_api.imagegen import service as imagegen_service
from persona_api.sandbox import (
    SandboxRequestContext,
    reset_sandbox_request_context,
    set_sandbox_request_context,
)
from persona_api.services.artifact_metadata import WorkspaceArtifactMetadata, utcnow
from persona_api.services.artifact_storage import write_sidecar
from persona_api.services.file_registry import content_hash, version_path
from persona_api.services.file_version_store import PathInUseError, PostgresFileVersionStore
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.services.workspace_persister import WorkspaceDirPersister
from persona_api.storage import LocalFileStorage
from test_file_edit_service import _app, _edit, _World
from test_file_model_write_guard import _code_execution

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.stores.embedder import Embedder

_PLANTED = b'{"planted": "first writer"}'
_CSV = b"name,amount\r\nada,10\r\n"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


def _at(world: _World, relative: str) -> Path:
    return world.workspace / world.owner / world.pid / relative


def _plant(world: _World, relative: str) -> Path:
    sidecar = _at(world, relative + ".f5.json")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_bytes(_PLANTED)
    return sidecar


def _context(world: _World, conversation: str | None = None) -> Any:  # noqa: ANN401
    return set_sandbox_request_context(
        SandboxRequestContext(owner_id=world.owner, conversation_id=conversation or world.conv)
    )


def _file_write(world: _World, path: str, content: str, conversation: str | None = None) -> Any:  # noqa: ANN401
    provider = RuntimeFactory._build_file_sandbox_root_provider(  # noqa: SLF001
        SimpleNamespace(_workspace_root=world.workspace), world.pid
    )
    persister = WorkspaceDirPersister(
        file_storage=world.state.file_storage,
        persona_id=world.pid,
        rls_engine=world.state.rls_engine,
    )
    tool = make_file_write_tool(sandbox_root=provider, persona_id=world.pid, persister=persister)
    token = _context(world, conversation)
    try:
        return asyncio.run(tool.execute(path=path, content=content))
    finally:
        reset_sandbox_request_context(token)


def _meta() -> WorkspaceArtifactMetadata:
    return WorkspaceArtifactMetadata(
        source="generated",
        type="doc",
        producing_spec="28",
        conversation_id=None,
        created_at=utcnow(),
        original_name="x",
    )


# ----- D-1: the one sidecar writer only creates ----------------------------------------


def test_the_one_writer_never_rewrites_on_local_storage(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path)
    assert write_sidecar(storage, "o/p/uploads/a.txt", _meta())
    first = (tmp_path / "o/p/uploads/a.txt.f5.json").read_bytes()
    assert not write_sidecar(storage, "o/p/uploads/a.txt", _meta())
    assert (tmp_path / "o/p/uploads/a.txt.f5.json").read_bytes() == first


def test_the_one_writer_never_rewrites_on_a_storage_without_an_atomic_create() -> None:
    class _Plain:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {"k.f5.json": _PLANTED}

        def exists(self, key: str) -> bool:
            return key in self.objects

        def put(self, key: str, data: bytes, *, content_type: str | None = None) -> str:  # noqa: ARG002
            self.objects[key] = data
            return key

    storage = _Plain()
    assert not write_sidecar(storage, "k", _meta())  # type: ignore[arg-type]
    assert storage.objects["k.f5.json"] == _PLANTED
    assert write_sidecar(storage, "j", _meta())  # type: ignore[arg-type]


def test_the_s3_create_is_a_conditional_put(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    from persona_api.storage import S3FileStorage

    class ClientError(Exception):  # botocore's, which this environment may not install
        def __init__(self, response: dict[str, Any], operation: str) -> None:
            super().__init__(operation)
            self.response = response

    exceptions = types.ModuleType("botocore.exceptions")
    exceptions.ClientError = ClientError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.exceptions", exceptions)
    calls: list[dict[str, Any]] = []

    class _Client:
        def put_object(self, **kwargs: Any) -> None:  # noqa: ANN401
            calls.append(kwargs)
            if len(calls) > 1:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")

    storage = S3FileStorage.__new__(S3FileStorage)
    storage._bucket, storage._client = "b", _Client()  # noqa: SLF001
    assert storage.put_if_absent("k.f5.json", b"{}")
    assert not storage.put_if_absent("k.f5.json", b"{}")
    assert all(call["IfNoneMatch"] == "*" for call in calls)


def test_no_module_writes_an_f5_sidecar_but_the_one_writer() -> None:
    """Every ``.f5.json`` write goes through ``write_sidecar``: no other module puts or
    writes a key ending in the F5 suffix."""
    src = Path(__file__).resolve().parents[1] / "src" / "persona_api"
    writes = re.compile(
        r"(\.put\(|write_nofollow_bytes\(|put_if_absent\(|put_atomic\()"
        r".*(\bSIDECAR_SUFFIX\b|f5\.json)"
    )
    offenders = [
        f"{path.relative_to(src)}:{number}"
        for path in src.rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if writes.search(line) and path.name != "artifact_storage.py"
    ]
    assert offenders == []


def test_the_persister_never_rewrites_a_sidecar(world: _World) -> None:
    notes = b"# notes\n"
    path = f"uploads/{content_hash(notes)}.md"
    sidecar = _plant(world, path)
    result = _file_write(world, "out/notes.md", "# notes\n")
    assert [a.workspace_path for a in result.artifacts] == [path]
    assert sidecar.read_bytes() == _PLANTED


def test_code_execution_never_rewrites_a_sidecar(world: _World) -> None:
    saved = version_path(b"made\n", "summary.txt")
    sidecar = _plant(world, saved)
    made = _code_execution(world, "summary.txt", b"made\n")
    assert [a.workspace_path for a in made.artifacts] == [saved]
    assert sidecar.read_bytes() == _PLANTED
    chart = _plant(world, "charts/plot.png")
    _code_execution(world, "charts/plot.png", b"\x89PNG chart")
    assert chart.read_bytes() == _PLANTED


def test_an_edit_never_rewrites_a_sidecar(world: _World) -> None:
    file_id = world.produce("notes.txt", b"one\n")
    target = version_path(b"one\ntwo\n", "notes.txt")
    sidecar = _plant(world, target)
    result = world.edit(file_id, _edit("txt", {"op": "append_text", "text": "two\n"}))
    assert result.version.workspace_path == target
    assert sidecar.read_bytes() == _PLANTED


def test_lazy_registration_never_rewrites_a_sidecar(world: _World) -> None:
    legacy = _at(world, "uploads/report.txt")
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"old report\n")
    write_sidecar(
        world.state.file_storage, f"{world.owner}/{world.pid}/uploads/report.txt", _meta()
    )
    copy = version_path(b"old report\n", "report.txt")
    sidecar = _plant(world, copy)
    r = world.client.get(
        f"/v1/personas/{world.pid}/files/resolve", params={"ref": "uploads/report.txt"}
    )
    assert r.status_code == 200, r.text
    assert sidecar.read_bytes() == _PLANTED


def _png() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (2, 2), (200, 10, 10)).save(out, "PNG")
    return out.getvalue()


def test_an_image_upload_never_rewrites_a_sidecar(world: _World) -> None:
    png = _png()
    sidecar = _plant(world, f"uploads/{content_hash(png)}.png")
    r = world.client.post(
        f"/v1/personas/{world.pid}/uploads",
        files={"file": ("dot.png", png, "image/png")},
        data={"conversation_id": world.conv},
    )
    assert r.status_code == 201, r.text
    assert sidecar.read_bytes() == _PLANTED


def test_a_task_attachment_never_rewrites_a_sidecar(world: _World) -> None:
    sidecar = _plant(world, f"uploads/{content_hash(_CSV)}.csv")
    r = world.client.post(
        f"/v1/personas/{world.pid}/uploads",
        files={"file": ("ledger.csv", _CSV, "text/csv")},
        data={"scope": "task"},
    )
    assert r.status_code == 201, r.text
    assert sidecar.read_bytes() == _PLANTED


def test_image_generation_never_rewrites_a_sidecar(world: _World) -> None:
    png = _png()
    sidecar = _plant(world, f"uploads/{content_hash(png)}.png")
    relative = imagegen_service._persist_bytes(  # noqa: SLF001
        file_storage=world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
        image_bytes=png,
        media_type="image/png",
    )
    assert relative == f"uploads/{content_hash(png)}.png"
    assert sidecar.read_bytes() == _PLANTED


def test_a_persona_edit_never_lands_on_an_uploads_version(world: _World) -> None:
    """The reviewer's D-1: a persona edits its own file until it equals a user file."""
    mine = b"name,amount\r\nada,99\r\n"
    legacy = _at(world, "uploads/ledger.csv")
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(_CSV)
    users = world.client.get(
        f"/v1/personas/{world.pid}/files/resolve", params={"ref": "uploads/ledger.csv"}
    ).json()["file"]
    v1 = version_path(_CSV, "ledger.csv")
    before = (
        _at(world, v1 + ".f5.json").read_bytes() if _at(world, v1 + ".f5.json").exists() else None
    )
    _code_execution(world, "ledger.csv", mine)
    produced = next(r for r in world.rows() if r["origin"] == "produced")

    with pytest.raises(PathInUseError) as taken:
        world.edit(
            produced["id"],
            _edit("csv", {"op": "set_cell", "row": 2, "column": 2, "value": "10"}),
            source="persona_self",
        )

    assert taken.value.file_id == users["file_id"]
    after = (
        _at(world, v1 + ".f5.json").read_bytes() if _at(world, v1 + ".f5.json").exists() else None
    )
    assert after == before
    assert [
        v["version"] for v in next(r for r in world.rows() if r["id"] == produced["id"])["versions"]
    ] == [1]


def test_a_persona_edit_back_to_its_own_bytes_is_fine(world: _World) -> None:
    file_id = world.produce("notes.txt", b"one\n")
    world.edit(file_id, _edit("txt", {"op": "append_text", "text": "two\n"}), source="persona_self")
    back = world.edit(
        file_id,
        _edit("txt", {"op": "replace_lines", "start_line": 2, "end_line": 2, "lines": []}, base=2),
        source="persona_self",
    )
    assert back.version.workspace_path == version_path(b"one\n", "notes.txt")


def test_the_user_edit_is_not_exclusive(world: _World) -> None:
    """Only a persona's write is kept off another file's path; the user's own edit that
    equals another file's version is recorded, its sidecar left as it was."""
    other = world.produce("notes.txt", b"one\ntwo\n")
    sidecar = _at(world, version_path(b"one\ntwo\n", "notes.txt") + ".f5.json")
    before = sidecar.read_bytes() if sidecar.exists() else None
    file_id = world.produce("notes.txt", b"one\n")
    result = world.edit(file_id, _edit("txt", {"op": "append_text", "text": "two\n"}))
    assert result.version.version == 2  # noqa: PLR2004
    assert other
    assert (sidecar.read_bytes() if sidecar.exists() else None) == before


# ----- D-3: one fold ------------------------------------------------------------------


@pytest.mark.parametrize("first", ["fıles", "FİLES", "ﬁles", "ｆiles"])
def test_every_unicode_spelling_of_files_is_refused(first: str) -> None:
    with pytest.raises(NonCanonicalRefError) as refused:
        canonical_ref(f"{first}/{'a' * 32}/notes.txt")
    assert refused.value.reason == "letter_case"


class _UpcaseStorage(LocalFileStorage):
    """An NTFS-like disk, the reviewer's emulation: names compared through an upcase
    table (``"fıles".upper() == "FILES"``)."""

    def _resolve(self, key: str) -> Path:
        return super()._resolve(key.upper())  # type: ignore[misc]


@pytest.mark.parametrize("first", ["fıles", "FİLES", "ﬁles"])
def test_an_upcasing_disk_never_loses_a_versions_bytes(world: _World, first: str) -> None:
    world.state.file_storage = _UpcaseStorage(world.workspace)
    base = f"/v1/personas/{world.pid}/files"
    file_id = world.produce("notes.txt", b"version one\n")
    path = version_path(b"version one\n", "notes.txt")
    variant = f"{first}/" + path.split("/", 1)[1]

    refused = world.client.delete(f"/v1/personas/{world.pid}/artifacts/{variant}")

    assert refused.status_code == 404, refused.text
    assert refused.json()["error"] == "non_canonical_ref"
    assert world.client.get(f"{base}/{file_id}/versions/1/content").content == b"version one\n"


def test_file_write_refuses_the_dotless_i(world: _World) -> None:
    path = version_path(b"version one\n", "notes.txt")
    world.produce("notes.txt", b"version one\n")
    for target in ("fıles/" + path.split("/", 1)[1], "uploads/a.txt.ındex.json"):
        provider = RuntimeFactory._build_file_sandbox_root_provider(  # noqa: SLF001
            SimpleNamespace(_workspace_root=world.workspace), world.pid
        )
        tool = make_file_write_tool(sandbox_root=provider, persona_id=world.pid)
        token = _context(world)
        try:
            result = asyncio.run(tool.execute(path=target, content="persona bytes\n"))
        finally:
            reset_sandbox_request_context(token)
        assert result.is_error, target
    assert _at(world, path).read_bytes() == b"version one\n"


def test_the_reference_check_uses_the_same_fold(world: _World) -> None:
    world.produce("notes.txt", b"version one\n")
    path = version_path(b"version one\n", "notes.txt")
    store = PostgresFileVersionStore(world.state.rls_engine, world.owner)
    removed: list[str] = []
    for first in ("fıles", "FİLES", "ﬁles", "FILES"):
        spelling = f"{first}/" + path.split("/", 1)[1]
        assert not store.remove_if_unreferenced(world.pid, spelling, lambda: removed.append("x"))
    assert removed == []


# ----- D-4: a persona's own outputs share a path ----------------------------------------


def _panel(world: _World, conversation: str) -> list[str]:
    r = world.client.get(
        f"/v1/personas/{world.pid}/artifacts", params={"conversation_id": conversation}
    )
    assert r.status_code == 200, r.text
    return [item["ref"] for item in r.json()["items"]]


def test_the_same_output_in_two_conversations_is_listed_in_both(world: _World) -> None:
    a = world.conv
    b = world.client.post(f"/v1/personas/{world.pid}/conversations", json={"title": ""}).json()[
        "id"
    ]
    ra = _file_write(world, "out/summary.md", "# Summary\n", a)
    rb = _file_write(world, "out/summary_again.md", "# Summary\n", b)
    (ref,) = {x.workspace_path for x in (*ra.artifacts, *rb.artifacts)}
    assert len(world.rows()) == 2  # noqa: PLR2004
    assert _panel(world, a) == [ref]
    assert _panel(world, b) == [ref]
    sidecar = json.loads(_at(world, ref + ".f5.json").read_text(encoding="utf-8"))
    assert sidecar["conversation_id"] == a  # written once, by the first

    gone = world.client.delete(
        f"/v1/personas/{world.pid}/artifacts/{ref}", params={"conversation_id": a}
    )
    assert gone.status_code == 204, gone.text
    assert world.client.get(f"/v1/personas/{world.pid}/uploads/{ref}").status_code == 200
    assert _panel(world, a) == []
    assert _panel(world, b) == [ref]


def test_a_later_upload_of_a_personas_bytes_is_shown_as_the_upload(world: _World) -> None:
    """A persona wrote the bytes first; the user uploads the same bytes later. The
    write-once sidecar is the persona's, but the path resolves to the upload, and the
    Files list shows it as one."""
    written = _file_write(world, "out/ledger.csv", _CSV.decode())
    (ref,) = [a.workspace_path for a in written.artifacts]
    r = world.client.post(
        f"/v1/personas/{world.pid}/uploads",
        files={"file": ("ledger.csv", _CSV, "text/csv")},
        data={"scope": "task"},
    )
    assert r.status_code == 201, r.text
    resolved = world.client.get(f"/v1/personas/{world.pid}/files/resolve", params={"ref": ref})
    assert resolved.json()["file"]["origin"] == "uploaded"
    items = world.client.get(f"/v1/personas/{world.pid}/artifacts").json()["items"]
    (item,) = [i for i in items if i["ref"] == ref]
    assert item["metadata"]["source"] == "upload"
    assert item["metadata"]["ai_generated"] is not True


def test_a_persona_write_never_shares_a_path_with_another_producers_file(world: _World) -> None:
    """D-4 keeps C-3 for every file that is not the persona's own: here an image the
    user asked image generation for (``produced``, by the user)."""
    from persona_api.services.file_registry import FileRegistrar

    png = _png()
    path = f"uploads/{content_hash(png)}.png"
    generated = FileRegistrar(
        rls_engine=world.state.rls_engine,
        file_storage=world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
    ).register_at(path, png, name="image.png", origin="produced", source="user", actor=world.owner)
    persister = WorkspaceDirPersister(
        file_storage=world.state.file_storage,
        persona_id=world.pid,
        rls_engine=world.state.rls_engine,
    )
    token = _context(world)
    try:
        persisted = asyncio.run(
            persister.persist(png, mime_type="image/png", suggested_filename="copy.png")
        )
    finally:
        reset_sandbox_request_context(token)
    assert persisted.workspace_path == path
    assert [row["id"] for row in world.rows()] == [generated.file.file_id]


def test_a_granted_persona_may_edit_an_upload_back_to_its_first_bytes(world: _World) -> None:
    """The exclusive check sets the edited file aside: an upload's version 1 is the file's
    own path, so a persona granted ``file_edit_uploads`` may edit the upload back to it."""
    from test_file_edit_consent import _grant

    ref = world.upload("notes.txt", b"one\n", "text/plain")
    (row,) = world.rows()
    v1 = row["versions"][0]["workspace_path"]
    assert v1 == version_path(b"one\n", "notes.txt")
    _grant(world)
    world.edit(ref, _edit("txt", {"op": "append_text", "text": "two\n"}), source="persona_self")

    back = world.edit(
        ref,
        _edit("txt", {"op": "replace_lines", "start_line": 2, "end_line": 2, "lines": []}, base=2),
        source="persona_self",
    )

    assert (back.version.version, back.version.workspace_path) == (3, v1)
