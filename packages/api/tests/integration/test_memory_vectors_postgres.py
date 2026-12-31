"""Two embedding models in one memory table, on real pgvector (R9-504).

The two models here are made up, and each places the same words elsewhere: a query of one
model compared with a row of the other gives a wrong answer that these tests would see.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from persona.schema.chunks import PersonaChunk
from persona.stores.memory_vectors import BASE_MODEL, MANY_LANGUAGES_MODEL, MemoryVectors
from persona.stores.postgres import PostgresBackend
from persona.stores.revector import MemoryRevector
from persona_api.db import memory_vectors as command
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_AT = datetime(2026, 12, 31, tzinfo=UTC)
_WORDS = ("dog", "boat", "bread", "choir", "camera", "fence")


class _Words:
    """One direction for each word. ``shift`` gives every model directions of its own order."""

    model_name = "words"
    dimension = 384

    def __init__(self, shift: int, *, fail_after: int | None = None) -> None:
        self.shift = shift
        self.fail_after = fail_after
        self.seen: list[str] = []

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        if self.fail_after is not None and len(self.seen) >= self.fail_after:
            raise RuntimeError("the machine stopped")
        self.seen += texts
        return [self._one(text) for text in texts]

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        for place, word in enumerate(_WORDS):
            if word in text:
                vector[(place + self.shift) % len(_WORDS)] = 1.0
        return vector if any(vector) else [1.0, *vector[1:]]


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


def _backend(engine: Engine, model: str = BASE_MODEL) -> PostgresBackend:
    base = _Words(0)
    vectors = MemoryVectors(base, model=model, extras={MANY_LANGUAGES_MODEL: _Words(1)})
    return PostgresBackend(engine=engine, embedder=base, vectors=vectors)


def _save(backend: PostgresBackend, *words: str, persona: str = "p1") -> None:
    backend.upsert(
        persona_id=persona,
        store_kind="episodic",
        chunks=[
            PersonaChunk(
                id=f"{persona}-{word}",
                text=f"about the {word}",
                created_at=_AT + timedelta(minutes=_WORDS.index(word)),
            )
            for word in words
        ],
    )


def _best(backend: PostgresBackend, word: str, *, persona: str = "p1") -> tuple[str, float]:
    [hit] = backend.query(persona_id=persona, store_kind="episodic", text=word, top_k=1)
    assert hit.distance is not None
    return hit.id, round(hit.distance, 6)


def _models(engine: Engine) -> dict[str, int]:
    return MemoryRevector(engine, MemoryVectors(_Words(0), model=BASE_MODEL)).counts()


def _revector(engine: Engine, model: str, other: _Words | None = None) -> MemoryRevector:
    extras = {MANY_LANGUAGES_MODEL: other or _Words(1)}
    return MemoryRevector(engine, MemoryVectors(_Words(0), model=model, extras=extras))


def test_without_the_setting_rows_and_distances_are_as_before(
    people: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERSONA_MEMORY_EMBEDDER_MODEL", raising=False)
    backend = PostgresBackend(engine=people, embedder=_Words(0))
    _save(backend, "dog", "boat")
    assert _models(people) == {BASE_MODEL: 2}
    hits = backend.query(persona_id="p1", store_kind="episodic", text="dog", top_k=5)
    assert [(h.id, h.distance) for h in hits] == [("p1-dog", 0.0), ("p1-boat", 1.0)]


def test_while_both_models_are_stored_each_word_finds_its_own_memory(people: Engine) -> None:
    _save(_backend(people), "dog", "boat", "bread")
    both = _backend(people, MANY_LANGUAGES_MODEL)
    _save(both, "choir", "camera")
    assert _models(people) == {BASE_MODEL: 3, MANY_LANGUAGES_MODEL: 2}
    for word in ("dog", "boat", "bread", "choir", "camera"):
        assert _best(both, word) == (f"p1-{word}", 0.0)
        assert _best(_backend(people), word) == (f"p1-{word}", 0.0), "the setting taken back"


def test_two_models_together_keep_to_the_number_asked_for(people: Engine) -> None:
    _save(_backend(people), "dog", "boat", "bread")
    both = _backend(people, MANY_LANGUAGES_MODEL)
    _save(both, "choir", "camera", "fence")
    hits = both.query(persona_id="p1", store_kind="episodic", text="camera", top_k=4)
    assert len(hits) == 4
    assert hits[0].id == "p1-camera"
    distances = [hit.distance or 0.0 for hit in hits]
    assert distances == sorted(distances)


def test_all_memories_are_computed_again_for_everybody_and_only_once(people: Engine) -> None:
    old = _backend(people)
    _save(old, "dog", "boat", "bread")
    _save(old, "choir", persona="p2")
    with people.connect() as conn:
        rest = "SELECT id, text, content_hash, created_at, strength FROM memory_chunks ORDER BY id"
        before = conn.execute(text(rest)).all()
    steps: list[int] = []
    assert _revector(people, MANY_LANGUAGES_MODEL).run(batch=3, on_batch=steps.append) == 4
    assert steps == [3, 4]
    assert _models(people) == {MANY_LANGUAGES_MODEL: 4}
    with people.connect() as conn:
        assert conn.execute(text(rest)).all() == before, "only the vectors change"
    new = _backend(people, MANY_LANGUAGES_MODEL)
    assert _best(new, "boat") == ("p1-boat", 0.0)
    assert _best(new, "choir", persona="p2") == ("p2-choir", 0.0)

    again = _Words(1)
    assert _revector(people, MANY_LANGUAGES_MODEL, again).run() == 0
    assert again.seen == [], "a second run computes nothing"


def test_a_crash_keeps_what_was_done_and_the_next_run_does_the_rest(people: Engine) -> None:
    _save(_backend(people), "dog", "boat", "bread", "choir", "camera")
    with pytest.raises(RuntimeError, match="the machine stopped"):
        _revector(people, MANY_LANGUAGES_MODEL, _Words(1, fail_after=2)).run(batch=2)
    assert _models(people) == {BASE_MODEL: 3, MANY_LANGUAGES_MODEL: 2}
    for word in ("dog", "boat", "bread", "choir", "camera"):
        assert _best(_backend(people, MANY_LANGUAGES_MODEL), word) == (f"p1-{word}", 0.0)

    rest = _Words(1)
    assert _revector(people, MANY_LANGUAGES_MODEL, rest).run(batch=2) == 3
    assert len(rest.seen) == 3
    assert _models(people) == {MANY_LANGUAGES_MODEL: 5}


def test_the_way_back_gives_the_first_vectors(people: Engine) -> None:
    _save(_backend(people), "dog", "boat")
    vectors = "SELECT id, embedding::text, embedding_model FROM memory_chunks ORDER BY id"
    with people.connect() as conn:
        first = conn.execute(text(vectors)).all()
    _revector(people, MANY_LANGUAGES_MODEL).run()
    assert _revector(people, BASE_MODEL).run() == 2
    with people.connect() as conn:
        assert conn.execute(text(vectors)).all() == first


def test_a_memory_that_changed_meanwhile_is_left_alone(people: Engine) -> None:
    _save(_backend(people), "dog")

    class _Slow(_Words):
        """Somebody saves the same memory with other words while the model runs."""

        def encode(self, texts: Sequence[str]) -> list[list[float]]:
            changed = PersonaChunk(id="p1-dog", text="about the boat", created_at=_AT)
            _backend(people).upsert(persona_id="p1", store_kind="episodic", chunks=[changed])
            return super().encode(texts)

    assert _revector(people, MANY_LANGUAGES_MODEL, _Slow(1)).run() == 0
    assert _models(people) == {BASE_MODEL: 1}
    assert _best(_backend(people), "boat") == ("p1-dog", 0.0)


def test_rows_of_a_model_nobody_knows_are_not_compared(people: Engine) -> None:
    _save(_backend(people), "dog", "boat")
    with people.begin() as conn:
        conn.execute(text("UPDATE memory_chunks SET embedding_model = 'lost' WHERE id = 'p1-dog'"))
    hits = _backend(people).query(persona_id="p1", store_kind="episodic", text="dog", top_k=5)
    assert [hit.id for hit in hits] == ["p1-boat"]


def _command_env(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("PERSONA_MEMORY_EMBEDDER_MODEL", MANY_LANGUAGES_MODEL)
    monkeypatch.setattr(command, "default_embedder", lambda _name: _Words(0))
    real = MemoryVectors

    def made_up(base: _Words, *, model: str) -> MemoryVectors:
        return real(base, model=model, extras={MANY_LANGUAGES_MODEL: _Words(1)})

    monkeypatch.setattr(command, "MemoryVectors", made_up)


def test_the_command_looks_first_then_works_and_prints_no_memory(
    people: Engine,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _save(_backend(people), "dog", "boat")
    _command_env(monkeypatch, database_url)
    assert command.main([]) == 1
    assert _models(people) == {BASE_MODEL: 2}, "a dry run changes nothing"
    assert command.main(["--apply"]) == 0
    assert _models(people) == {MANY_LANGUAGES_MODEL: 2}
    assert command.main(["--model", BASE_MODEL, "--apply"]) == 0
    assert _models(people) == {BASE_MODEL: 2}
    said = capsys.readouterr().out
    assert "2 do not use" in said
    assert "dog" not in said
    assert "p1" not in said


def test_the_command_refuses_a_role_that_cannot_see_every_memory(
    people: Engine, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(_backend(people), "dog")
    _command_env(monkeypatch, database_url)
    seen: list[bool] = []

    def blind(_engine: Engine) -> bool:
        seen.append(True)
        return False

    monkeypatch.setattr(command, "role_sees_every_tenant", blind)
    assert command.main(["--apply"]) == 2
    assert seen
    assert _models(people) == {BASE_MODEL: 1}
