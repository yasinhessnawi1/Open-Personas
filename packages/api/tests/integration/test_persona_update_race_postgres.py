"""An editor save serialises on the persona row with every other writer, on Postgres (R9-359).

``update_persona`` reads the stored YAML (for the voice memory merge) and writes the editor's
document in one transaction holding ``SELECT ... FOR NO KEY UPDATE`` on the row
(``persona_service.lock_persona_yaml``). These hold that row lock in a second connection,
commit a voice write meanwhile, and run the save in a thread on the non-superuser RLS engine.
The assertions are on the durable YAML: a slow thread makes a test pass trivially, never fail.
The SQLite version (``BEGIN IMMEDIATE``) is ``tests/unit/services/test_persona_update_race.py``.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator

import pytest
import yaml
from persona.errors import PersonaNotFoundError
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from persona_api.services import persona_service
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

pytestmark = pytest.mark.integration

_OWNER = "user_update_race"
_STRANGER = "user_update_race_other"
_PERSONA = "persona_update_race"
#: Long enough for the save thread to reach its read before the holder commits.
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

    def load_persona(self, persona: object) -> None:
        _ = persona


@pytest.fixture(autouse=True)
def _no_reindex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persona_service, "_build_registry", lambda *_a, **_k: _Registry())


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
            {"p": _PERSONA, "u": _OWNER, "y": _dump(_STORED)},
        )
    engine = make_rls_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield engine
    engine.dispose()


def _dump(doc: dict[str, object]) -> str:
    return yaml.safe_dump(doc, sort_keys=False)


def _with_voice(voice: str, by_provider: dict[str, str]) -> dict[str, object]:
    identity = {**_STORED["identity"], "voice": voice, "voice_by_provider": by_provider}  # type: ignore[dict-item]
    return {**_STORED, "identity": identity}


def _save(engine: Engine, doc: dict[str, object], *, as_user: str = _OWNER) -> None:
    token = current_user_id.set(as_user)  # a new thread starts with an empty context
    try:
        persona_service.update_persona(
            rls_engine=engine,
            embedder=None,  # type: ignore[arg-type]  # the stub registry never embeds
            audit_root=None,  # type: ignore[arg-type]
            owner_id=as_user,
            persona_id=_PERSONA,
            yaml_str=_dump(doc),
        )
    finally:
        current_user_id.reset(token)


def _identity(su: Engine) -> dict[str, object]:
    with su.begin() as conn:
        stored = conn.execute(
            text("SELECT yaml FROM personas WHERE id = :p"), {"p": _PERSONA}
        ).scalar_one()
    identity = yaml.safe_load(str(stored))["identity"]
    assert isinstance(identity, dict)
    return identity


def _race(su: Engine, new_yaml: str, save: Callable[[], object]) -> dict[str, object]:
    """Hold the persona row lock and commit ``new_yaml`` while ``save`` runs."""
    started = threading.Event()
    result: dict[str, object] = {}

    def _run() -> None:
        started.set()
        try:
            result["value"] = save()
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
    assert not thread.is_alive(), "the save never finished"
    return result


def test_a_voice_set_while_the_editor_saves_stays_remembered(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    voice_set_meanwhile = _with_voice(
        "elevenlabs:e-fresh", {"cartesia": "c-loaded", "elevenlabs": "e-fresh"}
    )
    result = _race(
        migrated_engine,
        _dump(voice_set_meanwhile),
        lambda: _save(app_engine, _with_voice("openai:o-picked", {"cartesia": "c-loaded"})),
    )

    assert "error" not in result, result.get("error")
    identity = _identity(migrated_engine)
    assert identity["voice"] == "openai:o-picked", "the editor's voice pick is saved as sent"
    assert identity["voice_by_provider"] == {
        "cartesia": "c-loaded",
        "elevenlabs": "e-fresh",
        "openai": "o-picked",
    }


def test_a_new_conversation_does_not_wait_for_a_save(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-364: the save's lock lets the persona's children in; ``FOR UPDATE`` held them up."""
    token = current_user_id.set(_OWNER)
    try:
        with app_engine.begin() as saving, migrated_engine.begin() as other:
            assert persona_service.lock_persona_row(saving, _PERSONA) is not None
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            other.execute(
                text(
                    "INSERT INTO conversations (id, owner_id, persona_id) "
                    "VALUES ('conv_during_save', :u, :p)"
                ),
                {"u": _OWNER, "p": _PERSONA},
            )
    finally:
        current_user_id.reset(token)


@pytest.mark.parametrize("wanted", ["FOR NO KEY UPDATE", "FOR UPDATE"])
def test_another_writer_and_a_delete_still_wait_for_a_save(
    migrated_engine: Engine, app_engine: Engine, wanted: str
) -> None:
    """The first is what every YAML writer takes, the second what a delete or an erasure does."""
    token = current_user_id.set(_OWNER)
    try:
        with app_engine.begin() as saving, migrated_engine.connect() as other:
            assert persona_service.lock_persona_row(saving, _PERSONA) is not None
            with pytest.raises(OperationalError, match="could not obtain lock"):
                other.execute(
                    text(f"SELECT id FROM personas WHERE id = :p {wanted} NOWAIT"),  # noqa: S608
                    {"p": _PERSONA},
                )
    finally:
        current_user_id.reset(token)


def test_another_owner_cannot_save_the_persona(migrated_engine: Engine, app_engine: Engine) -> None:
    """Row level security still scopes the locked read: the stranger finds no persona."""
    with pytest.raises(PersonaNotFoundError):
        _save(app_engine, _with_voice("openai:o-stranger", {}), as_user=_STRANGER)
    assert _identity(migrated_engine)["voice"] == "cartesia:c-loaded"


def _with_the_yaml_locked(app_engine: Engine, statement: str, su: Engine) -> str | None:
    """Run ``statement`` from a second connection while a YAML writer holds its lock.

    Returns the error's class name when the statement hit its lock timeout, else ``None``.
    """
    token = current_user_id.set(_OWNER)
    try:
        with app_engine.begin() as writer:
            assert persona_service.lock_persona_yaml(writer, _PERSONA) is not None
            try:
                with su.begin() as other:
                    other.execute(text("SET LOCAL lock_timeout = '500ms'"))
                    other.execute(text(statement), {"p": _PERSONA, "u": _OWNER, "y": "name: x"})
            except OperationalError as exc:
                return type(exc.orig).__name__
    finally:
        current_user_id.reset(token)
    return None


def test_a_child_row_is_inserted_while_a_save_holds_the_persona(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """R9-364: the foreign key's FOR KEY SHARE does not wait for the YAML writer."""
    insert = "INSERT INTO conversations (id, owner_id, persona_id) VALUES ('c_r9364', :u, :p)"
    assert _with_the_yaml_locked(app_engine, insert, migrated_engine) is None


@pytest.mark.parametrize(
    "statement",
    ["UPDATE personas SET yaml = :y WHERE id = :p", "DELETE FROM personas WHERE id = :p"],
)
def test_another_yaml_write_and_a_delete_still_wait_for_the_save(
    migrated_engine: Engine, app_engine: Engine, statement: str
) -> None:
    held = _with_the_yaml_locked(app_engine, statement, migrated_engine)
    assert held == "LockNotAvailable"
