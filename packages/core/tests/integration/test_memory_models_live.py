"""The two memory models on real texts: what the other languages gain, and the scale (R9-504).

The scale in :mod:`persona.stores.memory_vectors` brings the distances of the many-language
model to those of the base model, so that thresholds chosen for the base model keep their
meaning. Here it is held to real texts. The people and their memories are invented.
"""

from __future__ import annotations

import statistics
import warnings
from typing import TYPE_CHECKING

import pytest
from persona.stores.embedder import SentenceTransformerEmbedder
from persona.stores.memory_vectors import BASE_MODEL, MANY_LANGUAGES_MODEL, MemoryVectors

if TYPE_CHECKING:
    from collections.abc import Sequence

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

#: A memory in English and Norwegian, and a question about it in other words.
_FACTS = (
    (
        "My sister Tuva has started baking sourdough and wants to sell it on Saturdays.",
        "Min søster Tuva har begynt å bake surdeigsbrød og vil selge det på lørdager.",
        "Who in my family makes bread?",
        "Hvem i familien min lager brød?",
    ),
    (
        "Our dog Balder is afraid of fireworks, last year he hid in the bathtub.",
        "Hunden vår Balder er redd for fyrverkeri, i fjor gjemte han seg i badekaret.",
        "What should I think of for the pet on New Year's Eve?",
        "Hva bør jeg tenke på for kjæledyret på nyttårsaften?",
    ),
    (
        "The car failed inspection because of the rear brakes, the garage fixes it for 4,200.",
        "Bilen strøk på kontroll på grunn av bakbremsene, verkstedet fikser det for 4200.",
        "What did the vehicle repair cost?",
        "Hva kostet reparasjonen av kjøretøyet?",
    ),
    (
        "I sold my old Canon and bought a Fujifilm for the trip to Lofoten.",
        "Jeg solgte gamle Canon og kjøpte en Fujifilm til Lofoten-turen.",
        "What do I take photos with now?",
        "Hva tar jeg bilder med nå?",
    ),
    (
        "I'm allergic to penicillin, I got a rash as a child.",
        "Jeg er allergisk mot penicillin, jeg fikk utslett som barn.",
        "What medicine must the dentist not give me?",
        "Hvilken medisin må tannlegen ikke gi meg?",
    ),
    (
        "I've signed up for the choir on Tuesdays, I'm singing alto.",
        "Jeg har meldt meg på koret på tirsdager, jeg synger alt.",
        "Which evening am I busy with music?",
        "Hvilken kveld er jeg opptatt med musikk?",
    ),
    (
        "We're moving to Drammen in August, the flat is on the fourth floor without a lift.",
        "Vi flytter til Drammen i august, leiligheten er i fjerde etasje uten heis.",
        "Where will we be living after the summer?",
        "Hvor skal vi bo etter sommeren?",
    ),
    (
        "I quit coffee after lunch, otherwise I lie awake until two.",
        "Jeg har sluttet med kaffe etter lunsj, ellers ligger jeg våken til to.",
        "Why do I sleep better these days?",
        "Hvorfor sover jeg bedre for tiden?",
    ),
    (
        "My boss Henrik wants the quarterly report as one page, no charts.",
        "Sjefen min Henrik vil ha kvartalsrapporten på én side, uten grafer.",
        "How should the document for my manager look?",
        "Hvordan skal dokumentet til lederen min se ut?",
    ),
    (
        "I promised Jonas to help him paint the fence in week 20.",
        "Jeg lovet Jonas å hjelpe ham å male gjerdet i uke 20.",
        "What did I say yes to doing for my friend in spring?",
        "Hva sa jeg ja til å gjøre for vennen min i vår?",
    ),
)
#: The same said again, as a save that repeats a memory would.
_AGAIN = (
    "My sister Tuva began to bake sourdough and would like to sell it on Saturdays.",
    "Our dog Balder is scared of fireworks and hid in the bathtub last year.",
    "The car did not pass inspection, the rear brakes; the garage repairs it for 4,200.",
    "I bought a Fujifilm for the Lofoten trip and sold my old Canon.",
    "I have a penicillin allergy, as a child I got a rash.",
    "I joined the choir on Tuesdays and sing alto.",
    "In August we move to Drammen, to a fourth floor flat with no lift.",
    "I stopped drinking coffee after lunch because I lay awake until two.",
    "Henrik, my boss, wants a one page quarterly report without charts.",
    "In week 20 I will help Jonas paint his fence, I promised.",
)
_FILLER = (
    "Here is some more that may help. It is a good idea to write down what matters, to take one "
    "step at a time and to ask again when something is unclear. "
)


def _similar(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


@pytest.fixture(scope="module")
def vectors() -> MemoryVectors:
    return MemoryVectors(SentenceTransformerEmbedder(device="cpu"), model=MANY_LANGUAGES_MODEL)


def _table(
    vectors: MemoryVectors, model: str, asks: list[str], texts: list[str]
) -> list[list[float]]:
    """The scaled similarity of every question with every text."""
    embedder = vectors.embedder(model)
    questions, rows = embedder.encode(asks), embedder.encode(texts)
    return [[1 - vectors.distance(model, 1 - _similar(q, r)) for r in rows] for q in questions]


def _found(table: list[list[float]], best: int) -> int:
    """How many questions have their own memory among the ``best`` nearest."""
    return sum(
        sorted(row, reverse=True).index(row[place]) < best for place, row in enumerate(table)
    )


def _report(what: str, value: object) -> None:
    warnings.warn(f"memory models: {what}: {value}", stacklevel=2)


def _memory(words: str, *, answer: int = 0) -> str:
    return f"USER: {words}\nASSISTANT: Noted.{' ' + _FILLER * answer if answer else ''}"


def test_the_other_model_finds_norwegian_memories(vectors: MemoryVectors) -> None:
    asks = [fact[3] for fact in _FACTS]
    texts = [_memory(fact[1]) for fact in _FACTS]
    found = {
        model: [_found(_table(vectors, model, asks, texts), best) for best in (1, 3)]
        for model in (BASE_MODEL, MANY_LANGUAGES_MODEL)
    }
    _report("Norwegian, right memory first and in the best 3 of 10", found)
    assert found[MANY_LANGUAGES_MODEL][1] >= 8
    assert found[MANY_LANGUAGES_MODEL][1] > found[BASE_MODEL][1]


def test_the_other_model_still_finds_english_memories(vectors: MemoryVectors) -> None:
    asks = [fact[2] for fact in _FACTS]
    for answer in (0, 12):
        texts = [_memory(fact[0], answer=answer) for fact in _FACTS]
        found = {
            model: _found(_table(vectors, model, asks, texts), 3)
            for model in (BASE_MODEL, MANY_LANGUAGES_MODEL)
        }
        _report(f"English, best 3 of 10, answer of {answer * 35} words", found)
        assert found[MANY_LANGUAGES_MODEL] >= 8


def test_the_scale_gives_distances_the_meaning_they_had(vectors: MemoryVectors) -> None:
    facts = [fact[0] for fact in _FACTS]
    means: dict[str, list[float]] = {}
    for model in (BASE_MODEL, MANY_LANGUAGES_MODEL):
        again = _table(vectors, model, list(_AGAIN), facts)
        same = [row[place] for place, row in enumerate(again)]
        other = [v for place, row in enumerate(again) for i, v in enumerate(row) if i != place]
        asked = _table(vectors, model, [fact[2] for fact in _FACTS], facts)
        about = [row[place] for place, row in enumerate(asked)]
        _report(
            f"{model} scaled: the same again {min(same):.2f} to {max(same):.2f}, a question "
            f"about it {min(about):.2f} to {max(about):.2f}, something else",
            f"{min(other):.2f} to {max(other):.2f}",
        )
        means[model] = [statistics.mean(part) for part in (same, about, other)]
        # What a forget may delete without asking starts at 0.80.
        assert max(other) < 0.80
    _report("means: the same again, a question, something else", means)
    for base, scaled in zip(means[BASE_MODEL], means[MANY_LANGUAGES_MODEL], strict=True):
        assert scaled == pytest.approx(base, abs=0.08)
