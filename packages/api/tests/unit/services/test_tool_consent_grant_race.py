"""Writers of a persona's YAML never lose each other's change (R9-272).

A tool grant read the persona's YAML in one transaction and wrote it back in another, so a
second writer that committed in between was overwritten: a second grant was lost (the user is
asked again), and a revoke of another tool came back. The grant now reads and writes in one
transaction holding the persona row's lock (``FOR NO KEY UPDATE`` on Postgres, ``BEGIN
IMMEDIATE`` on SQLite), and ``set_voice``, the other read-modify-write of the same column,
takes the same lock.

These run on the community SQLite with each writer in its own thread and engine. The
assertions are on the durable YAML, never on timing: a slow thread can only make a test pass
trivially, never fail. The Postgres version, with two connections, is
``tests/integration/test_tool_consent_grant_race_postgres.py``.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import yaml
from persona.audit import MemoryAuditLogger
from persona.schema.chunks import PersonaChunk
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.services import persona_service, tool_consent_service
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from sqlalchemy.engine import Engine

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
_OWNER = "owner-race"
_PERSONA = "persona-race"
#: Long enough for the racing writer to reach its read before the first one commits.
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
    """An in-memory chunk transport for the consent audit; shared by both threads."""

    def __init__(self) -> None:
        self.rows: dict[str, PersonaChunk] = {}
        self._lock = threading.Lock()

    def upsert(self, *, persona_id: str, store_kind: str, chunks: list[PersonaChunk]) -> None:
        _ = (persona_id, store_kind)
        with self._lock:
            self.rows.update({chunk.id: chunk for chunk in chunks})

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[PersonaChunk]:
        _ = (persona_id, store_kind)
        with self._lock:
            return [
                chunk
                for chunk in self.rows.values()
                if chunk.provenance is not None and chunk.provenance.logical_id in logical_ids
            ]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "race.db"
    engine = make_community_engine(path)
    try:
        create_community_schema(engine)
        ensure_owner(engine, owner_id=_OWNER, email="owner@example.test")
        with engine.begin() as conn:
            conn.execute(
                personas_t.insert().values(
                    id=_PERSONA, owner_id=_OWNER, yaml=_YAML, schema_version="1.0"
                )
            )
    finally:
        engine.dispose()
    return path


def _grant(engine: Engine, chunks: _Chunks, tmp_path: Path, tool: str) -> bool:
    return tool_consent_service.grant_tool_consent(
        rls_engine=engine,
        embedder=None,  # type: ignore[arg-type]  # the injected transport never embeds
        audit_root=tmp_path,
        persona_id=_PERSONA,
        owner_id=_OWNER,
        tool_name=tool,
        written_by=_OWNER,
        now=_NOW,
        memory_backend=chunks,  # type: ignore[arg-type]
        audit_logger=MemoryAuditLogger(),
    )


def _stored(db_path: Path) -> dict[str, object]:
    engine = make_community_engine(db_path)
    try:
        with engine.begin() as conn:
            raw = conn.execute(
                select(personas_t.c.yaml).where(personas_t.c.id == _PERSONA)
            ).scalar_one()
    finally:
        engine.dispose()
    loaded = yaml.safe_load(str(raw))
    assert isinstance(loaded, dict)
    return loaded


def _in_thread(db_path: Path, work: Callable[[Engine], object]) -> tuple[threading.Thread, dict]:
    """Start ``work`` on its own engine in its own thread; the dict gets its value or error."""
    result: dict[str, object] = {}

    def _run() -> None:
        engine = make_community_engine(db_path)
        try:
            result["value"] = work(engine)
        except Exception as exc:  # noqa: BLE001 - surfaced by the caller's assertion
            result["error"] = exc
        finally:
            engine.dispose()

    thread = threading.Thread(target=_run)
    thread.start()
    return thread, result


def _finish(thread: threading.Thread, result: dict[str, object]) -> object:
    thread.join(30)
    assert not thread.is_alive(), "the racing writer never finished"
    assert "error" not in result, result.get("error")
    return result["value"]


def _hold_and_commit(db_path: Path, new_yaml: str, writer: Callable[[Engine], object]) -> object:
    """Commit ``new_yaml`` from a writer that holds the write lock while ``writer`` starts.

    The holder stands in for any writer that already locks the row (a revoke, another grant):
    it takes the lock first, writes, and commits only after ``writer`` has had time to read.
    """
    holder_engine = make_community_engine(db_path)
    try:
        with holder_engine.connect() as holder:
            holder.exec_driver_sql("BEGIN IMMEDIATE")
            holder.execute(
                update(personas_t).where(personas_t.c.id == _PERSONA).values(yaml=new_yaml)
            )
            thread, result = _in_thread(db_path, writer)
            time.sleep(_HOLD_SECONDS)
            holder.commit()
    finally:
        holder_engine.dispose()
    return _finish(thread, result)


def _with_tools(tools: list[str]) -> str:
    raw = yaml.safe_load(_YAML)
    raw["tools"] = tools
    return yaml.safe_dump(raw, sort_keys=False)


def test_two_grants_of_different_tools_racing_both_survive(
    db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second grant runs while the first sits between its read and its write."""
    chunks = _Chunks()
    validate = tool_consent_service.load_persona_from_yaml
    racer: dict[str, tuple[threading.Thread, dict[str, object]]] = {}
    spawned = threading.Event()  # set before the second grant starts, so it validates plainly

    def _validate_while_another_grants(yaml_str: str, **kwargs: str) -> object:
        if not spawned.is_set():
            spawned.set()
            racer["second"] = _in_thread(
                db_path, lambda engine: _grant(engine, chunks, tmp_path, "datetime")
            )
            racer["second"][0].join(_HOLD_SECONDS)
        return validate(yaml_str, **kwargs)

    monkeypatch.setattr(
        tool_consent_service, "load_persona_from_yaml", _validate_while_another_grants
    )
    engine = make_community_engine(db_path)
    try:
        first = _grant(engine, chunks, tmp_path, "regex_match")
    finally:
        engine.dispose()
    second = _finish(*racer["second"])

    assert (first, second) == (True, True)
    assert _stored(db_path)["tools"] == ["web_search", "calculator", "regex_match", "datetime"]
    granted = {chunk.metadata["tool"] for chunk in chunks.rows.values()}
    assert granted == {"regex_match", "datetime"}, "each grant leaves its own audit"


def test_a_grant_racing_a_revoke_of_another_tool_does_not_bring_it_back(
    db_path: Path, tmp_path: Path
) -> None:
    """The revoke of web_search commits while the grant of datetime is reading."""
    chunks = _Chunks()
    granted = _hold_and_commit(
        db_path,
        _with_tools(["calculator"]),
        lambda engine: _grant(engine, chunks, tmp_path, "datetime"),
    )

    assert granted is True
    assert _stored(db_path)["tools"] == ["calculator", "datetime"], "web_search stays revoked"


def test_a_grant_committed_after_a_revoke_of_the_same_tool_wins(
    db_path: Path, tmp_path: Path
) -> None:
    """Commit order decides: the revoke of calculator commits first, so the grant re-adds it.

    From the stale read the grant saw calculator still there, answered "already granted" and
    wrote nothing, so the user's grant was silently dropped with no audit of it.
    """
    chunks = _Chunks()
    granted = _hold_and_commit(
        db_path,
        _with_tools(["web_search"]),
        lambda engine: _grant(engine, chunks, tmp_path, "calculator"),
    )

    assert granted is True
    assert _stored(db_path)["tools"] == ["web_search", "calculator"]
    assert [chunk.metadata["tool"] for chunk in chunks.rows.values()] == ["calculator"]


def test_a_voice_write_racing_a_grant_keeps_the_granted_tool(db_path: Path) -> None:
    """``set_voice`` is the other read-modify-write of the column; a grant commits meanwhile."""

    def _set_voice(engine: Engine) -> None:
        persona_service.set_voice(
            rls_engine=engine, persona_id=_PERSONA, provider="elevenlabs", voice_id="v-race"
        )

    _hold_and_commit(db_path, _with_tools(["web_search", "calculator", "datetime"]), _set_voice)

    stored = _stored(db_path)
    assert stored["tools"] == ["web_search", "calculator", "datetime"], "the grant survives"
    identity = stored["identity"]
    assert isinstance(identity, dict)
    assert identity["voice"] == "elevenlabs:v-race"


class _Recording:
    """A connection that records what it is asked to run, on the Postgres dialect."""

    dialect = postgresql.dialect()

    def __init__(self) -> None:
        self.sql: list[str] = []

    def exec_driver_sql(self, statement: str) -> None:
        self.sql.append(statement)

    def execute(self, statement: object) -> _Recording:
        self.sql.append(str(statement.compile(dialect=self.dialect)))  # type: ignore[attr-defined]
        return self

    def first(self) -> None:
        return None


@pytest.mark.parametrize("only_complete", [True, False])
def test_on_postgres_the_read_takes_the_row_lock(only_complete: bool) -> None:  # noqa: FBT001
    """SQLite takes its lock with ``BEGIN IMMEDIATE``; Postgres needs one on the read.

    The SQLite tests above cannot see the Postgres half, so it is pinned here (the two
    connection race on Postgres is the integration test). ``FOR NO KEY UPDATE`` exactly
    (R9-364): ``FOR SHARE`` or less lets a second writer read the same old document, and
    ``FOR UPDATE`` makes every new conversation, task and run of the persona wait for a save.
    """
    conn = _Recording()
    found = persona_service.lock_persona_yaml(
        conn,  # type: ignore[arg-type]
        _PERSONA,
        only_complete=only_complete,
    )

    assert found is None
    assert len(conn.sql) == 1, "no BEGIN IMMEDIATE outside SQLite"
    assert conn.sql[0].rstrip().endswith("FOR NO KEY UPDATE")
    assert ("create_complete" in conn.sql[0]) is only_complete


def test_granting_a_tool_already_granted_changes_nothing(db_path: Path, tmp_path: Path) -> None:
    """The no-op answer is ``False``: no second entry in the list and no consent record."""
    chunks = _Chunks()
    engine = make_community_engine(db_path)
    try:
        granted = _grant(engine, chunks, tmp_path, "calculator")
    finally:
        engine.dispose()

    assert granted is False
    assert _stored(db_path)["tools"] == ["web_search", "calculator"]
    assert chunks.rows == {}


def test_a_stored_document_that_is_not_a_mapping_is_refused(db_path: Path, tmp_path: Path) -> None:
    engine = make_community_engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(
                update(personas_t).where(personas_t.c.id == _PERSONA).values(yaml="- not a map\n")
            )
        with pytest.raises(persona_service.PersonaNotFoundError, match="malformed"):
            _grant(engine, _Chunks(), tmp_path, "datetime")
    finally:
        engine.dispose()


def test_a_voice_is_set_on_a_persona_whose_create_has_not_finished(db_path: Path) -> None:
    """The create-time voice hook runs before the row is marked complete; a grant does not."""
    engine = make_community_engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(
                update(personas_t).where(personas_t.c.id == _PERSONA).values(create_complete=False)
            )
        persona_service.set_voice(
            rls_engine=engine, persona_id=_PERSONA, provider="elevenlabs", voice_id="v-new"
        )
    finally:
        engine.dispose()

    identity = _stored(db_path)["identity"]
    assert isinstance(identity, dict)
    assert identity["voice"] == "elevenlabs:v-new"
