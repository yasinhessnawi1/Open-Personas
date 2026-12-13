"""A persona's ``updated_at`` never repeats and never goes back, whichever writer runs (R9-359).

The editor's version check (``expected_updated_at``) is only as good as the stamp. A writer
that leaves ``updated_at`` to the column (the consent switch, the avatar job, the initiative
dial, the avatar URL) used to get ``onupdate=now()``, which on the community SQLite is
``CURRENT_TIMESTAMP`` with whole seconds. A stamp loaded at 23:14:22, moved by a grant to
23:14:22.091979, was set back to 23:14:22 by a consent write: equal to the stamp the stale
editor loaded, so its save was accepted and dropped the grant.

Every ``UPDATE`` of the ``personas`` table now sets ``updated_at`` to the shared
``persona_stamp_after`` expression in the same statement: the database clock, and at least
one microsecond past the stored stamp. These tests run each writer after a grant and show the
stamp is strictly past the grant's, and that the editor's stale save is refused.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from persona.audit import MemoryAuditLogger
from persona.initiative import InitiativeDial
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.errors import PersonaChangedElsewhereError
from persona_api.initiative import handler as initiative_handler
from persona_api.jobs.handlers import avatar as avatar_module
from persona_api.jobs.handlers.avatar import (
    AvatarGenerationHandler,
    AvatarGenerationPayload,
    AvatarResult,
)
from persona_api.services import consent_service, persona_service, tool_consent_service
from sqlalchemy import select, text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from persona.schema.persona import Persona
    from sqlalchemy.engine import Engine

_OWNER = "owner-stamp"
_PERSONA = "persona-stamp"
_STORED = {
    "schema_version": "1.0",
    "identity": {
        "name": "Astrid",
        "role": "assistant",
        "background": "A helper for the stamp test.",
        "voice": "cartesia:c-loaded",
        "voice_by_provider": {"cartesia": "c-loaded"},
    },
    "tools": ["web_search"],
}
_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


class _Registry:
    def load_persona(self, persona: Persona) -> None:
        _ = persona


class _Chunks:
    def upsert(self, *, persona_id: str, store_kind: str, chunks: list[object]) -> None:
        _ = (persona_id, store_kind, chunks)

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[object]:
        _ = (persona_id, store_kind, logical_ids)
        return []


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persona_service, "_build_registry", lambda *_a, **_k: _Registry())
    monkeypatch.setattr(persona_service, "notify_persona_ready", lambda **_k: None)
    monkeypatch.setattr(
        avatar_module.persona_service, "write_persona_ready", lambda _conn, _pid: None
    )
    monkeypatch.setattr(initiative_handler.audit_service, "record", lambda **_k: None)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = make_community_engine(tmp_path / "stamp.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_OWNER, email="owner@example.test")
    with engine.begin() as conn:
        conn.execute(
            personas_t.insert().values(
                id=_PERSONA,
                owner_id=_OWNER,
                yaml=yaml.safe_dump(_STORED, sort_keys=False),
                schema_version="1.0",
            )
        )
    yield engine
    engine.dispose()


class _Context:
    """The avatar job's world: the owner, a connection, a meter."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @property
    def owner_id(self) -> str:
        return _OWNER

    @property
    def job_id(self) -> str:
        return "job-stamp"

    @contextmanager
    def connection(self) -> Iterator[Any]:
        with self._engine.begin() as conn:
            yield conn

    def meter(self, *, amount_micros: int, kind: str, detail: Any = None) -> None:  # noqa: ANN401
        _ = (amount_micros, kind, detail)


class _Generator:
    async def generate(
        self, *, persona_id: str, owner_id: str, yaml_str: str, billing_key: str
    ) -> AvatarResult:
        _ = (persona_id, owner_id, yaml_str, billing_key)
        return AvatarResult(avatar_url="avatars/new.png")


def _consent(engine: Engine, _tmp: Path) -> None:
    consent_service.set_consent(rls_engine=engine, persona_id=_PERSONA, granted=True, now=_NOW)


def _avatar_job(engine: Engine, _tmp: Path) -> None:
    handler = AvatarGenerationHandler(generator=_Generator())
    payload = AvatarGenerationPayload(persona_id=_PERSONA, regenerate=True)
    asyncio.run(handler.handle(payload, _Context(engine)))  # type: ignore[arg-type]


def _initiative_dial(engine: Engine, _tmp: Path) -> None:
    assert initiative_handler.set_initiative_dial(
        engine, _OWNER, _PERSONA, InitiativeDial.OFF, now=_NOW
    )


def _avatar_url(engine: Engine, _tmp: Path) -> None:
    persona_service.set_avatar_url(
        rls_engine=engine, persona_id=_PERSONA, avatar_url="avatars/set.png"
    )


def _voice(engine: Engine, _tmp: Path) -> None:
    persona_service.set_voice(
        rls_engine=engine, persona_id=_PERSONA, provider="openai", voice_id="o-new"
    )


def _second_grant(engine: Engine, tmp: Path) -> None:
    assert _grant(engine, tmp, "calculator")


def _fresh_save(engine: Engine, _tmp: Path) -> None:
    """The editor's own save, sent with the stamp it has now."""
    doc, _ = _row(engine)
    doc["identity"]["background"] = "Saved again."  # type: ignore[index]
    _save(engine, doc, _row(engine)[1])


#: Every writer of the ``personas`` row besides the create's own finish, which keeps the
#: INSERT's stamp on a row no editor can load yet.
WRITERS: dict[str, Callable[[Engine, Path], None]] = {
    "consent": _consent,
    "avatar_job": _avatar_job,
    "initiative_dial": _initiative_dial,
    "set_avatar_url": _avatar_url,
    "set_voice": _voice,
    "grant_tool_consent": _second_grant,
    "update_persona": _fresh_save,
}


def _grant(engine: Engine, tmp: Path, tool: str) -> bool:
    return tool_consent_service.grant_tool_consent(
        rls_engine=engine,
        embedder=None,  # type: ignore[arg-type]
        audit_root=tmp,
        persona_id=_PERSONA,
        owner_id=_OWNER,
        tool_name=tool,
        written_by=_OWNER,
        now=_NOW,
        memory_backend=_Chunks(),  # type: ignore[arg-type]
        audit_logger=MemoryAuditLogger(),
    )


def _save(engine: Engine, doc: dict[str, Any], expected: datetime | None) -> None:
    persona_service.update_persona(
        rls_engine=engine,
        embedder=None,  # type: ignore[arg-type]
        audit_root=None,  # type: ignore[arg-type]
        owner_id=_OWNER,
        persona_id=_PERSONA,
        yaml_str=yaml.safe_dump(doc, sort_keys=False),
        expected_updated_at=expected,
    )


def _row(engine: Engine) -> tuple[dict[str, Any], datetime]:
    with engine.connect() as conn:
        raw, stamp = conn.execute(
            select(personas_t.c.yaml, personas_t.c.updated_at).where(personas_t.c.id == _PERSONA)
        ).one()
    doc = yaml.safe_load(str(raw))
    assert isinstance(doc, dict)
    return doc, _utc(stamp)


def _utc(stamp: datetime) -> datetime:
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def _set_stamp(engine: Engine, sql_value: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(f"UPDATE personas SET updated_at = {sql_value} WHERE id = :p"),  # noqa: S608
            {"p": _PERSONA},
        )


def _start_of_a_second() -> None:
    """Wait until early in a second, so the steps below share it with the load."""
    while datetime.now(UTC).microsecond > 300_000:
        time.sleep(0.02)


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_a_write_after_a_grant_moves_the_stamp_past_it_and_the_stale_save_is_refused(
    engine: Engine, tmp_path: Path, writer: str
) -> None:
    """The probe: load at a whole second, grant, then the writer, all in that second."""
    _start_of_a_second()
    # What the community create leaves: CURRENT_TIMESTAMP, whole seconds.
    _set_stamp(engine, "strftime('%Y-%m-%d %H:%M:%S', 'now')")
    loaded = persona_service.get_persona(rls_engine=engine, persona_id=_PERSONA)["updated_at"]
    assert isinstance(loaded, datetime)
    assert _grant(engine, tmp_path, "datetime")
    granted_at = _row(engine)[1]

    WRITERS[writer](engine, tmp_path)

    doc, written_at = _row(engine)
    assert written_at > granted_at, (writer, granted_at, written_at)
    assert "datetime" in doc["tools"]
    stale = {**_STORED, "identity": {**_STORED["identity"], "name": "Astrid Stale"}}  # type: ignore[dict-item]
    with pytest.raises(PersonaChangedElsewhereError):
        _save(engine, stale, loaded)
    assert "datetime" in _row(engine)[0]["tools"], "the grant stays"


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_a_write_never_moves_the_stamp_back(engine: Engine, tmp_path: Path, writer: str) -> None:
    """A stored stamp ahead of the clock (a clock step back) is still passed, never undone."""
    ahead = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    _set_stamp(engine, f"'{ahead.isoformat(sep=' ', timespec='microseconds')}'")
    before = _row(engine)[1]

    WRITERS[writer](engine, tmp_path)

    assert _row(engine)[1] > before, writer


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("2026-12-12 23:14:22", "2026-12-12 23:14:22.000001"),
        ("2026-12-12 23:14:22.5", "2026-12-12 23:14:22.500001"),
        ("2026-12-12 23:14:22.091979", "2026-12-12 23:14:22.091980"),
        ("2026-12-12 23:59:59.999999", "2026-12-13 00:00:00.000000"),
        # Stored by another writer in ISO 8601 form: a T, a Z or a zone suffix. The
        # stored value is normalised to UTC first, so the result always parses.
        ("2026-12-12T23:14:22", "2026-12-12 23:14:22.000001"),
        ("2026-12-12T23:14:22Z", "2026-12-12 23:14:22.000001"),
        ("2026-12-12T23:14:22.5+00:00", "2026-12-12 23:14:22.500001"),
        ("2026-12-12 23:14:22.091979+00:00", "2026-12-12 23:14:22.091980"),
        ("2026-12-12T23:14:22.25+01:00", "2026-12-12 22:14:22.250001"),
        ("2026-12-12 23:14:22-05:00", "2026-12-13 04:14:22.000001"),
        ("2026-12-12T23:59:59.999999Z", "2026-12-13 00:00:00.000000"),
    ],
)
def test_the_sqlite_stamp_is_one_microsecond_past_a_stored_one_ahead_of_the_clock(
    engine: Engine, stored: str, expected: str
) -> None:
    """Far in the future, the clock never wins, so the result is exactly stored plus 1 us."""
    future = stored.replace("2026", "2999", 1)
    _set_stamp(engine, f"'{future}'")

    consent_service.set_consent(rls_engine=engine, persona_id=_PERSONA, granted=False, now=_NOW)

    with engine.connect() as conn:
        raw = conn.execute(
            text("SELECT updated_at FROM personas WHERE id = :p"), {"p": _PERSONA}
        ).scalar_one()
    assert raw == expected.replace("2026", "2999", 1)
    datetime.fromisoformat(raw)  # always parses
