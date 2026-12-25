"""A tool grant serialises on the persona row with every other writer, on Postgres (R9-272).

The grant reads the persona's YAML and writes it back in one transaction holding
``SELECT ... FOR NO KEY UPDATE`` on the row (``persona_service.lock_persona_yaml``). These hold that
row lock in a second connection, commit a competing change to the YAML (a revoke, another
grant), and run the grant in a thread on the non-superuser RLS engine meanwhile. The
assertions are on the durable YAML: a slow thread makes a test pass trivially, never fail.
The SQLite version (``BEGIN IMMEDIATE``) is ``tests/unit/services/test_tool_consent_grant_race.py``.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from persona.audit import MemoryAuditLogger
from persona.errors import PersonaNotFoundError
from persona.schema.chunks import PersonaChunk
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from persona_api.services import tool_consent_service
from sqlalchemy import text
from sqlalchemy.engine import Engine

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
_OWNER = "user_grant_race"
_STRANGER = "user_grant_race_other"
_PERSONA = "persona_grant_race"
#: Long enough for the grant thread to reach its read before the holder commits.
_HOLD_SECONDS = 0.5
_YAML = """\
schema_version: "1.0"
identity:
  name: Astrid
  role: assistant
  background: A helper for the consent race test.
tools:
  - web_search
  - calculator
"""


class _Chunks:
    """An in-memory chunk transport for the consent audit; the YAML is what is under test."""

    def __init__(self) -> None:
        self.rows: dict[str, PersonaChunk] = {}

    def upsert(self, *, persona_id: str, store_kind: str, chunks: list[PersonaChunk]) -> None:
        _ = (persona_id, store_kind)
        self.rows.update({chunk.id: chunk for chunk in chunks})

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[PersonaChunk]:
        _ = (persona_id, store_kind)
        return [
            chunk
            for chunk in self.rows.values()
            if chunk.provenance is not None and chunk.provenance.logical_id in logical_ids
        ]


@pytest.fixture
def app_engine(migrated_engine: Engine) -> Iterator[Engine]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set; skipping the race test")
    with migrated_engine.begin() as conn:
        for user in (_OWNER, _STRANGER):
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:u, :e)"),
                {"u": user, "e": f"{user}@example.test"},
            )
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :u, :y)"),
            {"p": _PERSONA, "u": _OWNER, "y": _YAML},
        )
    engine = make_rls_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield engine
    engine.dispose()


def _grant(engine: Engine, tmp_path: Path, tool: str, *, as_user: str = _OWNER) -> bool:
    token = current_user_id.set(as_user)  # a new thread starts with an empty context
    try:
        return tool_consent_service.grant_tool_consent(
            rls_engine=engine,
            embedder=None,  # type: ignore[arg-type]  # the injected transport never embeds
            audit_root=tmp_path,
            persona_id=_PERSONA,
            owner_id=as_user,
            tool_name=tool,
            written_by=as_user,
            now=_NOW,
            memory_backend=_Chunks(),  # type: ignore[arg-type]
            audit_logger=MemoryAuditLogger(),
        )
    finally:
        current_user_id.reset(token)


def _tools(su: Engine) -> list[str]:
    with su.begin() as conn:
        stored = conn.execute(
            text("SELECT yaml FROM personas WHERE id = :p"), {"p": _PERSONA}
        ).scalar_one()
    return list(yaml.safe_load(str(stored))["tools"])


def _with_tools(tools: list[str]) -> str:
    raw = yaml.safe_load(_YAML)
    raw["tools"] = tools
    return yaml.safe_dump(raw, sort_keys=False)


def _race(su: Engine, new_yaml: str, decision: Callable[[], object]) -> dict[str, object]:
    """Hold the persona row lock and commit ``new_yaml`` while ``decision`` runs."""
    started = threading.Event()
    result: dict[str, object] = {}

    def _run() -> None:
        started.set()
        try:
            result["value"] = decision()
        except Exception as exc:  # noqa: BLE001 - the caller asserts on it
            result["error"] = exc

    with su.connect() as holder:
        holder.execute(text("SELECT id FROM personas WHERE id = :p FOR UPDATE"), {"p": _PERSONA})
        holder.execute(
            text("UPDATE personas SET yaml = :y WHERE id = :p"), {"y": new_yaml, "p": _PERSONA}
        )
        thread = threading.Thread(target=_run)
        thread.start()
        started.wait(5)
        time.sleep(_HOLD_SECONDS)
        holder.commit()
    thread.join(30)
    assert not thread.is_alive(), "the grant never finished"
    return result


def test_a_grant_racing_a_revoke_of_another_tool_does_not_bring_it_back(
    migrated_engine: Engine, app_engine: Engine, tmp_path: Path
) -> None:
    result = _race(
        migrated_engine,
        _with_tools(["calculator"]),
        lambda: _grant(app_engine, tmp_path, "datetime"),
    )
    assert result == {"value": True}
    assert _tools(migrated_engine) == ["calculator", "datetime"], "web_search stays revoked"


def test_a_grant_racing_a_grant_of_another_tool_keeps_both(
    migrated_engine: Engine, app_engine: Engine, tmp_path: Path
) -> None:
    result = _race(
        migrated_engine,
        _with_tools(["web_search", "calculator", "regex_match"]),
        lambda: _grant(app_engine, tmp_path, "datetime"),
    )
    assert result == {"value": True}
    assert _tools(migrated_engine) == ["web_search", "calculator", "regex_match", "datetime"]


def test_a_grant_committed_after_a_revoke_of_the_same_tool_wins(
    migrated_engine: Engine, app_engine: Engine, tmp_path: Path
) -> None:
    result = _race(
        migrated_engine,
        _with_tools(["web_search"]),
        lambda: _grant(app_engine, tmp_path, "calculator"),
    )
    assert result == {"value": True}, "the grant read the revoke, so it is not a no-op"
    assert _tools(migrated_engine) == ["web_search", "calculator"]


def test_another_owner_cannot_grant_on_the_persona(
    migrated_engine: Engine, app_engine: Engine, tmp_path: Path
) -> None:
    """Row level security still scopes the locked read: the stranger finds no persona."""
    with pytest.raises(PersonaNotFoundError):
        _grant(app_engine, tmp_path, "datetime", as_user=_STRANGER)
    assert _tools(migrated_engine) == ["web_search", "calculator"]
