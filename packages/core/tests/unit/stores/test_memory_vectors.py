"""The second vector of a memory: the three steps, and what happens without the model (R9-504)."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np
import pytest
from loguru import logger
from persona.audit import MemoryAuditLogger
from persona.recall.config import RecallSettings
from persona.recall.contiguity import DrillStop, QuestionType
from persona.recall.fusion import fuse
from persona.recall.gate import passes_confidence
from persona.recall.models import RecallLeg
from persona.schema.chunks import PersonaChunk
from persona.stores import many_languages, memory_vectors_fill
from persona.stores.episodic import EpisodicStore
from persona.stores.many_languages import (
    ManyLanguagesModel,
    ModelNotReadyError,
    WrongProcessorError,
)
from persona.stores.memory_vectors import (
    WIDE_DIM,
    ManyLanguages,
    ManyLanguagesSettings,
    SearchCount,
    WideVectors,
    memory_was_saved,
    wide_relevance,
)
from persona.stores.memory_vectors_fill import WideVectorKeeper
from pydantic import ValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence

_SETTING = "PERSONA_MEMORY_MANY_LANGUAGES"


class _Model:
    key = "made-up"
    ready = True

    def __init__(self, error: Exception | None = None, size: int = WIDE_DIM) -> None:
        self.error, self.size = error, size
        self.asked: list[tuple[str, list[str]]] = []

    def _answer(self, how: str, texts: Sequence[str]) -> list[list[float]]:
        self.asked.append((how, list(texts)))
        if self.error is not None:
            raise self.error
        return [[1.0] * self.size for _ in texts]

    def questions(self, texts: Sequence[str]) -> list[list[float]]:
        return self._answer("question", texts)

    def texts(self, texts: Sequence[str]) -> list[list[float]]:
        return self._answer("text", texts)


@pytest.mark.parametrize("value", [None, "", "off"])
def test_it_is_off_unless_somebody_switches_it_on(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.delenv(_SETTING, raising=False)
    if value is not None:
        monkeypatch.setenv(_SETTING, value)
    model = _Model()
    wide = WideVectors(model=model)
    assert wide.step is ManyLanguages.OFF
    assert wide.for_question("a") is None
    wide.warm()
    memory_was_saved.clear()
    wide.saved()
    assert not memory_was_saved.is_set()
    assert model.asked == [], "off never touches the model"


def test_a_step_nobody_knows_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_SETTING, "yes")
    with pytest.raises(ValidationError):
        ManyLanguagesSettings()


def test_only_the_third_step_searches_and_both_tell_the_keeper_of_a_save() -> None:
    model = _Model()
    for step, searched in ((ManyLanguages.WRITE, None), (ManyLanguages.SEARCH, [1.0] * WIDE_DIM)):
        memory_was_saved.clear()
        wide = WideVectors(step, model)
        wide.saved()
        assert memory_was_saved.is_set()
        assert wide.for_question("d") == searched
    assert model.asked == [("question", ["d"])]


@pytest.mark.parametrize(
    "model",
    [
        _Model(ModelNotReadyError("not here")),
        _Model(RuntimeError("secret words")),
        _Model(size=3),
    ],
)
def test_a_model_that_fails_is_left_alone_for_a_while(model: _Model) -> None:
    now = [0.0]
    wide = WideVectors(ManyLanguages.SEARCH, model, clock=lambda: now[0])
    assert wide.for_question("a") is None
    assert wide.for_question("a") is None
    assert len(model.asked) == 1
    now[0] = 301.0
    assert wide.for_question("a") is None
    assert len(model.asked) == 2


def test_a_search_on_an_event_loop_never_waits_for_the_model_to_load() -> None:
    model = _Model()
    model.ready = False
    wide = WideVectors(ManyLanguages.SEARCH, model)

    async def on_the_loop() -> list[float] | None:
        return wide.for_question("a")

    assert asyncio.run(on_the_loop()) is None
    assert model.asked == []
    model.ready = True
    assert asyncio.run(on_the_loop()) is not None, "and it uses it as soon as it is there"


def test_without_the_file_the_app_never_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    import huggingface_hub

    asked: list[bool] = []

    def not_here(*_args: object, local_files_only: bool, **_kwargs: object) -> str:
        asked.append(local_files_only)
        raise huggingface_hub.errors.LocalEntryNotFoundError("no")

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", not_here)
    with pytest.raises(ModelNotReadyError, match="python -m persona.stores.many_languages"):
        ManyLanguagesModel().questions(["hi"])
    assert asked == [True]


def test_another_file_under_the_same_name_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import huggingface_hub

    other = tmp_path / "model.onnx"
    other.write_bytes(b"something else")
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", lambda *_a, **_k: str(other))
    with pytest.raises(ModelNotReadyError, match="not the file we chose"):
        many_languages.fetch()


class _Tokenizer:
    """One number for each word, between a start and an end, as the real one."""

    def encode(self, text: str, *, add_special_tokens: bool = True) -> SimpleNamespace:
        words = [7 if word == "passage:" else 100 + int(word) for word in text.split()]
        return SimpleNamespace(ids=[0, *words, 2] if add_special_tokens else words)


@pytest.mark.parametrize("words", [1, 509, 510, 1500])
def test_a_long_text_is_read_to_its_end_in_pieces_that_fit(words: int) -> None:
    text = " ".join(str(n) for n in range(words))
    pieces = many_languages._pieces(_Tokenizer(), "passage: ", text)  # noqa: SLF001
    assert len(pieces) == (words + 508) // 509
    assert all(len(piece) <= 512 for piece in pieces)
    assert all((piece[0], piece[1], piece[-1]) == (0, 7, 2) for piece in pieces)
    read = [token - 100 for piece in pieces for token in piece[2:-1]]
    assert read == list(range(words)), "nothing lost, nothing twice"


def _kept() -> list[list[float]]:
    kept = json.loads(many_languages._CHECK_FILE.read_text(encoding="utf-8"))  # noqa: SLF001
    assert kept["key"] == many_languages.MODEL_KEY
    return [
        [float(x) for x in np.frombuffer(base64.b64decode(one), dtype="<f2")]
        for one in kept["vectors"]
    ]


def _machine(monkeypatch: pytest.MonkeyPatch, numbers: list[list[float]]) -> list[str]:
    """A machine that computes ``numbers``; returns what it did."""
    did: list[str] = []

    def opened() -> tuple[None, None]:
        did.append("opened")
        return None, None

    def ran(_loaded: object, _prefix: str, texts: Sequence[str], **_kwargs: object) -> object:
        did.append("ran")
        return numbers[: len(texts)]

    monkeypatch.setattr(many_languages, "_open_files", opened)
    monkeypatch.setattr(many_languages, "_run", ran)
    return did


def test_a_processor_with_the_kept_numbers_uses_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    did = _machine(monkeypatch, _kept())
    model = ManyLanguagesModel()
    assert not model.ready
    assert len(model.questions(["a"])[0]) == WIDE_DIM
    assert model.ready
    model.questions(["b"])
    assert did == ["opened", "ran", "ran", "ran"]


def test_a_processor_with_other_numbers_is_refused_once_for_the_whole_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = [[x + 0.02 * (-1) ** n for n, x in enumerate(one)] for one in _kept()]
    did = _machine(monkeypatch, other)
    said: list[str] = []
    sink = logger.add(lambda message: said.append(str(message)), level="WARNING")
    model = ManyLanguagesModel()
    try:
        for _call in range(3):  # each voice call builds its own
            wide = WideVectors(ManyLanguages.SEARCH, model)
            wide.warm()
            assert wide.for_question("a") is None
    finally:
        logger.remove(sink)
    assert did == ["opened", "ran"], "loaded and compared one time"
    assert len([line for line in said if "computes other numbers" in line]) == 1
    keeper = WideVectorKeeper(_Fill(WrongProcessorError("no")))  # type: ignore[arg-type]
    assert keeper._once() is None, "and the keeper ends"  # noqa: SLF001


def _chunk(distance: float, relevance: float | None = None) -> PersonaChunk:
    return PersonaChunk(
        id="a",
        text="x",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        distance=distance,
        relevance=relevance,
    )


def test_recall_reads_the_relevance_and_not_the_close_distances_of_the_wide_model() -> None:
    assert _chunk(0.4).similarity == pytest.approx(0.6)
    assert _chunk(0.17, wide_relevance(0.17)).similarity == pytest.approx(wide_relevance(0.17))
    candidates = fuse(
        legs={RecallLeg.EPISODIC_RAW: [_chunk(0.17, wide_relevance(0.17))]},
        settings=RecallSettings(),
        owner_id=None,
        persona_id="p",
        top_k=5,
    )
    assert candidates[0].relevance == pytest.approx(wide_relevance(0.17))
    # A right memory passes recall's floor, and one with nothing to do with it stays under half.
    assert passes_confidence(
        candidates, settings=RecallSettings(), question_type=QuestionType.POINT_FACT
    )
    assert wide_relevance(0.0) == 1.0
    assert wide_relevance(0.9) == 0.0
    # As a neighbour of the best hit: raw similarities of 0.83 and 0.7 would never stop it.
    stop = DrillStop(budget=4, beta=0.5)
    assert stop.stopped(
        added=0, seed_relevance=wide_relevance(0.1), neighbour_relevance=wide_relevance(0.3)
    )


class _Fill:
    def __init__(self, *answers: bool | Exception) -> None:
        self.answers = list(answers)
        self.asked = threading.Event()

        self.niceness: list[str] = []

    def load(self) -> None:
        self.niceness.append("loaded")

    def step(self) -> bool:
        self.asked.set()
        answer = self.answers.pop(0) if self.answers else False
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_the_keeper_rests_longer_when_nothing_waits_and_after_trouble() -> None:
    keeper = WideVectorKeeper(_Fill(True, False, RuntimeError("secret words")), idle_s=10.0)  # type: ignore[arg-type]
    assert [keeper._once() < 1, keeper._once(), keeper._once()] == [True, 10.0, 300.0]  # noqa: SLF001


def test_the_keeper_ends_when_it_is_asked_to() -> None:
    fill = _Fill()
    keeper = WideVectorKeeper(fill, idle_s=60.0)  # type: ignore[arg-type]
    keeper.start()
    assert fill.asked.wait(5)
    keeper.close()
    keeper._thread.join(5)  # noqa: SLF001
    assert not keeper._thread.is_alive()  # noqa: SLF001


def test_the_keeper_loads_the_model_before_its_priority_goes_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fill = _Fill()
    monkeypatch.setattr(
        memory_vectors_fill, "_lower_priority", lambda: fill.niceness.append("lowered")
    )
    keeper = WideVectorKeeper(fill, idle_s=60.0)  # type: ignore[arg-type]
    keeper.start()
    assert fill.asked.wait(5)
    keeper.close()
    keeper._thread.join(5)  # noqa: SLF001
    assert fill.niceness == ["loaded", "lowered"]


def test_a_save_wakes_the_keeper() -> None:
    fill = _Fill()
    keeper = WideVectorKeeper(fill, idle_s=60.0)  # type: ignore[arg-type]
    memory_was_saved.clear()
    keeper.start()
    assert fill.asked.wait(5)
    time.sleep(0.1)
    fill.asked.clear()
    WideVectors(ManyLanguages.WRITE, _Model()).saved()
    assert fill.asked.wait(5), "long before its next look"
    keeper.close()


def test_a_process_says_once_an_hour_how_many_searches_were_english_ones() -> None:
    said: list[str] = []
    sink = logger.add(lambda message: said.append(str(message)), level="WARNING")
    now = [0.0]
    count = SearchCount(clock=lambda: now[0])
    try:
        for in_english in (True, False, True):
            count.add(in_english=in_english)
        assert said == []
        now[0] = 3600.0
        count.add(in_english=False)
        assert len(said) == 1
        assert "2 of 4 memory searches" in said[0]
        now[0] = 7200.0
        count.add(in_english=False)
        assert len(said) == 1, "nothing to say about an hour without one"
    finally:
        logger.remove(sink)


def test_an_episodic_search_orders_by_relevance_and_not_by_raw_distance() -> None:
    """A memory from last month that answers, and one from now that does not."""
    now = datetime.now(UTC)

    def one(name: str, distance: float, days: int) -> PersonaChunk:
        return PersonaChunk(
            id=name,
            text=name,
            created_at=now - timedelta(days=days),
            distance=distance,
            relevance=wide_relevance(distance),
        )

    class _Found:
        def query(self, **_kwargs: object) -> list[PersonaChunk]:
            return [one("right", 0.12, 5), one("newer", 0.36, 0)]

    store = EpisodicStore(backend=_Found(), audit_logger=MemoryAuditLogger())  # type: ignore[arg-type]
    # Raw similarities of 0.88 and 0.64 lie too close: the newer one would win by its age.
    assert [c.id for c in store.query("p", "x", 2)] == ["right", "newer"]


def test_the_kept_numbers_are_the_servers_and_ci_has_its_own(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """GitHub's arm64 numbers in the app's file once made the server refuse the model."""
    github = Path(__file__).parents[2] / "integration/data/many_languages_github_arm64.json"
    packed = json.loads(github.read_text(encoding="utf-8"))["vectors"]
    numbers = [
        [float(x) for x in np.frombuffer(base64.b64decode(one), dtype="<f2")] for one in packed
    ]
    assert many_languages._apart(_kept()) == pytest.approx(0, abs=1e-6)  # noqa: SLF001
    assert many_languages._apart(numbers) > many_languages.SAME_WITHIN  # noqa: SLF001
    _machine(monkeypatch, numbers)
    monkeypatch.setattr(many_languages, "fetch", lambda: None)
    assert many_languages._main(["--check"]) == 1  # noqa: SLF001
    assert many_languages._main(["--check", "--against", str(github)]) == 0  # noqa: SLF001
    said = capsys.readouterr().out
    assert "can NOT use it" in said
    assert f"matches {github.name}" in said
