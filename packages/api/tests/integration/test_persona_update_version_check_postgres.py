"""A save from a stale editor is refused on Postgres too (R9-359).

The editor sends the ``updated_at`` it loaded as ``expected_updated_at``; under the row lock
(``SELECT ... FOR NO KEY UPDATE``), a save whose stamp is not the stored one writes nothing and
raises ``PersonaChangedElsewhereError``. Every YAML writer (the editor save, ``set_voice``,
a tool grant, and every other writer of the row) moves the stamp in the same ``UPDATE``, past
the stored one even when that is ahead of the clock. Runs on the non-superuser RLS engine.
The SQLite version is ``tests/unit/services/test_persona_update_version_check.py``.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
import yaml
from persona.audit import MemoryAuditLogger
from persona.initiative import InitiativeDial
from persona_api.db.engine import rls_connection
from persona_api.errors import PersonaChangedElsewhereError
from persona_api.initiative import handler as initiative_handler
from persona_api.jobs.handlers import avatar as avatar_module
from persona_api.jobs.handlers.avatar import (
    AvatarGenerationHandler,
    AvatarGenerationPayload,
    AvatarResult,
)
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from persona_api.schemas.requests import UpdatePersonaRequest
from persona_api.services import consent_service, persona_service, tool_consent_service
from sqlalchemy import text
from sqlalchemy.engine import Engine

pytestmark = pytest.mark.integration

_OWNER = "user_version_check"
_PERSONA = "persona_version_check"
_STORED = {
    "schema_version": "1.0",
    "identity": {
        "name": "Astrid",
        "role": "assistant",
        "background": "A helper for the editor version check test.",
        "voice": "cartesia:c-loaded",
        "voice_by_provider": {"cartesia": "c-loaded"},
    },
    "tools": ["web_search", "calculator"],
}


class _Registry:
    """Stands in for the memory re-index after the write; the YAML is what is under test."""

    def load_persona(self, persona: object) -> None:
        _ = persona


class _Chunks:
    """An in-memory chunk transport for the grant's consent audit."""

    def upsert(self, *, persona_id: str, store_kind: str, chunks: list[object]) -> None:
        _ = (persona_id, store_kind, chunks)

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[object]:
        _ = (persona_id, store_kind, logical_ids)
        return []


@pytest.fixture(autouse=True)
def _no_reindex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persona_service, "_build_registry", lambda *_a, **_k: _Registry())


@pytest.fixture
def app_engine(migrated_engine: Engine) -> Iterator[Engine]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set; skipping the version test")
    with migrated_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, :e)"),
            {"u": _OWNER, "e": f"{_OWNER}@example.test"},
        )
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :u, :y)"),
            {"p": _PERSONA, "u": _OWNER, "y": _dump(_STORED)},
        )
    engine = make_rls_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _as_owner() -> Iterator[None]:
    token = current_user_id.set(_OWNER)
    yield
    current_user_id.reset(token)


def _dump(doc: dict[str, object]) -> str:
    return yaml.safe_dump(doc, sort_keys=False)


def _editor_doc(name: str = "Astrid Renamed") -> dict[str, object]:
    identity = {**_STORED["identity"], "name": name}  # type: ignore[dict-item]
    return {**_STORED, "identity": identity}


def _save(engine: Engine, doc: dict[str, object], expected: datetime | None) -> datetime:
    """Save as the editor does; the stamp of the row the save returns (the one it wrote)."""
    written = persona_service.update_persona(
        rls_engine=engine,
        embedder=None,  # type: ignore[arg-type]  # the stub registry never embeds
        audit_root=None,  # type: ignore[arg-type]
        owner_id=_OWNER,
        persona_id=_PERSONA,
        yaml_str=_dump(doc),
        expected_updated_at=expected,
    )
    stamp = written["updated_at"]
    assert isinstance(stamp, datetime)
    return stamp


def _loaded(engine: Engine) -> datetime:
    stamp = persona_service.get_persona(rls_engine=engine, persona_id=_PERSONA)["updated_at"]
    assert isinstance(stamp, datetime)
    return stamp


def _stored(su: Engine) -> tuple[dict[str, object], datetime]:
    with su.begin() as conn:
        raw, stamp = conn.execute(
            text("SELECT yaml, updated_at FROM personas WHERE id = :p"), {"p": _PERSONA}
        ).one()
    return yaml.safe_load(str(raw)), stamp


def test_a_stale_save_after_a_grant_is_refused_and_the_grant_stays(
    migrated_engine: Engine, app_engine: Engine, tmp_path: object
) -> None:
    loaded = _loaded(app_engine)
    assert tool_consent_service.grant_tool_consent(
        rls_engine=app_engine,
        embedder=None,  # type: ignore[arg-type]
        audit_root=tmp_path,  # type: ignore[arg-type]
        persona_id=_PERSONA,
        owner_id=_OWNER,
        tool_name="datetime",
        written_by=_OWNER,
        now=datetime(2026, 12, 12, 9, 0, tzinfo=UTC),
        memory_backend=_Chunks(),  # type: ignore[arg-type]
        audit_logger=MemoryAuditLogger(),
    )
    before = _stored(migrated_engine)

    with pytest.raises(PersonaChangedElsewhereError):
        _save(app_engine, _editor_doc(), loaded)

    assert _stored(migrated_engine) == before
    assert "datetime" in before[0]["tools"]  # type: ignore[operator]


def test_a_stale_save_after_set_voice_is_refused_and_the_voice_stays(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    loaded = _loaded(app_engine)
    persona_service.set_voice(
        rls_engine=app_engine, persona_id=_PERSONA, provider="openai", voice_id="o-chat"
    )

    with pytest.raises(PersonaChangedElsewhereError):
        _save(app_engine, _editor_doc(), loaded)

    assert _stored(migrated_engine)[0]["identity"]["voice"] == "openai:o-chat"  # type: ignore[index]


def test_the_stamp_survives_json_and_a_save_with_it_returns_a_new_one(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    """The stamp the detail hands out, through JSON and the request model, is the stored one."""
    loaded = _loaded(app_engine)
    wire = UpdatePersonaRequest.model_validate_json(
        UpdatePersonaRequest(yaml="x", expected_updated_at=loaded).model_dump_json()
    ).expected_updated_at
    assert wire == loaded

    new_stamp = _save(app_engine, _editor_doc(), wire)

    doc, stored = _stored(migrated_engine)
    assert doc["identity"]["name"] == "Astrid Renamed"  # type: ignore[index]
    assert stored == new_stamp
    assert stored != loaded
    _save(app_engine, _editor_doc("Astrid Again"), new_stamp)


def test_a_save_without_the_stamp_behaves_as_before(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    persona_service.set_voice(
        rls_engine=app_engine, persona_id=_PERSONA, provider="openai", voice_id="o-chat"
    )

    _save(app_engine, _editor_doc(), None)

    assert _stored(migrated_engine)[0]["identity"]["name"] == "Astrid Renamed"  # type: ignore[index]


def test_two_saves_at_once_with_the_same_stamp_exactly_one_lands(
    migrated_engine: Engine, app_engine: Engine
) -> None:
    loaded = _loaded(app_engine)
    start = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def _run(name: str) -> None:
        token = current_user_id.set(_OWNER)  # a new thread starts with an empty context
        try:
            start.wait(10)
            _save(app_engine, _editor_doc(name), loaded)
            outcomes[name] = "saved"
        except PersonaChangedElsewhereError:
            outcomes[name] = "refused"
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertion below
            outcomes[name] = exc
        finally:
            current_user_id.reset(token)

    threads = [threading.Thread(target=_run, args=(n,)) for n in ("Astrid A", "Astrid B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert sorted(map(str, outcomes.values())) == ["refused", "saved"], outcomes
    (winner,) = [name for name, outcome in outcomes.items() if outcome == "saved"]
    assert _stored(migrated_engine)[0]["identity"]["name"] == winner  # type: ignore[index]


class _AvatarContext:
    """The avatar job's world on Postgres: the owner's RLS-scoped connection."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @property
    def owner_id(self) -> str:
        return _OWNER

    @property
    def job_id(self) -> str:
        return "job-stamp"

    @contextmanager
    def connection(self) -> Iterator[object]:
        with rls_connection(self._engine, _OWNER) as conn:
            yield conn

    def meter(self, *, amount_micros: int, kind: str, detail: object = None) -> None:
        _ = (amount_micros, kind, detail)


class _AvatarGenerator:
    async def generate(
        self, *, persona_id: str, owner_id: str, yaml_str: str, billing_key: str
    ) -> AvatarResult:
        _ = (persona_id, owner_id, yaml_str, billing_key)
        return AvatarResult(avatar_url="avatars/new.png")


def _grant_tool(engine: Engine, tool: str) -> bool:
    return tool_consent_service.grant_tool_consent(
        rls_engine=engine,
        embedder=None,  # type: ignore[arg-type]
        audit_root=None,  # type: ignore[arg-type]
        persona_id=_PERSONA,
        owner_id=_OWNER,
        tool_name=tool,
        written_by=_OWNER,
        now=datetime(2026, 12, 12, 9, 0, tzinfo=UTC),
        memory_backend=_Chunks(),  # type: ignore[arg-type]
        audit_logger=MemoryAuditLogger(),
    )


def _run_writer(name: str, engine: Engine) -> None:
    now = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
    if name == "consent":
        consent_service.set_consent(rls_engine=engine, persona_id=_PERSONA, granted=True, now=now)
    elif name == "avatar_job":
        handler = AvatarGenerationHandler(generator=_AvatarGenerator())
        payload = AvatarGenerationPayload(persona_id=_PERSONA, regenerate=True)
        asyncio.run(handler.handle(payload, _AvatarContext(engine)))  # type: ignore[arg-type]
    elif name == "initiative_dial":
        assert initiative_handler.set_initiative_dial(
            engine, _OWNER, _PERSONA, InitiativeDial.OFF, now=now
        )
    elif name == "set_avatar_url":
        persona_service.set_avatar_url(
            rls_engine=engine, persona_id=_PERSONA, avatar_url="avatars/set.png"
        )
    elif name == "set_voice":
        persona_service.set_voice(
            rls_engine=engine, persona_id=_PERSONA, provider="openai", voice_id="o-new"
        )
    elif name == "grant_tool_consent":
        assert _grant_tool(engine, "file_read")
    else:
        assert name == "update_persona"
        doc = {**_STORED, "tools": [*_STORED["tools"], "datetime"]}  # type: ignore[list-item]
        _save(engine, doc, _loaded(engine))


_WRITERS = [
    "avatar_job",
    "consent",
    "grant_tool_consent",
    "initiative_dial",
    "set_avatar_url",
    "set_voice",
    "update_persona",
]


@pytest.mark.parametrize("writer", _WRITERS)
def test_every_writer_moves_the_stamp_past_a_grant_even_one_ahead_of_the_clock(
    migrated_engine: Engine,
    app_engine: Engine,
    writer: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The grant's stamp is set ahead of the database clock; the writer still passes it."""
    monkeypatch.setattr(persona_service, "notify_persona_ready", lambda **_k: None)
    monkeypatch.setattr(avatar_module.persona_service, "write_persona_ready", lambda *_a: None)
    monkeypatch.setattr(initiative_handler.audit_service, "record", lambda **_k: None)
    loaded = _loaded(app_engine)
    assert _grant_tool(app_engine, "datetime")
    with migrated_engine.begin() as conn:
        conn.execute(
            text("UPDATE personas SET updated_at = now() + interval '1 hour' WHERE id = :p"),
            {"p": _PERSONA},
        )
    granted_at = _stored(migrated_engine)[1]

    _run_writer(writer, app_engine)

    doc, written_at = _stored(migrated_engine)
    assert written_at > granted_at, (writer, granted_at, written_at)
    assert "datetime" in doc["tools"]  # type: ignore[operator]
    with pytest.raises(PersonaChangedElsewhereError):
        _save(app_engine, _editor_doc("Astrid Stale"), loaded)
    assert "datetime" in _stored(migrated_engine)[0]["tools"]  # type: ignore[index]
