"""Two vectors for each memory, on real pgvector (R9-504).

The two models here are made up. Each word has a direction, and the two models give the words
different ones, so an answer from the wrong column or the wrong model would be a wrong word.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from persona.audit import MemoryAuditLogger
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores import memory_vectors
from persona.stores import postgres as postgres_module
from persona.stores.episodic import EpisodicStore
from persona.stores.many_languages import ModelNotReadyError
from persona.stores.memory_vectors import WIDE_DIM, ManyLanguages, WideVectors, wide_relevance
from persona.stores.memory_vectors_fill import WideVectorFill, WideVectorKeeper
from persona.stores.postgres import PostgresBackend
from persona_api.services.memory_service import match_episodic_by_text
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_AT = datetime(2026, 12, 31, tzinfo=UTC)
_WORDS = ("dog", "boat", "bread", "choir", "camera", "fence")
_OFF, _WRITE, _SEARCH = ManyLanguages.OFF, ManyLanguages.WRITE, ManyLanguages.SEARCH


def _direction(text: str, size: int, shift: int) -> list[float]:
    vector = [0.0] * size
    for place, word in enumerate(_WORDS):
        if word in text:
            vector[(place + shift) % len(_WORDS)] = 1.0
    return vector if any(vector) else [1.0] * size


class _English:
    model_name = "words"
    dimension = 384

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        return [_direction(text, 384, 0) for text in texts]


class _Wide:
    key = "made-up-1"
    ready = True

    def __init__(self, *, stop_after: int | None = None) -> None:
        self.seen: list[str] = []
        self.stop_after = stop_after

    def questions(self, texts: Sequence[str]) -> list[list[float]]:
        return [_direction(text, WIDE_DIM, 1) for text in texts]

    def texts(self, texts: Sequence[str]) -> list[list[float]]:
        if self.stop_after is not None and len(self.seen) >= self.stop_after:
            raise KeyboardInterrupt
        self.seen += texts
        return self.questions(texts)


class _Gone(_Wide):
    def questions(self, texts: Sequence[str]) -> list[list[float]]:
        raise ModelNotReadyError(f"not here, for {len(texts)}")


@pytest.fixture
def people(pg_engine: Engine) -> Engine:
    with pg_engine.begin() as conn:
        for n in ("1", "2"):
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:u, :e)"),
                {"u": f"u{n}", "e": f"u{n}@example.com"},
            )
            conn.execute(
                text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :u, 'name: x')"),
                {"p": f"p{n}", "u": f"u{n}"},
            )
    return pg_engine


def _backend(engine: Engine, step: ManyLanguages, model: _Wide | None = None) -> PostgresBackend:
    return PostgresBackend(
        engine=engine, embedder=_English(), wide=WideVectors(step, model or _Wide())
    )


def _memory(word: str, persona: str = "p1", words: str | None = None) -> PersonaChunk:
    return PersonaChunk(
        id=f"{persona}-{word}",
        text=words or f"about the {word}",
        created_at=_AT + timedelta(minutes=_WORDS.index(word)),
    )


def _save(backend: PostgresBackend, *words: str, persona: str = "p1") -> None:
    chunks = [_memory(word, persona) for word in words]
    backend.upsert(persona_id=persona, store_kind="episodic", chunks=chunks)


def _save_and_fill(engine: Engine, *words: str, persona: str = "p1") -> None:
    _save(_backend(engine, _WRITE), *words, persona=persona)
    _fill_all(engine)


def _fill_all(engine: Engine, model: _Wide | None = None) -> _Wide:
    model = model or _Wide()
    fill = WideVectorFill(engine, model)
    for _ in range(20):
        if not fill.step():
            return model
    raise AssertionError("it never ends")


def _hits(
    backend: PostgresBackend, word: str, *, persona: str = "p1", top_k: int = 9
) -> list[PersonaChunk]:
    return backend.query(persona_id=persona, store_kind="episodic", text=word, top_k=top_k)


def _wide_rows(engine: Engine) -> int:
    with engine.connect() as conn:
        stmt = "SELECT count(*) FROM memory_chunks WHERE embedding_wide IS NOT NULL"
        return int(conn.execute(text(stmt)).scalar_one())


def test_off_stores_and_finds_as_before(people: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERSONA_MEMORY_MANY_LANGUAGES", raising=False)
    backend = PostgresBackend(engine=people, embedder=_English())
    _save(backend, "dog", "boat")
    assert _wide_rows(people) == 0
    found = [(h.id, h.distance, h.relevance) for h in _hits(backend, "dog")]
    assert found == [("p1-dog", 0.0, None), ("p1-boat", 1.0, None)]


def test_the_steps_one_after_the_other_and_back(people: Engine) -> None:
    _save(_backend(people, _OFF), "dog", "boat")
    model = _Wide()
    write = _backend(people, _WRITE, model)
    _save(write, "bread")
    assert model.seen == [], "a save never waits for the model"
    assert _wide_rows(people) == 0
    assert _hits(write, "bread")[0].relevance is None, "the second step searches in English"

    _fill_all(people)
    search = _backend(people, _SEARCH)
    for word in ("dog", "boat", "bread"):
        best = _hits(search, word)[0]
        assert best.id == f"p1-{word}"
        assert best.distance == pytest.approx(0.0, abs=1e-6)
        assert best.relevance == pytest.approx(wide_relevance(0.0), abs=1e-5)

    back = _hits(_backend(people, _OFF), "boat")[0]
    assert (back.id, back.distance, back.relevance) == ("p1-boat", 0.0, None)


def test_while_an_old_memory_waits_the_search_is_an_english_one(people: Engine) -> None:
    _save_and_fill(people, "dog", "boat")
    _save_and_fill(people, "choir", persona="p2")
    _save(_backend(people, _WRITE), "camera")
    search = _backend(people, _SEARCH)
    found = _hits(search, "camera")
    assert {h.id for h in found} == {"p1-dog", "p1-boat", "p1-camera"}
    assert found[0].id == "p1-camera"
    assert all(h.relevance is None for h in found), "one model for the whole answer"
    assert _hits(search, "choir", persona="p2")[0].relevance is not None, "p2 has all of them"


def _save_now(engine: Engine, *words: str, edited: bool = False) -> None:
    """Saved a moment ago. ``edited``: an old memory that somebody changed just now."""
    now = datetime.now(UTC)
    provenance = ChunkProvenance(
        source=WriteSource.SYSTEM, logical_id="x", version=1, written_at=now, written_by="test"
    )
    chunks = [
        PersonaChunk(
            id=f"p1-{word}",
            text=f"about the {word}",
            created_at=_AT if edited else now,
            provenance=provenance.model_copy(update={"logical_id": word}) if edited else None,
        )
        for word in words
    ]
    _backend(engine, _WRITE).upsert(persona_id="p1", store_kind="episodic", chunks=chunks)


@pytest.mark.parametrize("edited", [False, True])
def test_up_to_three_fresh_memories_come_last_in_a_wide_search(
    people: Engine, *, edited: bool
) -> None:
    _save_and_fill(people, "dog", "boat")
    _save_now(people, "choir", "camera", "fence", edited=edited)
    search = _backend(people, _SEARCH)
    # Asked for one that waits: its English score would be the best of all, and is not used.
    found = _hits(search, "camera")
    assert {h.id for h in found[:2]} == {"p1-dog", "p1-boat"}
    assert {h.id for h in found[2:]} == {"p1-choir", "p1-camera", "p1-fence"}
    assert [(h.distance, h.relevance, h.similarity) for h in found[2:]] == [(None, 0.0, 0.0)] * 3
    assert _hits(search, "boat", top_k=1)[0].id == "p1-boat", "never in the place of an answer"

    _save_now(people, "bread", edited=edited)
    found = _hits(search, "camera")
    assert found[0].id == "p1-camera", "a fourth one: English again"
    assert all(h.relevance is None for h in found)


def test_fresh_memories_alone_are_searched_in_english(people: Engine) -> None:
    """A new persona: without one vector there is no order among them."""
    _save_now(people, "dog", "boat", "bread")
    found = _hits(_backend(people, _SEARCH), "boat")
    assert (found[0].id, found[0].relevance) == ("p1-boat", None)


def test_one_old_memory_beside_a_fresh_one_makes_the_search_english(people: Engine) -> None:
    _save_and_fill(people, "dog")
    _save(_backend(people, _OFF), "boat")
    _save_now(people, "bread")
    assert all(h.relevance is None for h in _hits(_backend(people, _SEARCH), "dog"))


def test_searches_are_counted_by_the_vectors_that_answered(
    people: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[bool] = []

    class _Count:
        def add(self, *, in_english: bool) -> None:
            counted.append(in_english)

    monkeypatch.setattr(memory_vectors, "_searches", _Count())
    _save_and_fill(people, "dog")
    search = _backend(people, _SEARCH)
    _hits(search, "dog")
    _hits(search, "dog", persona="p2")  # nothing there: nothing to count
    _save(_backend(people, _OFF), "boat")
    _hits(search, "dog")
    _hits(_backend(people, _SEARCH, _Gone()), "dog")
    _hits(search.with_english_search(), "dog")  # a forget: meant to be English
    _hits(_backend(people, _WRITE), "dog")
    assert counted == [False, True, True]


def test_the_newest_memory_is_filled_first_also_when_it_is_an_edit(people: Engine) -> None:
    _save(_backend(people, _OFF), "dog", "boat")
    _save_now(people, "bread", edited=True)
    model = _Wide()
    fill = WideVectorFill(people, model)
    while fill.step():
        pass
    assert model.seen == ["about the bread", "about the boat", "about the dog"]


def test_a_memory_saved_in_the_middle_of_a_search_is_not_lost(
    people: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the two statements of a search another process saves a row without a vector."""
    _save_and_fill(people, "dog", "boat")
    _save(_backend(people, _OFF), "bread")
    search = _backend(people, _SEARCH)
    real = search._nearest  # noqa: SLF001
    columns: list[str] = []

    def watched(column: str, *args: object) -> list[PersonaChunk]:
        columns.append(column)
        found = real(column, *args)  # type: ignore[arg-type]
        if len(columns) == 1:
            _save(_backend(people, _OFF), "camera")
        return found

    monkeypatch.setattr(search, "_nearest", watched)
    assert {h.id for h in _hits(search, "camera")} == {"p1-dog", "p1-boat", "p1-bread", "p1-camera"}
    assert columns == ["embedding_wide", "embedding"]


def test_a_text_changed_by_an_older_version_loses_its_old_vector(people: Engine) -> None:
    _save_and_fill(people, "dog")
    changed = _memory("dog", words="about the boat")
    with people.begin() as conn:  # it knows nothing of the second vector and leaves it
        conn.execute(
            text(
                "UPDATE memory_chunks SET text = :t, content_hash = :h, embedding = :v "
                "WHERE id = 'p1-dog'"
            ),
            {"t": changed.text, "h": changed.content_hash, "v": str(_direction("boat", 384, 0))},
        )
    [hit] = _hits(_backend(people, _SEARCH), "boat")
    assert (hit.distance, hit.relevance) == (0.0, None), "the English vector answers"
    assert _fill_all(people).seen == ["about the boat"]
    [hit] = _hits(_backend(people, _SEARCH), "boat")
    assert hit.relevance == pytest.approx(1.0, abs=1e-5)


def test_saving_over_a_memory_drops_the_vector_of_its_old_words(people: Engine) -> None:
    _save_and_fill(people, "dog")
    assert _wide_rows(people) == 1
    _save(_backend(people, _OFF), "dog")
    assert _wide_rows(people) == 0


def test_without_the_model_memories_are_saved_and_found(people: Engine) -> None:
    gone = _backend(people, _SEARCH, _Gone())
    _save(gone, "dog", "boat")
    assert _hits(gone, "boat")[0].id == "p1-boat"


def test_a_memory_forgotten_while_the_model_runs_stays_forgotten(people: Engine) -> None:
    """The keeper has read the memory. Then its chat is deleted with all it said."""
    _save(_backend(people, _WRITE), "dog", "boat")

    class _Slow(_Wide):
        def texts(self, texts: Sequence[str]) -> list[list[float]]:
            store = EpisodicStore(
                backend=_backend(people, _WRITE), audit_logger=MemoryAuditLogger()
            )
            store.remove_documents("p1", ["p1-dog"])
            return super().texts(texts)

    _fill_all(people, _Slow())
    with people.connect() as conn:
        left = conn.execute(text("SELECT id, embedding_wide IS NULL FROM memory_chunks")).all()
    assert [tuple(row) for row in left] == [("p1-boat", False)]


def test_one_memory_that_always_fails_does_not_stop_the_others(people: Engine) -> None:
    _save(_backend(people, _OFF), "dog", "boat", "bread", "choir")

    class _Chokes(_Wide):
        def texts(self, texts: Sequence[str]) -> list[list[float]]:
            if any("bread" in text for text in texts):
                raise RuntimeError("secret words")
            return super().texts(texts)

    now = [0.0]
    model = _Chokes()
    fill = WideVectorFill(people, model, clock=lambda: now[0])
    while fill.step():
        pass
    assert _wide_rows(people) == 3
    assert _hits(_backend(people, _SEARCH), "bread")[0].id == "p1-bread", "still found, in English"
    now[0] = 3601.0
    assert fill.step(), "tried again after an hour"
    assert not fill.step()


def test_filling_does_everybody_once_and_touches_nothing_else(people: Engine) -> None:
    _save(_backend(people, _OFF), "dog", "boat", "bread")
    _save(_backend(people, _OFF), "choir", persona="p2")
    rest = "SELECT id, text, content_hash, embedding::text, strength FROM memory_chunks ORDER BY id"
    with people.connect() as conn:
        before = conn.execute(text(rest)).all()
    assert len(_fill_all(people).seen) == 4
    assert _wide_rows(people) == 4
    with people.connect() as conn:
        assert conn.execute(text(rest)).all() == before
    assert _fill_all(people).seen == [], "a second time computes nothing"


def test_a_crash_keeps_what_was_done(people: Engine) -> None:
    _save(_backend(people, _OFF), "dog", "boat", "bread", "choir", "camera")
    with pytest.raises(KeyboardInterrupt):
        _fill_all(people, _Wide(stop_after=2))
    assert _wide_rows(people) == 2
    assert len(_fill_all(people).seen) == 3
    assert _wide_rows(people) == 5


def test_a_memory_that_changed_while_it_was_filled_keeps_waiting(people: Engine) -> None:
    _save(_backend(people, _OFF), "dog")

    class _Slow(_Wide):
        def texts(self, texts: Sequence[str]) -> list[list[float]]:
            changed = _memory("dog", words="about the boat")
            _backend(people, _OFF).upsert(persona_id="p1", store_kind="episodic", chunks=[changed])
            return super().texts(texts)

    assert WideVectorFill(people, _Slow()).step()
    assert _wide_rows(people) == 0
    _fill_all(people)
    assert _hits(_backend(people, _SEARCH), "boat")[0].relevance == pytest.approx(1.0, abs=1e-5)


def test_what_a_save_missed_comes_back_by_itself(people: Engine) -> None:
    """One save without the model sends the persona to the English search, and the keeper back."""
    _save_and_fill(people, "dog")
    _save(_backend(people, _WRITE, _Gone()), "boat")
    search = _backend(people, _SEARCH)
    assert _hits(search, "boat")[0].relevance is None
    keeper = WideVectorKeeper(WideVectorFill(people, _Wide()), idle_s=0.05)
    keeper.start()
    try:
        until = time.monotonic() + 10
        while _hits(search, "boat")[0].relevance is None and time.monotonic() < until:
            time.sleep(0.05)
    finally:
        keeper.close()
    assert _hits(search, "boat")[0].relevance == pytest.approx(1.0, abs=1e-5)


def test_what_a_forget_deletes_does_not_depend_on_the_setting(people: Engine) -> None:
    """The wide model here calls two memories the same that the English one tells apart."""

    class _Blurred(_Wide):
        def questions(self, texts: Sequence[str]) -> list[list[float]]:
            return [[1.0] * WIDE_DIM for _ in texts]

    _save(_backend(people, _WRITE), "dog", "boat")
    _fill_all(people, _Blurred())
    search = _backend(people, _SEARCH, _Blurred())
    assert all(h.distance == pytest.approx(0.0, abs=1e-6) for h in _hits(search, "dog"))
    for backend in (search, _backend(people, _OFF)):
        gone = match_episodic_by_text(backend, MemoryAuditLogger(), "p1", ["the dog"], 0.80)
        assert gone == ["p1-dog"]


def test_the_two_views_of_the_table_agree() -> None:
    from persona_api.db import models

    mine = postgres_module._memory_chunks.c  # noqa: SLF001
    assert models.WIDE_DIM == WIDE_DIM
    for name in ("embedding_wide", "embedding_wide_of"):
        assert models.memory_chunks.c[name].nullable
        assert str(mine[name].type) == str(models.memory_chunks.c[name].type)


def test_the_migration_adds_and_takes_away_both_columns(database_url: str) -> None:
    from pathlib import Path

    from alembic import command as alembic
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    folder = Path(__file__).resolve().parents[2]
    config = Config(str(folder / "alembic.ini"))
    config.set_main_option("script_location", str(folder / "alembic"))
    config.set_main_option("sqlalchemy.url", database_url)
    engine = create_engine(database_url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))

    def wide() -> set[str]:
        columns = {c["name"] for c in inspect(engine).get_columns("memory_chunks")}
        return columns & {"embedding_wide", "embedding_wide_of"}

    try:
        alembic.upgrade(config, "083_memory_wide_vector")
        assert len(wide()) == 2
        alembic.downgrade(config, "082_purchase_withdrawals")
        assert wide() == set()
        alembic.upgrade(config, "083_memory_wide_vector")
        assert len(wide()) == 2
    finally:
        engine.dispose()
