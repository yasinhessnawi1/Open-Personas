"""The compaction eval's pricing and hard spend cap (R9-335).

The cap is what stands between the paid run and an unbounded bill, so its duties are
pinned one by one: it trips at 90% of ``--max-usd``, it refuses a run before it starts,
it stops a run mid-way (also when the call that passes it is the step-cap summary) and
the matrix with it, and it counts the higher of the reported actual and the table
estimate, or a conservative rate when there is no usable estimate. Every test runs
against the deterministic fakes; nothing here can reach a provider.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from persona.backends.types import BackendAttempt, TokenUsage
from persona_runtime.agentic.run import StepUsage

from tools.compaction_eval import spend
from tools.compaction_eval.cli import fake_registry
from tools.compaction_eval.harness import Arm, EvalConfig, run_matrix, run_task
from tools.compaction_eval.metering import LeafMeter, wrap_registry
from tools.compaction_eval.spend import (
    CONSERVATIVE_INPUT_USD_PER_MTOK,
    CONSERVATIVE_OUTPUT_USD_PER_MTOK,
    TRIP_FRACTION,
    SpendCapExceededError,
    SpendCapRefusedError,
    SpendGuard,
    conservative_cost_usd,
    guard_price,
    price_usage,
)
from tools.compaction_eval.tasks import all_tasks

if TYPE_CHECKING:
    from tools.compaction_eval.summary import RunRecord

_SONNET = ("anthropic", "claude-sonnet-4-6")  # $3 / $15 per Mtok in the static table
_SONNET_COST = (1000 * 3 + 100 * 15) / 1_000_000


def _price(
    *, model: str = _SONNET[1], provider: str = _SONNET[0], reported: float | None = None
) -> spend.PricedCall:
    return guard_price(
        provider=provider,
        model=model,
        prompt_tokens=1000,
        completion_tokens=100,
        reported_usd=reported,
        source=None,
        label="step",
    )


class TestSpendGuard:
    def test_trips_at_ninety_percent_of_the_cap(self) -> None:
        guard = SpendGuard(10.0)
        assert guard.limit_usd == pytest.approx(10.0 * TRIP_FRACTION)
        guard.add(8.9)
        assert not guard.tripped
        guard.add(0.2)  # 9.1 > 9.0
        assert guard.tripped
        with pytest.raises(SpendCapExceededError):
            guard.check_open()

    def test_refuses_a_run_whose_estimate_would_pass_the_limit(self) -> None:
        guard = SpendGuard(1.0)
        with pytest.raises(SpendCapRefusedError, match="would pass the limit"):
            guard.check_can_start(0.95)  # under the cap, over 90% of it

    def test_reserve_is_the_dearest_run_so_far(self) -> None:
        guard = SpendGuard(1.0)
        guard.check_can_start(0.1)
        guard.begin_run()
        guard.add(0.5)
        assert guard.end_run() == pytest.approx(0.5)
        with pytest.raises(SpendCapRefusedError):
            guard.check_can_start(0.01)  # 0.5 + 0.5 > 0.9

    def test_allows_a_run_that_fits(self) -> None:
        guard = SpendGuard(1.0)
        guard.begin_run()
        guard.add(0.3)
        guard.end_run()
        guard.check_can_start(0.3)  # 0.3 + 0.3 <= 0.9

    def test_record_raises_once_tripped_and_keeps_the_call(self) -> None:
        guard = SpendGuard(1.0)
        guard.record(0.8)
        with pytest.raises(SpendCapExceededError):
            guard.record(0.2)
        assert guard.cumulative_usd == pytest.approx(1.0)
        with pytest.raises(SpendCapRefusedError, match="already passed"):
            guard.check_can_start(0.0)

    @pytest.mark.parametrize("cap", [0.0, -1.0, float("inf"), float("nan")])
    def test_rejects_a_cap_that_is_not_a_positive_number(self, cap: float) -> None:
        with pytest.raises(ValueError, match="positive"):
            SpendGuard(cap)

    def test_rejects_a_negative_cost(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            SpendGuard(1.0).add(-0.01)


class TestGuardPrice:
    def test_estimate_when_nothing_is_reported(self) -> None:
        priced = _price()
        assert priced.basis == "estimate_static"
        assert priced.cost_usd == pytest.approx(_SONNET_COST)

    def test_a_near_zero_actual_does_not_undercount(self) -> None:
        # Bring-your-own-key routes report an actual of about 0; the estimate wins.
        priced = _price(reported=0.0000001)
        assert priced.cost_usd == pytest.approx(_SONNET_COST)
        assert priced.reported_usd == pytest.approx(0.0000001)

    def test_a_higher_actual_wins(self) -> None:
        priced = _price(reported=1.0)
        assert priced.basis == "actual"
        assert priced.cost_usd == pytest.approx(1.0)

    def test_an_unpriced_model_is_conservative_and_never_named(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        priced = _price(model="model-no-table-knows")
        expected = (
            1000 * CONSERVATIVE_INPUT_USD_PER_MTOK + 100 * CONSERVATIVE_OUTPUT_USD_PER_MTOK
        ) / 1_000_000
        assert priced.conservative
        assert priced.cost_usd == pytest.approx(expected)
        assert priced.cost_usd == pytest.approx(conservative_cost_usd(1000, 100))
        warning = capsys.readouterr().err
        assert "no usable price" in warning
        assert "model-no-table-knows" not in warning

    def test_a_zero_price_for_a_paid_slot_is_conservative(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(spend, "compute_turn_cost", lambda **_kw: (0.0, "estimate_catalog"))
        assert _price(model="vendor/paid-model").conservative
        free = _price(model="vendor/some-model:free")
        assert free.cost_usd == 0.0
        assert free.basis == "estimate_catalog"

    def test_a_pricing_failure_falls_back_to_conservative(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def broken(**_kw: object) -> tuple[float, str]:
            msg = "lookup exploded on vendor/secret-model"
            raise RuntimeError(msg)

        monkeypatch.setattr(spend, "compute_turn_cost", broken)
        priced = _price()
        assert priced.conservative
        err = capsys.readouterr().err
        assert "RuntimeError" in err
        assert "secret-model" not in err

    def test_price_usage_adds_failed_tries(self) -> None:
        wasted = BackendAttempt(
            index=0,
            provider="anthropic",
            model="claude-haiku-4-5",  # $1 / $5
            error_class="EmptyCompletionError",
            usage=TokenUsage(prompt_tokens=1000, completion_tokens=0, total_tokens=1000),
        )
        usage = StepUsage(
            step=0,
            provider=_SONNET[0],
            model=_SONNET[1],
            prompt_tokens=1000,
            completion_tokens=100,
            failed_tries=(wasted,),
        )
        priced = price_usage(usage, source=None)
        assert priced.cost_usd == pytest.approx(_SONNET_COST + 1000 / 1_000_000)


def _config(arms: tuple[Arm, ...] = (Arm("4096", 4096),), max_steps: int = 20) -> EvalConfig:
    return EvalConfig(mode="fake", arms=arms, repeats=1, max_steps=max_steps, prune_ceiling=12_000)


class TestCapInTheMatrix:
    @pytest.mark.asyncio
    async def test_refuses_before_the_first_run(self) -> None:
        seen: list[RunRecord] = []
        with pytest.raises(SpendCapRefusedError):
            await run_matrix(
                all_tasks(("ledger_sum_07",)),
                _config(),
                registry_for=fake_registry,
                metadata_source=None,
                guard=SpendGuard(0.01),
                estimate_run_usd=lambda _task, _arm: 0.05,
                on_record=seen.append,
            )
        assert seen == []

    @pytest.mark.asyncio
    async def test_aborts_mid_run_and_stops_the_matrix(self) -> None:
        guard = SpendGuard(0.02)
        seen: list[RunRecord] = []
        with pytest.raises(SpendCapExceededError):
            await run_matrix(
                all_tasks(("ledger_sum_07",)),
                _config((Arm("4096", 4096), Arm("16384", 16384))),
                registry_for=fake_registry,
                metadata_source=None,
                guard=guard,
                estimate_run_usd=lambda _task, _arm: 0.0,
                on_record=seen.append,
            )
        (record,) = seen  # the second arm never started
        assert record.error_class == "SpendCapExceededError"
        assert record.status == "error"
        assert not record.success
        assert record.steps < 8
        assert guard.tripped
        assert record.cost_usd == pytest.approx(guard.cumulative_usd)
        assert record.cost_usd > guard.limit_usd

    @pytest.mark.asyncio
    async def test_a_trip_on_the_step_cap_summary_still_stops_the_matrix(self) -> None:
        (task,) = all_tasks(("ledger_sum_07",))
        config = _config((Arm("4096", 4096), Arm("8192", 8192)), max_steps=3)
        # A dry run (no guard) gives the exact call costs; the limit is then placed so
        # that only the LAST call, the step-cap summary, passes it.
        meter = LeafMeter(guard=None, source=None)
        dry = await run_task(
            task,
            wrap_registry(fake_registry(task), meter),
            arm=config.arms[0],
            repeat=0,
            config=config,
            metadata_source=None,
            meter=meter,
            guard=None,
        )
        assert dry.status == "max_steps_reached"
        assert dry.calls[-1].call == "summary"
        last = meter.calls[-1].cost_usd
        cap = (dry.cost_usd - last / 2) / TRIP_FRACTION

        guard = SpendGuard(cap)
        seen: list[RunRecord] = []
        with pytest.raises(SpendCapExceededError):
            await run_matrix(
                [task],
                config,
                registry_for=fake_registry,
                metadata_source=None,
                guard=guard,
                estimate_run_usd=lambda _task, _arm: 0.0,
                on_record=seen.append,
            )
        (record,) = seen
        assert record.status == "max_steps_reached"  # the summary itself was kept
        assert guard.tripped
