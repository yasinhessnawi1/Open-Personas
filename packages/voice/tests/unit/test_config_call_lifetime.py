"""The call lifetime bounds are configured, defaulted and validated (R9-204)."""

from __future__ import annotations

import pytest
from persona_voice.agent.call_lifetime import (
    DEFAULT_CALLER_LEFT_GRACE_S,
    DEFAULT_CALLER_NEVER_JOINED_S,
    DEFAULT_MAX_CALL_S,
)
from persona_voice.config import VoiceConfig
from pydantic import ValidationError

_GRACE = "PERSONA_VOICE_CALLER_LEFT_GRACE_S"
_MAX = "PERSONA_VOICE_MAX_CALL_MINUTES"
_NEVER = "PERSONA_VOICE_CALLER_NEVER_JOINED_S"


def test_the_grace_window_defaults_to_sixty_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_GRACE, raising=False)
    assert VoiceConfig().caller_left_grace_s == 60.0
    assert DEFAULT_CALLER_LEFT_GRACE_S == 60.0


def test_the_never_joined_window_defaults_to_five_minutes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_NEVER, raising=False)
    assert VoiceConfig().caller_never_joined_s == 300.0
    assert DEFAULT_CALLER_NEVER_JOINED_S == 300.0


def test_the_time_limit_defaults_to_the_billing_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two hours, the R9-202 per call billing ceiling, so the two cannot disagree."""
    monkeypatch.delenv(_MAX, raising=False)
    monkeypatch.delenv("PERSONA_VOICE_MAX_BILLABLE_CALL_MINUTES", raising=False)
    config = VoiceConfig()
    assert config.max_call_minutes == 120
    assert config.max_call_minutes == config.max_billable_call_minutes
    assert config.max_call_minutes * 60 == DEFAULT_MAX_CALL_S


def test_the_env_vars_override_them(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_GRACE, "90")
    monkeypatch.setenv(_MAX, "45")
    monkeypatch.setenv(_NEVER, "120")
    config = VoiceConfig()
    assert config.caller_left_grace_s == 90.0
    assert config.max_call_minutes == 45
    assert config.caller_never_joined_s == 120.0


@pytest.mark.parametrize(
    ("name", "value"), [(_GRACE, "0"), (_MAX, "0"), (_MAX, "-5"), (_NEVER, "0")]
)
def test_a_non_positive_bound_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """Zero would end every call at once; the backstop cannot be switched off."""
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        VoiceConfig()
