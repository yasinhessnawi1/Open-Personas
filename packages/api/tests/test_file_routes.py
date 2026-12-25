"""Spec FV0 T13: the files routes and the serve check, through a community app's real HTTP.

Every route over the real store, edit service and worker pool; the serve route and a
version's content with the structure check and their headers. Another owner, and the
same routes on Postgres, are in ``integration/test_file_routes_postgres.py``.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.files.limits import MAX_EDIT_BYTES_TEXT, MAX_OPERATIONS
from persona_api.routes.files import MAX_EDIT_BODY_BYTES
from persona_api.services.file_registry import FileRegistrar, version_path
from test_file_edit_service import _app, _World

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.stores.embedder import Embedder

_FIXTURES = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures"
_IMMUTABLE = "private, max-age=31536000, immutable"
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


def _base(world: _World) -> str:
    return f"/v1/personas/{world.pid}/files"


def _append(text: str, base: int) -> dict[str, Any]:
    return {
        "kind": "txt",
        "base_version": base,
        "operations": [{"op": "append_text", "text": text}],
    }


def _registrar(world: _World) -> FileRegistrar:
    return FileRegistrar(
        rls_engine=world.state.rls_engine,
        file_storage=world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
    )


# ----- resolve -------------------------------------------------------------------------------


def test_resolve_names_the_version_a_ref_is_and_the_head(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    first = world.client.get(f"{_base(world)}/resolve", params={"ref": ref})
    assert first.status_code == 200, first.text
    file_id = first.json()["file"]["file_id"]
    v1_path = version_path(b"a\n", "notes.txt")
    edited = world.client.post(f"{_base(world)}/{file_id}/edits", json=_append("b\n", 1))
    assert edited.status_code == 200, edited.text

    old = world.client.get(f"{_base(world)}/resolve", params={"ref": v1_path}).json()
    working = world.client.get(f"{_base(world)}/resolve", params={"ref": ref}).json()
    assert (old["version"], old["file"]["head_version"]) == (1, 2)  # a newer one exists
    assert working["version"] == 2  # the working copy is the head


def test_resolve_registers_a_file_from_before_fv0_once_as_a_copy(world: _World) -> None:
    legacy = world.workspace / world.owner / world.pid / "uploads" / "report.txt"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"old\n")

    first = world.client.get(f"{_base(world)}/resolve", params={"ref": "uploads/report.txt"})
    again = world.client.get(f"{_base(world)}/resolve", params={"ref": "uploads/report.txt"})
    other_spelling = world.client.get(
        f"{_base(world)}/resolve", params={"ref": "uploads/./report.txt"}
    )

    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert first.json()["version"] == 1
    # Review B, B-H3: another spelling is refused, never normalised to the same file.
    assert other_spelling.status_code == 404
    assert other_spelling.json()["error"] == "non_canonical_ref"
    (row,) = world.rows()
    assert (row["legacy_ref"], row["head_version"], row["origin"]) == (
        "uploads/report.txt",
        1,
        "uploaded",
    )
    # Review B, B-M1: version 1 is a copy, so the by-name path changing later never
    # changes it.
    assert row["versions"][0]["workspace_path"] == version_path(b"old\n", "report.txt")
    legacy.write_bytes(b"changed later\n")
    file_id = first.json()["file"]["file_id"]
    assert world.client.get(f"{_base(world)}/{file_id}/versions/1/content").content == b"old\n"


def test_a_shared_path_resolves_uploaded_then_by_the_conversation_then_the_most_recent(
    world: _World,
) -> None:
    """D-FV0-23, amended by Review B's second pass (C-3): a path two system producers share
    resolves by the conversation, then the most recent; once a user's upload shares it,
    the upload, whatever the conversation, so a user's ref never names a made file."""
    other = world.client.post(f"/v1/personas/{world.pid}/conversations", json={"title": ""}).json()[
        "id"
    ]
    registrar = _registrar(world)
    data = b"same bytes\n"

    def _make(conversation: str) -> str:
        return registrar.register_new(
            data,
            name="shared.txt",
            origin="produced",
            source="system",
            actor="file_extract",
            conversation_id=conversation,
        ).file.file_id

    older, newer = _make(world.conv), _make(other)
    path = version_path(data, "shared.txt")

    def _resolved(**params: str) -> str:
        r = world.client.get(f"{_base(world)}/resolve", params={"ref": path, **params})
        assert r.status_code == 200, r.text
        return str(r.json()["file"]["file_id"])

    assert _resolved(conversation_id=world.conv) == older  # the home conversation
    assert _resolved() == newer  # else the most recent
    assert _resolved(conversation_id="conv_elsewhere") == newer

    uploaded = registrar.register_new(
        data, name="shared.txt", origin="uploaded", source="user", actor=world.owner
    ).file.file_id
    newest = _make(world.conv)
    for params in ({}, {"conversation_id": world.conv}, {"conversation_id": other}):
        assert _resolved(**params) == uploaded, params  # the upload first, always
    assert newest != uploaded


def test_refs_that_are_no_file_are_not_found(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    for wrong in (ref + ".meta.json", "files/" + "0" * 32 + "/x.txt", "uploads/none.txt"):
        r = world.client.get(f"{_base(world)}/resolve", params={"ref": wrong})
        assert r.status_code == 404, wrong
    assert len(world.rows()) == 1


# ----- the model, versions and content -------------------------------------------------------


def test_the_file_its_versions_and_each_versions_content(world: _World) -> None:
    file_id = world.produce("notes.txt", b"a\n")
    world.client.post(f"{_base(world)}/{file_id}/edits", json=_append("b\n", 1))

    detail = world.client.get(f"{_base(world)}/{file_id}").json()
    assert (detail["file"]["head_version"], detail["head"]["version"]) == (2, 2)
    versions = world.client.get(f"{_base(world)}/{file_id}/versions").json()
    assert [v["version"] for v in versions["versions"]] == [1, 2]

    first = world.client.get(f"{_base(world)}/{file_id}/versions/1/content")
    second = world.client.get(f"{_base(world)}/{file_id}/versions/2/content")
    assert (first.content, second.content) == (b"a\n", b"a\nb\n")
    for response in (first, second):
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == _IMMUTABLE  # files/<hash>/<name>
        assert response.headers["content-type"].startswith("text/plain")
    assert world.client.get(f"{_base(world)}/{file_id}/versions/3/content").status_code == 404


def test_a_path_that_is_not_a_file_id_is_not_found(world: _World) -> None:
    world.upload("notes.txt", b"a\n", "text/plain")
    for wrong in ("notes.txt", "not-a-uuid", "00000000-0000-0000-0000-000000000000"):
        assert world.client.get(f"{_base(world)}/{wrong}").status_code == 404
        assert (
            world.client.post(f"{_base(world)}/{wrong}/edits", json=_append("x", 1)).status_code
            == 404
        )


# ----- edits and rollback ---------------------------------------------------------------------


def test_an_edit_and_a_rollback_over_http_with_a_stale_base(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    file_id = world.client.get(f"{_base(world)}/resolve", params={"ref": ref}).json()["file"][
        "file_id"
    ]

    edited = world.client.post(f"{_base(world)}/{file_id}/edits", json=_append("b\n", 1))
    assert edited.status_code == 200, edited.text
    assert (edited.json()["changed"], edited.json()["version"]["version"]) == (True, 2)
    assert world.bytes_at(ref) == b"a\nb\n"
    assert [a[1] for a in world.audit()] == ["file.edit"]

    stale = world.client.post(f"{_base(world)}/{file_id}/edits", json=_append("c\n", 1))
    assert stale.status_code == 409
    assert stale.json()["detail"]["error"] == "stale_file_version"
    assert stale.json()["detail"]["context"]["head_version"] == "2"

    back = world.client.post(
        f"{_base(world)}/{file_id}/rollback", json={"base_version": 2, "to_version": 1}
    )
    assert back.status_code == 200, back.text
    assert back.json()["version"]["restored_from"] == 1
    assert world.bytes_at(ref) == b"a\n"
    stale_back = world.client.post(
        f"{_base(world)}/{file_id}/rollback", json={"base_version": 2, "to_version": 1}
    )
    assert stale_back.status_code == 409
    assert stale_back.json()["detail"]["context"]["head_version"] == "3"


def test_the_users_own_edit_of_an_upload_needs_no_grant(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    file_id = world.client.get(f"{_base(world)}/resolve", params={"ref": ref}).json()["file"][
        "file_id"
    ]
    r = world.client.post(f"{_base(world)}/{file_id}/edits", json=_append("b\n", 1))
    assert r.status_code == 200, r.text


def test_an_edit_that_makes_a_document_too_long_changes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upload of the new text would be refused too, so the document keeps its version."""
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    file_id = world.client.get(f"{_base(world)}/resolve", params={"ref": ref}).json()["file"][
        "file_id"
    ]
    stored = {p: p.read_bytes() for p in world.workspace.rglob("*") if p.is_file()}
    monkeypatch.setattr("persona.documents.ingest.MAX_DOCUMENT_TOKENS", 20)

    r = world.client.post(f"{_base(world)}/{file_id}/edits", json=_append("word " * 100, 1))

    assert r.status_code == 422, r.text
    assert "document_too_long" in r.text
    assert {p: p.read_bytes() for p in world.workspace.rglob("*") if p.is_file()} == stored
    assert [row["head_version"] for row in world.rows()] == [1]
    small = world.client.post(f"{_base(world)}/{file_id}/edits", json=_append("b\n", 1))
    assert small.status_code == 200, small.text


def test_the_contracts_refusals_answer_with_their_status_sentence_and_reason(
    world: _World,
) -> None:
    csv_id = world.produce("ledger.csv", b"a,b\r\n1,2\r\n")
    unsafe = {
        "kind": "csv",
        "base_version": 1,
        "operations": [{"op": "set_cell", "row": 2, "column": 1, "value": "=1+1"}],
    }
    refused = world.client.post(f"{_base(world)}/{csv_id}/edits", json=unsafe)
    assert refused.status_code == 422
    body = refused.json()["detail"]
    assert (body["error"], body["context"]["reason"]) == (
        "unsupported_file_operation",
        "formula_injection",
    )
    assert body["detail"]  # the contract's sentence

    big_id = world.produce("big.txt", b"x" * (MAX_EDIT_BYTES_TEXT + 1))
    too_large = world.client.post(f"{_base(world)}/{big_id}/edits", json=_append("y", 1))
    assert too_large.status_code == 413
    assert too_large.json()["detail"]["error"] == "file_too_large"

    other_kind = world.client.post(f"{_base(world)}/{csv_id}/edits", json=_append("y", 1))
    assert other_kind.status_code == 422
    assert other_kind.json()["detail"]["context"]["reason"] == "unknown_operation"


def test_an_oversize_edit_body_is_refused(world: _World) -> None:
    file_id = world.produce("notes.txt", b"a\n")
    declared = world.client.post(
        f"{_base(world)}/{file_id}/edits",
        content=b"{}",
        headers={
            "content-type": "application/json",
            "content-length": str(MAX_EDIT_BODY_BYTES + 1),
        },
    )
    assert declared.status_code == 413
    assert declared.json()["detail"]["error"] == "edit_too_large"

    def _chunks() -> Iterator[bytes]:  # no Content-Length: counted as it arrives
        yield b'{"kind": "txt", "base_version": 1, "operations": [{"op": "append_text", "text": "'
        for _ in range(MAX_EDIT_BODY_BYTES // (1024 * 1024) + 1):
            yield b"x" * (1024 * 1024)
        yield b'"}]}'

    streamed = world.client.post(
        f"{_base(world)}/{file_id}/edits",
        content=_chunks(),
        headers={"content-type": "application/json"},
    )
    assert streamed.status_code == 413
    too_many = {
        "kind": "txt",
        "base_version": 1,
        "operations": [{"op": "append_text", "text": "x"}] * (MAX_OPERATIONS + 1),
    }
    assert world.client.post(f"{_base(world)}/{file_id}/edits", json=too_many).status_code == 422
    (row,) = world.rows()
    assert row["head_version"] == 1


# ----- serving --------------------------------------------------------------------------------


def _put(world: _World, relative: str, data: bytes) -> None:
    target = world.workspace / world.owner / world.pid / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _hostile_docx() -> bytes:
    genuine = (_FIXTURES / "docx" / "libreoffice_plain.docx").read_bytes()
    return b"<html><script>alert(1)</script>" + genuine  # data before the archive


def _no_content_types() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w/>")
    return buffer.getvalue()


@pytest.mark.parametrize("data", [_hostile_docx(), _no_content_types()], ids=["prefix", "parts"])
def test_a_hostile_office_file_is_refused_and_no_byte_is_sent(world: _World, data: bytes) -> None:
    _put(world, "uploads/evil.docx", data)
    r = world.client.get(f"/v1/personas/{world.pid}/uploads/uploads/evil.docx")
    assert r.status_code == 422
    body = r.json()["detail"]
    assert body["error"] == "unsafe_document"
    assert "not a well-formed docx file" in body["detail"]
    assert b"<script>" not in r.content


def test_a_genuine_office_file_is_served_as_an_attachment(world: _World) -> None:
    genuine = (_FIXTURES / "docx" / "libreoffice_plain.docx").read_bytes()
    _put(world, "uploads/report.docx", genuine)
    r = world.client.get(f"/v1/personas/{world.pid}/uploads/uploads/report.docx")
    assert r.status_code == 200
    assert r.content == genuine
    assert r.headers["content-type"] == _DOCX
    assert r.headers["content-disposition"].startswith('attachment; filename="report.docx"')
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "cache-control" not in r.headers  # a by-name legacy ref keeps no cache promise
    protected = (_FIXTURES / "docx" / "libreoffice_password.docx").read_bytes()
    _put(world, "uploads/locked.docx", protected)
    locked = world.client.get(f"/v1/personas/{world.pid}/uploads/uploads/locked.docx")
    assert (locked.status_code, locked.content) == (200, protected)  # no zip to check


def test_a_versions_office_content_takes_the_same_check(world: _World) -> None:
    hostile_id = world.produce("evil.docx", _hostile_docx())
    genuine = (_FIXTURES / "docx" / "libreoffice_plain.docx").read_bytes()
    genuine_id = world.produce("fine.docx", genuine)
    refused = world.client.get(f"{_base(world)}/{hostile_id}/versions/1/content")
    served = world.client.get(f"{_base(world)}/{genuine_id}/versions/1/content")
    assert refused.status_code == 422
    assert (served.status_code, served.content) == (200, genuine)
    assert served.headers["cache-control"] == _IMMUTABLE
    assert served.headers["content-disposition"].startswith('attachment; filename="fine.docx"')


def test_legacy_upload_refs_keep_their_headers(world: _World) -> None:
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
        "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae426082"
    )
    hashed = "uploads/" + "a" * 32 + ".png"
    _put(world, hashed, png)
    _put(world, "uploads/notes.md", b"# hi\n")
    image = world.client.get(f"/v1/personas/{world.pid}/uploads/{hashed}")
    note = world.client.get(f"/v1/personas/{world.pid}/uploads/uploads/notes.md")
    assert image.headers["cache-control"] == _IMMUTABLE
    assert "cache-control" not in note.headers
    assert (
        image.headers["x-content-type-options"]
        == note.headers["x-content-type-options"]
        == ("nosniff")
    )
    assert "content-disposition" not in image.headers
    # Only files/<32 hex>/<name> is a version path; other nested refs promise nothing.
    for nested in ("files/not-a-hash/notes.md", "uploads/sub/notes.md"):
        _put(world, nested, b"# hi\n")
        served = world.client.get(f"/v1/personas/{world.pid}/uploads/{nested}")
        assert served.status_code == 200, nested
        assert "cache-control" not in served.headers, nested
