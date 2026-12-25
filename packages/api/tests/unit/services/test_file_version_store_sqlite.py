"""Spec FV0 T8: ``PostgresFileVersionStore`` on the community SQLite engine (ruling A).

The same store runs on Postgres under RLS (``tests/integration/test_file_version_store.py``);
here its own owner predicate is the only scoping, so these tests also prove that predicate.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

import pytest
from persona.errors import PersonaNotFoundError
from persona.files.errors import StaleFileVersionError
from persona.files.model import VersionContent
from persona.files.ports import FileVersionStore
from persona_api.db.community import (
    build_community_metadata,
    create_community_schema,
    ensure_owner,
    make_community_engine,
)
from persona_api.services.file_version_store import PostgresFileVersionStore
from sqlalchemy import insert, select, text

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.engine import Engine

_COMMUNITY = build_community_metadata()


def _content(n: int) -> VersionContent:
    digest = f"{n:032x}"
    return VersionContent(
        workspace_path=f"files/{digest}/report.docx", content_hash=digest, size_bytes=100 + n
    )


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    engine = make_community_engine(tmp_path / "community.db")
    create_community_schema(engine)
    personas, conversations = _COMMUNITY.tables["personas"], _COMMUNITY.tables["conversations"]
    for owner in ("owner_a", "owner_b"):
        ensure_owner(engine, owner_id=owner, email=f"{owner}@example.com")
        with engine.begin() as conn:
            for persona in ("p1", "p2"):
                conn.execute(
                    insert(personas).values(id=f"{persona}_{owner}", owner_id=owner, yaml="x")
                )
                conn.execute(
                    insert(conversations).values(
                        id=f"c_{persona}_{owner}", owner_id=owner, persona_id=f"{persona}_{owner}"
                    )
                )
    return engine


def _create(store: PostgresFileVersionStore, owner: str = "owner_a", **values: Any) -> str:  # noqa: ANN401
    arguments: dict[str, Any] = {
        "persona_id": f"p1_{owner}",
        "origin": "produced",
        "kind": "docx",
        "display_name": "report.docx",
        "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "content": _content(1),
        "source": "persona_self",
        "actor": f"p1_{owner}",
        "conversation_id": f"c_p1_{owner}",
        **values,
    }
    return store.create_file(**arguments).file.file_id


def _rows(engine: Engine) -> list[tuple[Any, ...]]:
    with engine.connect() as conn:
        heads = conn.execute(text("SELECT id, head_version FROM files ORDER BY id")).all()
        versions = conn.execute(
            text("SELECT file_id, version FROM file_versions ORDER BY file_id, version")
        ).all()
    return [tuple(r) for r in heads] + [tuple(r) for r in versions]


def test_the_store_is_the_core_port(engine: Engine) -> None:
    assert isinstance(PostgresFileVersionStore(engine, "owner_a"), FileVersionStore)


def test_a_new_file_is_version_1_with_its_provenance(engine: Engine) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    result = store.create_file(
        persona_id="p1_owner_a",
        origin="uploaded",
        kind="docx",
        display_name="lease.docx",
        media_type="application/octet-stream",
        content=_content(1),
        source="user",
        actor="owner_a",
        conversation_id="c_p1_owner_a",
        document_ref="doc_1",
    )
    file_id = result.file.file_id
    assert (result.changed, result.file.head_version, result.file.document_ref) == (
        True,
        1,
        "doc_1",
    )
    assert result.version.model_dump(exclude={"created_at"}) == {
        "file_id": file_id,
        "version": 1,
        "workspace_path": _content(1).workspace_path,
        "content_hash": _content(1).content_hash,
        "size_bytes": 101,
        "source": "user",
        "actor": "owner_a",
        "conversation_id": "c_p1_owner_a",
        "operations": (),
        "restored_from": None,
    }
    assert result.file.created_at.tzinfo is not None
    assert store.get_file(file_id) == result.file
    assert store.head(file_id) == 1
    assert store.versions(file_id) == (result.version,)
    assert store.version(file_id, 1) == result.version


def test_an_edit_moves_the_head_and_a_stale_base_records_nothing(engine: Engine) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    file_id = _create(store)
    operations = ({"op": "replace_run_text", "paragraph": 1, "run": 1, "text": "x"},)
    edited = store.append_version(
        file_id,
        base_version=1,
        content=_content(2),
        source="persona_self",
        actor="p1_owner_a",
        conversation_id="c_p1_owner_a",
        operations=operations,
    )
    assert (edited.file.head_version, edited.version.version) == (2, 2)
    assert edited.version.operations == operations
    assert edited.file.updated_at >= edited.file.created_at
    before = _rows(engine)
    with pytest.raises(StaleFileVersionError) as caught:
        store.append_version(
            file_id, base_version=1, content=_content(3), source="user", actor="owner_a"
        )
    assert (caught.value.base_version, caught.value.head_version) == (1, 2)
    assert _rows(engine) == before
    with pytest.raises(StaleFileVersionError) as ahead:
        store.append_version(
            file_id, base_version=5, content=_content(3), source="user", actor="owner_a"
        )
    assert ahead.value.head_version == 2


def test_a_rollback_records_the_earlier_bytes_with_restored_from(engine: Engine) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    file_id = _create(store)
    store.append_version(
        file_id, base_version=1, content=_content(2), source="persona_self", actor="p1_owner_a"
    )
    restored = store.rollback(file_id, base_version=2, to_version=1, source="user", actor="owner_a")
    first = store.version(file_id, 1)
    assert restored.version.model_dump(exclude={"created_at"}) == {
        "file_id": file_id,
        "version": 3,
        "workspace_path": first.workspace_path,
        "content_hash": first.content_hash,
        "size_bytes": first.size_bytes,
        "source": "user",
        "actor": "owner_a",
        "conversation_id": None,
        "operations": (),
        "restored_from": 1,
    }
    assert [v.version for v in store.versions(file_id)] == [1, 2, 3]  # append-only
    assert store.version(file_id, 2).content_hash == _content(2).content_hash


@pytest.mark.parametrize("to_version", [0, 3, 4, -1])
def test_a_rollback_to_no_earlier_version_records_nothing(engine: Engine, to_version: int) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    file_id = _create(store)
    store.append_version(
        file_id, base_version=1, content=_content(2), source="user", actor="owner_a"
    )
    before = _rows(engine)
    with pytest.raises(PersonaNotFoundError):
        store.rollback(file_id, base_version=2, to_version=to_version, source="user", actor="o")
    assert _rows(engine) == before


def test_a_rollback_on_a_stale_base_records_nothing(engine: Engine) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    file_id = _create(store)
    store.append_version(
        file_id, base_version=1, content=_content(2), source="user", actor="owner_a"
    )
    before = _rows(engine)
    with pytest.raises(StaleFileVersionError) as caught:
        store.rollback(file_id, base_version=1, to_version=1, source="user", actor="owner_a")
    assert caught.value.head_version == 2
    assert _rows(engine) == before


@pytest.mark.parametrize(
    ("values", "missing"),
    [
        ({"persona_id": "p1_owner_b", "conversation_id": None}, "persona_id"),
        ({"conversation_id": "c_p1_owner_b"}, "conversation_id"),
        ({"conversation_id": "c_p2_owner_a"}, "conversation_id"),  # another persona's
        ({"persona_id": "nobody", "conversation_id": None}, "persona_id"),
        ({"conversation_id": "nowhere"}, "conversation_id"),
    ],
)
def test_a_file_cannot_name_a_persona_or_conversation_the_owner_cannot_see(
    engine: Engine, values: dict[str, Any], missing: str
) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    with pytest.raises(PersonaNotFoundError) as caught:
        _create(store, **values)
    assert missing in caught.value.context
    assert _rows(engine) == []


def test_another_owner_sees_and_changes_nothing(engine: Engine) -> None:
    mine = PostgresFileVersionStore(engine, "owner_a")
    file_id = _create(mine)
    theirs = PostgresFileVersionStore(engine, "owner_b")
    before = _rows(engine)
    for call in (
        lambda: theirs.get_file(file_id),
        lambda: theirs.head(file_id),
        lambda: theirs.versions(file_id),
        lambda: theirs.version(file_id, 1),
        lambda: theirs.append_version(
            file_id, base_version=1, content=_content(2), source="user", actor="owner_b"
        ),
        lambda: theirs.rollback(file_id, base_version=1, to_version=1, source="user", actor="b"),
    ):
        with pytest.raises(PersonaNotFoundError):
            call()
    assert _rows(engine) == before


def test_unknown_files_and_versions_are_not_found(engine: Engine) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    file_id = _create(store)
    with pytest.raises(PersonaNotFoundError):
        store.get_file("nope")
    with pytest.raises(PersonaNotFoundError):
        store.version(file_id, 2)
    with pytest.raises(PersonaNotFoundError):
        store.append_version(
            "nope", base_version=1, content=_content(2), source="user", actor="owner_a"
        )


def test_racing_writers_on_sqlite_leave_one_winner(engine: Engine) -> None:
    """Judged from the rows: one version 2, every other writer stale with head 2."""
    store = PostgresFileVersionStore(engine, "owner_a")
    file_id = _create(store)
    barrier, outcomes = threading.Barrier(6), []

    def _write(n: int) -> None:
        barrier.wait()
        try:
            store.append_version(
                file_id, base_version=1, content=_content(10 + n), source="user", actor=f"w{n}"
            )
            outcomes.append("won")
        except StaleFileVersionError as stale:
            outcomes.append(f"stale@{stale.head_version}")

    threads = [threading.Thread(target=_write, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["stale@2"] * 5 + ["won"]
    with engine.connect() as conn:
        versions = (
            conn.execute(select(_COMMUNITY.tables["file_versions"].c.version).order_by("version"))
            .scalars()
            .all()
        )
    assert versions == [1, 2]
    assert store.head(file_id) == 2


@pytest.mark.parametrize("to_version", [2, 3])
def test_a_rollback_to_a_middle_version_records_exactly_its_bytes(
    engine: Engine, to_version: int
) -> None:
    """Every version's contents differ (path, hash and size), so a copy of a neighbour
    cannot pass for version K."""
    store = PostgresFileVersionStore(engine, "owner_a")
    file_id = _create(store)
    for base in (1, 2, 3):
        store.append_version(
            file_id, base_version=base, content=_content(base + 1), source="user", actor="o"
        )
    restored = store.rollback(
        file_id, base_version=4, to_version=to_version, source="user", actor="owner_a"
    )

    def _bytes(version: Any) -> tuple[str, str, int]:  # noqa: ANN401
        return (version.workspace_path, version.content_hash, version.size_bytes)

    wanted = _bytes(store.version(file_id, to_version))
    assert (restored.version.version, restored.version.restored_from) == (5, to_version)
    assert _bytes(restored.version) == wanted
    assert _bytes(restored.version) != _bytes(store.version(file_id, to_version - 1))
    assert _bytes(restored.version) != _bytes(store.version(file_id, to_version + 1))
    assert _bytes(store.version(file_id, 5)) == wanted  # as stored, not only as returned


# ----- Spec FV0 T9a: lazy registration (D-FV0-02) ---------------------------------------


def _legacy(store: PostgresFileVersionStore, **values: Any) -> Any:  # noqa: ANN401
    arguments: dict[str, Any] = {
        "persona_id": "p1_owner_a",
        "legacy_ref": "uploads/report.docx",
        "origin": "produced",
        "kind": "docx",
        "display_name": "report.docx",
        "media_type": "application/octet-stream",
        "content": VersionContent(
            workspace_path="uploads/report.docx", content_hash="a" * 32, size_bytes=7
        ),
        "source": "system",
        "actor": "legacy",
        **values,
    }
    return store.register_legacy(**arguments)


def test_a_legacy_file_registers_once_and_then_is_found(engine: Engine) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    first = _legacy(store)
    again = _legacy(store)
    assert (first.changed, again.changed) == (True, False)
    assert again.file == first.file
    assert again.version == first.version
    assert first.version.workspace_path == "uploads/report.docx"  # the existing path
    assert _rows(engine) == [(first.file.file_id, 1), (first.file.file_id, 1)]


def test_a_pre_fv0_document_registers_once_by_its_doc_ref(engine: Engine) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    values = {
        "legacy_ref": "conversations/c_p1_owner_a/documents/d1.docx",
        "origin": "uploaded",
        "conversation_id": "c_p1_owner_a",
        "document_ref": "d1",
    }
    first = _legacy(store, **values)
    # The same document under another legacy spelling still converges on its doc key.
    again = _legacy(store, **{**values, "legacy_ref": "conversations/x/../c_p1_owner_a/d1"})
    assert (first.changed, again.changed, again.file.file_id) == (True, False, first.file.file_id)


def test_racing_first_resolves_on_sqlite_register_exactly_one_file(engine: Engine) -> None:
    store = PostgresFileVersionStore(engine, "owner_a")
    barrier, outcomes = threading.Barrier(6), []

    def _resolve() -> None:
        barrier.wait()
        outcomes.append(_legacy(store).changed)

    threads = [threading.Thread(target=_resolve) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == [False] * 5 + [True]
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM files")).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM file_versions")).scalar_one() == 1


def test_another_owner_cannot_register_into_this_persona(engine: Engine) -> None:
    with pytest.raises(PersonaNotFoundError):
        _legacy(PostgresFileVersionStore(engine, "owner_b"))
    assert _rows(engine) == []


def test_a_delete_never_removes_bytes_a_producer_registers_meanwhile_on_sqlite(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T10's race ruling on SQLite (``BEGIN IMMEDIATE``): the delete checks, the producer
    registers the same bytes, the delete removes. Forced by hooks; see ``_path_lock_race``."""
    import _path_lock_race  # noqa: PLC0415 - the shared interleaving

    seen = _path_lock_race.run(
        monkeypatch, engine=engine, root=tmp_path / "ws", owner="owner_a", persona="p1_owner_a"
    )
    assert seen["error"] is None
    assert (seen["refused"], seen["registered_first"]) == (True, False)
    assert seen["path"] == seen["deleted_path"]
    assert seen["bytes_survive"]
    with engine.connect() as conn:  # only the producer's file is left, naming the bytes
        paths = conn.execute(text("SELECT workspace_path FROM file_versions")).scalars().all()
    assert paths == [seen["path"]]
