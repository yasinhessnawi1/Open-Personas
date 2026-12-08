"""R9-317: the runtime factory makes no instant title call; the title tier config stays.

``RuntimeFactory.build_title`` was an unmetered mid-tier call the web route ran at
the end of every first turn, after the turn's charge. It duplicated the billed
``title_refresh`` job, whose first threshold (2) already fires on the first
exchange, so it is gone. ``PERSONA_API_TITLE_TIER`` still picks the tier that job
runs on (``worker_root``), so its config field is pinned here.
"""

from __future__ import annotations

import pytest
from persona_api.config import APIConfig
from persona_api.services.runtime_factory import RuntimeFactory


def test_the_factory_has_no_instant_title_builder() -> None:
    assert not hasattr(RuntimeFactory, "build_title")


class TestTitleTierConfigField:
    def test_default_is_mid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("PERSONA_API_TITLE_TIER", raising=False)
        assert APIConfig().title_tier == "mid"

    def test_env_var_is_respected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PERSONA_API_TITLE_TIER", "frontier")
        assert APIConfig().title_tier == "frontier"
