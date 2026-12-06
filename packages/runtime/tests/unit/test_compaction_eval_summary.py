"""The compaction eval's per-budget summary maths and record round trip (R9-335)."""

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
    budget: int = 4096,
    success: bool = True,
    compactions: int = 0,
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
        budget=budget,
        effective_budget=budget,
        repeat=0,
        success=success,
        status="completed" if error_class is None else "error",
        steps=steps,
        compactions=compactions,
        frontier_input_tokens=frontier_in,
        frontier_output_tokens=50,
        compaction_input_tokens=compaction_in,
        compaction_output_tokens=compaction_out,
        cost_usd=cost,
        frontier_cost_usd=cost,
        compaction_cost_usd=0.0,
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
    def test_rates_means_and_totals_per_budget(self) -> None:
        records = [
            _record(budget=4096, success=True, compactions=4, cost=0.10, compaction_in=300),
            _record(budget=4096, success=False, compactions=6, cost=0.30, compaction_out=100),
            _record(budget=16384, success=True, compactions=0, cost=0.50, frontier_in=3000),
        ]
        low, high = summarise(records)

        assert (low.budget, low.runs, low.successes) == (4096, 2, 1)
        assert low.success_rate == pytest.approx(0.5)
        assert low.mean_compactions == pytest.approx(5.0)
        assert low.mean_cost_usd == pytest.approx(0.20)
        assert low.total_cost_usd == pytest.approx(0.40)
        assert low.mean_compaction_tokens == pytest.approx(200.0)  # (300 + 100) / 2

        assert (high.budget, high.runs, high.successes) == (16384, 1, 1)
        assert high.success_rate == pytest.approx(1.0)
        assert high.mean_frontier_input_tokens == pytest.approx(3000.0)

    def test_budgets_come_out_in_ascending_order(self) -> None:
        records = [_record(budget=b) for b in (16384, 4096, 8192)]
        assert [row.budget for row in summarise(records)] == [4096, 8192, 16384]

    def test_errors_are_counted(self) -> None:
        records = [_record(error_class="SpendCapExceededError", success=False), _record()]
        (row,) = summarise(records)
        assert row.errors == 1

    def test_no_records_no_rows(self) -> None:
        assert summarise([]) == []


class TestFormatting:
    def test_summary_table_has_one_row_per_budget(self) -> None:
        text = format_summary(summarise([_record(budget=4096), _record(budget=8192)]))
        rows = [line for line in text.splitlines() if line.startswith(("| 4096", "| 8192"))]
        assert len(rows) == 2
        assert "1/1 (100%)" in text

    def test_per_task_table(self) -> None:
        records = [
            _record(task_id="a", budget=4096, compactions=3),
            _record(task_id="a", budget=16384, success=False),
        ]
        text = format_per_task(records)
        assert "| a | 1/1 / 3.0 | 0/1 / 0.0 |" in text


class TestRoundTrip:
    def test_jsonl_round_trip(self, tmp_path: Path) -> None:
        records = [_record(task_id="a"), _record(task_id="b", budget=8192, compactions=2)]
        path = tmp_path / "results.jsonl"
        path.write_text("".join(r.to_json() + "\n" for r in records), encoding="utf-8")
        assert load_records(path) == records
