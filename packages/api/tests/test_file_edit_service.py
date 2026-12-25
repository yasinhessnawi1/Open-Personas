"""Spec FV0 T10: ``FileEditService`` through the real chain, on a community app.

The community app's own SQLite engine and T8 store, its local ``FileStorage``, and its real
worker pool (each edit crosses the pipe to a real worker process). Files come in through the
real upload route (a conversation document, with its working copy) or a producer's
registration (a pptx, which the upload route does not take). The rows are read back as
stored and the bytes from disk.

Postgres (a real race, rollback, a refusal, an oversize edit, lazy registration on first
edit) is in ``integration/test_file_edit_service_postgres.py``.
"""

# ruff: noqa: PLC0415 - imports local to helpers.
from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _file_rows import file_rows
from fastapi.testclient import TestClient
from persona.files.engines import engine_for
from persona.files.errors import StaleFileVersionError, UnsupportedFileOperationError
from persona.files.operations import FileEdit
from persona_api.app import create_app
from persona_api.config import APIConfig, Edition
from persona_api.services.file_edit_service import (
    FileActor,
    FileEditService,
    FileVersionNotice,
    file_edit_service_for,
)
from persona_api.services.file_registry import FileRegistrar, version_path
from persona_api.services.file_version_store import PostgresFileVersionStore
from pydantic import TypeAdapter
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from fastapi import FastAPI
    from persona.stores.embedder import Embedder

_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)
#: A 1x1 PNG.
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae"
    "426082"
)
_FIXTURES = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures"
_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Sigrid\n"
    "  role: research assistant\n"
    "  background: A research assistant built to help with literature reviews.\n"
    "self_facts:\n"
    "  - fact: I was built to help with literature reviews.\n"
)


def _edit(kind: str, *ops: dict[str, Any], base: int = 1) -> Any:  # noqa: ANN401
    return _EDIT.validate_python({"kind": kind, "base_version": base, "operations": list(ops)})


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> FastAPI:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    from persona_api.services import persona_service

    monkeypatch.setattr(persona_service, "default_embedder", lambda *_a, **_k: embedder)
    return create_app(
        APIConfig(
            edition=Edition.community,
            community_db_path=tmp_path / "community.db",
            community_memory_path=tmp_path / "chroma",
            workspace_root=tmp_path / "work",
            audit_root=str(tmp_path / "audit"),
        )
    )


class _World:
    def __init__(self, client: TestClient, workspace: Path) -> None:
        self.client, self.workspace = client, workspace
        self.state: Any = client.app.state  # type: ignore[attr-defined]
        self.notices: list[tuple[FileVersionNotice, int]] = []
        self.pid = client.post("/v1/personas", json={"yaml": _YAML}).json()["id"]
        self.conv = client.post(
            f"/v1/personas/{self.pid}/conversations", json={"title": ""}
        ).json()["id"]

    @property
    def owner(self) -> str:
        with self.state.rls_engine.connect() as conn:
            return str(conn.execute(text("SELECT owner_id FROM personas")).scalar_one())

    def service(
        self,
        editor: Any = None,  # noqa: ANN401
        file_storage: Any = None,  # noqa: ANN401
        **seams: Any,  # noqa: ANN401
    ) -> FileEditService:
        return FileEditService(
            rls_engine=self.state.rls_engine,
            file_storage=file_storage or self.state.file_storage,
            editor=editor or self.state.document_parser,
            on_version=self._notice,
            **seams,
        )

    def _notice(self, notice: FileVersionNotice) -> None:
        """Records each notice with the head the store has at that moment, so a notice
        sent before the commit would show the old head."""
        store = PostgresFileVersionStore(self.state.rls_engine, self.owner)
        self.notices.append((notice, store.head(notice.file_id)))

    def run(self, work: Callable[[], Any]) -> Any:  # noqa: ANN401
        """Run a coroutine on the app's own loop, where its worker pool lives."""
        return self.client.portal.call(work)  # type: ignore[union-attr]

    def edit(self, file: str, edit: Any, *, source: str = "user", **seams: Any) -> Any:  # noqa: ANN401
        actor = FileActor(
            source=source,  # type: ignore[arg-type]
            actor_id=self.owner if source == "user" else self.pid,
            conversation_id=self.conv,
        )
        return self.run(
            partial(
                self.service(**seams).edit,
                owner_id=self.owner,
                persona_id=self.pid,
                file=file,
                edit=edit,
                actor=actor,
            )
        )

    def upload(self, name: str, body: bytes, media: str) -> str:
        """Upload a conversation document; returns its working copy's ref."""
        r = self.client.post(
            f"/v1/personas/{self.pid}/uploads",
            files={"file": (name, body, media)},
            data={"conversation_id": self.conv},
        )
        assert r.status_code == 201, r.text
        return f"conversations/{self.conv}/documents/{r.json()['doc_ref']}{Path(name).suffix}"

    def produce(self, name: str, body: bytes) -> str:
        """A persona's produced file (no working copy); returns its id."""
        registrar = FileRegistrar(
            rls_engine=self.state.rls_engine,
            file_storage=self.state.file_storage,
            owner_id=self.owner,
            persona_id=self.pid,
        )
        return registrar.register_new(
            body,
            name=name,
            origin="produced",
            source="persona_self",
            actor=self.pid,
            conversation_id=self.conv,
        ).file.file_id

    def bytes_at(self, relative: str) -> bytes:
        return (self.workspace / self.owner / self.pid / relative).read_bytes()

    def rows(self) -> list[dict[str, Any]]:
        return file_rows(self.state.rls_engine)

    def audit(self) -> list[tuple[str, str, str]]:
        with self.state.rls_engine.connect() as conn:
            rows = conn.execute(
                text("SELECT user_id, action, target FROM audit_log WHERE action = 'file.edit'")
            ).all()
        return [tuple(r) for r in rows]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


def _fixture(kind: str, name: str) -> bytes:
    return (_FIXTURES / kind / name).read_bytes()


_DOCUMENT_CASES = [
    (
        "notes.txt",
        "text/plain",
        lambda: b"port: 8080\nhost: a\n",
        {"op": "replace_lines", "start_line": 1, "end_line": 1, "lines": ["port: 9090"]},
    ),
    (
        "plan.md",
        "text/markdown",
        lambda: b"# Title\n\nbody\n",
        {"op": "insert_lines", "before_line": 3, "lines": ["## Part"]},
    ),
    (
        "ledger.csv",
        "text/csv",
        lambda: b"name,note\r\nada,first\r\n",
        {"op": "set_cell", "row": 2, "column": 2, "value": "second"},
    ),
    (
        "config.json",
        "application/json",
        lambda: b'{\n  "p": 12.50\n}',
        {"op": "set", "pointer": "/q", "value": "0.10"},
    ),
    (
        "pivot.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        lambda: _fixture("xlsx", "libreoffice_pivot.xlsx"),
        {"op": "set_cells", "sheet": "Data", "cells": [{"ref": "B7", "value": "twelve"}]},
    ),
    (
        "lease.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        lambda: _fixture("docx", "libreoffice_combined.docx"),
        {"op": "replace_run_text", "paragraph": 1, "run": 1, "text": "The lease runs, "},
    ),
    (
        "form.pdf",
        "application/pdf",
        lambda: _fixture("pdf", "libreoffice_form.pdf"),
        {"op": "fill_fields", "fields": [{"name": "name", "value": "Ada Lovelace"}]},
    ),
]


@pytest.mark.parametrize(
    ("name", "media", "body", "op"), _DOCUMENT_CASES, ids=[c[0] for c in _DOCUMENT_CASES]
)
def test_an_edit_of_a_document_is_a_new_version_new_head_bytes_and_its_working_copy(
    world: _World,
    name: str,
    media: str,
    body: Callable[[], bytes],
    op: dict[str, Any],
) -> None:
    data = body()
    ref = world.upload(name, data, media)
    kind = Path(name).suffix.lstrip(".")
    edit = _edit(kind, op)
    expected = engine_for(kind).apply(data, edit).data

    result = world.edit(ref, edit)

    assert (result.changed, result.version.version, result.file.head_version) == (True, 2, 2)
    (row,) = world.rows()
    v1, v2 = row["versions"]
    assert v2["workspace_path"] == version_path(expected, name) == result.version.workspace_path
    assert (v2["source"], v2["actor"], v2["conversation_id"]) == ("user", world.owner, world.conv)
    assert world.bytes_at(v2["workspace_path"]) == expected  # the new head's bytes
    assert world.bytes_at(ref) == expected  # the working copy follows the head
    assert world.bytes_at(v1["workspace_path"]) == data  # version 1 is kept as it was


def test_an_edit_of_a_produced_deck_is_a_new_version_with_no_working_copy(world: _World) -> None:
    data = _fixture("pptx", "libreoffice_combined.pptx")
    file_id = world.produce("deck.pptx", data)
    op = {
        "op": "replace_run_text",
        "slide": 1,
        "shape_id": 14,
        "paragraph": 1,
        "run": 1,
        "text": "Changed by the edit service ",
    }
    edit = _edit("pptx", op)
    expected = engine_for("pptx").apply(data, edit).data

    result = world.edit(file_id, edit)

    (row,) = world.rows()
    v1, v2 = row["versions"]
    assert result.version.version == 2
    assert v2["workspace_path"] == version_path(expected, "deck.pptx")
    assert world.bytes_at(v2["workspace_path"]) == expected
    assert world.bytes_at(v1["workspace_path"]) == data


def test_an_edit_that_changes_nothing_records_nothing(world: _World) -> None:
    ref = world.upload("notes.txt", b"port: 8080\n", "text/plain")
    same = {"op": "replace_lines", "start_line": 1, "end_line": 1, "lines": ["port: 8080"]}

    result = world.edit(ref, _edit("txt", same))

    assert (result.changed, result.version.version, result.file.head_version) == (False, 1, 1)
    (row,) = world.rows()
    assert [v["version"] for v in row["versions"]] == [1]
    assert world.notices == []
    assert world.audit() == []


def test_a_user_edit_is_audited_and_a_persona_edit_is_left_to_its_tool(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    first = world.edit(ref, _edit("txt", {"op": "append_text", "text": "b\n"}))
    # An uploaded file: the persona edits it once granted (T12, D-FV0-24).
    granted = world.client.post(
        f"/v1/personas/{world.pid}/tools", json={"tool_name": "file_edit_uploads"}
    )
    assert granted.status_code == 200, granted.text
    world.edit(
        ref, _edit("txt", {"op": "append_text", "text": "c\n"}, base=2), source="persona_self"
    )

    assert world.audit() == [(world.owner, "file.edit", first.file.file_id)]
    (row,) = world.rows()
    assert [(v["source"], v["actor"]) for v in row["versions"][1:]] == [
        ("user", world.owner),
        ("persona_self", world.pid),
    ]


def test_the_publish_hook_runs_once_per_version_after_commit_and_never_otherwise(
    world: _World,
) -> None:
    ref = world.upload("ledger.csv", b"name,note\r\nada,first\r\n", "text/csv")
    result = world.edit(ref, _edit("csv", {"op": "set_cell", "row": 2, "column": 2, "value": "x"}))
    # The notice was sent when the store already had the new head: after the commit.
    assert world.notices == [
        (
            FileVersionNotice(
                file_id=result.file.file_id,
                version=2,
                persona_id=world.pid,
                conversation_id=world.conv,
                owner_id=world.owner,
            ),
            2,
        )
    ]
    with pytest.raises(StaleFileVersionError) as stale:
        world.edit(ref, _edit("csv", {"op": "set_cell", "row": 2, "column": 2, "value": "y"}))
    assert stale.value.head_version == 2
    with pytest.raises(UnsupportedFileOperationError):
        world.edit(
            ref, _edit("csv", {"op": "set_cell", "row": 2, "column": 2, "value": "=1+1"}, base=2)
        )
    assert len(world.notices) == 1


def test_a_failing_publish_hook_never_fails_the_committed_edit(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")

    def _broken(_notice: FileVersionNotice) -> None:
        raise RuntimeError

    service = file_edit_service_for(world.state, on_version=_broken)
    assert service is not None
    actor = FileActor(source="user", actor_id=world.owner, conversation_id=world.conv)
    result = world.run(
        partial(
            service.edit,
            owner_id=world.owner,
            persona_id=world.pid,
            file=ref,
            edit=_edit("txt", {"op": "append_text", "text": "b\n"}),
            actor=actor,
        )
    )
    assert result.version.version == 2


def test_the_working_copy_ends_at_the_head_whatever_order_the_writes_come_in(
    world: _World,
) -> None:
    """Two edits commit v2 then v3; v2's working-copy write arriving last writes nothing."""
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    second = world.edit(ref, _edit("txt", {"op": "append_text", "text": "b\n"}))
    world.edit(ref, _edit("txt", {"op": "append_text", "text": "c\n"}, base=2))

    world.service()._rewrite_document(world.owner, second, b"a\nb\n", None)  # noqa: SLF001

    assert world.bytes_at(ref) == b"a\nb\nc\n"


def test_the_consent_seam_runs_before_any_worker_and_refuses_with_nothing_recorded(
    world: _World,
) -> None:
    """T12's gate goes here; a refusal from it stops the edit before the worker."""
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    seen: list[str] = []

    class _RefusedError(Exception):
        pass

    def _gate(owner_id: str, file: Any, actor: FileActor) -> None:  # noqa: ANN401
        seen.append(f"{owner_id == world.owner}:{file.origin}:{actor.source}")
        raise _RefusedError

    calls: list[str] = []
    pool = world.state.document_parser

    class _Spy:
        async def edit_file(self, data: bytes, **kwargs: Any) -> Any:  # noqa: ANN401
            calls.append("edit")
            return await pool.edit_file(data, **kwargs)

    with pytest.raises(_RefusedError):
        world.edit(
            ref,
            _edit("txt", {"op": "append_text", "text": "b\n"}),
            consent_gate=_gate,
            editor=_Spy(),
        )
    assert seen == ["True:uploaded:user"]
    assert calls == []
    (row,) = world.rows()
    assert [v["version"] for v in row["versions"]] == [1]


def test_a_put_that_fails_records_no_version(world: _World) -> None:
    """The bytes go in before the compare-and-set: a version never names bytes not there."""
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    real = world.state.file_storage

    class _FailingPut:
        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(real, name)

        def put(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
            if "/files/" in key:
                raise OSError
            return str(real.put(key, data, content_type=content_type))

    with pytest.raises(OSError):  # noqa: PT011 - the storage's own failure, untouched
        world.edit(
            ref,
            _edit("txt", {"op": "append_text", "text": "b\n"}),
            file_storage=_FailingPut(),
        )
    (row,) = world.rows()
    assert (row["head_version"], [v["version"] for v in row["versions"]]) == (1, [1])
    assert world.bytes_at(ref) == b"a\n"
    assert world.notices == []


def test_an_edit_of_another_kind_or_of_a_kind_with_no_engine_is_refused_before_the_worker(
    world: _World,
) -> None:
    ref = world.upload("ledger.csv", b"a,b\r\n1,2\r\n", "text/csv")
    image = world.client.post(
        f"/v1/personas/{world.pid}/uploads",
        files={"file": ("dot.png", _PNG, "image/png")},
        data={"conversation_id": world.conv},
    )
    assert image.status_code == 201, image.text
    calls: list[str] = []

    class _Spy:
        async def edit_file(self, data: bytes, **kwargs: Any) -> Any:  # noqa: ANN401
            calls.append("edit")
            return await world.state.document_parser.edit_file(data, **kwargs)

    text_edit = _edit("txt", {"op": "append_text", "text": "x\n"})
    with pytest.raises(UnsupportedFileOperationError) as other_kind:
        world.edit(ref, text_edit, editor=_Spy())
    with pytest.raises(UnsupportedFileOperationError) as no_engine:
        world.edit(image.json()["workspace_path"], text_edit, editor=_Spy())
    assert (other_kind.value.kind, other_kind.value.reason) == ("csv", "unknown_operation")
    assert (no_engine.value.kind, no_engine.value.reason) == ("other", "not_editable_kind")
    assert calls == []
    assert all(len(row["versions"]) == 1 for row in world.rows())
