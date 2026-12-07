"""The composed agentic loop gets the shared metadata chain and the budget knob (R9-314).

The runtime suite proves the loop compacts against whatever window its metadata source
reports. What it cannot see is that the api hands the loop the RIGHT source: the
factory's shared chain, the one the turn pricer reads (static tables plus the OpenRouter
catalog when a key is configured). Without that wiring a hosted run would fall back to
the static tables and miss every catalog-only model, so this builds the loop through
``RuntimeFactory.build_agentic_loop`` and checks what it holds.

The budget knob, ``PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS``, is an optional absolute
override since R9-335: unset, the loop sizes the budget from the model window (compaction
at 40% of it); set, the loop uses min(knob, usable window). An env file that still says
4096 must keep meaning 4,096.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from persona_api.config import APIConfig
from persona_api.services.runtime_factory import RuntimeFactory
from pydantic import ValidationError
from test_runtime_factory_context_cost_ceiling import _loop_from  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from persona_runtime.agentic.loop import AgenticLoop


def _source(loop: AgenticLoop) -> object:
    return loop._metadata_source  # noqa: SLF001 (the wiring IS the assertion)


@pytest.mark.asyncio
async def test_the_agentic_loop_reads_windows_from_the_factory_metadata_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[RuntimeFactory] = []
    original = RuntimeFactory.build_agentic_loop

    async def _capture(self: RuntimeFactory, *args: object, **kwargs: object) -> AgenticLoop:
        seen.append(self)
        return await original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(RuntimeFactory, "build_agentic_loop", _capture)
    loop = await _loop_from(None, monkeypatch)

    (factory,) = seen
    assert _source(loop) is factory.metadata_resolver


def _budget(loop: AgenticLoop) -> int:
    return loop._compaction_budget_tokens  # noqa: SLF001 (the wiring IS the assertion)


@pytest.mark.asyncio
async def test_without_a_config_the_loop_sizes_the_budget_from_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No override: the loop holds ``None`` and compacts at 40% of the model window."""
    loop = await _loop_from(None, monkeypatch)

    assert _budget(loop) is None


@pytest.mark.asyncio
async def test_an_unset_setting_reaches_the_loop_as_window_relative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS", raising=False)
    loop = await _loop_from(APIConfig(), monkeypatch)

    assert _budget(loop) is None


@pytest.mark.asyncio
async def test_the_configured_budget_reaches_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS", "50000")
    loop = await _loop_from(APIConfig(), monkeypatch)

    assert _budget(loop) == 50_000


@pytest.mark.asyncio
async def test_an_env_file_that_still_says_4096_keeps_4096(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old default, written out explicitly, is now an override that means what it says."""
    monkeypatch.setenv("PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS", "4096")
    config = APIConfig()
    loop = await _loop_from(config, monkeypatch)

    assert config.agentic_compaction_budget_tokens == 4096
    assert _budget(loop) == 4096


def test_the_default_setting_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS", raising=False)
    assert APIConfig().agentic_compaction_budget_tokens is None


@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_budget_that_is_not_positive_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS", value)
    with pytest.raises(ValidationError):
        APIConfig()
