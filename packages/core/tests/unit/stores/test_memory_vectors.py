"""The second vector of a memory: the three steps, and what happens without the model (R9-504)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from persona.recall.config import RecallSettings
from persona.recall.contiguity import DrillStop, QuestionType
from persona.recall.fusion import fuse
from persona.recall.gate import passes_confidence
from persona.recall.models import RecallLeg
from persona.schema.chunks import PersonaChunk
from persona.stores import many_languages
from persona.stores.many_languages import ManyLanguagesModel, ModelNotReadyError
from persona.stores.memory_vectors import (
    WIDE_DIM,
    ManyLanguages,
    ManyLanguagesSettings,
    WideVectors,
    wide_relevance,
)
from pydantic import ValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_SETTING = "PERSONA_MEMORY_MANY_LANGUAGES"


class _Model:
    key = "made-up"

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
    assert wide.for_texts(["a"]) is None
    assert wide.for_question("a") is None
    wide.warm()
    assert model.asked == [], "off never touches the model"


def test_a_step_nobody_knows_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_SETTING, "yes")
    with pytest.raises(ValidationError):
        ManyLanguagesSettings()


def test_the_second_step_stores_and_the_third_searches_too() -> None:
    model = _Model()
    write = WideVectors(ManyLanguages.WRITE, model)
    assert write.for_texts(["a", "b"]) is not None
    assert write.for_question("a") is None
    search = WideVectors(ManyLanguages.SEARCH, model)
    assert search.for_texts(["c"]) is not None
    assert search.for_question("d") == [1.0] * WIDE_DIM
    assert model.asked == [("text", ["a", "b"]), ("text", ["c"]), ("question", ["d"])]


@pytest.mark.parametrize(
    "model",
    [_Model(ModelNotReadyError("not here")), _Model(RuntimeError("secret words")), _Model(size=3)],
)
def test_a_model_that_fails_is_left_alone_for_a_while(model: _Model) -> None:
    now = [0.0]
    wide = WideVectors(ManyLanguages.SEARCH, model, clock=lambda: now[0])
    assert wide.for_question("a") is None
    assert wide.for_texts(["a"]) is None
    assert len(model.asked) == 1
    now[0] = 301.0
    assert wide.for_question("a") is None
    assert len(model.asked) == 2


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
