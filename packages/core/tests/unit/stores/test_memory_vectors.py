"""The choice of the model that stored memories use (R9-504)."""

from __future__ import annotations

import pytest
from persona.stores.memory_vectors import (
    BASE_MODEL,
    MANY_LANGUAGES_MODEL,
    MemoryModelSettings,
    MemoryVectors,
)
from pydantic import ValidationError
from tests._embedder import HashEmbedder

_SETTING = "PERSONA_MEMORY_EMBEDDER_MODEL"


@pytest.mark.parametrize("value", [None, "", BASE_MODEL])
def test_without_a_choice_memories_use_the_injected_embedder(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.delenv(_SETTING, raising=False)
    if value is not None:
        monkeypatch.setenv(_SETTING, value)
    base = HashEmbedder()
    vectors = MemoryVectors(base)
    assert vectors.model == BASE_MODEL
    assert vectors.embedder(vectors.model) is base
    assert vectors.distance(BASE_MODEL, 0.37) == 0.37


def test_the_setting_chooses_the_other_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_SETTING, MANY_LANGUAGES_MODEL)
    base, other = HashEmbedder(), HashEmbedder()
    vectors = MemoryVectors(base, extras={MANY_LANGUAGES_MODEL: other})
    assert vectors.model == MANY_LANGUAGES_MODEL
    assert vectors.embedder(MANY_LANGUAGES_MODEL) is other
    assert vectors.embedder(BASE_MODEL) is base, "rows not computed again yet"


def test_a_model_nobody_measured_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_SETTING, "some/other-model")
    with pytest.raises(ValidationError):
        MemoryModelSettings()
    with pytest.raises(ValueError, match="no such memory model"):
        MemoryVectors(HashEmbedder(), model="some/other-model")


def test_the_scale_keeps_the_order_and_equal_texts_at_zero() -> None:
    vectors = MemoryVectors(HashEmbedder(), model=MANY_LANGUAGES_MODEL)
    scaled = [vectors.distance(MANY_LANGUAGES_MODEL, d) for d in (0.0, 0.2, 0.5, 0.9, 1.1)]
    assert scaled[0] == 0.0
    assert scaled == sorted(scaled)
    assert len(set(scaled)) == len(scaled)


def test_one_process_loads_a_model_once() -> None:
    first = MemoryVectors(HashEmbedder(), model=MANY_LANGUAGES_MODEL)
    second = MemoryVectors(HashEmbedder(), model=BASE_MODEL)
    assert first.embedder(MANY_LANGUAGES_MODEL) is second.embedder(MANY_LANGUAGES_MODEL)
