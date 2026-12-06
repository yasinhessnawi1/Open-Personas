"""The compaction eval's pricing and hard spend cap (R9-335).

The cap is what stands between the paid run and an unbounded bill, so each of its three
duties is pinned: it refuses a run before it starts, it stops a run mid-way once a call
passes the cap (and the matrix stops with it), and a call nobody can price is counted
high, never at zero. Every test runs against the deterministic fakes; nothing here can
reach a provider.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from persona_runtime.agentic.run import StepUsage

from tools.compaction_eval.cli import fake_registry
from tools.compaction_eval.harness import EvalConfig, run_matrix
from tools.compaction_eval.spend import (
    CONSERVATIVE_INPUT_USD_PER_MTOK,
    CONSERVATIVE_OUTPUT_USD_PER_MTOK,
    SpendCapExceededError,
    SpendCapRefusedError,
    SpendGuard,
    conservative_cost_usd,
    price_usage,
)
from tools.compaction_eval.tasks import all_tasks

if TYPE_CHECKING:
    from tools.compaction_eval.summary import RunRecord


def _usage(
    *, provider: str, model: str, prompt: int, completion: int, cost: float | None = None
) -> StepUsage:
    return StepUsage(
        step=0,
        provider=provider,
        model=model,
        prompt_tokens=prompt,
        completion_tokens=completion,
        cost_usd=cost,
    )


class TestSpendGuard:
    def test_refuses_a_run_whose_estimate_would_pass_the_cap(self) -> None:
        guard = SpendGuard(1.0)
        with pytest.raises(SpendCapRefusedError, match="would exceed the cap"):
            guard.check_can_start(1.5)

    def test_reserve_is_the_dearest_run_so_far(self) -> None:
        guard = SpendGuard(1.0)
        guard.check_can_start(0.1)
        guard.begin_run()
        guard.record(0.6)
        assert guard.end_run() == pytest.approx(0.6)
        # 0.6 spent + 0.6 reserve (the dearest run) > 1.0, though the estimate is tiny.
        with pytest.raises(SpendCapRefusedError):
            guard.check_can_start(0.01)

    def test_allows_a_run_that_fits(self) -> None:
        guard = SpendGuard(1.0)
        guard.check_can_start(0.4)
        guard.begin_run()
        guard.record(0.3)
        guard.end_run()
        guard.check_can_start(0.3)  # 0.3 + max(0.3, 0.3) = 0.6 <= 1.0

    def test_record_raises_once_the_cap_is_passed(self) -> None:
        guard = SpendGuard(1.0)
        guard.begin_run()
        guard.record(0.9)
        with pytest.raises(SpendCapExceededError):
            guard.record(0.2)
        assert guard.tripped
        assert guard.cumulative_usd == pytest.approx(1.1)  # the call that passed is counted
        with pytest.raises(SpendCapRefusedError, match="already passed"):
            guard.check_can_start(0.0)

    @pytest.mark.parametrize("cap", [0.0, -1.0, float("inf"), float("nan")])
    def test_rejects_a_cap_that_is_not_a_positive_number(self, cap: float) -> None:
        with pytest.raises(ValueError, match="positive"):
            SpendGuard(cap)

    def test_rejects_a_negative_cost(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            SpendGuard(1.0).record(-0.01)


class TestPriceUsage:
    def test_a_statically_priced_model_uses_the_app_estimate(self) -> None:
        # claude-sonnet-4-6 is $3 / $15 per Mtok in the static table.
        usage = _usage(provider="anthropic", model="claude-sonnet-4-6", prompt=1000, completion=100)
        priced = price_usage(usage, source=None)
        assert priced.basis == "estimate_static"
        assert priced.cost_usd == pytest.approx((1000 * 3 + 100 * 15) / 1_000_000)

    def test_an_openrouter_actual_wins(self) -> None:
        usage = _usage(
            provider="openrouter", model="vendor/some-model", prompt=1000, completion=100, cost=0.02
        )
        priced = price_usage(usage, source=None)
        assert priced.basis == "actual_openrouter"
        assert priced.cost_usd == pytest.approx(0.02)

    def test_an_unpriced_call_is_counted_conservatively_with_a_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        usage = _usage(
            provider="anthropic", model="model-no-table-knows", prompt=2000, completion=500
        )
        priced = price_usage(usage, source=None)
        assert priced.conservative
        expected = (
            2000 * CONSERVATIVE_INPUT_USD_PER_MTOK + 500 * CONSERVATIVE_OUTPUT_USD_PER_MTOK
        ) / 1_000_000
        assert priced.cost_usd == pytest.approx(expected)
        assert priced.cost_usd == pytest.approx(conservative_cost_usd(2000, 500))
        warning = capsys.readouterr().err
        assert "no price" in warning
        assert "model-no-table-knows" not in warning  # a configured value is never printed


def _config(budgets: tuple[int, ...] = (4096,)) -> EvalConfig:
    return EvalConfig(mode="fake", budgets=budgets, repeats=1, max_steps=30, prune_ceiling=12_000)


class TestCapInTheMatrix:
    @pytest.mark.asyncio
    async def test_refuses_before_the_first_run(self) -> None:
        tasks = all_tasks(("ledger_sum_07",))
        seen: list[RunRecord] = []
        with pytest.raises(SpendCapRefusedError):
            await run_matrix(
                tasks,
                _config(),
                registry_for=fake_registry,
                metadata_source=None,
                guard=SpendGuard(0.01),
                estimate_run_usd=lambda _task, _budget: 0.05,
                on_record=seen.append,
            )
        assert seen == []  # nothing ran, nothing was spent

    @pytest.mark.asyncio
    async def test_aborts_mid_run_and_stops_the_matrix(self) -> None:
        # One run of this task costs about $0.07 at the fakes' static prices; the cap is
        # passed a few steps in, and the second budget must never start.
        tasks = all_tasks(("ledger_sum_07",))
        guard = SpendGuard(0.02)
        seen: list[RunRecord] = []
        with pytest.raises(SpendCapExceededError):
            await run_matrix(
                tasks,
                _config((4096, 16384)),
                registry_for=fake_registry,
                metadata_source=None,
                guard=guard,
                estimate_run_usd=lambda _task, _budget: 0.0,
                on_record=seen.append,
            )
        assert len(seen) == 1
        (record,) = seen
        assert record.error_class == "SpendCapExceededError"
        assert record.status == "error"
        assert not record.success
        assert record.steps < 8  # stopped before the chain's end
        assert guard.tripped
        assert record.cost_usd == pytest.approx(guard.cumulative_usd)
        assert record.cost_usd > 0.02
