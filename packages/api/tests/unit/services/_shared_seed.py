"""Shared personas on SQLite: the same statements the hosted edition runs, for one connection.

The sharing tables are hosted only, so they are added to the community schema here, with a plain
``memory_chunks``. What SQLite cannot show (row level security, the trigger, row locks and races)
is in ``tests/integration/test_shared_personas_postgres.py``.
"""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from persona_api.db.community import create_community_schema, make_community_engine
from persona_api.db.models import (
    persona_share_invites,
    persona_share_members,
    persona_shares,
)
from persona_api.sensitive_data import CURRENT_SENSITIVE_DATA_VERSION
from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy import Engine

OWNER, MEMBER, OTHER = "user_owner", "user_member", "user_other"
PERSONA = "persona_" + "a" * 32
MEMBERS_OWN = "persona_" + "b" * 32


def document(**changes: object) -> str:
    identity = {"name": "Astrid", "role": "guide", "background": "Knows the harbour."}
    return yaml.safe_dump({"schema_version": "1.0", "identity": identity, **changes})


def make_engine(tmp_path: Path) -> Engine:
    """A database of its own for one test, from a copy of the seeded one."""
    path = tmp_path / "shared.db"
    path.write_bytes(_seeded())
    return make_community_engine(path)


@lru_cache(maxsize=1)
def _seeded() -> bytes:
    """Made once: creating every table takes longer than a test does."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "seed.db"
        engine = make_community_engine(path)
        _seed(engine)
        engine.dispose()  # the last connection to close writes everything into the one file
        return path.read_bytes()


def _seed(engine: Engine) -> None:
    create_community_schema(engine)
    with engine.begin() as conn:
        for table in (persona_shares, persona_share_members, persona_share_invites):
            table.create(conn)
        conn.execute(
            text("CREATE TABLE memory_chunks (id TEXT, persona_id TEXT, kind TEXT, text TEXT)")
        )
        for user in (OWNER, MEMBER, OTHER):
            conn.execute(
                text(
                    "INSERT INTO users (id, email, sensitive_data_consent, "
                    "sensitive_data_consent_version, sensitive_data_consent_at) "
                    "VALUES (:u, :e, 'agreed', :v, :now)"
                ),
                {
                    "u": user,
                    "e": f"{user}@example.test",
                    "v": CURRENT_SENSITIVE_DATA_VERSION,
                    "now": datetime.now(UTC).isoformat(),
                },
            )
        for pid, owner in ((PERSONA, OWNER), (MEMBERS_OWN, MEMBER)):
            conn.execute(
                text(
                    "INSERT INTO personas (id, owner_id, yaml, schema_version, create_complete, "
                    "created_at, updated_at) VALUES (:p, :o, :y, '1.0', 1, "
                    "'2026-01-01 00:00:00.000000', '2026-01-01 00:00:00.000000')"
                ),
                {"p": pid, "o": owner, "y": document()},
            )


def scalar(engine: Engine, sql: str, **values: object) -> object:
    with engine.connect() as conn:
        return conn.execute(text(sql), values).scalar()


def run(engine: Engine, sql: str, **values: object) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), values)
