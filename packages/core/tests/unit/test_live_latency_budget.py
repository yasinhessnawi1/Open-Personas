"""How a live latency test holds a wall-clock budget (R9-327).

The K9 budget is the target everywhere. Only a run that declares itself a shared runner
(``PERSONA_LATENCY_SHARED_RUNNER=1``, set in ``ci.yml``) gates at a documented margin
above it, and it still reports every breach of the target. No other machine gets the
margin: an unset, empty or unexpected value is the strict reference gate.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests._latency_budget import (
    SHARED_RUNNER_ENV,
    SHARED_RUNNER_MARGIN,
    judge,
    nearest_rank_p95,
    on_shared_runner,
    write_step_summary,
)

if TYPE_CHECKING:
    from pathlib import Path


class TestNearestRankP95:
    def test_of_fifty_samples_it_is_the_48th_smallest(self) -> None:
        # ceil(0.95 * 50) = 48: index 47. The pre-R9-327 test took index 46 (the 47th),
        # one sample more lenient than the nearest-rank definition.
        samples = [float(i) for i in range(1, 51)]
        assert nearest_rank_p95(samples) == 48.0

    def test_the_input_order_does_not_matter(self) -> None:
        samples = [float(i) for i in range(50, 0, -1)]
        assert nearest_rank_p95(samples) == 48.0

    def test_of_twenty_samples_it_is_the_19th(self) -> None:
        assert nearest_rank_p95([float(i) for i in range(1, 21)]) == 19.0

    def test_one_sample_is_its_own_p95(self) -> None:
        assert nearest_rank_p95([7.0]) == 7.0

    def test_no_samples_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="at least one sample"):
            nearest_rank_p95([])


class TestOnSharedRunner:
    def test_only_the_explicit_opt_in_counts(self) -> None:
        assert on_shared_runner({SHARED_RUNNER_ENV: "1"}) is True

    @pytest.mark.parametrize("value", ["", "0", "true", "yes", " 1"])
    def test_anything_else_is_the_reference_machine(self, value: str) -> None:
        assert on_shared_runner({SHARED_RUNNER_ENV: value}) is False

    def test_the_generic_ci_flag_alone_does_not_loosen_the_gate(self) -> None:
        assert on_shared_runner({"CI": "true", "GITHUB_ACTIONS": "true"}) is False

    def test_unset_is_the_reference_machine(self) -> None:
        assert on_shared_runner({}) is False


class TestJudgeOnTheReferenceMachine:
    def test_the_gate_is_the_target_itself(self) -> None:
        verdict = judge(119.9, 120.0, shared_runner=False)
        assert verdict.gate_ms == 120.0
        assert verdict.passed is True
        assert verdict.over_target is False

    def test_reaching_the_target_fails(self) -> None:
        # The same strict ``p95 < budget`` the test asserted before R9-327.
        verdict = judge(120.0, 120.0, shared_runner=False)
        assert verdict.passed is False
        assert verdict.over_target is True


class TestJudgeOnASharedRunner:
    def test_the_gate_is_the_target_times_the_documented_margin(self) -> None:
        verdict = judge(100.0, 120.0, shared_runner=True)
        assert verdict.gate_ms == pytest.approx(120.0 * SHARED_RUNNER_MARGIN)
        assert verdict.target_ms == 120.0

    def test_the_measurement_that_failed_ci_passes_but_is_reported(self) -> None:
        # CI run 45316169850: voice top-12 p95 120.4 ms on ubuntu-latest.
        verdict = judge(120.4, 120.0, shared_runner=True)
        assert verdict.passed is True
        assert verdict.over_target is True

    def test_a_real_regression_past_the_margin_still_fails(self) -> None:
        verdict = judge(120.0 * SHARED_RUNNER_MARGIN, 120.0, shared_runner=True)
        assert verdict.passed is False

    def test_the_margin_is_modest(self) -> None:
        # A margin wide enough to swallow a doubling would stop guarding anything.
        assert 1.0 < SHARED_RUNNER_MARGIN < 2.0


class TestVerdictMessages:
    def test_a_strict_failure_names_the_target_and_the_reference_machine(self) -> None:
        text = judge(130.0, 120.0, shared_runner=False).describe("voice top-12")
        assert "voice top-12" in text
        assert "130.0ms" in text
        assert "120ms" in text
        assert "reference" in text

    def test_a_shared_runner_message_names_the_target_and_the_gate(self) -> None:
        text = judge(150.0, 120.0, shared_runner=True).describe("voice top-12")
        assert "150.0ms" in text
        assert "120ms" in text
        assert "180ms" in text
        assert "shared runner" in text

    def test_a_shared_runner_failure_names_the_gate_it_breached(self) -> None:
        text = judge(200.0, 120.0, shared_runner=True).describe("voice top-12")
        assert "breaches the 180ms shared-runner gate" in text
        assert "regression" in text

    @pytest.mark.parametrize("measured", [100.0, 150.0, 200.0])
    def test_messages_carry_no_newlines_so_an_annotation_stays_one_line(
        self, measured: float
    ) -> None:
        for shared in (True, False):
            assert "\n" not in judge(measured, 120.0, shared_runner=shared).describe("x")


class TestStepSummary:
    def test_appends_one_row_per_measurement(self, tmp_path: Path) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("earlier step output\n", encoding="utf-8")
        voice = judge(120.4, 120.0, shared_runner=True)
        chat = judge(300.0, 800.0, shared_runner=True)
        broken = judge(180.0, 120.0, shared_runner=True)  # exactly at the gate fails it
        write_step_summary(str(summary), "voice top-12", 100.4, voice)
        write_step_summary(str(summary), "chat top-20", 250.0, chat)
        write_step_summary(str(summary), "voice top-12", 170.0, broken)

        text = summary.read_text(encoding="utf-8")
        assert text.startswith("earlier step output\n")
        # One table: the header is written once, however many legs report into it.
        assert text.count("### Live latency budgets (shared runner)") == 1
        assert text.count("| leg | p50 ms | p95 ms |") == 1
        assert "| voice top-12 | 100.4 | 120.4 | 120 | 180 | over target |" in text
        assert "| chat top-20 | 250.0 | 300.0 | 800 | 1200 | within target |" in text
        assert "| voice top-12 | 170.0 | 180.0 | 120 | 180 | FAILED gate |" in text

    def test_no_summary_file_is_a_no_op(self) -> None:
        write_step_summary(None, "voice top-12", 1.0, judge(2.0, 120.0, shared_runner=True))
