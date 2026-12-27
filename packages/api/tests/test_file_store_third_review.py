"""What the third review found in how files are stored, named and deleted (Spec FV0).

A turn is a real chat turn: only the model is scripted.
"""

# ruff: noqa: PLR2004 - versions are numbers in these cases.
from __future__ import annotations

import errno
import io
import json
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona_api.imagegen.service import _persist_bytes, _store_images
from persona_api.services import document_service, turn_documents
from persona_api.services.file_registry import FileRegistrar, content_hash
from persona_api.storage import LocalFileStorage
from test_file_edit_consent import _grant
from test_file_edit_service import _app, _edit, _World
from test_file_tools_turn import _Turns
from test_file_write_then_edit import _append, _listed, _write

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.stores.embedder import Embedder


@pytest.fixture
def turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_Turns]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _Turns(_World(client, tmp_path / "work"))


def _delete(turns: _Turns, ref: str) -> None:
    r = turns.world.client.delete(f"/v1/personas/{turns.pid}/artifacts/{ref}")
    assert r.status_code == 204, r.text


def _ref_of(turns: _Turns, body: bytes, origin: str = "produced") -> str:
    """The path of the one file of ``origin`` whose head holds ``body``."""
    (path,) = [
        row["versions"][-1]["workspace_path"]
        for row in turns.world.rows()
        if row["origin"] == origin and row["versions"][-1]["content_hash"] == content_hash(body)
    ]
    return str(path)


def _at(turns: _Turns, relative: str) -> Path:
    return turns.world.workspace / turns.world.owner / turns.pid / relative


def _new_conversation(turns: _Turns) -> str:
    r = turns.world.client.post(f"/v1/personas/{turns.pid}/conversations", json={"title": ""})
    return str(r.json()["id"])


# ----- nothing a user deleted stays readable, and nothing readable is hidden ----------------


@pytest.mark.parametrize("name", ["report.md", "out/report.md", "uploads/report.md"])
def test_a_deleted_file_is_gone_under_the_name_it_was_written_to(turns: _Turns, name: str) -> None:
    turns.turn([_write(name, "FIRST\n"), ("file_inspect", {"file": name})])
    turns.turn([_write(name, "SECOND secret\n")])
    _delete(turns, _ref_of(turns, b"SECOND secret\n"))
    assert not _at(turns, name).exists()
    seen = turns.turn([("file_read", {"path": name})])
    assert "SECOND" not in seen["file_read"]
    assert name not in _listed(turns)


def test_a_file_never_named_again_is_gone_under_its_name_too(turns: _Turns) -> None:
    turns.turn([_write("report.md", "only\n")])
    _delete(turns, _ref_of(turns, b"only\n"))
    assert not _at(turns, "report.md").exists()
    assert _listed(turns) == []


def test_a_name_that_holds_something_else_is_listed_and_deleted_alone(turns: _Turns) -> None:
    turns.turn([_write("report.md", "FIRST\n"), ("file_inspect", {"file": "report.md"})])
    assert "report.md" not in _listed(turns)
    _at(turns, "report.md").write_bytes(b"by another tool\n")
    assert "report.md" in _listed(turns)
    _delete(turns, "report.md")
    assert not _at(turns, "report.md").exists()
    assert _listed(turns) == [_ref_of(turns, b"FIRST\n")]  # the file itself was not named


def test_a_name_is_kept_while_another_file_has_its_content(turns: _Turns) -> None:
    """Two files of one name and content: the one that is left is still read by the name."""
    turns.turn([_write("report.md", "same\n"), _append("report.md", "more\n")])
    turns.turn([_write("report.md", "same\nmore\n")])
    rows = turns.world.rows()
    assert len(rows) == 2
    _delete(turns, _ref_of_first_version(rows, b"same\nmore\n"))
    assert turns.world.bytes_at("report.md").replace(b"\r\n", b"\n") == b"same\nmore\n"


def _ref_of_first_version(rows: list[dict[str, Any]], body: bytes) -> str:
    (path,) = [
        row["versions"][0]["workspace_path"]
        for row in rows
        if row["versions"][0]["content_hash"] == content_hash(body)
    ]
    return str(path)


def test_a_delete_leaves_other_names_and_other_content(turns: _Turns) -> None:
    turns.turn([_write("report.md", "one\n")])
    turns.turn([_write("copy/report.md", "two\n")])
    turns.turn([_write("other.txt", "one\n")])
    ref = _ref_of_name(turns, "report.md", b"one\n")
    _delete(turns, ref)
    assert _at(turns, "copy/report.md").is_file()
    assert _at(turns, "other.txt").is_file()


def _ref_of_name(turns: _Turns, name: str, body: bytes) -> str:
    (path,) = [
        row["versions"][0]["workspace_path"]
        for row in turns.world.rows()
        if row["display_name"] == name and row["versions"][0]["content_hash"] == content_hash(body)
    ]
    return str(path)


# ----- a stored version is never written over ----------------------------------------------


@pytest.fixture
def full_disk(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """While it holds something, every write opens its file and then finds the disk full."""
    broken: list[int] = []
    real = LocalFileStorage._write  # noqa: SLF001

    def _write_none(self: LocalFileStorage, path: Any, data: bytes, *args: Any, **kw: Any) -> None:  # noqa: ANN401
        if not broken:
            return real(self, path, data, *args, **kw)
        real(self, path, b"", *args, **kw)
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(LocalFileStorage, "_write", _write_none)
    yield broken
    broken.clear()


def _png() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (2, 2), (200, 10, 10)).save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize("what", ["attachment", "image"])
def test_the_same_upload_again_on_a_full_disk_keeps_the_version(
    turns: _Turns, full_disk: list[int], what: str
) -> None:
    file, data = {
        "attachment": (("ledger.csv", b"a,b\n1,2\n", "text/csv"), {"scope": "task"}),
        "image": (("dot.png", _png(), "image/png"), {"conversation_id": turns.conv}),
    }[what]
    url = f"/v1/personas/{turns.pid}/uploads"
    assert turns.world.client.post(url, files={"file": file}, data=data).status_code == 201
    (row,) = turns.world.rows()
    path = row["versions"][0]["workspace_path"]
    before = turns.world.bytes_at(path)
    assert before

    full_disk.append(1)
    again = turns.world.client.post(url, files={"file": file}, data=data)

    assert turns.world.bytes_at(path) == before
    assert again.status_code == 201  # they are stored already: nothing is written


@pytest.mark.parametrize("what", ["attachment", "image"])
def test_an_upload_that_is_not_recorded_leaves_no_bytes(
    turns: _Turns, full_disk: list[int], what: str
) -> None:
    file, data = {
        "attachment": (("ledger.csv", b"a,b\n1,2\n", "text/csv"), {"scope": "task"}),
        "image": (("dot.png", _png(), "image/png"), {"conversation_id": turns.conv}),
    }[what]
    full_disk.append(1)
    with pytest.raises(OSError, match="no space"):
        turns.world.client.post(
            f"/v1/personas/{turns.pid}/uploads", files={"file": file}, data=data
        )
    uploads = _at(turns, "uploads")
    assert [p for p in uploads.rglob("*") if p.is_file()] == []
    assert turns.world.rows() == []


@pytest.mark.parametrize("registered", [True, False])
def test_the_same_picture_again_on_a_full_disk_keeps_the_version(
    turns: _Turns, full_disk: list[int], registered: bool
) -> None:
    from persona.imagegen.result import GeneratedImage

    registrar = FileRegistrar(
        rls_engine=turns.world.state.rls_engine,
        file_storage=turns.world.state.file_storage,
        owner_id=turns.world.owner,
        persona_id=turns.pid,
    )
    image = GeneratedImage(image_bytes=_png(), media_type="image/png", width=2, height=2)
    scope = {
        "file_storage": turns.world.state.file_storage,
        "owner_id": turns.world.owner,
        "persona_id": turns.pid,
    }
    (stored,), failure = _store_images([image], registrar=registrar, **scope)
    assert failure is None
    before = turns.world.bytes_at(str(stored.workspace_path))

    full_disk.append(1)
    if registered:
        _store_images([image], registrar=registrar, **scope)
    else:  # an avatar is not registered, and shares the path all the same
        _persist_bytes(image_bytes=_png(), media_type="image/png", **scope)

    assert turns.world.bytes_at(str(stored.workspace_path)) == before


# ----- a name in the uploads folder ----------------------------------------------------------

_DRAFT = "uploads/draft.md"


def test_a_name_in_uploads_is_read_as_it_is_now(turns: _Turns) -> None:
    turns.turn([_write(_DRAFT, "FIRST\n"), ("file_inspect", {"file": _DRAFT})])
    seen = turns.turn(
        [
            _write(_DRAFT, "SECOND\n"),
            ("file_render", {"file": _DRAFT}),
            ("file_inspect", {"file": _DRAFT}),
            _append(_DRAFT, "more\n"),
        ]
    )
    assert "SECOND" in seen["file_render"]
    assert "FIRST" not in seen["file_render"]
    inspected = json.loads(seen["file_inspect"])["file"]
    assert inspected["origin"] == "uploaded"
    assert "consent_required" in seen["file_edit"]  # still the user's folder


def test_a_granted_edit_in_uploads_builds_on_what_is_there(turns: _Turns) -> None:
    turns.turn([_write(_DRAFT, "FIRST\n"), ("file_inspect", {"file": _DRAFT})])
    _grant(turns.world)
    seen = turns.turn([_write(_DRAFT, "SECOND\n"), _append(_DRAFT, "more\n")])
    assert seen["file_edit"].startswith("Saved"), seen["file_edit"]
    edited = [row for row in turns.world.rows() if row["head_version"] == 2]
    assert [row["origin"] for row in edited] == ["uploaded"]
    data = turns.world.bytes_at(edited[0]["versions"][1]["workspace_path"])
    assert data.replace(b"\r\n", b"\n") == b"SECOND\nmore\n"


def test_a_name_in_uploads_that_holds_a_later_version_is_that_version(turns: _Turns) -> None:
    turns.turn([_write(_DRAFT, "FIRST\n"), ("file_inspect", {"file": _DRAFT})])
    (row,) = [r for r in turns.world.rows() if r["origin"] == "uploaded"]
    turns.world.edit(row["id"], _edit("md", {"op": "append_text", "text": "more\n"}))
    url = f"/v1/personas/{turns.pid}/files/resolve"

    def _resolved() -> tuple[str, int]:
        found = turns.world.client.get(url, params={"ref": _DRAFT}).json()
        return found["file"]["file_id"], found["version"]

    assert _resolved() == (row["id"], 1)
    head = [r for r in turns.world.rows() if r["id"] == row["id"]][0]["versions"][1]
    _at(turns, _DRAFT).write_bytes(turns.world.bytes_at(head["workspace_path"]))
    assert _resolved() == (row["id"], 2)


# ----- a chat turn reads a document as its file is -------------------------------------------


def _behind(turns: _Turns, monkeypatch: pytest.MonkeyPatch) -> str:
    """A document whose edit was saved while its text could not be stored."""
    ref = turns.upload("notes.txt", b"OLD\n")

    def _full(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as broken:
        broken.setattr(document_service, "_store_text", _full)
        turns.world.edit(ref, _edit("txt", {"op": "append_text", "text": "NEWER\n"}))
    assert b"NEWER" not in turns.world.bytes_at(ref + ".text.json")
    return ref


def _contexts(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The document contexts the turns are given."""
    seen: list[Any] = []
    real = document_service.build_document_context

    async def _build(**kwargs: Any) -> Any:  # noqa: ANN401
        seen.append(await real(**kwargs))
        return seen[-1]

    monkeypatch.setattr(document_service, "build_document_context", _build)
    return seen


def test_a_turn_brings_a_document_to_its_files_head_first(
    turns: _Turns, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = _behind(turns, monkeypatch)
    contexts = _contexts(monkeypatch)
    turns.turn([])
    assert b"NEWER" in turns.world.bytes_at(ref + ".text.json")
    (document,) = contexts[0].whole_inject_docs
    assert "NEWER" in document.model_dump_json()


@pytest.mark.parametrize("how", ["slow", "broken"])
def test_a_repair_that_does_not_work_out_never_holds_the_turn(
    turns: _Turns, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    import asyncio

    _behind(turns, monkeypatch)
    contexts = _contexts(monkeypatch)
    started: list[int] = []

    async def _repair(*_: Any, **__: Any) -> None:  # noqa: ANN401
        started.append(1)
        if how == "broken":
            raise OSError(errno.ENOSPC, "full")
        await asyncio.sleep(3600)

    monkeypatch.setattr(turn_documents, "REPAIR_WAIT_SECONDS", 0.05)
    monkeypatch.setattr("persona_api.services.file_edit_service.FileEditService._reparse", _repair)
    turns.turn([])
    assert started == [1]
    assert "OLD" in contexts[0].whole_inject_docs[0].model_dump_json()


# ----- which file a name means ----------------------------------------------------------------


def test_a_name_means_the_file_made_in_the_same_conversation(turns: _Turns) -> None:
    first = turns.conv
    turns.turn([_write("a/notes.md", "# Notes\n")])
    turns.conv = _new_conversation(turns)
    turns.turn([_write("b/notes.md", "# Notes\n")])
    turns.conv = first
    seen = turns.turn([_append("a/notes.md", "mine\n")])
    assert seen["file_edit"].startswith("Saved"), seen["file_edit"]
    heads = {row["conversation_id"]: row["head_version"] for row in turns.world.rows()}
    assert heads[first] == 2
    assert sorted(heads.values()) == [1, 2]


def test_a_name_finds_the_newer_file_after_the_older_was_edited(turns: _Turns) -> None:
    turns.turn([_write("report.md", "FIRST\n"), ("file_inspect", {"file": "report.md"})])
    (older,) = turns.world.rows()
    turns.turn([_write("report.md", "SECOND\n")])
    turns.world.edit(older["id"], _edit("md", {"op": "append_text", "text": "the user's\n"}))
    seen = turns.turn([_append("report.md", "more\n")])
    assert seen["file_edit"].startswith("Saved"), seen["file_edit"]
    rows = turns.world.rows()
    assert len(rows) == 2  # no third copy
    (newer,) = [row for row in rows if row["id"] != older["id"]]
    data = turns.world.bytes_at(newer["versions"][1]["workspace_path"])
    assert data.replace(b"\r\n", b"\n") == b"SECOND\nmore\n"


# ----- a delete takes only the file it was asked for ----------------------------------------


def test_the_users_own_file_with_the_same_content_stays(turns: _Turns) -> None:
    """A file from before versions that no row names: its F5 sidecar says it is somebody's."""
    turns.turn([_write("copy/notes.md", "same\n")])
    own = _at(turns, "uploads/notes.md")
    own.write_bytes(_at(turns, "copy/notes.md").read_bytes())
    sidecar = own.with_name(own.name + ".f5.json")
    sidecar.write_text(json.dumps({"source": "upload", "created_at": "2026-01-01T00:00:00Z"}))
    (row,) = turns.world.rows()
    _delete(turns, row["versions"][0]["workspace_path"])
    assert own.is_file()
    assert sidecar.is_file()
    assert not _at(turns, "copy/notes.md").exists()


def test_a_name_another_conversation_still_uses_stays(turns: _Turns) -> None:
    turns.turn([_write("notes.md", "# Notes\n"), ("file_inspect", {"file": "notes.md"})])
    first = turns.conv
    turns.conv = _new_conversation(turns)
    turns.turn([_write("notes.md", "# Notes\n")])
    assert len(turns.world.rows()) == 2
    ref = turns.world.rows()[0]["versions"][0]["workspace_path"]
    r = turns.world.client.delete(
        f"/v1/personas/{turns.pid}/artifacts/{ref}", params={"conversation_id": first}
    )
    assert r.status_code == 204, r.text
    assert len(turns.world.rows()) == 1
    assert _at(turns, "notes.md").is_file()
