"""After a save, only the authored facts and views in the text are recalled (R9-390).

A save wrote what was new or changed and never looked at what was gone, so a fact the owner had
removed stayed current and went on being recalled into the instructions. The other half of these
tests is what a save must never touch: anything the persona learned, and anything whose author
cannot be told.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.audit import AuditAction, MemoryAuditLogger
from persona.autonomy import record_autonomy_update, resolve_autonomy
from persona.registry import PersonaRegistry
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource, make_chunk_id
from persona.schema.persona import EpisodicEntry, Persona, SelfFact, WorldviewClaim
from persona.stores.episodic import EpisodicStore
from persona.stores.identity import IdentityStore
from persona.stores.self_facts import SelfFactsStore
from persona.stores.worldview import WorldviewStore
from tests.unit.stores.test_registry_save_race import _YAML, _TableKeyedBackend

if TYPE_CHECKING:
    from persona.stores.base import TypedStore

_PERSONA = "persona-under-test"
_NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


class _CountingBackend(_TableKeyedBackend):
    """Also records which rows a write sent to be embedded, and answers a query with every row."""

    def __init__(self) -> None:
        super().__init__()
        self.embedded: list[str] = []

    def upsert(self, *, chunks: list[PersonaChunk], **kwargs: object) -> None:  # type: ignore[override]
        super().upsert(chunks=chunks, **kwargs)  # type: ignore[arg-type]
        self.embedded += [c.text for c in chunks]

    def query(
        self, *, persona_id: str, store_kind: str, text: str, top_k: int, where: object = None
    ) -> list[PersonaChunk]:
        _ = (text, where)
        return self._of(persona_id, store_kind)[:top_k]


class _World:
    def __init__(self) -> None:
        self.backend = _CountingBackend()
        self.audit = MemoryAuditLogger()
        kinds = (IdentityStore, SelfFactsStore, WorldviewStore, EpisodicStore)
        self.stores: dict[str, TypedStore] = {
            k.STORE_KIND: k(backend=self.backend, audit_logger=self.audit)  # type: ignore[arg-type]
            for k in kinds
        }
        self.registry = PersonaRegistry(stores=self.stores, audit_logger=self.audit)

    def save(self, *facts: str | SelfFact, views: tuple[str, ...] = ()) -> None:
        self.backend.embedded.clear()
        self.registry.load_persona(_persona(*facts, views=views))

    def recalled(self, kind: str = "self_facts") -> list[str]:
        """What a turn sees, by search and by listing, which must agree."""
        store = self.stores[kind]
        listed = sorted(c.text.split(": ", 1)[-1] for c in store.get_all(_PERSONA))
        searched = sorted(c.text.split(": ", 1)[-1] for c in store.query(_PERSONA, "q", 100))
        assert listed == searched
        return listed

    def current(self, text: str) -> PersonaChunk:
        (chunk,) = (
            c for c in self.stores["self_facts"].get_all(_PERSONA) if c.text == f"self_fact: {text}"
        )
        return chunk

    def healthy(self) -> bool:
        reports = [s.diagnose(_PERSONA) for k, s in self.stores.items() if k != "identity"]
        assert sum(r.chains_checked for r in reports) > 0
        return all(r.healthy for r in reports)


def _persona(*facts: str | SelfFact, views: tuple[str, ...] = ()) -> Persona:
    return Persona.from_yaml(_YAML).model_copy(
        update={
            "persona_id": _PERSONA,
            "self_facts": [f if isinstance(f, SelfFact) else SelfFact(fact=f) for f in facts],
            "worldview": [WorldviewClaim(claim=v) for v in views],
            "episodic": [],
        }
    )


def _logical(chunk: PersonaChunk) -> str:
    assert chunk.provenance is not None
    return chunk.provenance.logical_id


@pytest.fixture
def world() -> _World:
    return _World()


def test_a_removed_fact_and_view_are_no_longer_recalled(world: _World) -> None:
    world.save("A", "B", "C", views=("V", "W"))
    world.save("A", "B", views=("V",))

    assert world.recalled() == ["A", "B"]
    assert world.recalled("worldview") == ["V"]
    assert world.healthy()


def test_removing_every_fact_leaves_none(world: _World) -> None:
    world.save("A", "B")
    world.save()
    assert world.recalled() == []


def test_removing_one_from_the_middle_leaves_the_others_as_they_were(world: _World) -> None:
    world.save("A", "B", "C")
    before = {t: world.current(t) for t in ("A", "C")}
    world.save("A", "C")

    assert world.recalled() == ["A", "C"]
    assert {t: world.current(t) for t in ("A", "C")} == before
    assert world.backend.embedded == [], "nothing changed, so nothing is embedded again"


def test_a_changed_fact_replaces_the_old_one_in_its_own_history(world: _World) -> None:
    world.save("A", "B")
    chain = _logical(world.current("B"))
    world.save("A", "B2")

    assert world.recalled() == ["A", "B2"]
    history = world.stores["self_facts"].history(_PERSONA, chain)
    assert [c.text for c in history] == ["self_fact: B", "self_fact: B2"]
    assert world.backend.embedded == ["self_fact: B2"]


def test_a_new_confidence_stays_with_its_own_fact(world: _World) -> None:
    world.save("A", "B")
    chain = _logical(world.current("B"))
    world.save(SelfFact(fact="B", confidence=0.4), "A2", "N")
    assert _logical(world.current("B")) == chain, "matched by its words, not by its place"
    assert world.recalled() == ["A2", "B", "N"]


def test_a_reorder_or_a_repeated_line_changes_nothing(world: _World) -> None:
    world.save("A", "B", "C")
    rows, events = dict(world.backend.rows), len(world.audit.events)
    world.save("C", "A", "B", "A")
    assert world.backend.rows == rows
    assert len(world.audit.events) == events


def test_a_fact_put_back_is_recalled_again_and_keeps_its_history(world: _World) -> None:
    world.save("A", "B")
    chain = _logical(world.current("B"))
    world.save("A")
    world.save("A", "B")
    world.save("A")
    assert world.recalled() == ["A"]
    world.save("A", "B")

    assert world.recalled() == ["A", "B"]
    assert _logical(world.current("B")) == chain
    assert len(world.stores["self_facts"].history(_PERSONA, chain)) == 3
    assert world.healthy()


def test_an_old_wording_put_back_beside_the_new_one_is_its_own_fact(world: _World) -> None:
    world.save("K")
    world.save("K", "X")
    world.save("K", "Y")
    world.save("K", "Y", "X")
    assert world.recalled() == ["K", "X", "Y"]
    assert world.healthy()


def test_retiring_is_audited_and_deletes_nothing(world: _World) -> None:
    world.save("A", "B")
    gone = world.current("B")
    world.save("A")

    (event,) = (e for e in world.audit.events if e.action is AuditAction.RETIRE)
    assert (event.chunk_ids, event.logical_ids) == ([gone.id], [_logical(gone)])
    assert event.source is WriteSource.USER
    history = world.stores["self_facts"].history(_PERSONA, _logical(gone))
    assert [c.text for c in history] == ["self_fact: B"]


def test_a_retired_fact_can_be_rolled_back_to_and_repair_leaves_it_alone(world: _World) -> None:
    world.save("A", "B")
    chain = _logical(world.current("B"))
    world.save("A")
    store = world.stores["self_facts"]

    assert store.diagnose(_PERSONA).healthy
    assert store.repair(_PERSONA) == 0
    assert world.recalled() == ["A"], "a repair must not bring a removed fact back"

    store.rollback(_PERSONA, chain, 1, source=WriteSource.USER)
    assert world.recalled() == ["A", "B"]
    assert len(store.history(_PERSONA, chain)) == 2

    world.save("A")  # the text is still the authority
    assert world.recalled() == ["A"]


# --- what a save must never retire -------------------------------------------------------


def _foreign(source: WriteSource, logical_id: str, reason: str | None) -> PersonaChunk:
    return PersonaChunk(
        id=logical_id,
        text=f"kept: {logical_id}",
        metadata={"confidence": "0.95", "epistemic": "belief"},
        created_at=_NOW,
        provenance=ChunkProvenance(
            source=source, logical_id=logical_id, written_at=_NOW, reason=reason
        ),
    )


@pytest.mark.parametrize("kind", ["self_facts", "worldview"])
@pytest.mark.parametrize("source", list(WriteSource))
def test_nothing_the_registry_did_not_write_is_retired(
    world: _World, kind: str, source: WriteSource
) -> None:
    """Any source, with the owner's included: the source alone does not say a row was authored."""
    logical_id = f"{_PERSONA}::{kind}::learned"
    world.stores[kind].write(
        _PERSONA,
        [_foreign(source, logical_id, "learned in chat")],
        source=source,
        reason="learned in chat",
        force=True,
    )
    world.save("A", "B", views=("V", "W"))
    world.save()
    assert world.recalled(kind) == [logical_id]


def test_a_learned_autonomy_survives_even_after_the_owner_rolled_it_back(world: _World) -> None:
    """A rollback writes the head as the owner, so the head's source is not the test either."""
    world.save("A")
    store = world.stores["self_facts"]
    for day, level in ((1, "cautious"), (2, "decisive")):
        record_autonomy_update(
            store,
            _PERSONA,
            level,  # type: ignore[arg-type]
            now=datetime(2026, 12, day, tzinfo=UTC),
            written_by="model",
            reason="asked to",
        )
    store.rollback(_PERSONA, "autonomy", 1, source=WriteSource.USER)
    world.save()

    assert resolve_autonomy(_persona(), store.get_all(_PERSONA)) == "cautious"


def test_a_fact_the_persona_revised_itself_is_left_alone(world: _World) -> None:
    world.save("A", "B")
    chain = _logical(world.current("B"))
    revised = _foreign(WriteSource.PERSONA_SELF, chain, "learned").model_copy(update={"id": "own"})
    world.stores["self_facts"].write(
        _PERSONA, [revised], source=WriteSource.PERSONA_SELF, reason="learned", force=True
    )
    world.save("A")
    assert world.recalled() == ["A", chain]


def test_an_authored_memory_taken_out_of_the_text_stays_in_episodic(world: _World) -> None:
    entry = EpisodicEntry(content="we met", created_at=_NOW)
    world.registry.load_persona(_persona("A").model_copy(update={"episodic": [entry]}))
    world.save("A")
    assert world.recalled("episodic") == ["we met"]


# --- rows older releases left behind ------------------------------------------------------


def _left_behind(world: _World, text: str, *, position: int, version: int = 1) -> None:
    """A row exactly as every release since the first has written it: position id, one reason."""
    row_id = make_chunk_id(_PERSONA, "self_facts", position)
    row = PersonaChunk(
        id=row_id,
        text=f"self_fact: {text}",
        metadata={"confidence": "1.000"},
        created_at=_NOW,
        provenance=ChunkProvenance(
            source=WriteSource.USER,
            logical_id=row_id,
            version=version,
            written_at=_NOW,
            written_by="some-owner",
            reason="initial persona load",
        ),
    )
    _TableKeyedBackend.upsert(
        world.backend, persona_id=_PERSONA, store_kind="self_facts", chunks=[row]
    )


def test_rows_an_older_version_left_behind_are_retired_on_the_next_save(world: _World) -> None:
    world.save("A")
    _left_behind(world, "removed long ago", position=7)
    assert world.recalled() == ["A", "removed long ago"]
    world.save("A")
    assert world.recalled() == ["A"]


@pytest.mark.parametrize("text", [("A2",), ("A3",), ("Z", "A2"), ()])
def test_a_fact_an_older_version_edited_in_place_follows_the_text(
    world: _World, text: tuple[str, ...]
) -> None:
    """Until September 2026 an edit landed on the row it replaced: only version 2 is stored."""
    _left_behind(world, "A2", position=0, version=2)
    world.save(*text)
    assert world.recalled() == sorted(text)


def test_a_line_an_older_version_stored_twice_is_recalled_once(world: _World) -> None:
    """Lines used to be matched by position: A, B, C saved as B, C left B, C, C."""
    for position, text in enumerate(("B", "C", "C")):
        _left_behind(world, text, position=position)
    assert world.recalled() == ["B", "C", "C"]
    world.save("B", "C")
    assert world.recalled() == ["B", "C"]

    rows = dict(world.backend.rows)
    world.save("B", "C")
    assert world.backend.rows == rows, "the next save finds nothing left to do"
    assert world.healthy()


# --- two saves at once -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("A", "B2"), ("A",)),  # one edits what the other removes
        (("A",), ("A", "B2")),
        (("A",), ("A",)),  # both remove it
        (("B",), ("A",)),
    ],
)
def test_the_save_that_lands_last_wins_whole(
    world: _World, first: tuple[str, ...], second: tuple[str, ...]
) -> None:
    world.save("A", "B")
    world.backend.before_next_upsert = lambda: world.registry.load_persona(_persona(*second))
    world.save(*first)
    assert world.recalled() == sorted(first)
    assert world.healthy()


def test_two_saves_putting_a_fact_back_make_one_version(world: _World) -> None:
    world.save("A", "B")
    chain = _logical(world.current("B"))
    world.save("A")
    world.backend.before_next_upsert = lambda: world.registry.load_persona(_persona("A", "B"))
    world.save("A", "B")
    assert world.recalled() == ["A", "B"]
    assert len(world.stores["self_facts"].history(_PERSONA, chain)) == 2


def test_two_saves_adding_different_facts_do_not_write_over_each_other(world: _World) -> None:
    world.save("A")
    world.backend.before_next_upsert = lambda: world.registry.load_persona(_persona("A", "Y"))
    world.save("A", "X")
    assert world.recalled() == ["A", "X"]
    stored = {c.text for c in world.stores["self_facts"].get_all(_PERSONA, include_superseded=True)}
    assert "self_fact: Y" in stored, "the other save's fact is in the history, not overwritten"
