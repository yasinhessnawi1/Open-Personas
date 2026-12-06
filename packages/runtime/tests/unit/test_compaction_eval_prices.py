"""Tier prices and run estimates in the compaction eval (R9-335, review M6)."""

from __future__ import annotations

import pytest
from persona.backends import BackendConfig
from persona.backends.multi_model import MultiModelChatBackend
from persona.skills import count_tokens
from persona_runtime.tier import TierConfig, TierRegistry

from tools.compaction_eval.fake_backends import FakeAgentBackend, FakeSummariserBackend
from tools.compaction_eval.prices import estimate_from_records, estimate_run_usd, tier_prices
from tools.compaction_eval.spend import (
    CONSERVATIVE_INPUT_USD_PER_MTOK,
    CONSERVATIVE_OUTPUT_USD_PER_MTOK,
)
from tools.compaction_eval.tasks import EvalTask, all_tasks

_SONNET = ("anthropic", "claude-sonnet-4-6")  # $3 / $15 per Mtok
_HAIKU = ("anthropic", "claude-haiku-4-5")  # $1 / $5 per Mtok


def _task() -> EvalTask:
    return all_tasks(("ledger_sum_07",))[0]


def _registry(frontier: object, small: object) -> TierRegistry:
    def config(name: str, backend: object) -> TierConfig:
        return TierConfig(
            name=name,
            backend_config=BackendConfig(provider="anthropic", model="m", api_key=None),
            preconstructed_backend=backend,  # type: ignore[arg-type]
        )

    return TierRegistry({"frontier": config("frontier", frontier), "small": config("small", small)})


def test_a_tier_is_priced_at_its_dearest_member_with_the_unit_conversion() -> None:
    task = _task()
    chain = MultiModelChatBackend(
        [FakeAgentBackend(task, identity=_HAIKU), FakeAgentBackend(task, identity=_SONNET)]
    )
    frontier, small = tier_prices(_registry(chain, FakeSummariserBackend(identity=_HAIKU)), None)
    assert frontier.fully_priced
    # cents per 1k tokens * 10 = USD per million tokens: haiku 0.10 -> 1.0, sonnet 0.30 -> 3.0
    assert [m.input_usd_per_mtok for m in frontier.members] == [
        pytest.approx(1.0),
        pytest.approx(3.0),
    ]
    assert frontier.input_usd_per_mtok == pytest.approx(3.0)
    assert frontier.output_usd_per_mtok == pytest.approx(15.0)
    assert small.input_usd_per_mtok == pytest.approx(1.0)
    assert small.output_usd_per_mtok == pytest.approx(5.0)
    assert frontier.cost_usd(1_000_000, 1_000_000) == pytest.approx(18.0)


def test_an_unknown_member_makes_the_tier_conservative() -> None:
    task = _task()
    chain = MultiModelChatBackend(
        [
            FakeAgentBackend(task, identity=_SONNET),
            FakeAgentBackend(task, identity=("anthropic", "model-without-a-price")),
        ]
    )
    frontier, _small = tier_prices(_registry(chain, FakeSummariserBackend()), None)
    assert not frontier.fully_priced
    assert frontier.members[1].input_usd_per_mtok is None
    assert frontier.input_usd_per_mtok == CONSERVATIVE_INPUT_USD_PER_MTOK
    assert frontier.output_usd_per_mtok == CONSERVATIVE_OUTPUT_USD_PER_MTOK


def test_the_run_estimate_assumes_every_step_and_the_summary() -> None:
    task = _task()
    frontier, small = tier_prices(
        _registry(FakeAgentBackend(task, identity=_SONNET), FakeSummariserBackend()), None
    )
    estimate = estimate_run_usd(
        task,
        4096,
        prune_ceiling=12_000,
        max_steps=20,
        frontier=frontier,
        small=small,
        fixed_tokens=2_140,
    )
    calls = 21  # max_steps + the step-cap summary
    record = max(count_tokens(text) for text in task.records.values())
    step_input = 12_000 + 2 * record + 2_140
    expected = (
        frontier.cost_usd(calls * step_input, calls * 800)
        + small.cost_usd(calls * 4096, calls * 600)
    ) * 1.25
    assert estimate == pytest.approx(expected)
    longer = estimate_run_usd(
        task,
        4096,
        prune_ceiling=12_000,
        max_steps=41,
        frontier=frontier,
        small=small,
        fixed_tokens=2_140,
    )
    assert longer == pytest.approx(estimate * 2)


def test_estimates_from_records_group_by_arm() -> None:
    from test_compaction_eval_summary import _record  # type: ignore[import-not-found]

    task = _task()
    frontier, small = tier_prices(
        _registry(FakeAgentBackend(task, identity=_SONNET), FakeSummariserBackend()), None
    )
    records = [_record(arm="4096"), _record(arm="4096"), _record(arm="16384:noprune")]
    totals = estimate_from_records(records, frontier, small)
    one = frontier.cost_usd(1000, 50)
    assert totals == {"4096": pytest.approx(2 * one), "16384:noprune": pytest.approx(one)}
