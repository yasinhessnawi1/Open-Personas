"""A save from a stale editor is refused, not applied over newer changes (R9-359).

The editor loads the whole persona and sends the whole document back. A tool granted in chat
(``grant_tool_consent``) or a voice set (``set_voice``) after it loaded was then dropped by
its save, and the server cannot tell a stale omission from a removal the user made. The
editor now sends the ``updated_at`` it loaded as ``expected_updated_at``; under the row lock,
a save whose value is not the stored one writes nothing and raises
``PersonaChangedElsewhereError`` (409 ``persona_changed_elsewhere`` at the route). A save
without the field behaves as before.

The check proves something only if every writer of the YAML moves ``updated_at`` in the same
statement as its write, to a value no earlier write had. The column's ``onupdate=now()`` is
not enough on the community SQLite, where ``CURRENT_TIMESTAMP`` has whole seconds: a grant in
the same second as the editor's load left the stamp where it was. Every YAML writer now sets
a microsecond stamp past the stored one.

These run on the community SQLite, as ``test_persona_update_race.py`` does. The Postgres
version is ``tests/integration/test_persona_update_version_check_postgres.py``.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import yaml
from persona.audit import MemoryAuditLogger
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.errors import PersonaChangedElsewhereError
from persona_api.services import persona_service, tool_consent_service
from sqlalchemy import select

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.schema.persona import Persona
    from sqlalchemy.engine import Engine

_OWNER = "owner-version-check"
_PERSONA = "persona-version-check"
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

    def load_persona(self, persona: Persona) -> None:
        _ = persona


class _Chunks:
    """An in-memory chunk transport for the grant's consent audit."""

    def __init__(self) -> None:
        self.rows: dict[str, object] = {}

    def upsert(self, *, persona_id: str, store_kind: str, chunks: list[object]) -> None:
        _ = (persona_id, store_kind)
        self.rows.update({getattr(chunk, "id", str(i)): chunk for i, chunk in enumerate(chunks)})

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[object]:
        _ = (persona_id, store_kind, logical_ids)
        return []


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persona_service, "_build_registry", lambda *_a, **_k: _Registry())


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = make_community_engine(tmp_path / "version-check.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_OWNER, email="owner@example.test")
    with engine.begin() as conn:
        conn.execute(
            personas_t.insert().values(
                id=_PERSONA, owner_id=_OWNER, yaml=_dump(_STORED), schema_version="1.0"
            )
        )
    yield engine
    engine.dispose()


def _dump(doc: dict[str, object]) -> str:
    return yaml.safe_dump(doc, sort_keys=False)


def _editor_doc(*, name: str = "Astrid Renamed") -> dict[str, object]:
    """What the editor loaded, with the name changed: its tool list is the loaded one."""
    identity = dict(_STORED["identity"])  # type: ignore[call-overload]
    identity["name"] = name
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
    return _utc(stamp)


def _grant(engine: Engine, tmp_path: Path, tool: str) -> bool:
    return tool_consent_service.grant_tool_consent(
        rls_engine=engine,
        embedder=None,  # type: ignore[arg-type]
        audit_root=tmp_path,
        persona_id=_PERSONA,
        owner_id=_OWNER,
        tool_name=tool,
        written_by=_OWNER,
        now=datetime(2026, 12, 12, 9, 0, tzinfo=UTC),
        memory_backend=_Chunks(),  # type: ignore[arg-type]
        audit_logger=MemoryAuditLogger(),
    )


def _row(engine: Engine) -> tuple[dict[str, object], datetime]:
    with engine.connect() as conn:
        raw, stamp = conn.execute(
            select(personas_t.c.yaml, personas_t.c.updated_at).where(personas_t.c.id == _PERSONA)
        ).one()
    doc = yaml.safe_load(str(raw))
    assert isinstance(doc, dict)
    return doc, stamp


def _utc(stamp: datetime) -> datetime:
    """SQLite hands the stamp back without a zone; it is UTC."""
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def _loaded_stamp(engine: Engine) -> datetime:
    """The ``updated_at`` the editor loaded, as ``PersonaDetail`` hands it out."""
    return persona_service.get_persona(rls_engine=engine, persona_id=_PERSONA)["updated_at"]  # type: ignore[return-value]


def test_a_stale_save_after_a_grant_is_refused_and_the_grant_stays(
    engine: Engine, tmp_path: Path
) -> None:
    loaded = _loaded_stamp(engine)
    assert _grant(engine, tmp_path, "datetime")
    before = _row(engine)

    with pytest.raises(PersonaChangedElsewhereError):
        _save(engine, _editor_doc(), loaded)

    assert _row(engine) == before, "nothing was written"
    doc, _ = before
    assert "datetime" in doc["tools"]  # type: ignore[operator]
    assert doc["identity"]["name"] == "Astrid"  # type: ignore[index]


def test_a_stale_save_after_set_voice_is_refused_and_the_voice_stays(engine: Engine) -> None:
    loaded = _loaded_stamp(engine)
    persona_service.set_voice(
        rls_engine=engine, persona_id=_PERSONA, provider="openai", voice_id="o-chat"
    )
    before = _row(engine)

    with pytest.raises(PersonaChangedElsewhereError):
        _save(engine, _editor_doc(), loaded)

    assert _row(engine) == before
    identity = before[0]["identity"]
    assert identity["voice"] == "openai:o-chat"  # type: ignore[index]


def test_a_save_with_the_current_stamp_succeeds_and_returns_a_new_one(engine: Engine) -> None:
    loaded = _loaded_stamp(engine)

    new_stamp = _save(engine, _editor_doc(), loaded)

    doc, stored = _row(engine)
    assert doc["identity"]["name"] == "Astrid Renamed"  # type: ignore[index]
    assert new_stamp == _utc(stored)
    assert new_stamp != _utc(loaded)
    assert _utc(_loaded_stamp(engine)) == new_stamp, "the next load hands out what it returned"
    # The editor's next save, with the stamp this one returned, goes through too.
    _save(engine, _editor_doc(name="Astrid Again"), new_stamp)
    assert _row(engine)[0]["identity"]["name"] == "Astrid Again"  # type: ignore[index]


def test_a_save_without_the_stamp_behaves_as_before(engine: Engine, tmp_path: Path) -> None:
    """Older clients keep working: no check, the editor's document is written as sent."""
    assert _grant(engine, tmp_path, "datetime")

    _save(engine, _editor_doc(), None)

    doc, _ = _row(engine)
    assert doc["identity"]["name"] == "Astrid Renamed"
    assert "datetime" not in doc["tools"]  # type: ignore[operator]


def test_of_two_saves_with_the_same_stamp_one_wins_and_the_other_is_refused(
    engine: Engine,
) -> None:
    loaded = _loaded_stamp(engine)

    _save(engine, _editor_doc(name="Astrid First"), loaded)
    with pytest.raises(PersonaChangedElsewhereError):
        _save(engine, _editor_doc(name="Astrid Second"), loaded)

    assert _row(engine)[0]["identity"]["name"] == "Astrid First"  # type: ignore[index]


def test_two_saves_at_once_with_the_same_stamp_exactly_one_lands(
    engine: Engine, tmp_path: Path
) -> None:
    """Both start together, each on its own engine; the row lock orders them."""
    loaded = _loaded_stamp(engine)
    db_path = tmp_path / "version-check.db"
    start = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def _run(name: str) -> None:
        own = make_community_engine(db_path)
        try:
            start.wait(10)
            _save(own, _editor_doc(name=name), loaded)
            outcomes[name] = "saved"
        except PersonaChangedElsewhereError:
            outcomes[name] = "refused"
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertion below
            outcomes[name] = exc
        finally:
            own.dispose()

    threads = [threading.Thread(target=_run, args=(n,)) for n in ("Astrid A", "Astrid B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert sorted(map(str, outcomes.values())) == ["refused", "saved"], outcomes
    (winner,) = [name for name, outcome in outcomes.items() if outcome == "saved"]
    assert _row(engine)[0]["identity"]["name"] == winner  # type: ignore[index]


def test_every_yaml_writer_moves_the_stamp_even_within_one_second(
    engine: Engine, tmp_path: Path
) -> None:
    """``CURRENT_TIMESTAMP`` on SQLite has whole seconds; each write must still move it."""
    stamps = [_row(engine)[1]]
    assert _grant(engine, tmp_path, "datetime")
    stamps.append(_row(engine)[1])
    persona_service.set_voice(
        rls_engine=engine, persona_id=_PERSONA, provider="openai", voice_id="o-1"
    )
    stamps.append(_row(engine)[1])
    _save(engine, _editor_doc(), None)
    stamps.append(_row(engine)[1])

    assert len(set(stamps)) == len(stamps), stamps
    assert stamps == sorted(stamps), "each write's stamp is past the one before"


def test_an_idempotent_grant_writes_nothing_and_leaves_the_stamp(
    engine: Engine, tmp_path: Path
) -> None:
    """A grant of a tool the persona has already writes nothing, so an editor stays current."""
    loaded = _loaded_stamp(engine)
    assert not _grant(engine, tmp_path, "calculator")

    _save(engine, _editor_doc(), loaded)  # not refused


def test_a_stamp_without_a_zone_is_read_as_utc(engine: Engine) -> None:
    """SQLite hands the stamp back without a zone; the same instant with one still matches."""
    _save(engine, _editor_doc(), _utc(_loaded_stamp(engine)))

    assert _row(engine)[0]["identity"]["name"] == "Astrid Renamed"  # type: ignore[index]
