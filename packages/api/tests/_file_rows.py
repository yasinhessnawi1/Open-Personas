"""A real owner-scoped engine for producer tests (Spec FV0 T9a), and the rows it holds.

The community SQLite engine, built from the canonical metadata, with an owner, personas and
conversations seeded, so a producer's registration runs through the real T8 store. The
rows are read back exactly as stored.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from persona_api.db.community import (
    build_community_metadata,
    create_community_schema,
    ensure_owner,
    make_community_engine,
)
from sqlalchemy import insert, text

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from sqlalchemy.engine import Engine

_COMMUNITY = build_community_metadata()


def seeded_engine(
    db_path: Path,
    *,
    owner: str = "alice",
    conversations: Mapping[str, str] | None = None,
    personas: tuple[str, ...] = ("persona-A",),
) -> Engine:
    """``conversations`` maps a conversation id to its persona."""
    engine = make_community_engine(db_path)
    create_community_schema(engine)
    ensure_owner(engine, owner_id=owner, email=f"{owner}@example.com")
    with engine.begin() as conn:
        for persona in personas:
            conn.execute(
                insert(_COMMUNITY.tables["personas"]).values(id=persona, owner_id=owner, yaml="x")
            )
        for conversation, persona in (conversations or {}).items():
            conn.execute(
                insert(_COMMUNITY.tables["conversations"]).values(
                    id=conversation, owner_id=owner, persona_id=persona
                )
            )
    return engine


def file_rows(engine: Engine) -> list[dict[str, Any]]:
    """Every file with its versions, as stored, oldest first."""
    with engine.connect() as conn:
        files = (
            conn.execute(
                text(
                    "SELECT id, owner_id, persona_id, conversation_id, origin, kind, "
                    "display_name, media_type, head_version, legacy_ref, document_ref "
                    "FROM files ORDER BY created_at"
                )
            )
            .mappings()
            .all()
        )
        versions = (
            conn.execute(
                text(
                    "SELECT file_id, version, workspace_path, content_hash, size_bytes, source, "
                    "actor, conversation_id, restored_from FROM file_versions ORDER BY version"
                )
            )
            .mappings()
            .all()
        )
    return [
        {**dict(f), "versions": [dict(v) for v in versions if v["file_id"] == f["id"]]}
        for f in files
    ]
