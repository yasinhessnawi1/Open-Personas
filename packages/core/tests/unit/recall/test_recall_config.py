"""RecallSettings — env-tunable defaults + validation (Spec K9, T1)."""

from __future__ import annotations

import pytest
from persona.recall.config import RecallSettings, SecondSearchSettings
from pydantic import ValidationError


def test_defaults_are_the_phase3_starting_points() -> None:
    s = RecallSettings()
    assert s.rrf_k == 60
    assert s.pool_size == 20
    assert s.result_budget == 10
    # The measured chat/voice rerank split (K9-D-3): top-20 chat, top-12 voice.
    assert s.rerank_top_k_chat == 20
    assert s.rerank_top_k_voice == 12


def test_traversal_weight_defaults_below_the_dense_weight() -> None:
    s = RecallSettings()
    assert s.weight_graph_traversal < s.weight_graph_dense  # augment, never displace


def test_env_overrides_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONA_RECALL_RRF_K", "30")
    monkeypatch.setenv("PERSONA_RECALL_RERANK_TOP_K_VOICE", "8")
    s = RecallSettings()
    assert s.rrf_k == 30
    assert s.rerank_top_k_voice == 8


def test_rrf_k_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        RecallSettings(rrf_k=0)


def test_a_weight_may_be_zero_but_not_negative() -> None:
    assert RecallSettings(weight_graph_traversal=0.0).weight_graph_traversal == 0.0
    with pytest.raises(ValidationError):
        RecallSettings(weight_graph_dense=-1.0)


def test_the_second_search_is_off_until_it_is_switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ENABLED", "TIMEOUT_S"):
        monkeypatch.delenv(f"PERSONA_MEMORY_SECOND_SEARCH_{name}", raising=False)
    assert SecondSearchSettings() == SecondSearchSettings(enabled=False, timeout_s=2.0)

    monkeypatch.setenv("PERSONA_MEMORY_SECOND_SEARCH_ENABLED", "true")
    monkeypatch.setenv("PERSONA_MEMORY_SECOND_SEARCH_TIMEOUT_S", "0.5")
    assert SecondSearchSettings() == SecondSearchSettings(enabled=True, timeout_s=0.5)

    with pytest.raises(ValidationError):
        SecondSearchSettings(timeout_s=0)
