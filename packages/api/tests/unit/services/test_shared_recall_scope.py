"""A shared persona recalls what this person told it, and nothing that belongs to their account.

The real ``RuntimeFactory`` over the community engine and Chroma, with everything account-wide
present: a knowledge graph, the person's name and the summary of the person. The same setup is
asked for one of the person's own personas first, which does use all three; without that, a copy
that uses none of them would prove nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Iterator  # noqa: TC003 - fixture annotations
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
from loguru import logger as loguru_logger
from persona.errors import PersonaNotFoundError
from persona.recall import core_memory
from persona.schema.chunks import PersonaChunk
from persona.schema.persona import Persona
from persona.stores import EpisodicStore
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import claude_connector_service as service
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.services.shared_turns import _CopyTurns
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


def test_3_a_failed_graph_search_reaches_the_prepared_turn(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3: through the factory's own wrapper, which catches the error before the preparer does."""
    monkeypatch.setattr(EpisodicStore, "query", lambda *_, **__: [])
    monkeypatch.setattr(EpisodicStore, "recent", lambda *_: [])
    graph = _Graph()
    lines: list[str] = []
    sink = loguru_logger.add(lambda line: lines.append(str(line)), level="DEBUG")
    try:
        turn = _factory(seeded, graph).build_turn_preparer(OWN).prepare("my private question")
    finally:
        loguru_logger.remove(sink)
    assert graph.touched
    assert turn.memory == "unavailable"
    assert turn.recall_failed is True
    logged = "".join(lines)
    assert "RuntimeError" in logged
    assert "the graph was asked for" not in logged
    assert "my private question" not in logged


_ASKED = "I moved to Bergen.\r\n\r\nIt rains a lot."
_ANSWERED = "{{#happy}} Lovely!\n\n\nTell me more."


@pytest.fixture
def connector(seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    """Save and prepare through the service, for the own persona or the copy, with no memories."""

    def insert_once(*, persona_id: str, store_kind: str, chunks: list[PersonaChunk]) -> bool:
        seeded.memory.upsert(persona_id=persona_id, store_kind=store_kind, chunks=chunks)
        return True

    # Chroma has no such write. One that always writes is enough for turns that are all new.
    monkeypatch.setattr(seeded.memory, "insert_once", insert_once, raising=False)
    # Nothing is deleted here, and this database has no table for the marks.
    monkeypatch.setattr(service, "is_forgotten", lambda *_, **__: False)
    factory = _factory(seeded)

    def source(persona_id: str) -> Any:  # noqa: ANN401
        EpisodicStore(backend=seeded.memory, audit_logger=seeded.audit).delete(persona_id)
        return _CopyTurns(factory) if persona_id == COPY else factory

    def save(turns: Any, persona_id: str, turn: str, asked: str, answered: str) -> None:  # noqa: ANN401
        assert service.save_turn(
            turns,
            engine=seeded.engine,
            owner_id=OWNER,
            persona_id=persona_id,
            conversation_id="c",
            turn_id=turn,
            message=asked,
            reply=answered,
            facts=[f"Fact {turn} number {n}." for n in range(3)],
        )

    return lambda persona_id: (source(persona_id), save)


@pytest.mark.parametrize("persona_id", [OWN, COPY])
@pytest.mark.usefixtures("no_gate")
def test_the_open_chat_is_not_an_earlier_conversation(
    connector: Callable[..., Any], persona_id: str
) -> None:
    """Its saved turns and their facts stay out, and give their places to other memories."""
    turns, save = connector(persona_id)
    counted: list[tuple[str | None, bool]] = []

    def saw(memory: str | None, *, failed: bool, has_memories: Callable[[], bool]) -> None:
        assert failed is False
        counted.append((memory, has_memories()))

    watch = SimpleNamespace(saw=saw)

    def prepare(earlier: list[tuple[str, str]]) -> PreparedTurn:
        return service.prepare_turn(
            turns,
            persona_id=persona_id,
            message="And where do I live now?",
            earlier=earlier,  # type: ignore[arg-type]
            watch=watch,  # type: ignore[arg-type]
        )

    chat = [(_ASKED, _ANSWERED), *((f"Question {n}", f"Answer {n}") for n in range(8))]
    earlier = [line for a, b in chat for line in (("user", a), ("assistant", b))]
    for n, (asked, answered) in enumerate(chat):
        save(turns, persona_id, f"own{n}", asked, answered)

    alone = prepare(earlier)
    assert alone.memory == "none"
    assert "From earlier conversations" not in (alone.instructions or "")
    assert counted == [("none", False)], "and it is not counted as a turn that missed something"

    save(turns, persona_id, "other", "I keep bees.", "Nice.")
    beside = prepare(earlier)
    assert beside.memory == "found"
    assert "I keep bees." in (beside.instructions or "")
    assert "Fact own" not in (beside.instructions or "")
    assert "I moved to Bergen." not in (beside.instructions or "")

    # In a new chat the same turns are earlier conversations.
    assert "From earlier conversations" in (prepare([]).instructions or "")


@pytest.mark.usefixtures("no_gate")
def test_another_chats_turn_with_the_same_question_stays(connector: Callable[..., Any]) -> None:
    turns, save = connector(OWN)
    save(turns, OWN, "other", "Hi", "Good to see you, the boat is ready.")
    turn = service.prepare_turn(
        turns, persona_id=OWN, message="And?", earlier=[("user", "Hi"), ("assistant", "Hello")]
    )
    assert "the boat is ready" in (turn.instructions or "")
