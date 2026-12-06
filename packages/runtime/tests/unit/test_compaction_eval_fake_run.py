"""The compaction eval end to end in fake mode (R9-335).

Drives the REAL agentic loop over a long fixture task with the deterministic fakes at two
budgets, and checks what the eval exists to measure: the small budget compacts more often
and sends less frontier input per run. Also runs the command line in fake mode and checks
the paid mode cannot start without a spend cap. Nothing here can reach a provider.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from tools.compaction_eval.cli import fake_registry, main, parse_args
from tools.compaction_eval.harness import EvalConfig, effective_budget, run_task
from tools.compaction_eval.tasks import all_tasks

if TYPE_CHECKING:
    from pathlib import Path


def _config() -> EvalConfig:
    return EvalConfig(
        mode="fake", budgets=(4096, 16384), repeats=1, max_steps=30, prune_ceiling=12_000
    )


@pytest.mark.asyncio
async def test_a_small_budget_compacts_more_than_a_large_one() -> None:
    (task,) = all_tasks(("seal_first_last_19",))
    small = await run_task(
        task,
        fake_registry(task),
        budget=4096,
        repeat=0,
        config=_config(),
        metadata_source=None,
        guard=None,
    )
    large = await run_task(
        task,
        fake_registry(task),
        budget=16384,
        repeat=0,
        config=_config(),
        metadata_source=None,
        guard=None,
    )

    assert small.status == large.status == "completed"
    assert small.steps == large.steps == task.hops + 1
    assert small.compactions > large.compactions
    assert small.compaction_input_tokens > 0
    # Compaction keeps each step's context small, so the frontier input per run falls.
    assert small.frontier_input_tokens < large.frontier_input_tokens
    # Every call was priced by the app's path (the fakes are in the static tables).
    assert all(call.basis == "estimate_static" for call in small.calls + large.calls)
    assert small.cost_usd == pytest.approx(sum(c.cost_usd for c in small.calls))
    assert small.compactions == sum(1 for c in small.calls if c.call == "compaction")


def test_the_fakes_never_clamp_a_budget() -> None:
    (task,) = all_tasks(("ledger_sum_07",))
    registry = fake_registry(task)
    for budget in (4096, 8192, 16384):
        assert effective_budget(registry, budget, None) == budget


def test_fake_mode_command_line_writes_results(tmp_path: Path) -> None:
    out = tmp_path / "run"
    code = main(
        ["--fake", "--tasks", "ledger_sum_07", "--budgets", "4096,16384", "--out", str(out)]
    )

    assert code == 0
    lines = (out / "results.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]
    assert [(r["task_id"], r["budget"]) for r in rows] == [
        ("ledger_sum_07", 4096),
        ("ledger_sum_07", 16384),
    ]
    assert rows[0]["compactions"] > rows[1]["compactions"]
    assert all("provider" not in call and "model" not in call for r in rows for call in r["calls"])
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "| 4096 |" in summary
    assert "| 16384 |" in summary


def test_fake_mode_stops_at_the_spend_cap(tmp_path: Path) -> None:
    out = tmp_path / "capped"
    code = main(["--fake", "--tasks", "ledger_sum_07", "--max-usd", "0.01", "--out", str(out)])
    assert code == 3
    assert (out / "summary.md").exists()


def test_real_mode_requires_a_spend_cap() -> None:
    with pytest.raises(SystemExit) as raised:
        parse_args(["--real"])
    assert raised.value.code == 2


def test_modes_are_exclusive_and_one_is_required() -> None:
    with pytest.raises(SystemExit):
        parse_args(["--fake", "--real", "--max-usd", "5"])
    with pytest.raises(SystemExit):
        parse_args([])


@pytest.mark.parametrize("value", ["0", "-3", "inf", "nan"])
def test_the_cap_must_be_positive(value: str) -> None:
    with pytest.raises(SystemExit):
        parse_args(["--real", "--max-usd", value])
