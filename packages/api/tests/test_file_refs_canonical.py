"""Review B, B-H3 and B-M1: one spelling per ref; lazy registration records what cannot change.

Through a community app's real routes:

- Another spelling of a version's path is refused by the artifact delete, the serve route
  and resolve (404 ``non_canonical_ref``), so it never deletes bytes a version names; the
  rows, the bytes and a rollback all stay sound, for one file and for bytes two files
  share. A by-name artifact no file names is still deleted, through the path's lock.
- Lazy registration copies a by-name path's bytes into ``files/<hash>/<name>``, so the
  path changing later never changes version 1; a content-addressed ``uploads/`` path whose
  bytes match its name is recorded in place, one whose bytes do not is copied; the staged
  document mirror never registers (422 ``staged_copy``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from persona.files.paths import NonCanonicalRefError
from persona_api.services import chat_service, file_lifecycle
from persona_api.services.file_registry import FileRegistrar, content_hash, version_path
from test_file_edit_service import _app, _World

if TYPE_CHECKING:
    from collections.abc import Iterator, MutableMapping

    from persona.stores.embedder import Embedder

_SPELLINGS = [
    "files//{h}/{n}",
    "files/{h}//{n}",
    "files/%2E/{h}/{n}",
    "files/%252E/{h}/{n}",  # decoded once by the server: a literal %2E reaches the ref
    "files/{h}%252F{n}",
    "files/./{h}/{n}",
    "files/x/../{h}/{n}",
    "files/{h}/{n}/",
]


def _raw(world: _World, method: str, path: str) -> tuple[int, Any]:
    """``method`` on ``path`` exactly as written: an HTTP client folds ``./`` and ``x/../``
    away before sending, a raw request (``curl --path-as-is``) does not, and the server
    takes the path as it arrives."""
    sent: list[MutableMapping[str, Any]] = []

    async def _call() -> None:
        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: MutableMapping[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": unquote(path),
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"testserver")],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": world.client.app_state.copy(),
            "extensions": {},
        }
        await world.client.app(scope, receive, send)

    assert world.client.portal is not None
    world.client.portal.call(_call)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(body) if body else None


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


def _edited_document(world: _World) -> tuple[str, str]:
    """A document edited once: (its file id, version 1's path)."""
    base = f"/v1/personas/{world.pid}/files"
    ref = world.upload("notes.txt", b"v1 text\n", "text/plain")
    file_id = world.client.get(f"{base}/resolve", params={"ref": ref}).json()["file"]["file_id"]
    edited = world.client.post(
        f"{base}/{file_id}/edits",
        json={
            "kind": "txt",
            "base_version": 1,
            "operations": [{"op": "append_text", "text": "v2\n"}],
        },
    )
    assert edited.status_code == 200, edited.text
    return file_id, version_path(b"v1 text\n", "notes.txt")


@pytest.mark.parametrize("spelling", _SPELLINGS)
def test_another_spelling_never_deletes_a_versions_bytes(world: _World, spelling: str) -> None:
    file_id, v1 = _edited_document(world)
    h, n = v1.split("/")[1:]
    url = f"/v1/personas/{world.pid}/artifacts/" + spelling.format(h=h, n=n)

    status, body = _raw(world, "DELETE", url)

    assert status in (404, 405), body  # a trailing "/" routes nowhere
    if status == 404:
        assert body["error"] == "non_canonical_ref", body
    base = f"/v1/personas/{world.pid}/files"
    assert world.client.get(f"{base}/{file_id}/versions/1/content").content == b"v1 text\n"
    rolled = world.client.post(
        f"{base}/{file_id}/rollback", json={"base_version": 2, "to_version": 1}
    )
    assert rolled.status_code == 200, rolled.text
    assert world.rows()[0]["head_version"] == 3


def test_a_mangled_ref_never_removes_bytes_two_files_share(world: _World) -> None:
    registrar = FileRegistrar(
        rls_engine=world.state.rls_engine,
        file_storage=world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
    )
    data = b"shared content bytes\n"
    ids = [
        registrar.register_new(
            data, name="a.txt", origin="produced", source="system", actor="file_extract"
        ).file.file_id
        for _ in range(2)
    ]
    h = version_path(data, "a.txt").split("/")[1]
    for spelling in (f"files//{h}/a.txt", f"files/{h}/./a.txt", f"files/%2e/{h}/a.txt"):
        status, body = _raw(world, "DELETE", f"/v1/personas/{world.pid}/artifacts/{spelling}")
        assert (status, body["error"]) == (404, "non_canonical_ref"), spelling
    for file_id in ids:
        served = world.client.get(f"/v1/personas/{world.pid}/files/{file_id}/versions/1/content")
        assert served.content == data
    assert len(world.rows()) == 2


def test_the_lifecycle_lookup_refuses_another_spelling_itself(world: _World) -> None:
    """The lookup a delete by ref starts from takes only the canonical spelling, whoever
    calls it, so a lookup and the delete after it never use two strings."""
    file_id, _ = _edited_document(world)
    produced = FileRegistrar(
        rls_engine=world.state.rls_engine,
        file_storage=world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
    ).register_new(
        b"made\n", name="m.txt", origin="produced", source="persona_self", actor=world.pid
    )
    made = produced.version.workspace_path
    for spelling in (made.replace("/", "//", 1), f"./{made}", made.replace("/", "/%2e/", 1)):
        with pytest.raises(NonCanonicalRefError):
            file_lifecycle.delete_file_for_ref(
                rls_engine=world.state.rls_engine,
                file_storage=world.state.file_storage,
                owner_id=world.owner,
                persona_id=world.pid,
                ref=spelling,
            )
    assert {row["id"] for row in world.rows()} == {file_id, produced.file.file_id}
    assert world.client.get(f"/v1/personas/{world.pid}/uploads/{made}").content == b"made\n"


def test_serve_and_resolve_refuse_another_spelling(world: _World) -> None:
    _, v1 = _edited_document(world)
    for spelling in (v1.replace("files/", "files//"), "./" + v1, v1.replace("/", "/./", 1)):
        served, body = _raw(world, "GET", f"/v1/personas/{world.pid}/uploads/{spelling}")
        resolved = world.client.get(
            f"/v1/personas/{world.pid}/files/resolve", params={"ref": spelling}
        )
        assert served == resolved.status_code == 404, spelling
        assert body["error"] == resolved.json()["error"] == "non_canonical_ref"
    assert world.client.get(f"/v1/personas/{world.pid}/uploads/{v1}").content == b"v1 text\n"


def test_a_by_name_artifact_no_file_names_is_still_deleted(world: _World) -> None:
    target = world.workspace / world.owner / world.pid / "uploads" / "old.md"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"# old\n")
    Path(f"{target}.f5.json").write_text("{}", encoding="utf-8")
    r = world.client.delete(f"/v1/personas/{world.pid}/artifacts/uploads/old.md")
    assert r.status_code == 204, r.text
    assert not target.exists()
    assert not Path(f"{target}.f5.json").exists()


def test_an_object_no_row_names_is_deleted_by_its_one_spelling(world: _World) -> None:
    """Bytes under files/ that no version names were left by a write or a delete that
    failed. They are listed, so they can be deleted; a case variant of the folder is the
    same folder on a case-insensitive disk, and deletes nothing."""
    orphan = world.workspace / world.owner / world.pid / "files" / ("a" * 32) / "x.txt"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphan\n")
    url = f"/v1/personas/{world.pid}/artifacts"
    r = world.client.delete(f"{url}/Files/{'a' * 32}/x.txt")
    assert r.status_code == 404, r.text
    assert orphan.read_bytes() == b"orphan\n"
    r = world.client.delete(f"{url}/files/{'a' * 32}/x.txt")
    assert r.status_code == 204, r.text
    assert not orphan.exists()


# ----- lazy registration (B-M1) ----------------------------------------------------------


def _resolve(world: _World, ref: str) -> Any:  # noqa: ANN401
    return world.client.get(f"/v1/personas/{world.pid}/files/resolve", params={"ref": ref})


def _put(world: _World, relative: str, data: bytes) -> Path:
    target: Path = world.workspace / world.owner / world.pid / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def test_a_by_name_path_registers_a_copy_whose_version_never_changes(world: _World) -> None:
    target = _put(world, "uploads/report.txt", b"the persona's pre-FV0 report\n")
    r = _resolve(world, "uploads/report.txt")
    assert r.status_code == 200, r.text
    file_id = r.json()["file"]["file_id"]
    (row,) = world.rows()
    v1 = row["versions"][0]
    assert v1["workspace_path"] == version_path(b"the persona's pre-FV0 report\n", "report.txt")
    assert row["origin"] == "uploaded"

    target.write_bytes(b"something else now\n")  # the by-name path changes
    other = _resolve(world, "uploads/report.txt").json()["file"]
    assert other["file_id"] != file_id  # what is there now is a file of its own
    assert other["origin"] == "uploaded"
    content = world.client.get(f"/v1/personas/{world.pid}/files/{file_id}/versions/1/content")
    assert content.content == b"the persona's pre-FV0 report\n"
    assert content_hash(content.content) == v1["content_hash"]

    edited = world.client.post(
        f"/v1/personas/{world.pid}/files/{file_id}/edits",
        json={
            "kind": "txt",
            "base_version": 1,
            "operations": [{"op": "append_text", "text": "x\n"}],
        },
    )
    assert edited.status_code == 200, edited.text


def test_a_by_name_path_is_the_version_it_holds_not_the_head(world: _World) -> None:
    _put(world, "uploads/report.txt", b"a\n")
    file_id = _resolve(world, "uploads/report.txt").json()["file"]["file_id"]
    edited = world.client.post(
        f"/v1/personas/{world.pid}/files/{file_id}/edits",
        json={
            "kind": "txt",
            "base_version": 1,
            "operations": [{"op": "append_text", "text": "x\n"}],
        },
    )
    assert edited.status_code == 200, edited.text
    again = _resolve(world, "uploads/report.txt").json()
    assert again["file"]["file_id"] == file_id
    assert (again["file"]["head_version"], again["version"]) == (2, 1)


def test_a_content_addressed_upload_is_recorded_in_place_only_if_its_bytes_match(
    world: _World,
) -> None:
    good = b"\x89PNG good bytes"
    good_ref = f"uploads/{content_hash(good)}.png"
    _put(world, good_ref, good)
    bad_ref = f"uploads/{'b' * 32}.png"
    _put(world, bad_ref, b"\x89PNG bytes that do not hash to the name")

    assert _resolve(world, good_ref).status_code == 200
    assert _resolve(world, bad_ref).status_code == 200
    paths = {row["legacy_ref"]: row["versions"][0]["workspace_path"] for row in world.rows()}
    assert paths[good_ref] == good_ref  # immutable: its name is its hash
    assert paths[bad_ref] == version_path(
        b"\x89PNG bytes that do not hash to the name", f"{'b' * 32}.png"
    )


def test_the_staged_document_mirror_never_registers(world: _World) -> None:
    world.upload("notes.txt", b"first conversation's notes\n", "text/plain")
    documents = chat_service._resolve_turn_documents(  # noqa: SLF001
        file_storage=world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
        conversation_id=world.conv,
    )
    chat_service._stage_documents_for_file_read(  # noqa: SLF001
        workspace_root=world.workspace,
        owner_id=world.owner,
        persona_id=world.pid,
        documents=documents,
    )
    assert (
        world.workspace / world.owner / world.pid / "uploads" / world.conv / "notes.txt"
    ).is_file()
    rows_before = world.rows()

    r = _resolve(world, f"uploads/{world.conv}/notes.txt")

    assert r.status_code == 422
    assert r.json()["error"] == "staged_copy"
    assert "open or edit the document itself" in r.json()["detail"]
    assert world.rows() == rows_before
