"""A shared persona recalls what this person told it, and nothing that belongs to their account.

The real ``RuntimeFactory`` over the community engine and Chroma, with everything account-wide
present: a knowledge graph, the person's name and the summary of the person. The same setup is
asked for one of the person's own personas first, which does use all three; without that, a copy
that uses none of them would prove nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator  # noqa: TC003 - a fixture annotation
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 - a fixture annotation
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from _erase_seed import (
    OWNER,
    PERSONA,
    SECRET,
    SIBLING,
    Seeded,
    SeedTemplates,
    chunk,
    legacy_edition,
)
from persona.errors import PersonaNotFoundError
from persona.recall import core_memory
from persona.schema.chunks import PersonaChunk
from persona.schema.persona import Persona
from persona.stores import EpisodicStore
from persona_api.middleware.rls_context import current_user_id
from persona_api.services.runtime_factory import RuntimeFactory
from persona_runtime.turn_preparer import PreparedTurn  # noqa: TC002 - an annotation
from sqlalchemy import text

COPY, OWN = PERSONA, SIBLING
_SUMMARY = "SUMMARY-OF-THE-PERSON"
_NAME = "Realname"


class _Graph:
    """A knowledge graph that remembers being asked for anything at all."""

    def __init__(self) -> None:
        self.touched: list[str] = []

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        self.touched.append(name)
        msg = f"the graph was asked for {name}"
        raise RuntimeError(msg)


def _document(*facts: str, background: str = "Knows the harbour.") -> str:
    return yaml.safe_dump(
        {
            "schema_version": "1.0",
            "identity": {"name": "Astrid", "role": "guide", "background": background},
            "self_facts": [{"fact": f} for f in facts],
        }
    )


@pytest.fixture(params=["false", "true"], ids=["two paths", "unified recall"])
def seeded(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    embedder: object,
    erase_templates: SeedTemplates,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Seeded]:
    monkeypatch.setenv("PERSONA_RECALL_UNIFIED_ENABLED", request.param)
    monkeypatch.setenv("PERSONA_RECALL_RERANK_ENABLED", "false")
    monkeypatch.setattr(core_memory, "read_core_block", lambda *_: SimpleNamespace(text=_SUMMARY))
    with legacy_edition(tmp_path, embedder, erase_templates) as legacy:  # type: ignore[arg-type]
        with legacy.engine.begin() as conn:
            conn.execute(text("UPDATE personas SET yaml = :y"), {"y": _document()})
            conn.execute(
                text("UPDATE personas SET shared_from = 'share_x' WHERE id = :p"), {"p": COPY}
            )
            conn.execute(
                text("UPDATE users SET first_name = :n WHERE id = :u"), {"n": _NAME, "u": OWNER}
            )
        token = current_user_id.set(OWNER)
        yield legacy
        current_user_id.reset(token)


def _factory(seeded: Seeded, graph: _Graph | None = None) -> RuntimeFactory:
    factory = RuntimeFactory(
        rls_engine=seeded.engine,
        embedder=None,  # type: ignore[arg-type]
        tier_registry=None,  # type: ignore[arg-type]
        turn_log_writer=None,  # type: ignore[arg-type]
        audit_root=seeded.audit_root,
        audit_logger=seeded.audit,
        memory_backend=seeded.memory,
    )
    factory._graph_store = graph  # type: ignore[assignment]  # noqa: SLF001
    return factory


def test_the_persons_own_persona_does_use_the_account(seeded: Seeded) -> None:
    graph = _Graph()
    with contextlib.suppress(RuntimeError):
        _factory(seeded, graph).build_turn_preparer(OWN).prepare("hello")
    assert graph.touched
    said = _factory(seeded).build_turn_preparer(OWN).prepare("hello").instructions or ""
    assert _NAME in said
    assert _SUMMARY in said


def test_a_copy_uses_none_of_it_and_still_remembers(seeded: Seeded) -> None:
    graph = _Graph()
    said = _factory(seeded, graph).build_shared_turn_preparer(COPY).prepare(SECRET).instructions
    assert said is not None
    assert SECRET in said, "what this person told it"
    assert graph.touched == []
    assert _NAME not in said
    assert _SUMMARY not in said


def test_the_doors_of_a_copy_and_of_a_persona_are_not_the_same(seeded: Seeded) -> None:
    factory = _factory(seeded)
    for refused in (
        lambda: factory.build_turn_preparer(COPY),
        lambda: factory.episodic_store_for(COPY),
        lambda: factory.build_shared_turn_preparer(OWN),
        lambda: factory.shared_episodic_store_for(OWN),
    ):
        with pytest.raises(PersonaNotFoundError):
            refused()


def test_a_new_definition_replaces_the_old_one_and_nothing_else(seeded: Seeded) -> None:
    def stored(persona_id: str) -> dict[str, set[str]]:
        kinds = ("identity", "self_facts", "worldview", "episodic", "episodic_gist", "core_memory")
        return {
            k: {c.text for c in seeded.memory.get_all(persona_id=persona_id, store_kind=k)}
            for k in kinds
        }

    seeded.memory.upsert(
        persona_id=COPY, store_kind="worldview", chunks=[chunk("an old view of the owner")]
    )
    mine, own = stored(COPY), stored(OWN)

    def take_over(document: str) -> None:
        raw = {**yaml.safe_load(document), "persona_id": COPY, "owner_id": OWNER}
        _factory(seeded).replace_shared_definition(Persona.model_validate(raw))

    take_over(_document("I keep bees.", "I sail."))
    take_over(_document("I sail.", background="Knows the forest."))
    now = stored(COPY)
    assert now["self_facts"] == {"self_fact: I sail."}
    assert now["worldview"] == set()
    assert "forest" in " ".join(now["identity"])
    assert "harbour" not in " ".join(now["identity"])
    for kind in ("episodic", "episodic_gist", "core_memory"):
        assert now[kind] == mine[kind] != set()
    assert stored(OWN) == own


def test_a_copy_never_gets_the_chat_loop_so_no_model_reads_its_memories(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second memory search lives in the chat loop only. A copy is refused there, and
    what it is given instead prepares its turn with no model at all in the factory."""
    monkeypatch.setenv("PERSONA_MEMORY_SECOND_SEARCH_ENABLED", "true")
    factory = _factory(seeded)
    with pytest.raises(PersonaNotFoundError):
        asyncio.run(factory.build_conversation_loop(COPY))
    said = factory.build_shared_turn_preparer(COPY).prepare(SECRET).instructions or ""
    assert SECRET in said


# ----- what a prepared turn holds, through the real factory ------------------------------------


@pytest.fixture
def no_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The unified recall as it is run in production: its gate lets everything through."""
    for limit in ("FLOOR", "MARGIN_FLOOR", "MASS_FLOOR"):
        monkeypatch.setenv(f"PERSONA_RECALL_ABSTAIN_{limit}", "0")


def _prepare(seeded: Seeded, persona_id: str) -> PreparedTurn:
    factory = _factory(seeded)
    build = (
        factory.build_shared_turn_preparer if persona_id == COPY else factory.build_turn_preparer
    )
    return build(persona_id).prepare("Which boat was late?")


@pytest.mark.parametrize("persona_id", [OWN, COPY])
@pytest.mark.usefixtures("no_gate")
def test_6_a_turn_has_the_room_of_a_chat_on_this_server(
    seeded: Seeded, persona_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """6: one setting for both, and what does not fit goes one by one. A copy is no exception."""
    long = " The boat was late again." * 110
    now = datetime.now(UTC)
    seeded.memory.upsert(
        persona_id=persona_id,
        store_kind="episodic",
        chunks=[
            PersonaChunk(id=f"long{n}", text=f"Demo Fjord AS {n}.{long}", created_at=now)
            for n in range(6)
        ],
    )

    def standing() -> int:
        turn = _prepare(seeded, persona_id)
        assert turn.memory == "found"
        return sum(f"Demo Fjord AS {n}." in (turn.instructions or "") for n in range(6))

    monkeypatch.delenv("PERSONA_CHAT_PROMPT_TOKENS", raising=False)
    assert 0 < standing() < 6  # noqa: PLR2004
    monkeypatch.setenv("PERSONA_CHAT_PROMPT_TOKENS", "16384")
    assert standing() == 6  # noqa: PLR2004


@pytest.mark.parametrize("persona_id", [OWN, COPY])
def test_3_a_recall_that_raises_is_said_and_not_hidden(
    seeded: Seeded, persona_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3: an own persona and a copy."""

    def broken(*_: object, **__: object) -> list[object]:
        raise RuntimeError

    monkeypatch.setattr(EpisodicStore, "query", broken)
    monkeypatch.setattr(EpisodicStore, "recent", broken)
    turn = _prepare(seeded, persona_id)
    assert turn.memory == "unavailable"
    assert "You do remember across conversations" not in (turn.instructions or "")
