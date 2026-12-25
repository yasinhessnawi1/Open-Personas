"""The voice graph pool's worker count is configured, defaulted and validated (R9-323)."""

from __future__ import annotations

import importlib.util
import sys

import pytest
from persona_runtime import graph_voice
from persona_voice.config import VoiceConfig
from pydantic import ValidationError

_ENV = "PERSONA_VOICE_GRAPH_QUERY_WORKERS"


def test_the_default_is_two_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    assert VoiceConfig().graph_query_workers == 2


def test_the_default_is_the_runtime_pools_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """One number, one place (R9-324): the documented default follows the pool's own.

    The config module is built afresh against a changed runtime constant (and the
    original module is put back after), so a literal that only happens to match
    today fails here.
    """
    monkeypatch.delenv(_ENV, raising=False)
    monkeypatch.setattr(graph_voice, "DEFAULT_GRAPH_QUERY_WORKERS", 7)
    spec = importlib.util.find_spec("persona_voice.config")
    assert spec is not None
    assert spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "persona_voice.config", fresh)
    spec.loader.exec_module(fresh)
    assert fresh.VoiceConfig().graph_query_workers == 7


def test_the_env_var_overrides_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_ENV, "4")
    assert VoiceConfig().graph_query_workers == 4


@pytest.mark.parametrize("value", ["0", "-1", "65"])
def test_an_out_of_range_count_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Zero workers would never run a query; a huge pool defeats the bound."""
    monkeypatch.setenv(_ENV, value)
    with pytest.raises(ValidationError):
        VoiceConfig()
