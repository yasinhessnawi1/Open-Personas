"""Spec FV0 T13: the files routes on Postgres, as the app role under RLS, over real HTTP.

- Another owner gets 404 on every route, the same answer as for a persona that does not
  exist: the pre-flight refuses before any file is looked at.
- The shared-ref rule, one case per step; lazy registration through resolve.
- An edit and a rollback, with a stale base answering 409 with the head.
- A version's content with the serve route's headers.
"""

# ruff: noqa: PLC0415 - imports local to fixtures.
from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.middleware.rls_context import make_rls_engine
from persona_api.services.file_registry import FileRegistrar, version_path
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_A, _B = "u_routes_a", "u_routes_b"
_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Astrid\n"
    "  role: assistant\n"
    "  background: Helps.\n"
    "  language_default: en\n"
    "  constraints: []\n"
)
_IMMUTABLE = "private, max-age=31536000, immutable"


def _auth(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user}"}


class _World:
    def __init__(self, client: TestClient, workspace: Path) -> None:
        self.client, self.workspace = client, workspace
        self.state: Any = client.app.state  # type: ignore[attr-defined]
        self.pid = str(
            client.post("/v1/personas", json={"yaml": _YAML}, headers=_auth(_A)).json()["id"]
        )
        self.conv = self.conversation()
        self.base = f"/v1/personas/{self.pid}/files"

    def conversation(self) -> str:
        return str(
            self.client.post(
                f"/v1/personas/{self.pid}/conversations", json={"title": ""}, headers=_auth(_A)
            ).json()["id"]
        )

    def upload(self, name: str, body: bytes) -> str:
        r = self.client.post(
            f"/v1/personas/{self.pid}/uploads",
            files={"file": (name, body, "text/plain")},
            data={"conversation_id": self.conv},
            headers=_auth(_A),
        )
        assert r.status_code == 201, r.text
        return f"conversations/{self.conv}/documents/{r.json()['doc_ref']}.txt"

    def produce(
        self,
        data: bytes,
        name: str,
        conversation: str | None = None,
        *,
        origin: str = "produced",
    ) -> str:
        """A file a system producer made (two may share a path; a persona's own write
        may not, Review B second pass C-3), or with ``origin='uploaded'`` a user's."""
        return (
            FileRegistrar(
                rls_engine=self.state.rls_engine,
                file_storage=self.state.file_storage,
                owner_id=_A,
                persona_id=self.pid,
            )
            .register_new(
                data,
                name=name,
                origin=origin,  # type: ignore[arg-type]
                source="system" if origin == "produced" else "user",
                actor="file_extract" if origin == "produced" else _A,
                conversation_id=conversation,
            )
            .file.file_id
        )

    def get(self, path: str, user: str = _A, **params: str) -> Any:  # noqa: ANN401
        return self.client.get(path, params=params, headers=_auth(user))

    def post(self, path: str, body: dict[str, Any], user: str = _A) -> Any:  # noqa: ANN401
        return self.client.post(path, json=body, headers=_auth(user))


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
        yield _World(client, workspace)
        with su.begin() as conn:
            conn.execute(
                text("DELETE FROM audit_log WHERE user_id IN (:a, :b)"), {"a": _A, "b": _B}
            )
            conn.execute(text("DELETE FROM users WHERE id IN (:a, :b)"), {"a": _A, "b": _B})
        su.dispose()


def _append(text_: str, base: int) -> dict[str, Any]:
    return {
        "kind": "txt",
        "base_version": base,
        "operations": [{"op": "append_text", "text": text_}],
    }


def test_another_owner_gets_404_on_every_route_as_for_no_persona(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n")
    file_id = world.get(f"{world.base}/resolve", ref=ref).json()["file"]["file_id"]
    missing = f"/v1/personas/persona_{'0' * 32}/files"

    def _calls(base: str) -> list[Any]:
        return [
            world.get(f"{base}/resolve", _B, ref=ref),
            world.get(f"{base}/{file_id}", _B),
            world.get(f"{base}/{file_id}/versions", _B),
            world.get(f"{base}/{file_id}/versions/1/content", _B),
            world.post(f"{base}/{file_id}/edits", _append("b\n", 1), _B),
            world.post(f"{base}/{file_id}/rollback", {"base_version": 2, "to_version": 1}, _B),
        ]

    theirs, none = _calls(world.base), _calls(missing)
    assert [r.status_code for r in theirs] == [404] * 6
    for got, expected in zip(theirs, none, strict=True):
        body, reference = got.json(), expected.json()
        assert body["error"] == reference["error"]
        assert set(body.get("context", {})) == set(reference.get("context", {}))
        assert "file_id" not in body.get("context", {})  # refused before any file is read
    head = world.get(f"{world.base}/{file_id}").json()["file"]["head_version"]
    assert head == 1  # nothing changed


def test_the_shared_path_rule_and_lazy_registration_through_resolve(world: _World) -> None:
    other = world.conversation()
    data = b"shared\n"
    older = world.produce(data, "shared.txt", world.conv)
    newer = world.produce(data, "shared.txt", other)
    path = version_path(data, "shared.txt")

    def _resolved(**params: str) -> str:
        r = world.get(f"{world.base}/resolve", ref=path, **params)
        assert r.status_code == 200, r.text
        return str(r.json()["file"]["file_id"])

    assert _resolved(conversation_id=world.conv) == older
    assert _resolved() == newer
    # D-FV0-23 as amended (Review B second pass, C-3): an upload at the path comes first.
    uploaded = world.produce(data, "shared.txt", origin="uploaded")
    world.produce(data, "shared.txt", world.conv)
    for params in ({}, {"conversation_id": world.conv}, {"conversation_id": other}):
        assert _resolved(**params) == uploaded, params

    legacy = world.workspace / _A / world.pid / "uploads" / "report.txt"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"old\n")
    first = world.get(f"{world.base}/resolve", ref="uploads/report.txt")
    again = world.get(f"{world.base}/resolve", ref="uploads/report.txt")
    assert first.status_code == 200, first.text
    assert first.json() == again.json()
    assert first.json()["version"] == 1


def test_an_edit_a_stale_edit_and_a_rollback_over_http(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n")
    file_id = world.get(f"{world.base}/resolve", ref=ref).json()["file"]["file_id"]

    edited = world.post(f"{world.base}/{file_id}/edits", _append("b\n", 1))
    stale = world.post(f"{world.base}/{file_id}/edits", _append("c\n", 1))
    back = world.post(f"{world.base}/{file_id}/rollback", {"base_version": 2, "to_version": 1})

    assert edited.status_code == 200, edited.text
    assert (stale.status_code, stale.json()["detail"]["context"]["head_version"]) == (409, "2")
    assert back.status_code == 200, back.text
    assert (back.json()["version"]["version"], back.json()["version"]["restored_from"]) == (3, 1)
    versions = world.get(f"{world.base}/{file_id}/versions").json()["versions"]
    assert [(v["version"], v["source"]) for v in versions] == [
        (1, "user"),
        (2, "user"),
        (3, "user"),
    ]

    content = world.get(f"{world.base}/{file_id}/versions/2/content")
    assert content.content == b"a\nb\n"
    assert content.headers["cache-control"] == _IMMUTABLE
    assert content.headers["x-content-type-options"] == "nosniff"
