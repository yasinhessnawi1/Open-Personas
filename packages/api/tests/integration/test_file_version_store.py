"""Spec FV0 T8: ``PostgresFileVersionStore`` on Postgres, as the app role under RLS.

- N writers race on one base: exactly one wins and the rest are stale with the right
  head, judged from the rows. A second test holds the winner inside its transaction, so
  the loser's compare-and-set is shown to wait on the row lock and then find the head
  moved.
- The store's own queries under RLS: another owner sees and changes nothing, even with
  the store's owner predicate taken away (only RLS is left; see the mutations).
- ``create_file`` refuses another owner's persona or conversation.
- Rollback and provenance (D-FV0-20).
"""

# ruff: noqa: PLC0415, SLF001 - fixture-local imports; the lock test wraps a private step.
from __future__ import annotations

import os
import threading
from typing import TYPE_CHECKING, Any

import pytest
from persona.errors import PersonaNotFoundError
from persona.files.errors import StaleFileVersionError
from persona.files.model import VersionContent
from persona_api.services.file_version_store import PostgresFileVersionStore
from sqlalchemy import create_engine, text

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine

pytestmark = pytest.mark.integration

WRITERS = 8


def _content(n: int) -> VersionContent:
    digest = f"{n:032x}"
    return VersionContent(
        workspace_path=f"files/{digest}/report.docx", content_hash=digest, size_bytes=100 + n
    )


@pytest.fixture
def seeded(migrated_engine: Engine) -> Engine:
    with migrated_engine.begin() as conn:
        for owner in ("user_a", "user_b"):
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:o, :e)"),
                {"o": owner, "e": f"{owner}@example.com"},
            )
            conn.execute(
                text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :o, 'name: x')"),
                {"p": f"p_{owner}", "o": owner},
            )
            conn.execute(
                text("INSERT INTO conversations (id, owner_id, persona_id) VALUES (:c, :o, :p)"),
                {"c": f"c_{owner}", "o": owner, "p": f"p_{owner}"},
            )
    return migrated_engine


@pytest.fixture
def app_engine(seeded: Engine) -> Iterator[Engine]:  # noqa: ARG001 - seeds first
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    engine = create_engine(app_url.replace("+asyncpg", "+psycopg"), pool_size=WRITERS + 2)
    yield engine
    engine.dispose()


def _create(store: PostgresFileVersionStore, owner: str = "user_a", **values: Any) -> str:  # noqa: ANN401
    arguments: dict[str, Any] = {
        "persona_id": f"p_{owner}",
        "origin": "produced",
        "kind": "xlsx",
        "display_name": "budget.xlsx",
        "media_type": "application/octet-stream",
        "content": _content(1),
        "source": "persona_self",
        "actor": f"p_{owner}",
        "conversation_id": f"c_{owner}",
        **values,
    }
    return store.create_file(**arguments).file.file_id


def _rows(seeded: Engine, file_id: str) -> tuple[int, list[tuple[int, str]]]:
    with seeded.connect() as conn:  # the superuser: what is really there
        head = conn.execute(
            text("SELECT head_version FROM files WHERE id = :f"), {"f": file_id}
        ).scalar_one()
        versions = conn.execute(
            text("SELECT version, actor FROM file_versions WHERE file_id = :f ORDER BY version"),
            {"f": file_id},
        ).all()
    return head, [(r[0], r[1]) for r in versions]


@pytest.mark.parametrize("round_", range(5))
def test_n_writers_on_one_base_leave_exactly_one_winner(
    seeded: Engine, app_engine: Engine, round_: int
) -> None:
    store = PostgresFileVersionStore(app_engine, "user_a")
    file_id = _create(store)
    barrier = threading.Barrier(WRITERS)
    outcomes: dict[int, str] = {}

    def _write(n: int) -> None:
        barrier.wait()
        try:
            store.append_version(
                file_id,
                base_version=1,
                content=_content(10 + n),
                source="user",
                actor=f"writer_{n}",
            )
            outcomes[n] = "won"
        except StaleFileVersionError as stale:
            outcomes[n] = f"stale@{stale.head_version}"

    threads = [threading.Thread(target=_write, args=(n,)) for n in range(WRITERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [n for n, outcome in outcomes.items() if outcome == "won"]
    assert len(winners) == 1, (round_, outcomes)
    assert sorted(o for o in outcomes.values() if o != "won") == ["stale@2"] * (WRITERS - 1)
    head, versions = _rows(seeded, file_id)
    assert (head, versions) == (2, [(1, "p_user_a"), (2, f"writer_{winners[0]}")])


def test_a_second_writer_waits_on_the_row_lock_then_finds_the_head_moved(
    seeded: Engine, app_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The winner is held inside its transaction (after its update, before its insert);
    the second writer's compare-and-set must wait, then see the new head."""
    store = PostgresFileVersionStore(app_engine, "user_a")
    file_id = _create(store)
    inside, release, second_done = threading.Event(), threading.Event(), threading.Event()
    insert_version = PostgresFileVersionStore._insert_version
    holding = threading.local()

    def _held(self: PostgresFileVersionStore, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if getattr(holding, "hold", False):
            inside.set()
            assert release.wait(10)
        insert_version(self, *args, **kwargs)

    outcome: list[str] = []

    def _first() -> None:
        holding.hold = True
        store.append_version(
            file_id, base_version=1, content=_content(2), source="user", actor="first"
        )

    def _second() -> None:
        try:
            store.append_version(
                file_id, base_version=1, content=_content(3), source="user", actor="second"
            )
            outcome.append("won")
        except StaleFileVersionError as stale:
            outcome.append(f"stale@{stale.head_version}")
        second_done.set()

    monkeypatch.setattr(PostgresFileVersionStore, "_insert_version", _held)
    first = threading.Thread(target=_first)
    first.start()
    assert inside.wait(10)
    second = threading.Thread(target=_second)
    second.start()
    assert not second_done.wait(1)  # blocked on the first writer's row lock
    release.set()
    first.join()
    second.join()
    assert outcome == ["stale@2"]
    assert _rows(seeded, file_id) == (2, [(1, "p_user_a"), (2, "first")])


def test_rollback_and_provenance_on_postgres(seeded: Engine, app_engine: Engine) -> None:
    store = PostgresFileVersionStore(app_engine, "user_a")
    file_id = _create(store)
    operations = ({"op": "set_cells", "sheet": "S", "cells": [{"ref": "A1", "value": 1}]},)
    store.append_version(
        file_id,
        base_version=1,
        content=_content(2),
        source="persona_self",
        actor="p_user_a",
        conversation_id="c_user_a",
        operations=operations,
    )
    restored = store.rollback(file_id, base_version=2, to_version=1, source="user", actor="user_a")
    versions = store.versions(file_id)
    assert [(v.version, v.source, v.actor, v.restored_from) for v in versions] == [
        (1, "persona_self", "p_user_a", None),
        (2, "persona_self", "p_user_a", None),
        (3, "user", "user_a", 1),
    ]
    # A list leaves the operations out; one version read by its number has them.
    assert [v.operations for v in versions] == [(), (), ()]
    assert [store.version(file_id, n).operations for n in (1, 2, 3)] == [(), operations, ()]
    assert [v.version for v in store.versions(file_id, after=1, limit=1)] == [2]
    assert (restored.version.content_hash, restored.version.workspace_path) == (
        versions[0].content_hash,
        versions[0].workspace_path,
    )
    assert restored.file.head_version == 3
    with seeded.connect() as conn:  # the JSON as stored
        stored = (
            conn.execute(
                text("SELECT operations FROM file_versions WHERE file_id = :f ORDER BY version"),
                {"f": file_id},
            )
            .scalars()
            .all()
        )
    assert stored == [[], [dict(operations[0])], []]


def test_another_owner_sees_and_changes_nothing_through_the_store(
    seeded: Engine, app_engine: Engine
) -> None:
    file_id = _create(PostgresFileVersionStore(app_engine, "user_a"))
    theirs = PostgresFileVersionStore(app_engine, "user_b")
    for call in (
        lambda: theirs.get_file(file_id),
        lambda: theirs.versions(file_id),
        lambda: theirs.version(file_id, 1),
        lambda: theirs.append_version(
            file_id, base_version=1, content=_content(2), source="user", actor="user_b"
        ),
        lambda: theirs.rollback(
            file_id, base_version=1, to_version=1, source="user", actor="user_b"
        ),
    ):
        with pytest.raises(PersonaNotFoundError):
            call()
    assert _rows(seeded, file_id) == (1, [(1, "p_user_a")])


def test_rls_alone_hides_another_owners_rows_from_the_stores_queries(app_engine: Engine) -> None:
    """The store's lookups with its owner predicate left out, in the other owner's RLS
    session: nothing comes back and nothing moves. RLS holds without the predicate (and
    the predicate holds without RLS, on SQLite: the unit tests)."""
    from persona_api.db.engine import rls_connection
    from persona_api.db.models import file_versions as versions_t
    from persona_api.db.models import files as files_t
    from sqlalchemy import select, update

    file_id = _create(PostgresFileVersionStore(app_engine, "user_a"))
    with rls_connection(app_engine, "user_b") as conn:
        assert conn.execute(select(files_t).where(files_t.c.id == file_id)).first() is None
        assert conn.execute(select(versions_t).where(versions_t.c.file_id == file_id)).all() == []
        moved = conn.execute(
            update(files_t)
            .where(files_t.c.id == file_id, files_t.c.head_version == 1)
            .values(head_version=files_t.c.head_version + 1)
            .returning(files_t.c.head_version)
        ).first()
    assert moved is None
    with rls_connection(app_engine, "user_a") as conn:
        assert conn.execute(select(files_t.c.head_version)).scalar_one() == 1


@pytest.mark.parametrize(
    ("values", "missing"),
    [
        ({"persona_id": "p_user_b", "conversation_id": None}, "persona_id"),
        ({"conversation_id": "c_user_b"}, "conversation_id"),
    ],
)
def test_create_file_refuses_another_owners_persona_or_conversation(
    seeded: Engine, app_engine: Engine, values: dict[str, Any], missing: str
) -> None:
    store = PostgresFileVersionStore(app_engine, "user_a")
    with pytest.raises(PersonaNotFoundError) as caught:
        _create(store, **values)
    assert missing in caught.value.context
    with seeded.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM files")).scalar_one() == 0


def test_without_its_check_the_database_alone_would_take_another_owners_conversation(
    seeded: Engine, app_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why the store checks (ruling on finding 3): the plain foreign key accepts it."""
    store = PostgresFileVersionStore(app_engine, "user_a")
    monkeypatch.setattr(store, "_check_home", lambda *_: None)
    _create(store, conversation_id="c_user_b")
    with seeded.connect() as conn:
        assert conn.execute(text("SELECT conversation_id FROM files")).scalar_one() == "c_user_b"


@pytest.mark.parametrize("to_version", [2, 3])
def test_a_rollback_to_a_middle_version_records_exactly_its_bytes(
    seeded: Engine, app_engine: Engine, to_version: int
) -> None:
    """Every version's contents differ (path, hash and size), so a copy of a neighbour
    cannot pass for version K. Judged from the rows as stored."""
    store = PostgresFileVersionStore(app_engine, "user_a")
    file_id = _create(store)
    for base in (1, 2, 3):
        store.append_version(
            file_id, base_version=base, content=_content(base + 1), source="user", actor="u"
        )
    restored = store.rollback(
        file_id, base_version=4, to_version=to_version, source="user", actor="user_a"
    )
    with seeded.connect() as conn:
        rows = {
            r[0]: (r[1], r[2], r[3], r[4])
            for r in conn.execute(
                text(
                    "SELECT version, workspace_path, content_hash, size_bytes, restored_from "
                    "FROM file_versions WHERE file_id = :f"
                ),
                {"f": file_id},
            )
        }
    assert sorted(rows) == [1, 2, 3, 4, 5]
    assert rows[5] == (*rows[to_version][:3], to_version)
    assert rows[5][:3] != rows[to_version - 1][:3]
    assert rows[5][:3] != rows[to_version + 1][:3]
    assert (restored.version.content_hash, restored.file.head_version) == (rows[5][1], 5)


# ----- Spec FV0 T9a: lazy registration races (D-FV0-02) ----------------------------------


@pytest.mark.parametrize("round_", range(3))
def test_racing_first_resolves_register_exactly_one_file(
    seeded: Engine, app_engine: Engine, tmp_path: Path, round_: int
) -> None:
    """N first resolves of one legacy ref at once, through the real registrar (it reads
    the legacy bytes through FileStorage): one file, one version, everyone gets it."""
    from persona_api.services.file_registry import FileRegistrar
    from persona_api.storage import LocalFileStorage

    storage = LocalFileStorage(tmp_path)
    storage.put("user_a/p_user_a/uploads/report.docx", b"legacy bytes")
    barrier = threading.Barrier(WRITERS)
    outcomes: dict[int, tuple[bool, str]] = {}

    def _resolve(n: int) -> None:
        registrar = FileRegistrar(
            rls_engine=app_engine, file_storage=storage, owner_id="user_a", persona_id="p_user_a"
        )
        barrier.wait()
        result = registrar.register_legacy(
            "uploads/report.docx",
            name="report.docx",
            origin="produced",
            source="system",
            actor="legacy",
        )
        outcomes[n] = (result.changed, result.file.file_id)

    threads = [threading.Thread(target=_resolve, args=(n,)) for n in range(WRITERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(changed for changed, _ in outcomes.values()) == [False] * (WRITERS - 1) + [
        True
    ], (round_, outcomes)
    with seeded.connect() as conn:
        files = conn.execute(text("SELECT id, legacy_ref FROM files")).all()
        versions = conn.execute(text("SELECT file_id, workspace_path FROM file_versions")).all()
    assert len(files) == 1
    assert {file_id for _, file_id in outcomes.values()} == {files[0][0]}
    assert [tuple(v) for v in versions] == [(files[0][0], "uploads/report.docx")]


def test_racing_first_resolves_of_a_pre_fv0_document_register_one_file(
    seeded: Engine, app_engine: Engine, tmp_path: Path
) -> None:
    """A T0 document from before FV0: its bytes are copied to files/ first, and the
    document key (conversation, doc ref) converges the race."""
    from persona_api.services.file_registry import FileRegistrar, version_path
    from persona_api.storage import LocalFileStorage

    storage = LocalFileStorage(tmp_path)
    ref = "conversations/c_user_a/documents/d1.docx"
    storage.put(f"user_a/p_user_a/{ref}", b"document bytes")
    barrier = threading.Barrier(WRITERS)

    def _resolve() -> None:
        registrar = FileRegistrar(
            rls_engine=app_engine, file_storage=storage, owner_id="user_a", persona_id="p_user_a"
        )
        barrier.wait()
        registrar.register_legacy(
            ref,
            name="lease.docx",
            origin="uploaded",
            source="user",
            actor="user_a",
            conversation_id="c_user_a",
            document_ref="d1",
            copy=True,
        )

    threads = [threading.Thread(target=_resolve) for _ in range(WRITERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with seeded.connect() as conn:
        files = conn.execute(text("SELECT document_ref, legacy_ref FROM files")).all()
        versions = conn.execute(text("SELECT workspace_path FROM file_versions")).scalars().all()
    assert [tuple(f) for f in files] == [("d1", ref)]
    assert versions == [version_path(b"document bytes", "lease.docx")]


def test_a_pre_fv0_document_met_under_another_spelling_is_the_same_file(
    seeded: Engine, app_engine: Engine
) -> None:
    """The document key (conversation, doc ref) finds it when the legacy ref differs."""
    store = PostgresFileVersionStore(app_engine, "user_a")
    content = _content(1)
    values: dict[str, Any] = {
        "persona_id": "p_user_a",
        "origin": "uploaded",
        "kind": "docx",
        "display_name": "lease.docx",
        "media_type": "application/octet-stream",
        "content": content,
        "source": "user",
        "actor": "user_a",
        "conversation_id": "c_user_a",
        "document_ref": "d1",
    }
    first = store.register_legacy(legacy_ref="conversations/c_user_a/documents/d1.docx", **values)
    again = store.register_legacy(legacy_ref="conversations/c_user_a/documents/./d1.docx", **values)
    assert (first.changed, again.changed) == (True, False)
    assert again.file.file_id == first.file.file_id
    with seeded.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM files")).scalar_one() == 1


def test_a_delete_never_removes_bytes_a_producer_registers_meanwhile(
    seeded: Engine, app_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T10's race ruling on Postgres (the advisory lock): the delete checks, the producer
    registers the same bytes, the delete removes. Forced by hooks; see ``_path_lock_race``."""
    import _path_lock_race

    seen = _path_lock_race.run(
        monkeypatch, engine=app_engine, root=tmp_path / "ws", owner="user_a", persona="p_user_a"
    )
    assert seen["error"] is None
    assert (seen["refused"], seen["registered_first"]) == (True, False)
    assert seen["path"] == seen["deleted_path"]
    assert seen["bytes_survive"]
    with seeded.connect() as conn:  # only the producer's file is left, naming the bytes
        paths = conn.execute(text("SELECT workspace_path FROM file_versions")).scalars().all()
    assert paths == [seen["path"]]


def test_a_persona_write_never_records_a_file_at_a_path_another_file_uses(
    seeded: Engine, app_engine: Engine
) -> None:
    """Review B second pass, C-3 (a), as the app role: under the path's lock, nothing is
    put and nothing is recorded, in any letter case of the path."""
    from persona_api.services.file_version_store import PathInUseError  # noqa: PLC0415

    store = PostgresFileVersionStore(app_engine, "user_a")
    users = _create(store, origin="uploaded", source="user", actor="user_a")
    put: list[str] = []
    for path in (_content(1).workspace_path, _content(1).workspace_path.upper()):
        content = VersionContent(workspace_path=path, content_hash=f"{1:032x}", size_bytes=101)
        with pytest.raises(PathInUseError) as taken:
            _create(store, content=content, put=lambda: put.append("put"), exclusive_path=True)
        assert taken.value.file_id == users
    assert put == []
    with seeded.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM files")).scalar_one() == 1
    assert store.file_for_ref("p_user_a", _content(1).workspace_path, "c_user_a") == users


def test_a_persona_edit_is_kept_off_an_uploads_path_but_may_share_its_own(
    seeded: Engine,  # noqa: ARG001 - the rows it seeds
    app_engine: Engine,
) -> None:
    """Review B third pass, D-1 and D-4, as the app role: ``append_version`` refuses a
    persona's edit onto an upload's path, and lets it share the persona's own output's;
    the reference check folds ``ı`` like an upcasing disk."""
    from persona_api.services.file_version_store import PathInUseError  # noqa: PLC0415

    store = PostgresFileVersionStore(app_engine, "user_a")
    users = _create(store, origin="uploaded", source="user", actor="user_a")
    own = _create(store, content=_content(2))
    mine = _create(store, content=_content(3))
    with pytest.raises(PathInUseError) as taken:
        store.append_version(
            mine,
            base_version=1,
            content=_content(1),
            source="persona_self",
            actor="p_user_a",
            exclusive_path=True,
        )
    assert taken.value.file_id == users
    shared = store.append_version(
        mine,
        base_version=1,
        content=_content(2),
        source="persona_self",
        actor="p_user_a",
        exclusive_path=True,
    )
    assert (shared.version.version, shared.version.workspace_path) == (
        2,
        _content(2).workspace_path,
    )
    assert own != mine
    removed: list[str] = []
    dotless = "fıles/" + _content(1).workspace_path.split("/", 1)[1]
    assert not store.remove_if_unreferenced("p_user_a", dotless, lambda: removed.append("x"))
    assert removed == []


def test_a_refused_write_puts_nothing_and_a_failed_put_is_taken_back(
    seeded: Engine, app_engine: Engine
) -> None:
    store = PostgresFileVersionStore(app_engine, "user_a")
    did: list[str] = []
    hooks: dict[str, Any] = {
        "put": lambda: did.append("put"),
        "discard": lambda: did.append("discard"),
    }
    with pytest.raises(PersonaNotFoundError):
        _create(store, conversation_id="c_gone", put=hooks["put"])
    file_id = _create(store)
    with pytest.raises(StaleFileVersionError):
        store.append_version(
            file_id,
            base_version=7,
            content=_content(2),
            source="user",
            actor="user_a",
            put=hooks["put"],
        )
    assert did == []

    def _full() -> None:
        did.append("put")
        raise OSError

    with pytest.raises(OSError):  # noqa: PT011 - the storage's own failure
        store.append_version(
            file_id,
            base_version=1,
            content=_content(2),
            source="user",
            actor="user_a",
            put=_full,
            discard=hooks["discard"],
        )
    assert did == ["put", "discard"]
    assert _rows(seeded, file_id) == (1, [(1, "p_user_a")])


def test_a_personas_delete_waits_for_a_version_being_stored(
    seeded: Engine, app_engine: Engine
) -> None:
    """The new file's row holds its persona, so an erasure removes the persona's folder only
    after the bytes are in it."""
    store = PostgresFileVersionStore(app_engine, "user_a")
    order: list[str] = []
    deleted = threading.Event()

    def _erase() -> None:
        with seeded.begin() as conn:
            conn.execute(text("DELETE FROM personas WHERE id = 'p_user_a'"))
        order.append("deleted")
        deleted.set()

    eraser = threading.Thread(target=_erase)

    def _put() -> None:
        eraser.start()
        assert not deleted.wait(1)
        order.append("stored")

    _create(store, put=_put)
    eraser.join(10)
    assert order == ["stored", "deleted"]
    with seeded.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM files")).scalar_one() == 0


def test_a_personas_name_moves_to_what_it_wrote_last(app_engine: Engine) -> None:
    from persona_api.services.file_names import PersonaFileNames

    store = PostgresFileVersionStore(app_engine, "user_a")
    names = PersonaFileNames(app_engine, "user_a", store)
    first = _create(store, content=_content(1))
    _create(store, content=_content(2), origin="uploaded", source="user", actor="user_a")

    def _means(n: int) -> str | None:
        return names.file_for(
            "p_user_a",
            "out/budget.xlsx",
            display_name="budget.xlsx",
            content_hash=_content(n).content_hash,
        )

    assert _means(1) == first
    assert store.names([first]) == {
        first: ("out/budget.xlsx", frozenset({_content(1).content_hash}))
    }
    assert _means(2) is None  # the user's upload of those bytes is not the persona's
    second = _create(store, content=_content(3))
    assert _means(3) == second
    assert store.names([first, second]).keys() == {second}
