"""Saving a persona makes its memory match the text, on the community edition (R9-390).

The real service, SQLite and Chroma: create, then edit, then what a turn would recall. The
planning itself is tested in core (``test_registry_retires_removed_entries.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml
from persona.audit import MemoryAuditLogger
from persona.errors import ChainConflictError
from persona.registry import PersonaRegistry
from persona.stores.chroma import ChromaBackend
from persona.stores.self_facts import SelfFactsStore
from persona.stores.worldview import WorldviewStore
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.services import persona_service

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from persona.schema.persona import Persona
    from sqlalchemy.engine import Engine

_OWNER = "owner-retire"


class _Embedder:
    """One direction per text length: enough for a search to return every row."""

    model_name = "test"
    dimension = 4

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        return [[1.0, len(t) / 100, 0.0, 0.0] for t in texts]


def _doc(facts: list[str], views: list[str]) -> str:
    return yaml.safe_dump(
        {
            "schema_version": "1.0",
            "identity": {"name": "Astrid", "role": "assistant", "background": "A test helper."},
            "self_facts": [{"fact": f} for f in facts],
            "worldview": [{"claim": v} for v in views],
        }
    )


class _Edition:
    def __init__(self, engine: Engine, root: Path) -> None:
        self.engine = engine
        self.root = root
        self.backend = ChromaBackend(persist_path=root / "chroma", embedder=_Embedder())
        self.audit = MemoryAuditLogger()

    def create(self, yaml_str: str) -> str:
        return persona_service.create_persona(
            rls_engine=self.engine,
            embedder=_Embedder(),
            audit_root=self.root,
            owner_id=_OWNER,
            yaml_str=yaml_str,
            memory_backend=self.backend,
            audit_logger=self.audit,
        )

    def save(self, persona_id: str, yaml_str: str) -> None:
        persona_service.update_persona(
            rls_engine=self.engine,
            embedder=_Embedder(),
            audit_root=self.root,
            owner_id=_OWNER,
            persona_id=persona_id,
            yaml_str=yaml_str,
            memory_backend=self.backend,
            audit_logger=self.audit,
        )

    def recalled(self, persona_id: str, kind: str = "self_facts") -> list[str]:
        store_class = SelfFactsStore if kind == "self_facts" else WorldviewStore
        store = store_class(backend=self.backend, audit_logger=self.audit)
        assert store.diagnose(persona_id).healthy
        return sorted(c.text.split(": ", 1)[1] for c in store.query(persona_id, "q", 20))


@pytest.fixture
def edition(tmp_path: Path) -> Iterator[_Edition]:
    engine = make_community_engine(tmp_path / "retire.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_OWNER, email="owner@example.test")
    made = _Edition(engine, tmp_path)
    yield made
    made.backend.close()
    engine.dispose()


def test_a_saved_persona_recalls_only_what_its_text_holds(edition: _Edition) -> None:
    pid = edition.create(_doc(["one", "two", "three"], ["view", "other view"]))
    edition.save(pid, _doc(["one", "three", "four"], ["view"]))
    assert edition.recalled(pid) == ["four", "one", "three"]
    assert edition.recalled(pid, "worldview") == ["view"]

    edition.save(pid, _doc([], []))
    assert edition.recalled(pid) == []
    assert edition.recalled(pid, "worldview") == []

    edition.save(pid, _doc(["two"], ["view"]))
    assert edition.recalled(pid) == ["two"]
    assert edition.recalled(pid, "worldview") == ["view"]


def test_an_older_save_indexed_last_does_not_undo_the_newer_one(
    edition: _Edition, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The older save has committed its text; the newer one runs whole before it indexes."""
    pid = edition.create(_doc(["one"], []))
    real, newer = PersonaRegistry.load_persona, [_doc(["one", "new"], [])]

    def load(self: PersonaRegistry, persona: Persona) -> Persona:
        if newer:
            edition.save(pid, newer.pop())
        return real(self, persona)

    monkeypatch.setattr(PersonaRegistry, "load_persona", load)
    edition.save(pid, _doc(["old"], []))

    assert not newer, "the newer save never ran"
    assert edition.recalled(pid) == ["new", "one"]


def test_a_save_beaten_by_another_goes_round_again(
    edition: _Edition, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = edition.create(_doc(["one", "two"], []))
    real, beaten = PersonaRegistry.load_persona, [True]

    def load(self: PersonaRegistry, persona: Persona) -> Persona:
        if beaten:
            beaten.pop()
            raise ChainConflictError("another writer kept moving the chain")
        return real(self, persona)

    monkeypatch.setattr(PersonaRegistry, "load_persona", load)
    edition.save(pid, _doc(["one"], []))
    assert edition.recalled(pid) == ["one"]
