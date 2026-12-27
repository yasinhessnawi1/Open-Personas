"""A file's versions, its bytes and its rows always agree (Spec FV0).

Through the community app: a write that is refused stores nothing, a stored version is
never damaged by a later write, what a delete or an erasure removes is all of it, an edit
that committed is always followed through, and a version list stays small.
"""

# ruff: noqa: PLR2004 - versions are numbers in these cases.
from __future__ import annotations

import asyncio
import errno
import json
import os
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.errors import PersonaNotFoundError
from persona.files.errors import StaleFileVersionError
from persona.files.operations import Rollback
from persona_api.services import document_service
from persona_api.services.file_edit_service import FileActor
from persona_api.services.file_registry import FileRegistrar, version_path
from persona_api.services.file_version_store import (
    MAX_STORED_OPERATIONS_BYTES,
    PostgresFileVersionStore,
)
from persona_api.storage import LocalFileStorage
from sqlalchemy import text
from test_file_edit_consent import _grant
from test_file_edit_service import _app, _edit, _World

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.stores.embedder import Embedder

_APPEND = {"op": "append_text", "text": "more\n"}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


def _registrar(world: _World, storage: Any = None) -> FileRegistrar:  # noqa: ANN401
    return FileRegistrar(
        rls_engine=world.state.rls_engine,
        file_storage=storage or world.state.file_storage,
        owner_id=world.owner,
        persona_id=world.pid,
    )


def _store(world: _World) -> PostgresFileVersionStore:
    return PostgresFileVersionStore(world.state.rls_engine, world.owner)


def _root(world: _World) -> Path:
    return world.workspace / world.owner / world.pid


def _stored(world: _World) -> set[str]:
    """Every object under ``files/``, sidecars aside."""
    root = _root(world)
    return {
        p.relative_to(root).as_posix()
        for p in (root / "files").rglob("*")
        if p.is_file() and not p.name.endswith(".f5.json")
    }


def _recorded(world: _World) -> set[str]:
    return {v["workspace_path"] for row in world.rows() for v in row["versions"]}


def _listed(world: _World) -> dict[str, dict[str, Any]]:
    r = world.client.get(f"/v1/personas/{world.pid}/artifacts")
    assert r.status_code == 200, r.text
    return {item["ref"]: item for item in r.json()["items"]}


def _delete(world: _World, ref: str) -> int:
    return int(world.client.delete(f"/v1/personas/{world.pid}/artifacts/{ref}").status_code)


def _put(world: _World, relative: str, data: bytes) -> Path:
    target = _root(world) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _resolve(world: _World, ref: str) -> Any:  # noqa: ANN401
    r = world.client.get(f"/v1/personas/{world.pid}/files/resolve", params={"ref": ref})
    assert r.status_code == 200, r.text
    return r.json()


# ----- a refused write stores nothing ------------------------------------------------------


def test_a_file_for_a_conversation_that_is_gone_stores_no_bytes(world: _World) -> None:
    with pytest.raises(PersonaNotFoundError):
        _registrar(world).register_new(
            b"text\n",
            name="notes.txt",
            origin="uploaded",
            source="user",
            actor=world.owner,
            conversation_id="conv_gone",
        )
    assert _stored(world) == set()


def test_a_file_for_an_erased_persona_stores_no_bytes(world: _World) -> None:
    registrar = _registrar(world)
    assert world.client.delete(f"/v1/personas/{world.pid}").status_code in (202, 204)
    with pytest.raises(PersonaNotFoundError):
        registrar.register_new(
            b"late\n", name="r.txt", origin="produced", source="persona_self", actor=world.pid
        )
    assert not list(world.workspace.rglob("r.txt"))


def test_of_two_edits_on_one_base_the_refused_one_stores_no_bytes(world: _World) -> None:
    file_id = world.produce("a.csv", b"a,b\r\n1,2\r\n")
    pool = world.state.document_parser
    owner, actor = world.owner, FileActor(source="user", actor_id=world.owner)

    async def _both() -> list[Any]:
        arrived = asyncio.Event()
        waiting: list[int] = []

        class _Together:
            async def edit_file(self, data: bytes, **kwargs: Any) -> Any:  # noqa: ANN401
                outcome = await pool.edit_file(data, **kwargs)
                waiting.append(1)
                if len(waiting) == 2:
                    arrived.set()
                await arrived.wait()
                return outcome

        service = world.service(editor=_Together())
        return await asyncio.gather(
            *(
                service.edit(
                    owner_id=owner,
                    persona_id=world.pid,
                    file=file_id,
                    edit=_edit("csv", {"op": "append_row", "cells": [str(n), "x"]}),
                    actor=actor,
                )
                for n in (7, 8)
            ),
            return_exceptions=True,
        )

    results = world.run(_both)
    assert sum(isinstance(r, StaleFileVersionError) for r in results) == 1, results
    assert _stored(world) == _recorded(world)
    assert len(_listed(world)) == 1


def test_bytes_stored_before_a_failure_are_taken_back(world: _World) -> None:
    def _fails(_path: str) -> None:
        raise RuntimeError

    with pytest.raises(RuntimeError):
        _registrar(world).register_new(
            b"text\n",
            name="notes.txt",
            origin="produced",
            source="system",
            actor="x",
            then=_fails,
        )
    assert world.rows() == []
    assert _stored(world) == set()


def test_a_failure_never_takes_bytes_another_file_has(world: _World) -> None:
    world.produce("notes.txt", b"text\n")

    def _fails(_path: str) -> None:
        raise RuntimeError

    with pytest.raises(RuntimeError):
        _registrar(world).register_new(
            b"text\n",
            name="notes.txt",
            origin="produced",
            source="persona_self",
            actor=world.pid,
            then=_fails,
        )
    assert world.bytes_at(version_path(b"text\n", "notes.txt")) == b"text\n"


# ----- a stored version is never damaged ---------------------------------------------------


def test_restoring_earlier_content_never_touches_the_earlier_version(world: _World) -> None:
    file_id = world.produce("a.txt", b"old\n")
    line = {"op": "replace_lines", "start_line": 1, "end_line": 1}
    world.edit(file_id, _edit("txt", {**line, "lines": ["new"]}))
    first = _root(world) / version_path(b"old\n", "a.txt")
    before = first.stat().st_mtime_ns

    result = world.edit(file_id, _edit("txt", {**line, "lines": ["old"]}, base=2))

    assert result.version.version == 3
    assert first.read_bytes() == b"old\n"
    assert first.stat().st_mtime_ns == before


def test_a_damaged_object_at_a_versions_path_is_replaced_whole(world: _World) -> None:
    damaged = _put(world, version_path(b"whole\n", "a.txt"), b"wh")
    world.produce("a.txt", b"whole\n")
    assert damaged.read_bytes() == b"whole\n"


def test_an_atomic_put_that_fails_leaves_what_was_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = LocalFileStorage(tmp_path)
    storage.put("o/p/a.txt", b"before")

    def _full(_fd: int, _data: Any) -> int:  # noqa: ANN401
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(os, "write", _full)
    with pytest.raises(OSError, match="full"):
        storage.put_atomic("o/p/a.txt", b"after")
    monkeypatch.undo()
    assert storage.get("o/p/a.txt") == b"before"
    assert [p.name for p in (tmp_path / "o/p").iterdir()] == ["a.txt"]


@pytest.mark.parametrize("method", ["put", "put_atomic"])
def test_a_put_writes_all_the_bytes_when_the_system_takes_a_few_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    storage = LocalFileStorage(tmp_path)
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data)[:3]))
    getattr(storage, method)("o/p/a.txt", b"ten bytes!")
    monkeypatch.undo()
    assert storage.get("o/p/a.txt") == b"ten bytes!"


def test_an_unfinished_put_is_never_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = LocalFileStorage(tmp_path)
    seen: list[list[str]] = []
    real = os.replace

    def _replace(source: Path, target: Path) -> None:
        seen.append([o.key for o in storage.list("o/p")])
        real(source, target)

    monkeypatch.setattr(os, "replace", _replace)
    storage.put_atomic("o/p/a.txt", b"x")
    assert seen == [[]]


# ----- deletes take everything -------------------------------------------------------------


def test_an_object_no_file_names_can_be_deleted(world: _World) -> None:
    orphan = _put(world, f"files/{'a' * 32}/x.txt", b"orphan\n")
    assert _delete(world, f"files/{'a' * 32}/x.txt") == 204
    assert not orphan.exists()


def test_a_versions_sidecar_is_not_deleted_by_its_own_ref(world: _World) -> None:
    world.produce("a.txt", b"a\n")
    ref = version_path(b"a\n", "a.txt")
    sidecar = _put(world, ref + ".f5.json", b"{}")
    assert _delete(world, ref + ".f5.json") == 409
    assert sidecar.exists()


@pytest.mark.parametrize("by", ["original", "copy"])
def test_a_file_from_before_versions_is_listed_once_and_deleted_whole(
    world: _World, by: str
) -> None:
    original = _put(world, "uploads/contract.txt", b"terms\n")
    file_id = _resolve(world, "uploads/contract.txt")["file"]["file_id"]
    copy = version_path(b"terms\n", "contract.txt")
    assert set(_listed(world)) == {copy}
    world.edit(file_id, _edit("txt", _APPEND))
    head = version_path(b"terms\nmore\n", "contract.txt")
    assert set(_listed(world)) == {head}

    assert _delete(world, "uploads/contract.txt" if by == "original" else head) == 204

    assert not original.exists()
    assert (world.rows(), _stored(world), _listed(world)) == ([], set(), {})


def test_a_file_from_before_versions_is_shown_as_its_sidecar_says(world: _World) -> None:
    _put(world, "uploads/report.txt", b"made\n")
    sidecar = {
        "source": "generated",
        "type": "doc",
        "producing_spec": "12",
        "conversation_id": world.conv,
        "created_at": "2026-01-01T00:00:00Z",
        "original_name": "report.txt",
    }
    _put(world, "uploads/report.txt.f5.json", json.dumps(sidecar).encode())
    assert _resolve(world, "uploads/report.txt")["file"]["origin"] == "uploaded"  # for consent
    (item,) = _listed(world).values()
    assert item["metadata"]["source"] == "generated"


def test_a_conversation_row_deleted_alone_leaves_its_documents_file_deletable(
    world: _World,
) -> None:
    """The version of the product before this one knows no files: it deletes the row alone."""
    world.upload("notes.txt", b"a\n", "text/plain")
    with world.state.rls_engine.begin() as conn:
        conn.execute(text("DELETE FROM conversations WHERE id = :c"), {"c": world.conv})
    (row,) = world.rows()
    ref = row["versions"][0]["workspace_path"]
    file = _store(world).get_file(row["id"])
    assert (file.conversation_id, file.document_ref) == (None, None)
    assert ref in _listed(world)
    assert _delete(world, ref) == 204
    assert (world.rows(), _stored(world)) == ([], set())


def test_a_document_must_belong_to_a_conversation(world: _World) -> None:
    with pytest.raises(PersonaNotFoundError):
        _registrar(world).register_new(
            b"a\n",
            name="a.txt",
            origin="uploaded",
            source="user",
            actor=world.owner,
            document_ref="a-12345678",
        )
    assert world.rows() == []


# ----- an edit that committed is followed through ------------------------------------------


def test_a_cancelled_edit_that_committed_still_updates_its_document(world: _World) -> None:
    ref = world.upload("notes.txt", b"OLD\n", "text/plain")
    owner, service = world.owner, world.service()
    real = service._commit_edit  # noqa: SLF001

    async def _cancel_at_the_commit() -> None:
        loop, committed = asyncio.get_running_loop(), asyncio.Event()

        def _commit(*args: Any) -> Any:  # noqa: ANN401
            result = real(*args)
            loop.call_soon_threadsafe(committed.set)
            return result

        service._commit_edit = _commit  # type: ignore[method-assign]  # noqa: SLF001
        task = asyncio.ensure_future(
            service.edit(
                owner_id=owner,
                persona_id=world.pid,
                file=ref,
                edit=_edit("txt", _APPEND),
                actor=FileActor(source="user", actor_id=owner),
            )
        )
        await committed.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    world.run(_cancel_at_the_commit)

    assert world.rows()[0]["head_version"] == 2
    assert world.bytes_at(ref) == b"OLD\nmore\n"
    assert b"more" in world.bytes_at(ref + ".text.json")
    assert [n.version for n, _ in world.notices] == [2]
    assert len(world.audit()) == 1


def test_an_edit_whose_document_update_fails_is_saved_and_repaired_later(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = world.upload("notes.txt", b"OLD\n", "text/plain")

    def _full(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as broken:
        broken.setattr(document_service, "_store_text", _full)
        result = world.edit(ref, _edit("txt", _APPEND))

    assert (result.changed, result.version.version) == (True, 2)
    assert [n.version for n, _ in world.notices] == [2]
    assert len(world.audit()) == 1
    assert b"more" not in world.bytes_at(ref + ".text.json")

    assert _resolve(world, ref)["file"]["head_version"] == 2

    assert world.bytes_at(ref) == b"OLD\nmore\n"
    assert b"more" in world.bytes_at(ref + ".text.json")
    assert json.loads(world.bytes_at(ref + ".meta.json"))["file_version"] == 2


# ----- two uploads of the same bytes -------------------------------------------------------


def test_a_granted_persona_makes_the_same_edit_to_two_copies_of_one_upload(world: _World) -> None:
    first = world.upload("budget.txt", b"a\n", "text/plain")
    second = world.upload("budget.txt", b"a\n", "text/plain")
    assert first != second
    _grant(world)
    for ref in (first, second):
        result = world.edit(ref, _edit("txt", _APPEND), source="persona_self")
        assert result.version.version == 2
        assert world.bytes_at(ref) == b"a\nmore\n"


# ----- version lists stay small ------------------------------------------------------------


def _versions(world: _World, file_id: str, **params: Any) -> Any:  # noqa: ANN401
    r = world.client.get(f"/v1/personas/{world.pid}/files/{file_id}/versions", params=params)
    assert r.status_code == 200, r.text
    return r.json()["versions"]


def test_the_version_list_is_paged_and_leaves_the_operations_out(world: _World) -> None:
    file_id = world.produce("a.txt", b"a\n")
    for base in (1, 2, 3):
        world.edit(file_id, _edit("txt", _APPEND, base=base))
    assert [(v["version"], v["operations"]) for v in _versions(world, file_id)] == [
        (1, []),
        (2, []),
        (3, []),
        (4, []),
    ]
    assert [v["version"] for v in _versions(world, file_id, limit=2)] == [1, 2]
    assert [v["version"] for v in _versions(world, file_id, limit=2, after=2)] == [3, 4]
    detail = world.client.get(f"/v1/personas/{world.pid}/files/{file_id}").json()
    assert detail["head"]["operations"] == [_APPEND]


def test_a_very_large_edit_is_recorded_by_its_operations_names(world: _World) -> None:
    file_id = world.produce("a.txt", b"a\n")
    lines = ["x" * 1000 for _ in range(MAX_STORED_OPERATIONS_BYTES // 1000 + 1)]
    result = world.edit(
        file_id,
        _edit("txt", {"op": "replace_lines", "start_line": 1, "end_line": 1, "lines": lines}),
    )
    assert result.version.operations == ({"op": "replace_lines", "content_omitted": True},)
    assert world.bytes_at(result.version.workspace_path).count(b"x") == 1000 * len(lines)


@pytest.mark.parametrize("version", ["99999999999999999999999", "2147483648", "0"])
def test_a_version_number_no_file_can_have_is_not_found(world: _World, version: str) -> None:
    file_id = world.produce("a.txt", b"a\n")
    base = f"/v1/personas/{world.pid}/files/{file_id}"
    assert world.client.get(f"{base}/versions/{version}/content").status_code == 404


def test_a_rollback_with_a_number_no_file_can_have_is_refused(world: _World) -> None:
    file_id = world.produce("a.txt", b"a\n")
    world.edit(file_id, _edit("txt", _APPEND))
    base = f"/v1/personas/{world.pid}/files/{file_id}/rollback"
    huge = 10**22
    assert world.client.post(base, json={"base_version": huge, "to_version": 1}).status_code == 409
    assert world.client.post(base, json={"base_version": 2, "to_version": huge}).status_code == 422
    assert (
        world.run(
            partial(
                world.service().rollback,
                owner_id=world.owner,
                persona_id=world.pid,
                file=file_id,
                rollback=Rollback(base_version=2, to_version=1),
                actor=FileActor(source="user", actor_id=world.owner),
            )
        ).version.version
        == 3
    )
