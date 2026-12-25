"""Spec FV0 T8: ``files`` and ``file_versions`` on the canonical metadata and in community.

Migration 076 creates both tables from these same ``Table`` objects (split-home), so the
model and the migration cannot disagree on columns, keys or constraints; the round trip on
Postgres, the RLS and every constraint are in
``tests/integration/test_file_versions_migration.py``. Here: the shape D-FV0-30 and the
re-plan's section 3 fixed, the Postgres DDL, and the community (SQLite) create path built
from the same metadata.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from persona_api.db import models
from persona_api.db.community import (
    build_community_metadata,
    create_community_schema,
    ensure_owner,
    make_community_engine,
)
from sqlalchemy import CheckConstraint, UniqueConstraint, insert, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

_MIGRATION = Path(__file__).resolve().parents[3] / "alembic" / "versions" / "079_file_versions.py"
OWNER = "owner_1"


def _constraints(table: object, kind: type) -> dict[str, str]:
    return {
        c.name: str(getattr(c, "sqltext", "")) or ",".join(col.name for col in c.columns)
        for c in table.constraints  # type: ignore[attr-defined]
        if isinstance(c, kind)
    }


def test_files_has_every_column_and_constraint_the_ddl_fixed() -> None:
    files = models.files
    assert [c.name for c in files.columns] == [
        "id",
        "owner_id",
        "persona_id",
        "conversation_id",
        "origin",
        "kind",
        "display_name",
        "media_type",
        "head_version",
        "legacy_ref",
        "document_ref",
        "created_at",
        "updated_at",
    ]
    assert {c.name for c in files.columns if c.nullable} == {
        "conversation_id",
        "legacy_ref",
        "document_ref",
    }
    assert _constraints(files, UniqueConstraint) == {
        "uq_files_id_owner": "id,owner_id",
        "uq_files_persona_legacy_ref": "persona_id,legacy_ref",
        "uq_files_conversation_document": "conversation_id,document_ref",
    }
    assert _constraints(files, CheckConstraint) == {
        "files_origin_check": "origin IN ('produced', 'uploaded')",
        "files_kind_check": "kind IN ('txt','md','csv','json','xlsx','docx','pptx','pdf','other')",
        "files_head_version_check": "head_version >= 1",
        "files_document_ref_check": "document_ref IS NULL OR conversation_id IS NOT NULL",
    }
    keys = {fk.constraint.name: fk for fk in files.foreign_keys}
    assert keys["fk_files_persona_owner"].ondelete == "CASCADE"
    conversation = next(fk for fk in files.foreign_keys if fk.parent.name == "conversation_id")
    assert (conversation.target_fullname, conversation.ondelete) == (
        "conversations.id",
        "SET NULL",
    )
    assert {ix.name: [c.name for c in ix.columns] for ix in files.indexes} == {
        "idx_files_owner": ["owner_id"],
        "idx_files_persona_created": ["persona_id", "created_at"],
    }


def test_file_versions_has_every_column_and_constraint_the_ddl_fixed() -> None:
    versions = models.file_versions
    assert [c.name for c in versions.primary_key.columns] == ["file_id", "version"]
    assert [c.name for c in versions.columns] == [
        "file_id",
        "version",
        "owner_id",
        "workspace_path",
        "content_hash",
        "size_bytes",
        "source",
        "actor",
        "conversation_id",
        "operations",
        "restored_from",
        "created_at",
    ]
    assert {c.name for c in versions.columns if c.nullable} == {
        "conversation_id",
        "restored_from",
    }
    assert _constraints(versions, CheckConstraint) == {
        "file_versions_version_check": "version >= 1",
        "file_versions_source_check": "source IN ('persona_self', 'user', 'system')",
    }
    (key,) = versions.foreign_key_constraints
    assert (key.name, key.ondelete, [c.name for c in key.columns]) == (
        "fk_file_versions_file_owner",
        "CASCADE",
        ["file_id", "owner_id"],
    )
    assert [e.target_fullname for e in key.elements] == ["files.id", "files.owner_id"]
    # No foreign key on conversation_id: history survives a deleted conversation.
    assert not [fk for fk in versions.foreign_keys if fk.parent.name == "conversation_id"]
    assert {ix.name for ix in versions.indexes} == {"idx_file_versions_owner_path"}


def test_the_postgres_ddl_uses_jsonb_and_a_server_uuid() -> None:
    files_ddl = str(CreateTable(models.files).compile(dialect=postgresql.dialect()))
    versions_ddl = str(CreateTable(models.file_versions).compile(dialect=postgresql.dialect()))
    assert "id TEXT DEFAULT gen_random_uuid()::text NOT NULL" in files_ddl
    assert "operations JSONB DEFAULT '[]' NOT NULL" in versions_ddl


def test_the_migration_creates_these_tables_and_owns_their_rls() -> None:
    """Split-home: 076 creates the canonical tables (so they cannot drift) and their RLS."""
    source = _MIGRATION.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "persona_api.db.models"
        for alias in node.names
    }
    assert imported == {"files", "file_versions"}
    assert 'down_revision = "078_document_index_backlog"' in source
    assert "_RLS_PREDICATE = \"owner_id = current_setting('app.current_user_id', true)\"" in source
    from persona_api.db.rls import _POLICIES  # noqa: PLC0415

    assert not {"files", "file_versions"} & set(_POLICIES)  # 076 owns their RLS


# ----- community (SQLite) ---------------------------------------------------------------

_COMMUNITY = build_community_metadata()
_C_FILES = _COMMUNITY.tables["files"]
_C_VERSIONS = _COMMUNITY.tables["file_versions"]


@pytest.fixture
def community(tmp_path: Path) -> Engine:
    engine = make_community_engine(tmp_path / "community.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id=OWNER, email="o@example.com")
    with engine.begin() as conn:
        conn.execute(
            insert(_COMMUNITY.tables["personas"]).values(id="p1", owner_id=OWNER, yaml="name: x")
        )
        conn.execute(
            insert(_COMMUNITY.tables["conversations"]).values(
                id="c1", owner_id=OWNER, persona_id="p1"
            )
        )
    return engine


def test_the_community_schema_has_both_tables() -> None:
    assert {"files", "file_versions"} <= set(_COMMUNITY.tables)


def _file(**values: object) -> dict[str, object]:
    return {
        "owner_id": OWNER,
        "persona_id": "p1",
        "origin": "produced",
        "kind": "docx",
        "display_name": "a.docx",
        "media_type": "application/octet-stream",
        **values,
    }


def _version(file_id: str, version: int, **values: object) -> dict[str, object]:
    return {
        "file_id": file_id,
        "version": version,
        "owner_id": OWNER,
        "workspace_path": f"files/{'0' * 32}/a.docx",
        "content_hash": "0" * 32,
        "size_bytes": 10,
        "source": "user",
        "actor": OWNER,
        **values,
    }


def test_the_community_create_path_round_trips_a_file_and_its_versions(
    community: Engine,
) -> None:
    files, versions = _C_FILES, _C_VERSIONS
    with community.begin() as conn:
        file_id = conn.execute(insert(files).values(_file()).returning(files.c.id)).scalar_one()
        conn.execute(insert(versions).values(_version(file_id, 1)))
        conn.execute(
            insert(versions).values(
                _version(file_id, 2, operations=[{"op": "append_text", "text": "x"}])
            )
        )
        row = conn.execute(select(files).where(files.c.id == file_id)).one()
        stored = conn.execute(
            select(versions.c.version, versions.c.operations).order_by(versions.c.version)
        ).all()
    assert (row.head_version, len(file_id)) == (1, 36)  # the server default, a client uuid
    assert [tuple(r) for r in stored] == [(1, []), (2, [{"op": "append_text", "text": "x"}])]


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"origin": "found"}, "files_origin_check"),
        ({"kind": "exe"}, "files_kind_check"),
        ({"head_version": 0}, "files_head_version_check"),
        ({"document_ref": "d1"}, "files_document_ref_check"),  # produced, no conversation
        ({"document_ref": "d1", "origin": "uploaded"}, "files_document_ref_check"),
        ({"persona_id": "nobody"}, "FOREIGN KEY"),
        ({"conversation_id": "nowhere"}, "FOREIGN KEY"),
    ],
)
def test_community_enforces_the_file_constraints(
    community: Engine, values: dict[str, object], constraint: str
) -> None:
    with pytest.raises(IntegrityError) as caught, community.begin() as conn:
        conn.execute(insert(_C_FILES).values(_file(**values)))
    assert constraint in str(caught.value) or "CHECK constraint failed" in str(caught.value)


def test_community_enforces_the_unique_keys_and_the_version_constraints(
    community: Engine,
) -> None:
    files, versions = _C_FILES, _C_VERSIONS
    with community.begin() as conn:
        file_id = conn.execute(insert(files).values(_file()).returning(files.c.id)).scalar_one()
        conn.execute(insert(versions).values(_version(file_id, 1)))
        conn.execute(
            insert(files).values(_file(origin="uploaded", conversation_id="c1", document_ref="d1"))
        )
    bad = [
        (insert(versions).values(_version(file_id, 1)), "UNIQUE"),  # a double head
        (insert(versions).values(_version(file_id, 0)), "CHECK"),
        (insert(versions).values(_version(file_id, 2, source="robot")), "CHECK"),
        (insert(versions).values(_version("no-file", 1)), "FOREIGN KEY"),
        (
            insert(files).values(_file(origin="uploaded", conversation_id="c1", document_ref="d1")),
            "UNIQUE",
        ),
        (update(files).where(files.c.id == file_id).values(head_version=0), "CHECK"),
    ]
    for statement, kind in bad:
        with pytest.raises(IntegrityError) as caught, community.begin() as conn:
            conn.execute(statement)
        assert kind in str(caught.value), statement


def test_a_community_persona_delete_takes_its_files_and_versions(community: Engine) -> None:
    files, versions = _C_FILES, _C_VERSIONS
    with community.begin() as conn:
        file_id = conn.execute(insert(files).values(_file()).returning(files.c.id)).scalar_one()
        conn.execute(insert(versions).values(_version(file_id, 1)))
        conn.execute(text("DELETE FROM conversations"))
        conn.execute(text("DELETE FROM personas"))
        left = conn.execute(text("SELECT count(*) FROM files")).scalar_one()
        left += conn.execute(text("SELECT count(*) FROM file_versions")).scalar_one()
    assert left == 0


@pytest.mark.parametrize("origin", ["uploaded", "produced"])
def test_a_conversation_document_may_be_uploaded_or_produced(
    community: Engine, origin: str
) -> None:
    """Ruling U3: a document made for a conversation (Turn-into-file) links its doc ref."""
    with community.begin() as conn:
        conn.execute(
            insert(_C_FILES).values(_file(origin=origin, conversation_id="c1", document_ref="d1"))
        )
        stored = conn.execute(select(_C_FILES.c.origin, _C_FILES.c.document_ref)).one()
    assert tuple(stored) == (origin, "d1")
