"""An editor save reads and writes the persona's YAML under the row lock (R9-359).

``update_persona`` (the editor's PATCH) read the stored YAML to merge the voice memory
(``identity.voice_by_provider``) and wrote the editor's document back in a later statement,
with no lock between them. A ``set_voice`` or another save that committed in between was
then overwritten from the older read: the voice memory it recorded was lost, and of two
saves at once the one that committed first could win. The read now goes through
``persona_service.lock_persona_yaml`` (``BEGIN IMMEDIATE`` on SQLite, ``FOR NO KEY UPDATE`` on
Postgres) in the same transaction as the write.

The voice memory is not the editor's to write: the editor has no control for it and sends
back whatever map it loaded, so the stored entries win over the editor's for every provider
but the one of the voice it saves. The voice itself, the tool list and every other field
are the editor's (the user changes them there) and are saved as sent, last write wins.

These run on the community SQLite with each writer in its own thread and engine, as the
R9-272 race tests do. The assertions are on the durable YAML, never on timing: a slow thread
can only make a test pass trivially, never fail. The Postgres version is
``tests/integration/test_persona_update_race_postgres.py``.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

import pytest
import yaml
from persona.errors import PersonaError, PersonaNotFoundError
from persona.schema.defaults import DEFAULT_TOOLS
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.services import persona_service
from sqlalchemy import select, update

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from persona.schema.persona import Persona
    from sqlalchemy.engine import Engine
    from sqlalchemy.sql import ClauseElement

_OWNER = "owner-update-race"
_PERSONA = "persona-update-race"
#: Long enough for the racing writer to reach its read before the first one commits.
_HOLD_SECONDS = 0.5
_STORED = {
    "schema_version": "1.0",
    "identity": {
        "name": "Astrid",
        "role": "assistant",
        "background": "A helper for the editor save race test.",
        "voice": "cartesia:c-loaded",
        "voice_by_provider": {"cartesia": "c-loaded"},
    },
    "tools": ["web_search", "calculator"],
}


class _Registry:
    """Stands in for the memory re-index after the write; the YAML is what is under test."""

    def __init__(self) -> None:
        self.loaded: list[Persona] = []

    def load_persona(self, persona: Persona) -> None:
        self.loaded.append(persona)


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> _Registry:
    stub = _Registry()
    monkeypatch.setattr(persona_service, "_build_registry", lambda *_args, **_kwargs: stub)
    return stub


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "update-race.db"
    engine = make_community_engine(path)
    try:
        create_community_schema(engine)
        ensure_owner(engine, owner_id=_OWNER, email="owner@example.test")
        with engine.begin() as conn:
            conn.execute(
                personas_t.insert().values(
                    id=_PERSONA, owner_id=_OWNER, yaml=_dump(_STORED), schema_version="1.0"
                )
            )
    finally:
        engine.dispose()
    return path


def _dump(doc: dict[str, object]) -> str:
    return yaml.safe_dump(doc, sort_keys=False)


def _doc(
    *,
    name: str = "Astrid",
    voice: str | None = None,
    voice_by_provider: dict[str, str] | None = None,
    tools: list[str] | None = None,
) -> dict[str, object]:
    """The editor's document: what it loaded, with the given fields changed."""
    identity = dict(_STORED["identity"])  # type: ignore[call-overload]
    identity["name"] = name
    if voice is not None:
        identity["voice"] = voice
    if voice_by_provider is not None:
        identity["voice_by_provider"] = voice_by_provider
    doc = {**_STORED, "identity": identity}
    if tools is not None:
        doc["tools"] = tools
    return doc


def _save(engine: Engine, doc: dict[str, object]) -> None:
    persona_service.update_persona(
        rls_engine=engine,
        embedder=None,  # type: ignore[arg-type]  # the stub registry never embeds
        audit_root=None,  # type: ignore[arg-type]
        owner_id=_OWNER,
        persona_id=_PERSONA,
        yaml_str=_dump(doc),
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


def _identity(db_path: Path) -> dict[str, object]:
    identity = _stored(db_path)["identity"]
    assert isinstance(identity, dict)
    return identity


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
    return result.get("value")


def _hold_and_commit(db_path: Path, new_yaml: str, writer: Callable[[Engine], object]) -> object:
    """Commit ``new_yaml`` from a writer that holds the write lock while ``writer`` starts.

    The holder stands in for a writer that already locks the row (``set_voice``, a tool grant):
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


def _voice_set_elsewhere(provider: str, voice_id: str) -> str:
    """The stored document after ``set_voice(provider, voice_id)``, as that function writes it."""
    identity = dict(_STORED["identity"])  # type: ignore[call-overload]
    identity["voice"] = f"{provider}:{voice_id}"
    identity["voice_by_provider"] = {**identity["voice_by_provider"], provider: voice_id}
    return _dump({**_STORED, "identity": identity})


def test_a_voice_set_while_the_editor_saves_stays_remembered(db_path: Path) -> None:
    """The register's second half: ``set_voice`` commits between the save's read and write.

    The save read the stored voice memory before the voice write committed, merged into
    that, and wrote it back, so the elevenlabs voice set meanwhile was forgotten.
    """
    _hold_and_commit(
        db_path,
        _voice_set_elsewhere("elevenlabs", "e-fresh"),
        lambda engine: _save(engine, _doc(voice="openai:o-picked")),
    )

    identity = _identity(db_path)
    assert identity["voice"] == "openai:o-picked", "the editor's voice pick is saved as sent"
    assert identity["voice_by_provider"] == {
        "cartesia": "c-loaded",
        "elevenlabs": "e-fresh",
        "openai": "o-picked",
    }


def test_the_stored_voice_memory_wins_over_the_editors_stale_copy(db_path: Path) -> None:
    """No race needed: the editor sends back the memory it loaded, older than the row's.

    ``set_voice`` remembered c-new for cartesia after the editor loaded c-loaded. The editor
    has no control for this map, so its copy is not a choice the user made.
    """
    engine = make_community_engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(
                update(personas_t)
                .where(personas_t.c.id == _PERSONA)
                .values(yaml=_voice_set_elsewhere("cartesia", "c-new"))
            )
        _save(engine, _doc(voice="elevenlabs:e-picked"))
    finally:
        engine.dispose()

    assert _identity(db_path)["voice_by_provider"] == {
        "cartesia": "c-new",
        "elevenlabs": "e-picked",
    }


def test_a_save_without_a_voice_keeps_the_stored_voice_memory(db_path: Path) -> None:
    """The editor's stale copy of the map is not written over the stored one either."""
    doc = _doc(voice_by_provider={"cartesia": "c-stale"})
    identity = dict(doc["identity"])  # type: ignore[call-overload]
    del identity["voice"]
    engine = make_community_engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(
                update(personas_t)
                .where(personas_t.c.id == _PERSONA)
                .values(yaml=_voice_set_elsewhere("cartesia", "c-new"))
            )
        _save(engine, {**doc, "identity": identity})
    finally:
        engine.dispose()

    stored = _identity(db_path)
    assert "voice" not in stored, "removing the voice is the editor's to do"
    assert stored["voice_by_provider"] == {"cartesia": "c-new"}


def test_the_voice_the_editor_saves_is_remembered_for_its_own_provider(db_path: Path) -> None:
    """For the provider of the voice it saves, the editor's pick is the newest fact."""
    engine = make_community_engine(db_path)
    try:
        _save(engine, _doc(voice="cartesia:c-repicked"))
    finally:
        engine.dispose()

    identity = _identity(db_path)
    assert identity["voice"] == "cartesia:c-repicked"
    assert identity["voice_by_provider"] == {"cartesia": "c-repicked"}


def test_fields_the_editor_owns_are_saved_as_sent(db_path: Path) -> None:
    """A voice write and a tool grant commit during the save; the editor's fields still win.

    The name, the voice and the tool list are all changed in the editor by the user, so the
    save that commits last decides them. The tool list stays last write wins here, for a save
    that sends no ``expected_updated_at``; one that sends the stamp it loaded is refused
    instead (``test_persona_update_version_check.py``).
    """
    meanwhile = yaml.safe_load(_voice_set_elsewhere("elevenlabs", "e-fresh"))
    meanwhile["tools"] = ["web_search", "calculator", "datetime"]
    _hold_and_commit(
        db_path,
        _dump(meanwhile),
        lambda engine: _save(
            engine, _doc(name="Astrid Renamed", voice="openai:o-picked", tools=["calculator"])
        ),
    )

    stored = _stored(db_path)
    identity = stored["identity"]
    assert isinstance(identity, dict)
    assert identity["name"] == "Astrid Renamed"
    assert identity["voice"] == "openai:o-picked"
    assert stored["tools"] == ["calculator", *DEFAULT_TOOLS]


def test_two_saves_at_once_both_land_in_commit_order(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second save starts while the first sits between its read and its write.

    The second waits for the first to commit, then reads it: its own fields are what is
    stored at the end, the voice each picked is remembered, and neither raises. Before, the
    second ran to the end in the gap and the first wrote over it from its older read.
    """
    merge = persona_service._remember_voice_by_provider  # noqa: SLF001
    racer: dict[str, tuple[threading.Thread, dict[str, object]]] = {}
    spawned = threading.Event()  # set before the second save starts, so it merges plainly

    def _merge_while_another_saves(*args: object, **kwargs: object) -> object:
        if not spawned.is_set():
            spawned.set()
            racer["second"] = _in_thread(
                db_path,
                lambda engine: _save(engine, _doc(name="Astrid Second", voice="openai:o-second")),
            )
            racer["second"][0].join(_HOLD_SECONDS)
        return merge(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(persona_service, "_remember_voice_by_provider", _merge_while_another_saves)
    engine = make_community_engine(db_path)
    try:
        _save(engine, _doc(name="Astrid First", voice="elevenlabs:e-first"))
    finally:
        engine.dispose()
    _finish(*racer["second"])

    identity = _identity(db_path)
    assert identity["name"] == "Astrid Second", "the save that committed last decides"
    assert identity["voice"] == "openai:o-second"
    assert identity["voice_by_provider"] == {
        "cartesia": "c-loaded",
        "elevenlabs": "e-first",
        "openai": "o-second",
    }


def test_an_editor_document_that_is_not_a_mapping_is_refused(db_path: Path) -> None:
    """Refused before any lock is taken, and the stored document is left as it was."""
    engine = make_community_engine(db_path)
    try:
        with pytest.raises(PersonaError, match="mapping"):
            persona_service.update_persona(
                rls_engine=engine,
                embedder=None,  # type: ignore[arg-type]
                audit_root=None,  # type: ignore[arg-type]
                owner_id=_OWNER,
                persona_id=_PERSONA,
                yaml_str="- not a map\n",
            )
    finally:
        engine.dispose()

    assert _stored(db_path) == _STORED


def test_a_stored_document_that_is_not_a_mapping_is_replaced_by_the_editors(
    db_path: Path,
) -> None:
    """As before: the stored side has no voice memory to keep, and the save repairs it."""
    engine = make_community_engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(
                update(personas_t).where(personas_t.c.id == _PERSONA).values(yaml="- not a map\n")
            )
        _save(engine, _doc(voice="openai:o-picked"))
    finally:
        engine.dispose()

    assert _identity(db_path)["voice_by_provider"] == {
        "cartesia": "c-loaded",
        "openai": "o-picked",
    }


def test_a_save_of_a_persona_whose_create_has_not_finished_is_refused(db_path: Path) -> None:
    engine = make_community_engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(
                update(personas_t).where(personas_t.c.id == _PERSONA).values(create_complete=False)
            )
        with pytest.raises(PersonaNotFoundError):
            _save(engine, _doc(name="Astrid Renamed"))
    finally:
        engine.dispose()

    assert _stored(db_path) == _STORED


def test_a_save_releases_the_lock_when_it_is_refused(db_path: Path) -> None:
    """A refused save holds no write lock afterwards: the next writer goes straight through."""
    engine = make_community_engine(db_path)
    try:
        with pytest.raises(PersonaNotFoundError):
            persona_service.update_persona(
                rls_engine=engine,
                embedder=None,  # type: ignore[arg-type]
                audit_root=None,  # type: ignore[arg-type]
                owner_id=_OWNER,
                persona_id="persona-missing",
                yaml_str=_dump(_doc()),
            )
        persona_service.set_voice(
            rls_engine=engine, persona_id=_PERSONA, provider="openai", voice_id="o-after"
        )
    finally:
        engine.dispose()

    assert _identity(db_path)["voice"] == "openai:o-after"


def test_on_postgres_the_yaml_lock_lets_a_child_row_be_inserted() -> None:
    """R9-364: FOR NO KEY UPDATE, the lock the YAML write takes anyway, so a new conversation,
    task or run of the persona does not wait for a save. Proven on Postgres in CI."""
    from sqlalchemy.dialects import postgresql

    class _Conn:
        dialect = postgresql.dialect()
        sql = ""

        def execute(self, stmt: ClauseElement) -> _Conn:
            self.sql = str(stmt.compile(dialect=self.dialect))
            return self

        def first(self) -> None:
            return None

    conn = _Conn()
    persona_service.lock_persona_yaml(conn, _PERSONA)  # type: ignore[arg-type]
    assert conn.sql.endswith("FOR NO KEY UPDATE")
