"""What the process remembers about renewals must not reach the next test."""

from __future__ import annotations

import pytest
from persona_api.mcp.oauth import service


@pytest.fixture(autouse=True)
def _no_earlier_renewals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "_under_way", {})
    monkeypatch.setattr(service, "_paused_until", {})
