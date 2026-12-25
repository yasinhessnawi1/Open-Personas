"""Spec FV0 T9b: the Files list and every delete path, through the real routes on Postgres.

The hosted app runs on Postgres as the app role under RLS, with the real document worker,
the real store and the local storage backend. Each test drives the real routes, then reads
the rows (as the superuser) and the bytes (on disk) as they really are.

- The Files list shows each file once, at its head: an uploaded document once (its working
  copy, never its version under ``files/``), a file after an edit only at its head, and a
  file from before FV0 (no row) once. Persona-scoped and conversation-scoped alike.
- Deleting a file deletes it whole: rows, then the bytes no other file references. Shared
  bytes stay until the last file that names them goes.
- The artifact, document, conversation and persona deletes each take their files.
"""

# ruff: noqa: PLC0415 - imports local to fixtures and helpers.
from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.middleware.rls_context import make_rls_engine
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_A, _B = "u_files_a", "u_files_b"
_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Astrid\n"
    "  role: assistant\n"
    "  background: Helps.\n"
    "  language_default: en\n"
    "  constraints: []\n"
)
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae"
    "426082"
)


class _World:
    def __init__(self, client: TestClient, su: Engine, workspace: Path) -> None:
        self.client, self.su, self.workspace = client, su, workspace

    def auth(self, user: str = _A) -> dict[str, str]:
        return {"Authorization": f"Bearer {user}"}

    def persona(self, user: str = _A) -> str:
        r = self.client.post("/v1/personas", json={"yaml": _YAML}, headers=self.auth(user))
        assert r.status_code == 201, r.text
        return str(r.json()["id"])

    def conversation(self, pid: str, user: str = _A) -> str:
        r = self.client.post(
            f"/v1/personas/{pid}/conversations", json={"title": ""}, headers=self.auth(user)
        )
        assert r.status_code == 201, r.text
        return str(r.json()["id"])

    def upload(self, pid: str, name: str, body: bytes, media: str, **data: str) -> dict[str, Any]:
        r = self.client.post(
            f"/v1/personas/{pid}/uploads",
            files={"file": (name, body, media)},
            data=data,
            headers=self.auth(),
        )
        assert r.status_code == 201, r.text
        return dict(r.json())

    def listed(self, pid: str, conversation_id: str | None = None) -> list[str]:
        params = {"limit": "200"}
        if conversation_id is not None:
            params["conversation_id"] = conversation_id
        r = self.client.get(f"/v1/personas/{pid}/artifacts", params=params, headers=self.auth())
        assert r.status_code == 200, r.text
        return sorted(item["ref"] for item in r.json()["items"])

    def files(self) -> list[dict[str, Any]]:
        with self.su.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT f.id, f.conversation_id, f.origin, f.document_ref, "
                        "array_agg(v.workspace_path ORDER BY v.version) AS paths "
                        "FROM files f JOIN file_versions v ON v.file_id = f.id "
                        "WHERE f.owner_id = :o GROUP BY f.id ORDER BY f.created_at"
                    ),
                    {"o": _A},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def on_disk(self, pid: str, relative: str) -> bool:
        return (self.workspace / _A / pid / relative).exists()

    def registrar(self, pid: str) -> Any:  # noqa: ANN401
        from persona_api.services.file_registry import FileRegistrar

        return FileRegistrar(
            rls_engine=self.client.app.state.rls_engine,  # type: ignore[attr-defined]
            file_storage=self.client.app.state.file_storage,  # type: ignore[attr-defined]
            owner_id=_A,
            persona_id=pid,
        )


@pytest.fixture
def world(
    migrated_engine: Engine,  # noqa: ARG001 - the schema and grants
    embedder: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_World]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    from persona_api.services import persona_service

    monkeypatch.setattr(persona_service, "default_embedder", lambda *_a, **_k: embedder)
    workspace = tmp_path / "workspace"
    app = create_app(
        APIConfig(
            app_database_url=app_url, audit_root=str(tmp_path / "audit"), workspace_root=workspace
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    with TestClient(app) as client:
        app.state.verify_token = _verify
        app.state.embedder = embedder
        if hasattr(app.state, "tier_registry"):
            app.state.tier_registry = None
        su = make_rls_engine(os.environ["DATABASE_URL"])
        with su.begin() as conn:
            for user in (_A, _B):
                conn.execute(
                    text("INSERT INTO users (id, email) VALUES (:i, :e) ON CONFLICT DO NOTHING"),
                    {"i": user, "e": f"{user}@x.test"},
                )
        yield _World(client, su, workspace)
        with su.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id IN (:a, :b)"), {"a": _A, "b": _B})
        su.dispose()


# ----- the Files list ---------------------------------------------------------------------


def test_an_uploaded_document_is_listed_once(world: _World) -> None:
    """The interim double listing of T9a is gone: the working copy, never files/."""
    pid = world.persona()
    conv = world.conversation(pid)
    world.upload(pid, "lease.txt", b"twelve months\n", "text/plain", conversation_id=conv)
    (row,) = world.files()
    persona_list, conversation_list = world.listed(pid), world.listed(pid, conv)
    assert row["paths"][0] not in persona_list  # its version under files/
    documents = [ref for ref in persona_list if ref.startswith(f"conversations/{conv}/")]
    assert len(documents) == 1
    assert conversation_list == documents


def test_a_file_after_an_edit_is_listed_only_at_its_head(world: _World) -> None:
    from persona.files.model import VersionContent
    from persona_api.services.artifact_metadata import WorkspaceArtifactMetadata, utcnow
    from persona_api.services.artifact_storage import artifact_key, write_sidecar

    pid = world.persona()
    first = world.upload(pid, "brief.csv", b"a,b\n1,2\n", "text/csv", scope="task")
    (row,) = world.files()
    registrar = world.registrar(pid)
    # A second version, as T10's edit will make it: its bytes and its sidecar.
    content: VersionContent = registrar.put_version(b"a,b\n1,3\n", "brief.csv")
    write_sidecar(
        world.client.app.state.file_storage,  # type: ignore[attr-defined]
        artifact_key(_A, pid, content.workspace_path),
        WorkspaceArtifactMetadata(
            source="generated",
            type="data",
            producing_spec="12",
            conversation_id=None,
            created_at=utcnow(),
            original_name="brief.csv",
        ),
    )
    registrar.store.append_version(
        row["id"], base_version=1, content=content, source="user", actor=_A
    )
    listed = world.listed(pid)
    assert content.workspace_path in listed
    assert first["workspace_path"] not in listed  # version 1 is history, not a file


def test_a_path_that_is_one_files_history_and_anothers_head_is_listed(world: _World) -> None:
    """Content addressing: file A's version 1 and file B's head are the same bytes, so the
    same path. A's history must not hide B."""
    from persona_api.services.artifact_metadata import WorkspaceArtifactMetadata, utcnow
    from persona_api.services.artifact_storage import artifact_key, write_sidecar

    pid = world.persona()
    shared = world.upload(pid, "brief.csv", b"a,b\n1,2\n", "text/csv", scope="task")
    (a,) = world.files()
    registrar = world.registrar(pid)
    content = registrar.put_version(b"a,b\n1,3\n", "brief.csv")
    write_sidecar(
        world.client.app.state.file_storage,  # type: ignore[attr-defined]
        artifact_key(_A, pid, content.workspace_path),
        WorkspaceArtifactMetadata(
            source="generated",
            type="data",
            producing_spec="12",
            conversation_id=None,
            created_at=utcnow(),
            original_name="brief.csv",
        ),
    )
    registrar.store.append_version(
        a["id"], base_version=1, content=content, source="user", actor=_A
    )
    world.upload(pid, "copy.csv", b"a,b\n1,2\n", "text/csv", scope="task")  # file B
    assert len(world.files()) == 2
    assert world.listed(pid) == sorted([shared["workspace_path"], content.workspace_path])


def test_a_file_from_before_fv0_is_listed_once(world: _World) -> None:
    from persona_api.services.artifact_storage import artifact_key

    pid = world.persona()
    world.client.app.state.file_storage.put(  # type: ignore[attr-defined]
        artifact_key(_A, pid, "uploads/report.docx"), b"legacy"
    )
    assert world.listed(pid) == ["uploads/report.docx"]
    assert world.files() == []


def test_two_files_sharing_bytes_are_both_listed_once(world: _World) -> None:
    """Content addressing: one path, two files; the head of a file is never hidden."""
    pid = world.persona()
    world.upload(pid, "dot.png", _PNG, "image/png")
    world.upload(pid, "same.png", _PNG, "image/png")
    assert len(world.files()) == 2
    assert world.listed(pid) == [world.files()[0]["paths"][0]]


# ----- delete: an artifact ------------------------------------------------------------------


def test_deleting_a_file_keeps_bytes_another_file_still_names(world: _World) -> None:
    pid = world.persona()
    ref = world.upload(pid, "dot.png", _PNG, "image/png")["workspace_path"]
    world.upload(pid, "same.png", _PNG, "image/png")
    first, second = world.files()
    r = world.client.delete(f"/v1/personas/{pid}/artifacts/{ref}", headers=world.auth())
    assert r.status_code == 204, r.text
    # The most recently created file named by the ref goes; the bytes stay for the other.
    assert [f["id"] for f in world.files()] == [first["id"]]
    assert world.on_disk(pid, ref)
    r = world.client.delete(f"/v1/personas/{pid}/artifacts/{ref}", headers=world.auth())
    assert r.status_code == 204, r.text
    assert world.files() == []
    assert not world.on_disk(pid, ref)
    assert not world.on_disk(pid, ref + ".f5.json")
    assert second["id"] != first["id"]


def test_deleting_a_document_version_as_an_artifact_is_refused(world: _World) -> None:
    pid = world.persona()
    conv = world.conversation(pid)
    world.upload(pid, "lease.txt", b"twelve months\n", "text/plain", conversation_id=conv)
    (row,) = world.files()
    r = world.client.delete(f"/v1/personas/{pid}/artifacts/{row['paths'][0]}", headers=world.auth())
    assert r.status_code == 409
    assert len(world.files()) == 1


def test_an_artifact_no_file_names_is_deleted_as_before(world: _World) -> None:
    from persona_api.services.artifact_storage import artifact_key

    pid = world.persona()
    world.client.app.state.file_storage.put(  # type: ignore[attr-defined]
        artifact_key(_A, pid, "uploads/report.docx"), b"legacy"
    )
    r = world.client.delete(
        f"/v1/personas/{pid}/artifacts/uploads/report.docx", headers=world.auth()
    )
    assert r.status_code == 204, r.text
    assert not world.on_disk(pid, "uploads/report.docx")


# ----- delete: a document, a conversation, a persona -------------------------------------


def test_deleting_a_document_deletes_its_file(world: _World) -> None:
    pid = world.persona()
    conv = world.conversation(pid)
    ref = world.upload(pid, "lease.txt", b"twelve months\n", "text/plain", conversation_id=conv)
    (row,) = world.files()
    r = world.client.delete(
        f"/v1/conversations/{conv}/documents/{ref['doc_ref']}", headers=world.auth()
    )
    assert r.status_code == 204, r.text
    assert world.files() == []
    assert not world.on_disk(pid, row["paths"][0])


def test_deleting_a_conversation_takes_its_documents_files_and_keeps_produced_ones(
    world: _World,
) -> None:
    """Every document's file, uploaded or made for it, goes before the conversation row;
    a produced file without a doc ref stays, without a home (D-FV0-04)."""
    pid = world.persona()
    conv = world.conversation(pid)
    world.upload(pid, "lease.txt", b"twelve months\n", "text/plain", conversation_id=conv)
    registrar = world.registrar(pid)
    made = registrar.register_new(
        b"%PDF-made",
        name="Plan.pdf",
        origin="produced",
        source="system",
        actor="file_extract",
        conversation_id=conv,
        document_ref="plan-1a2b3c4d",
    )
    kept = registrar.register_new(
        b"kept bytes",
        name="notes.md",
        origin="produced",
        source="persona_self",
        actor=pid,
        conversation_id=conv,
    )
    r = world.client.delete(f"/v1/conversations/{conv}", headers=world.auth())
    assert r.status_code == 204, r.text
    rows = world.files()
    assert [(f["id"], f["conversation_id"]) for f in rows] == [(kept.file.file_id, None)]
    assert not world.on_disk(pid, made.version.workspace_path)
    assert world.on_disk(pid, kept.version.workspace_path)


def test_deleting_a_persona_takes_every_file_and_its_bytes(world: _World) -> None:
    """Through the storage backend, not only by removing the local tree: on S3 that
    removal reaches nothing, and the row cascade alone would leave every version."""
    pid = world.persona()
    conv = world.conversation(pid)
    world.upload(pid, "lease.txt", b"twelve months\n", "text/plain", conversation_id=conv)
    world.upload(pid, "dot.png", _PNG, "image/png")
    paths = [p for f in world.files() for p in f["paths"]]
    storage = world.client.app.state.file_storage  # type: ignore[attr-defined]
    deleted: list[str] = []
    real_delete = storage.delete_prefix

    def _recording(prefix: str) -> int:
        deleted.append(prefix)
        return int(real_delete(prefix))

    object.__setattr__(storage, "delete_prefix", _recording)
    try:
        r = world.client.delete(f"/v1/personas/{pid}", headers=world.auth())
    finally:
        object.__delattr__(storage, "delete_prefix")
    # Accepted, then erased in the background, which the test client waits for (R9-284).
    assert r.status_code == 202, r.text
    assert world.files() == []
    assert paths
    assert f"{_A}/{pid}" in deleted
    assert not any(world.on_disk(pid, p) for p in paths)


def test_another_owner_cannot_delete_or_list_these_files(world: _World) -> None:
    pid = world.persona()
    ref = world.upload(pid, "dot.png", _PNG, "image/png")["workspace_path"]
    r = world.client.delete(f"/v1/personas/{pid}/artifacts/{ref}", headers=world.auth(_B))
    assert r.status_code == 404
    r = world.client.get(f"/v1/personas/{pid}/artifacts", headers=world.auth(_B))
    assert r.status_code == 404
    assert len(world.files()) == 1
