"""Spec FV0 T8: migration 076, ``files`` and ``file_versions`` on Postgres.

- The migration on a deployed database: upgrade, downgrade (in the stated order, leaving
  every other table), upgrade again; RLS ENABLE and FORCE with ``user_isolation`` on both.
- The migrated tables match the canonical model (the alembic comparison, and every named
  constraint and index).
- RLS: two owners see only their own rows; nothing is visible or writable with no owner.
- Every constraint, violated once.
"""

# ruff: noqa: PLC0415 - imports local to the fixtures and helpers.
from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from persona_api.db import models
from sqlalchemy import MetaData, create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Connection, Engine

pytestmark = pytest.mark.integration

_API_DIR = Path(__file__).resolve().parents[2]
_TABLES = ("files", "file_versions")
_PREDICATE = "(owner_id = current_setting('app.current_user_id'::text, true))"


def _config(url: str) -> Config:
    cfg = Config(str(_API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_API_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@pytest.fixture
def clean_db(database_url: str) -> Iterator[str]:
    def _reset() -> None:
        engine = create_engine(database_url)
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        engine.dispose()

    _reset()
    yield database_url
    _reset()


def _rls(url: str) -> dict[str, tuple[Any, ...]]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            flags = {
                r[0]: (r[1], r[2])
                for r in conn.execute(
                    text(
                        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                        "WHERE relname IN ('files', 'file_versions') AND relkind = 'r'"
                    )
                )
            }
            policies = {
                r[0]: (r[1], r[2], r[3])
                for r in conn.execute(
                    text(
                        "SELECT tablename, policyname, qual, with_check FROM pg_policies "
                        "WHERE tablename IN ('files', 'file_versions')"
                    )
                )
            }
    finally:
        engine.dispose()
    return {t: (*flags[t], *policies.get(t, ())) for t in flags}


def _tables(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_076_round_trips_on_a_deployed_database(clean_db: str) -> None:
    cfg = _config(clean_db)
    command.upgrade(cfg, "head")  # fresh: 001's create_all built them, 076 adds the RLS
    expected = (True, True, "user_isolation", _PREDICATE, _PREDICATE)
    assert _rls(clean_db) == {"files": expected, "file_versions": expected}
    before = _tables(clean_db)

    command.downgrade(cfg, "075_document_index_backlog")
    assert _rls(clean_db) == {}
    assert _tables(clean_db) == before - set(_TABLES)  # only these two go

    command.upgrade(cfg, "head")  # a deployed database: 076 genuinely creates them
    assert _rls(clean_db) == {"files": expected, "file_versions": expected}
    assert _tables(clean_db) == before


def test_the_downgrade_drops_in_the_stated_order() -> None:
    """Policies, NO FORCE, DISABLE, then file_versions, then files."""
    source = (_API_DIR / "alembic" / "versions" / "076_file_versions.py").read_text()
    body = source[source.index("def downgrade") :]
    order = [
        body.index("DROP POLICY"),
        body.index("NO FORCE ROW LEVEL SECURITY"),
        body.index("DISABLE ROW LEVEL SECURITY"),
        body.index("file_versions.drop"),
        body.index("files.drop"),
    ]
    assert order == sorted(order)


def test_the_migrated_tables_match_the_model(migrated_engine: Engine) -> None:
    def _ours(obj: Any, name: str | None, type_: str, *_: Any) -> bool:  # noqa: ANN401
        if type_ == "table":
            return name in _TABLES
        table = getattr(obj, "table", None)
        return table is None or table.name in _TABLES

    with migrated_engine.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"include_object": _ours, "compare_type": True}
        )
        assert compare_metadata(context, models.metadata) == []
        live = MetaData()
        live.reflect(conn, only=list(_TABLES))
    insp = inspect(migrated_engine)
    for name in _TABLES:
        model = models.metadata.tables[name]
        checks = {c["name"] for c in insp.get_check_constraints(name)}
        uniques = {c["name"] for c in insp.get_unique_constraints(name)}
        keys = {(k["name"], k["options"].get("ondelete")) for k in insp.get_foreign_keys(name)}
        indexes = {i["name"] for i in insp.get_indexes(name) if not i.get("duplicates_constraint")}
        model_checks = {
            c.name for c in model.constraints if c.__class__.__name__ == "CheckConstraint"
        }
        model_uniques = {
            c.name for c in model.constraints if c.__class__.__name__ == "UniqueConstraint"
        }
        model_keys = {(k.name, k.ondelete) for k in model.foreign_key_constraints}
        named_keys = {k for k in keys if not k[0].endswith("_fkey")}
        assert checks == model_checks
        assert uniques == model_uniques
        assert named_keys == {k for k in model_keys if k[0] is not None}
        assert indexes == {i.name for i in model.indexes}
        assert {c.name for c in live.tables[name].columns} == {c.name for c in model.columns}


# ----- RLS --------------------------------------------------------------------------------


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
    engine = create_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield engine
    engine.dispose()


def _insert_file(conn: Connection, owner: str, file_id: str, **values: Any) -> None:  # noqa: ANN401
    row = {
        "id": file_id,
        "owner_id": owner,
        "persona_id": f"p_{owner}",
        "conversation_id": None,
        "origin": "produced",
        "kind": "docx",
        "display_name": "a.docx",
        "media_type": "application/octet-stream",
        "head_version": 1,
        "legacy_ref": None,
        "document_ref": None,
        **values,
    }
    conn.execute(
        text(
            "INSERT INTO files (id, owner_id, persona_id, conversation_id, origin, kind, "
            "display_name, media_type, head_version, legacy_ref, document_ref) VALUES "
            "(:id, :owner_id, :persona_id, :conversation_id, :origin, :kind, :display_name, "
            ":media_type, :head_version, :legacy_ref, :document_ref)"
        ),
        row,
    )


def _insert_version(
    conn: Connection,
    owner: str,
    file_id: str,
    version: int,
    **values: Any,  # noqa: ANN401
) -> None:
    row = {
        "file_id": file_id,
        "version": version,
        "owner_id": owner,
        "path": f"files/{'0' * 32}/a.docx",
        "source": "user",
        **values,
    }
    conn.execute(
        text(
            "INSERT INTO file_versions (file_id, version, owner_id, workspace_path, "
            "content_hash, size_bytes, source, actor) VALUES "
            "(:file_id, :version, :owner_id, :path, repeat('0', 32), 10, :source, :owner_id)"
        ),
        row,
    )


def test_each_owner_sees_and_writes_only_its_own_files(app_engine: Engine) -> None:
    from persona_api.db.engine import rls_connection

    for owner in ("user_a", "user_b"):
        with rls_connection(app_engine, owner) as conn:
            _insert_file(conn, owner, f"f_{owner}")
            _insert_version(conn, owner, f"f_{owner}", 1)
    for owner in ("user_a", "user_b"):
        with rls_connection(app_engine, owner) as conn:
            files = conn.execute(text("SELECT id FROM files")).scalars().all()
            versions = conn.execute(text("SELECT file_id FROM file_versions")).scalars().all()
            moved = (
                conn.execute(text("UPDATE files SET head_version = head_version + 1 RETURNING id"))
                .scalars()
                .all()
            )
        assert files == versions == moved == [f"f_{owner}"]


@pytest.mark.parametrize(
    "write",
    [
        # another owner's row: refused by WITH CHECK
        lambda c: _insert_file(c, "user_b", "planted"),
        # a version under one's own owner_id that names another owner's file: the composite FK
        lambda c: _insert_version(c, "user_a", "f_user_b", 2),
        # a version claiming another owner: WITH CHECK
        lambda c: _insert_version(c, "user_b", "f_user_b", 2),
        # a file naming another owner's persona under one's own owner_id: the composite FK
        lambda c: _insert_file(c, "user_a", "f2", persona_id="p_user_b"),
    ],
)
def test_a_write_across_owners_is_refused(app_engine: Engine, write: Any) -> None:  # noqa: ANN401
    from persona_api.db.engine import rls_connection

    with rls_connection(app_engine, "user_b") as conn:
        _insert_file(conn, "user_b", "f_user_b")
    with pytest.raises(DBAPIError), rls_connection(app_engine, "user_a") as conn:
        write(conn)


def test_with_no_owner_set_nothing_is_visible_or_writable(app_engine: Engine) -> None:
    from persona_api.db.engine import rls_connection

    with rls_connection(app_engine, "user_a") as conn:
        _insert_file(conn, "user_a", "f_user_a")
        _insert_version(conn, "user_a", "f_user_a", 1)
    with app_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM files")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM file_versions")).scalar_one() == 0
        updated = conn.execute(text("UPDATE files SET head_version = 9")).rowcount
        assert updated == 0
        conn.rollback()
    with pytest.raises(DBAPIError), app_engine.begin() as conn:
        _insert_file(conn, "user_a", "f_unscoped")


# ----- every constraint, violated once ----------------------------------------------------


def _constraint(error: IntegrityError) -> str:
    return str(getattr(error.orig.diag, "constraint_name", ""))  # type: ignore[union-attr]


_FILE_VIOLATIONS: list[tuple[dict[str, Any], str]] = [
    ({"origin": "found"}, "files_origin_check"),
    ({"kind": "exe"}, "files_kind_check"),
    ({"head_version": 0}, "files_head_version_check"),
    ({"document_ref": "d1"}, "files_document_ref_check"),  # produced, no conversation
    ({"document_ref": "d1", "origin": "uploaded"}, "files_document_ref_check"),
    ({"persona_id": "p_user_b"}, "fk_files_persona_owner"),
    ({"conversation_id": "nowhere"}, "files_conversation_id_fkey"),
    ({"id": "f_kept"}, "files_pkey"),
    (
        {"origin": "uploaded", "conversation_id": "c_user_a", "document_ref": "d_kept"},
        "uq_files_conversation_document",
    ),
    ({"legacy_ref": "legacy_kept"}, "uq_files_persona_legacy_ref"),
]


@pytest.mark.parametrize(("values", "name"), _FILE_VIOLATIONS)
def test_every_files_constraint_refuses(seeded: Engine, values: dict[str, Any], name: str) -> None:
    with seeded.begin() as conn:
        _insert_file(
            conn,
            "user_a",
            "f_kept",
            origin="uploaded",
            conversation_id="c_user_a",
            document_ref="d_kept",
            legacy_ref="legacy_kept",
        )
    with pytest.raises(IntegrityError) as caught, seeded.begin() as conn:
        _insert_file(conn, "user_a", values.pop("id", "f_new"), **values)
    assert _constraint(caught.value) == name


def test_uq_files_id_owner_cannot_be_violated_on_its_own() -> None:
    """``id`` is the primary key, so a second (id, owner_id) is refused as files_pkey
    first; the constraint exists for the composite foreign key from file_versions."""
    model = models.metadata.tables["files"]
    assert [c.name for c in model.primary_key.columns] == ["id"]


@pytest.mark.parametrize(
    ("version", "values", "file_id", "name"),
    [
        (1, {}, "f1", "file_versions_pkey"),  # a double head
        (0, {}, "f1", "file_versions_version_check"),
        (2, {"source": "robot"}, "f1", "file_versions_source_check"),
        (2, {}, "no_file", "fk_file_versions_file_owner"),
        (2, {"owner_id": "user_b"}, "f1", "fk_file_versions_file_owner"),  # another owner
    ],
)
def test_every_file_versions_constraint_refuses(
    seeded: Engine, version: int, values: dict[str, Any], file_id: str, name: str
) -> None:
    with seeded.begin() as conn:
        _insert_file(conn, "user_a", "f1")
        _insert_version(conn, "user_a", "f1", 1)
    owner = values.pop("owner_id", "user_a")
    with pytest.raises(IntegrityError) as caught, seeded.begin() as conn:
        _insert_version(conn, owner, file_id, version, **values)
    assert _constraint(caught.value) == name


def test_produced_files_never_collide_on_the_document_key(seeded: Engine) -> None:
    """NULLs are distinct: two produced files in one conversation are fine."""
    with seeded.begin() as conn:
        _insert_file(conn, "user_a", "f1", conversation_id="c_user_a")
        _insert_file(conn, "user_a", "f2", conversation_id="c_user_a")
        _insert_file(conn, "user_a", "f3", legacy_ref=None)
        count = conn.execute(text("SELECT count(*) FROM files")).scalar_one()
    assert count == 3


def test_deleting_a_conversation_nulls_a_produced_files_home_and_keeps_its_history(
    seeded: Engine,
) -> None:
    with seeded.begin() as conn:
        _insert_file(conn, "user_a", "f1", conversation_id="c_user_a")
        _insert_version(conn, "user_a", "f1", 1)
        conn.execute(text("DELETE FROM conversations WHERE id = 'c_user_a'"))
        home = conn.execute(text("SELECT conversation_id FROM files")).scalar_one()
        versions = conn.execute(text("SELECT count(*) FROM file_versions")).scalar_one()
    assert (home, versions) == (None, 1)


@pytest.mark.parametrize("origin", ["uploaded", "produced"])
def test_a_conversation_with_a_documents_file_cannot_be_deleted_before_it(
    seeded: Engine, origin: str
) -> None:
    """SET NULL would break files_document_ref_check, so the delete is refused: the
    document's file, uploaded or made for the conversation (ruling U3), must go first
    (the owner's option A, done by T9b's delete)."""
    with seeded.begin() as conn:
        _insert_file(
            conn,
            "user_a",
            "f1",
            origin=origin,
            conversation_id="c_user_a",
            document_ref="d1",
        )
    with pytest.raises(IntegrityError) as caught, seeded.begin() as conn:
        conn.execute(text("DELETE FROM conversations WHERE id = 'c_user_a'"))
    assert _constraint(caught.value) == "files_document_ref_check"
    with seeded.begin() as conn:
        conn.execute(text("DELETE FROM files WHERE id = 'f1'"))
        conn.execute(text("DELETE FROM conversations WHERE id = 'c_user_a'"))


def test_deleting_a_persona_or_a_user_takes_its_files_and_versions(seeded: Engine) -> None:
    """Documents' files included: the cascade that nulls the conversation also deletes
    the file, so files_document_ref_check never stands in the way."""
    with seeded.begin() as conn:
        for owner in ("user_a", "user_b"):
            _insert_file(conn, owner, f"f_{owner}")
            _insert_version(conn, owner, f"f_{owner}", 1)
            for n, origin in enumerate(("uploaded", "produced")):
                _insert_file(
                    conn,
                    owner,
                    f"doc{n}_{owner}",
                    origin=origin,
                    conversation_id=f"c_{owner}",
                    document_ref=f"d{n}",
                )
                _insert_version(conn, owner, f"doc{n}_{owner}", 1)
        conn.execute(text("DELETE FROM personas WHERE id = 'p_user_a'"))
        conn.execute(text("DELETE FROM users WHERE id = 'user_b'"))
        left = conn.execute(text("SELECT count(*) FROM files")).scalar_one()
        left += conn.execute(text("SELECT count(*) FROM file_versions")).scalar_one()
    assert left == 0


def test_a_produced_conversation_document_links_its_doc_ref(seeded: Engine) -> None:
    """Ruling U3: Turn-into-file documents are produced and still carry document_ref."""
    with seeded.begin() as conn:
        _insert_file(conn, "user_a", "f1", conversation_id="c_user_a", document_ref="d1")
        stored = conn.execute(text("SELECT origin, document_ref FROM files")).one()
    assert tuple(stored) == ("produced", "d1")
