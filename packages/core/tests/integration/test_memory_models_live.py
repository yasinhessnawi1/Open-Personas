"""The two search models for memories, on real texts (R9-504).

What the other languages gain, what happens to the end of a long text, and whether recall can
read the wide distances as it reads the English ones. The people and their memories are
invented. The measured numbers are printed as warnings, so a run shows them without a failure.

Only on arm64, the family of the server. The workflow ``search-model.yml`` runs this on GitHub's
machine, whose numbers are up to 0.02 from the server's, so run it on the server too before the
search is switched on there.
"""

from __future__ import annotations

import platform
import statistics
import sys
import warnings
from typing import TYPE_CHECKING

import pytest
from persona.recall.config import RecallSettings
from persona.stores.embedder import SentenceTransformerEmbedder
from persona.stores.many_languages import ManyLanguagesModel
from persona.stores.memory_vectors import wide_relevance

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(1200),
    pytest.mark.skipif(
        platform.machine().lower() not in ("aarch64", "arm64") or sys.platform != "linux",
        reason="the many-language model is used on arm64 Linux only",
    ),
]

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


Table = list[list[float]]


def _distance(a: Sequence[float], b: Sequence[float]) -> float:
    return 1 - sum(x * y for x, y in zip(a, b, strict=True))


@pytest.fixture(scope="module")
def english() -> SentenceTransformerEmbedder:
    return SentenceTransformerEmbedder(device="cpu")


@pytest.fixture(scope="module")
def wide() -> ManyLanguagesModel:
    # Unchecked: GitHub's arm64 machine is not the server, whose numbers are the kept ones.
    return ManyLanguagesModel(checked=False)


def _table(asks: list[list[float]], texts: list[list[float]]) -> Table:
    """The distance of every question to every text."""
    return [[_distance(ask, one) for one in texts] for ask in asks]


def _found(table: Table, best: int) -> int:
    """How many questions have their own memory among the ``best`` nearest. A tie is a miss."""
    return sum(
        sum(d <= row[place] + 1e-9 for d in row) - 1 < best for place, row in enumerate(table)
    )


def _report(what: str, value: object) -> None:
    warnings.warn(f"memory models: {what}: {value}", stacklevel=2)


def _memory(words: str, answer: str = "Noted.") -> str:
    return f"USER: {words}\nASSISTANT: {answer}"


@pytest.mark.parametrize(
    ("asked", "stored", "least"),
    [("English", "English", 9), ("Norwegian", "Norwegian", 9), ("Norwegian", "English", 8)],
)
def test_a_question_finds_its_memory(
    english: SentenceTransformerEmbedder,
    wide: ManyLanguagesModel,
    asked: str,
    stored: str,
    least: int,
) -> None:
    asks = [fact[2 if asked == "English" else 3] for fact in _FACTS]
    texts = [_memory(fact[0 if stored == "English" else 1]) for fact in _FACTS]
    before = _found(_table(english.encode(asks), english.encode(texts)), 3)
    now = _found(_table(wide.questions(asks), wide.texts(texts)), 3)
    _report(f"{asked} question, {stored} memory, best 3 of 10, before and now", (before, now))
    assert now >= least


def test_a_fact_is_found_anywhere_in_a_long_memory(
    english: SentenceTransformerEmbedder, wide: ManyLanguagesModel
) -> None:
    """At the start and at the very end, also far behind the 512 tokens the model reads at once."""
    questions = [fact[2] for fact in _FACTS]
    found: dict[str, tuple[int, int]] = {}
    for sentences in (3, 12, 30, 60):
        more = _FILLER * sentences
        for where, make in (
            ("start", lambda fact, more=more: f"USER: {fact}\nASSISTANT: {more}"),
            ("end", lambda fact, more=more: f"USER: {more}{fact}"),
        ):
            texts = [make(fact[0]) for fact in _FACTS]
            found[f"{len(texts[0].split())} words, {where}"] = (
                _found(_table(english.encode(questions), english.encode(texts)), 3),
                _found(_table(wide.questions(questions), wide.texts(texts)), 3),
            )
    _report("a fact in a long memory, best 3 of 10, before and now", found)
    for case, (_, now) in found.items():
        assert now >= 7, case


def test_recall_can_read_the_distances_as_it_reads_the_english_ones(
    english: SentenceTransformerEmbedder, wide: ManyLanguagesModel
) -> None:
    means: dict[str, dict[str, list[float]]] = {}
    lowest: dict[str, float] = {}
    for language, place in (("English", 0), ("Norwegian", 1)):
        facts = [_memory(fact[place]) for fact in _FACTS]
        asks = [fact[2 + place] for fact in _FACTS]
        read: dict[str, tuple[Table, Callable[[float], float]]] = {
            "english": (_table(english.encode(asks), english.encode(facts)), lambda d: 1 - d),
            "wide": (_table(wide.questions(asks), wide.texts(facts)), wide_relevance),
        }
        means[language] = {}
        for model, (table, relevance) in read.items():
            right = [relevance(row[at]) for at, row in enumerate(table)]
            other = [
                relevance(d) for at, row in enumerate(table) for i, d in enumerate(row) if i != at
            ]
            raw = [statistics.mean(row[at] for at, row in enumerate(table))]
            raw.append(statistics.mean(d for r in table for d in r))
            means[language][model] = [
                round(x, 3) for x in (statistics.mean(right), statistics.mean(other), *raw)
            ]
            lowest[f"{language} {model}"] = round(min(right), 3)
    _report("relevance of the right memory, of another; raw distances of both", means)
    _report("lowest relevance of a right memory", lowest)
    now = means["English"]
    assert now["wide"][0] == pytest.approx(now["english"][0], abs=0.1)
    assert now["wide"][1] == pytest.approx(now["english"][1], abs=0.1)
    floor = RecallSettings().abstain_floor
    assert lowest["English wide"] > floor
    assert lowest["Norwegian wide"] > floor


def test_the_floor_for_a_forget_would_not_fit_the_wide_distances(wide: ManyLanguagesModel) -> None:
    """Why a forget keeps to the English vectors: 0.80 would match nearly everything."""
    texts = [fact[0] for fact in _FACTS]
    table = _table(wide.texts(list(_AGAIN)), wide.texts(texts))
    other = [1 - d for at, row in enumerate(table) for i, d in enumerate(row) if i != at]
    same = [1 - row[at] for at, row in enumerate(table)]
    _report(
        "raw similarity: the same again, something else",
        f"{min(same):.2f} to {max(same):.2f}, {min(other):.2f} to {max(other):.2f}",
    )
    assert min(same) > max(other)
