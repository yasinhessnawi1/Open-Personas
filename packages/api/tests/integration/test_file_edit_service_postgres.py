"""Spec FV0 T10: ``FileEditService`` on Postgres, as the app role under RLS.

The hosted app's own engine, local storage and real worker pool; files come in through the
real upload route or a producer's registration. The rows are read as the superuser, the
bytes from disk.

- Edits racing on one base: all reach the worker before any commits (a hook holds them
  there), then exactly one compare-and-set wins and the rest are stale with its head.
- A rollback records version K's bytes and puts them back in the working copy.
- A refused edit records nothing, writes nothing and publishes nothing.
- An oversize edit is refused from the row, before its bytes are read or a worker starts.
- The first edit of a file from before FV0 registers it (in place), and of a pre-FV0
  document (copied to ``files/``), then edits it.
"""

# ruff: noqa: PLC0415 - imports local to fixtures and helpers.
from __future__ import annotations

import asyncio
import os
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.files.errors import (
    FileTooLargeError,
    StaleFileVersionError,
    UnsupportedFileOperationError,
)
from persona.files.limits import MAX_EDIT_BYTES_TEXT
from persona.files.operations import FileEdit, Rollback
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.middleware.rls_context import make_rls_engine
from persona_api.services.file_edit_service import (
    REGISTRATION_ACTOR,
    FileActor,
    FileEditService,
    FileVersionNotice,
)
from persona_api.services.file_registry import FileRegistrar, version_path
from pydantic import TypeAdapter
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_A = "u_edit_a"
_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)
_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Astrid\n"
    "  role: assistant\n"
    "  background: Helps.\n"
    "  language_default: en\n"
    "  constraints: []\n"
)


def _append(line: str, base: int = 1) -> Any:  # noqa: ANN401
    return _EDIT.validate_python(
        {"kind": "txt", "base_version": base, "operations": [{"op": "append_text", "text": line}]}
    )


class _World:
    def __init__(self, client: TestClient, su: Engine, workspace: Path) -> None:
        self.client, self.su, self.workspace = client, su, workspace
        self.state: Any = client.app.state  # type: ignore[attr-defined]
        self.notices: list[FileVersionNotice] = []
        headers = {"Authorization": f"Bearer {_A}"}
        r = client.post("/v1/personas", json={"yaml": _YAML}, headers=headers)
        assert r.status_code == 201, r.text
        self.pid = str(r.json()["id"])
        r = client.post(
            f"/v1/personas/{self.pid}/conversations", json={"title": ""}, headers=headers
        )
        assert r.status_code == 201, r.text
        self.conv = str(r.json()["id"])

    def service(self, *, editor: Any = None, storage: Any = None) -> FileEditService:  # noqa: ANN401
        return FileEditService(
            rls_engine=self.state.rls_engine,
            file_storage=storage or self.state.file_storage,
            editor=editor or self.state.document_parser,
            on_version=self.notices.append,
        )

    def actor(self) -> FileActor:
        return FileActor(source="user", actor_id=_A, conversation_id=self.conv)

    def run(self, work: Any) -> Any:  # noqa: ANN401
        return self.client.portal.call(work)  # type: ignore[union-attr]

    def edit(self, file: str, edit: Any, **service: Any) -> Any:  # noqa: ANN401
        return self.run(
            partial(
                self.service(**service).edit,
                owner_id=_A,
                persona_id=self.pid,
                file=file,
                edit=edit,
                actor=self.actor(),
            )
        )

    def upload(self, name: str, body: bytes, media: str) -> str:
        r = self.client.post(
            f"/v1/personas/{self.pid}/uploads",
            files={"file": (name, body, media)},
            data={"conversation_id": self.conv},
            headers={"Authorization": f"Bearer {_A}"},
        )
        assert r.status_code == 201, r.text
        return f"conversations/{self.conv}/documents/{r.json()['doc_ref']}{Path(name).suffix}"

    def registrar(self) -> FileRegistrar:
        return FileRegistrar(
            rls_engine=self.state.rls_engine,
            file_storage=self.state.file_storage,
            owner_id=_A,
            persona_id=self.pid,
        )

    def path(self, relative: str) -> Path:
        return self.workspace / _A / self.pid / relative

    def files(self) -> list[dict[str, Any]]:
        with self.su.connect() as conn:
            files = conn.execute(
                text(
                    "SELECT id, origin, conversation_id, document_ref, legacy_ref, head_version "
                    "FROM files WHERE owner_id = :o ORDER BY created_at"
                ),
                {"o": _A},
            ).mappings()
            out = [dict(f) for f in files]
            for f in out:
                f["versions"] = [
                    dict(v)
                    for v in conn.execute(
                        text(
                            "SELECT version, workspace_path, content_hash, source, actor, "
                            "restored_from, operations FROM file_versions "
                            "WHERE file_id = :f ORDER BY version"
                        ),
                        {"f": f["id"]},
                    ).mappings()
                ]
        return out

    def audit(self) -> list[dict[str, Any]]:
        with self.su.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT target, metadata FROM audit_log "
                    "WHERE user_id = :o AND action = 'file.edit' ORDER BY created_at"
                ),
                {"o": _A},
            ).mappings()
            return [dict(r) for r in rows]

    def under_files(self) -> list[str]:
        root = self.path("files")
        return sorted(str(p.relative_to(self.path(""))) for p in root.rglob("*") if p.is_file())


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
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:i, :e) ON CONFLICT DO NOTHING"),
                {"i": _A, "e": f"{_A}@x.test"},
            )
        yield _World(client, su, workspace)
        with su.begin() as conn:
            conn.execute(text("DELETE FROM audit_log WHERE user_id = :a"), {"a": _A})
            conn.execute(text("DELETE FROM users WHERE id = :a"), {"a": _A})
        su.dispose()


class _HoldAtTheWorker:
    """Holds each edit at the worker until all ``n`` have arrived: every one has passed
    the early base check, so the compare-and-set alone decides."""

    def __init__(self, inner: Any, n: int) -> None:  # noqa: ANN401
        self.inner, self.n, self.arrived = inner, n, 0
        self.all_in: asyncio.Event | None = None

    async def edit_file(self, data: bytes, **kwargs: Any) -> Any:  # noqa: ANN401
        if self.all_in is None:
            self.all_in = asyncio.Event()
        self.arrived += 1
        if self.arrived == self.n:
            self.all_in.set()
        await self.all_in.wait()
        return await self.inner.edit_file(data, **kwargs)


@pytest.mark.parametrize("writers", [2, 4])
def test_edits_racing_on_one_base_leave_one_version_and_the_rest_stale(
    world: _World, writers: int
) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    service = world.service(editor=_HoldAtTheWorker(world.state.document_parser, writers))

    async def _race() -> list[Any]:
        return await asyncio.gather(
            *(
                service.edit(
                    owner_id=_A,
                    persona_id=world.pid,
                    file=ref,
                    edit=_append(f"writer {n}\n"),
                    actor=world.actor(),
                )
                for n in range(writers)
            ),
            return_exceptions=True,
        )

    outcomes = world.run(_race)

    won = [o for o in outcomes if not isinstance(o, BaseException)]
    stale = [o for o in outcomes if isinstance(o, StaleFileVersionError)]
    assert (len(won), len(stale)) == (1, writers - 1), outcomes
    assert {s.head_version for s in stale} == {2}
    (row,) = world.files()
    assert row["head_version"] == 2
    assert [v["version"] for v in row["versions"]] == [1, 2]
    winner = won[0].version.workspace_path
    assert world.path(winner).read_bytes() == world.path(ref).read_bytes()
    assert [n.version for n in world.notices] == [2]
    assert [a["target"] for a in world.audit()] == [row["id"]]


def test_a_rollback_records_version_k_and_the_working_copy_goes_back(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    world.edit(ref, _append("b\n"))
    assert world.path(ref).read_bytes() == b"a\nb\n"

    result = world.run(
        partial(
            world.service().rollback,
            owner_id=_A,
            persona_id=world.pid,
            file=ref,
            rollback=Rollback(base_version=2, to_version=1),
            actor=world.actor(),
        )
    )

    (row,) = world.files()
    v1, _, v3 = row["versions"]
    assert (result.version.version, v3["restored_from"]) == (3, 1)
    assert (v3["workspace_path"], v3["content_hash"]) == (v1["workspace_path"], v1["content_hash"])
    assert (v3["source"], v3["actor"], v3["operations"]) == ("user", _A, [])
    assert world.path(ref).read_bytes() == b"a\n"
    assert [n.version for n in world.notices] == [2, 3]
    assert world.audit()[-1]["metadata"] == {
        "persona_id": world.pid,
        "version": "3",
        "kind": "txt",
        "edit": "rollback",
        "restored_from": "1",
    }
    with pytest.raises(StaleFileVersionError) as caught:
        world.run(
            partial(
                world.service().rollback,
                owner_id=_A,
                persona_id=world.pid,
                file=ref,
                rollback=Rollback(base_version=2, to_version=1),
                actor=world.actor(),
            )
        )
    assert caught.value.head_version == 3


def test_a_refused_edit_records_writes_and_publishes_nothing(world: _World) -> None:
    body = b"name,note\r\nada,first\r\n"
    ref = world.upload("ledger.csv", body, "text/csv")
    before, files_before = world.files(), world.under_files()
    edit = _EDIT.validate_python(
        {
            "kind": "csv",
            "base_version": 1,
            "operations": [
                {"op": "set_cell", "row": 2, "column": 2, "value": "ok"},
                {"op": "set_cell", "row": 2, "column": 1, "value": "=HYPERLINK(1)"},
            ],
        }
    )

    with pytest.raises(UnsupportedFileOperationError) as caught:
        world.edit(ref, edit)

    # The contract's error, untouched: its reason and the refused operation's number.
    assert (caught.value.reason, caught.value.operation_number) == ("formula_injection", 2)
    assert world.files() == before
    assert world.under_files() == files_before
    assert world.path(ref).read_bytes() == body
    assert world.notices == []
    assert world.audit() == []


def test_an_oversize_edit_is_refused_before_its_bytes_are_read_or_a_worker_starts(
    world: _World,
) -> None:
    body = b"x" * (MAX_EDIT_BYTES_TEXT + 1)
    file_id = (
        world.registrar()
        .register_new(
            body, name="big.txt", origin="produced", source="persona_self", actor=world.pid
        )
        .file.file_id
    )
    reads: list[str] = []
    real = world.state.file_storage

    class _Counting:
        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(real, name)

        def get(self, key: str) -> bytes:
            reads.append(key)
            return bytes(real.get(key))

    with pytest.raises(FileTooLargeError) as caught:
        world.edit(file_id, _append("y\n"), storage=_Counting())

    assert caught.value.max_bytes == MAX_EDIT_BYTES_TEXT
    assert reads == []
    assert world.state.document_parser.worker_pids == ()
    (row,) = world.files()
    assert [v["version"] for v in row["versions"]] == [1]


def test_the_first_edit_of_a_file_from_before_fv0_registers_a_copy_as_uploaded(
    world: _World,
) -> None:
    legacy = "uploads/report.txt"
    world.path(legacy).parent.mkdir(parents=True)
    world.path(legacy).write_bytes(b"old\n")
    world.path(legacy + ".f5.json").write_text(
        '{"source": "generated", "type": "doc", "producing_spec": "12", '
        f'"conversation_id": "{world.conv}", "created_at": "2026-01-01T00:00:00Z", '
        '"original_name": "report.txt"}'
    )

    result = world.edit(legacy, _append("new\n"))

    (row,) = world.files()
    v1, v2 = row["versions"]
    # Review B, B-H2: the sidecar says "generated", and the origin is still uploaded:
    # it is never taken from a sidecar a persona could have written.
    assert (row["origin"], row["legacy_ref"], row["conversation_id"]) == (
        "uploaded",
        legacy,
        world.conv,
    )
    # Review B, B-M1: version 1 is a copy of the by-name path's bytes.
    assert (v1["workspace_path"], v1["source"], v1["actor"]) == (
        version_path(b"old\n", "report.txt"),
        "system",
        REGISTRATION_ACTOR,
    )
    assert (v2["workspace_path"], v2["source"]) == (
        version_path(b"old\nnew\n", "report.txt"),
        "user",
    )
    assert result.version.version == 2
    assert world.path(legacy).read_bytes() == b"old\n"  # a legacy ref keeps its bytes
    assert world.path(v2["workspace_path"]).read_bytes() == b"old\nnew\n"
    assert world.path(v2["workspace_path"] + ".f5.json").exists()  # the head's sidecar


def test_the_first_edit_of_a_pre_fv0_document_copies_it_to_files_then_edits(
    world: _World,
) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    with world.su.begin() as conn:  # as if uploaded before FV0: no file row
        conn.execute(text("DELETE FROM files WHERE owner_id = :o"), {"o": _A})

    result = world.edit(ref, _append("b\n"))

    (row,) = world.files()
    v1, v2 = row["versions"]
    assert (row["origin"], row["document_ref"]) == ("uploaded", ref.rsplit("/", 1)[1][:-4])
    assert row["legacy_ref"] == ref
    assert v1["workspace_path"] == version_path(b"a\n", "notes.txt")
    assert (v1["source"], v1["actor"]) == ("system", REGISTRATION_ACTOR)
    assert world.path(v1["workspace_path"]).read_bytes() == b"a\n"
    assert result.version.workspace_path == v2["workspace_path"]
    assert world.path(ref).read_bytes() == b"a\nb\n"


def test_a_ref_that_is_not_a_file_is_not_found_and_registers_nothing(world: _World) -> None:
    from persona.errors import PersonaNotFoundError

    ref = world.upload("notes.txt", b"a\n", "text/plain")
    before = world.files()
    for wrong in (
        ref + ".meta.json",  # a sidecar
        "files/" + "0" * 32 + "/x.txt",  # version bytes no row names
        ref.replace("conversations", "Conversations"),  # another spelling of a document
        "uploads/nothing.txt",  # nothing there
        ref.rsplit(".", 1)[0] + ".page-0001.png",  # another name in the document's directory
    ):
        with pytest.raises(PersonaNotFoundError):
            world.edit(wrong, _append("b\n"))
    assert world.files() == before
