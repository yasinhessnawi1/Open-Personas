"""The compaction eval's per-arm summary maths and record round trip (R9-335)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tools.compaction_eval.summary import (
    CallRecord,
    RunRecord,
    format_per_task,
    format_summary,
    load_records,
    summarise,
)

if TYPE_CHECKING:
    from pathlib import Path


def _record(
    *,
    task_id: str = "t1",
    arm: str = "4096",
    budget: int = 4096,
    prune_ceiling: int = 12_000,
    success: bool = True,
    answer_marker: bool = True,
    compactions: int = 0,
    prunes: int = 0,
    steps: int = 8,
    cost: float = 0.1,
    frontier_in: int = 1000,
    compaction_in: int = 0,
    compaction_out: int = 0,
    error_class: str | None = None,
) -> RunRecord:
    return RunRecord(
        mode="fake",
        task_id=task_id,
        arm=arm,
        budget=budget,
        effective_budget=budget,
        prune_ceiling=prune_ceiling,
        repeat=0,
        success=success,
        answer_marker=answer_marker,
        status="completed" if error_class is None else "error",
        steps=steps,
        compactions=compactions,
        prunes=prunes,
        floor_tokens=1457,
        frontier_input_tokens=frontier_in,
        frontier_output_tokens=50,
        compaction_input_tokens=compaction_in,
        compaction_output_tokens=compaction_out,
        cost_usd=cost,
        frontier_cost_usd=cost,
        compaction_cost_usd=0.0,
        unattributed_cost_usd=0.0,
        reported_cost_usd=0.0,
        leaf_calls=1,
        failed_leaf_calls=0,
        conservative_calls=0,
        wall_time_s=0.5,
        expected="42",
        answer="ANSWER: 42",
        error_class=error_class,
        calls=(
            CallRecord(
                call="step",
                tier="frontier",
                step=0,
                prompt_tokens=frontier_in,
                completion_tokens=50,
                reported_cost_usd=None,
                cost_usd=cost,
                basis="estimate_static",
            ),
        ),
    )


class TestSummarise:
    def test_rates_means_and_totals_per_arm(self) -> None:
        records = [
            _record(success=True, compactions=4, prunes=2, cost=0.10, compaction_in=300),
            _record(success=False, compactions=6, cost=0.30, compaction_out=100),
            _record(arm="16384:noprune", budget=16384, prune_ceiling=0, cost=0.5, frontier_in=3000),
        ]
        low, high = summarise(records)

        assert (low.arm, low.budget, low.runs, low.successes) == ("4096", 4096, 2, 1)
        assert low.success_rate == pytest.approx(0.5)
        assert low.mean_compactions == pytest.approx(5.0)
        assert low.mean_prunes == pytest.approx(1.0)
        assert low.mean_cost_usd == pytest.approx(0.20)
        assert low.total_cost_usd == pytest.approx(0.40)
        assert low.mean_compaction_tokens == pytest.approx(200.0)  # (300 + 100) / 2

        assert (high.arm, high.prune_ceiling, high.runs) == ("16384:noprune", 0, 1)
        assert high.mean_frontier_input_tokens == pytest.approx(3000.0)

    def test_arms_keep_the_order_they_ran_in(self) -> None:
        records = [_record(arm=a) for a in ("16384", "4096", "16384:noprune", "4096")]
        assert [row.arm for row in summarise(records)] == ["16384", "4096", "16384:noprune"]

    def test_errors_and_missing_answer_markers_are_counted(self) -> None:
        records = [
            _record(error_class="SpendCapExceededError", success=False),
            _record(success=False, answer_marker=False),
            _record(),
        ]
        (row,) = summarise(records)
        assert row.errors == 1
        assert row.no_marker == 1
        assert row.successes == 1

    def test_no_records_no_rows(self) -> None:
        assert summarise([]) == []


class TestFormatting:
    def test_summary_table_has_one_row_per_arm(self) -> None:
        text = format_summary(summarise([_record(arm="4096"), _record(arm="8192", budget=8192)]))
        rows = [line for line in text.splitlines() if line.startswith(("| 4096", "| 8192"))]
        assert len(rows) == 2
        assert "1/1 (100%)" in text

    def test_per_task_table(self) -> None:
        records = [
            _record(task_id="a", compactions=3, prunes=1),
            _record(task_id="a", arm="16384", budget=16384, success=False),
        ]
        assert "| a | 1/1 / 3.0 / 1.0 | 0/1 / 0.0 / 0.0 |" in format_per_task(records)


class TestRoundTrip:
    def test_jsonl_round_trip(self, tmp_path: Path) -> None:
        records = [_record(task_id="a"), _record(task_id="b", arm="8192", compactions=2)]
        path = tmp_path / "results.jsonl"
        path.write_text("".join(r.to_json() + "\n" for r in records), encoding="utf-8")
        assert load_records(path) == records
