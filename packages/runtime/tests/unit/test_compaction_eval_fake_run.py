"""The compaction eval end to end in fake mode (R9-335).

Drives the REAL agentic loop over fixture tasks with the deterministic fakes, and checks
what the eval exists to measure (a small budget compacts more and sends less frontier
input; the pruner shows up as prune events), how a run's success and costs are recorded,
and how the command line behaves: arms, the error stop, the cap, and the log switch that
must never outlive a call. Nothing here can reach a provider.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona_runtime.agentic.run import Run, RunStatus

from tools.compaction_eval import cli
from tools.compaction_eval.cli import fake_registry, main, parse_args
from tools.compaction_eval.composition import effective_budget
from tools.compaction_eval.fake_backends import FakeAgentBackend
from tools.compaction_eval.harness import (
    Arm,
    EvalConfig,
    RunErroredError,
    _record,
    _RunContext,
    _tier_of,
    parse_arms,
    run_matrix,
    run_task,
)
from tools.compaction_eval.metering import LeafMeter, wrap_registry
from tools.compaction_eval.tasks import EvalTask, all_tasks

if TYPE_CHECKING:
    from pathlib import Path

    from persona_runtime.tier import TierRegistry

    from tools.compaction_eval.summary import RunRecord

_FIXED = ["--floor-tokens", "0", "--schema-tokens", "0"]  # skip the measurement: speed


def _config(*arms: Arm, max_steps: int = 20) -> EvalConfig:
    return EvalConfig(mode="fake", arms=arms, repeats=1, max_steps=max_steps, prune_ceiling=12_000)


async def _run(task: EvalTask, arm: Arm, config: EvalConfig) -> RunRecord:
    meter = LeafMeter(guard=None, source=None)
    return await run_task(
        task,
        wrap_registry(fake_registry(task), meter),
        arm=arm,
        repeat=0,
        config=config,
        metadata_source=None,
        meter=meter,
        guard=None,
    )


@pytest.mark.asyncio
async def test_a_small_budget_compacts_more_than_a_large_one() -> None:
    (task,) = all_tasks(("seal_first_last_16",))
    small_arm, large_arm = Arm("4096", 4096), Arm("16384", 16384)
    config = _config(small_arm, large_arm)
    small = await _run(task, small_arm, config)
    large = await _run(task, large_arm, config)

    assert small.status == large.status == "completed"
    assert small.steps == large.steps == task.hops + 1
    assert small.compactions > large.compactions
    assert small.compaction_input_tokens > 0
    assert small.frontier_input_tokens < large.frontier_input_tokens
    assert large.prunes > 0  # 16384 compacts at 13,107: the 12,000 pruner fires first
    assert small.prunes == 0


@pytest.mark.asyncio
async def test_costs_are_summed_by_tier_and_metered_at_the_leaf() -> None:
    (task,) = all_tasks(("ledger_sum_07",))
    arm = Arm("4096", 4096)
    record = await _run(task, arm, _config(arm, max_steps=4))  # ends on the step-cap summary

    frontier = [c for c in record.calls if c.tier == "frontier"]
    small = [c for c in record.calls if c.tier == "small"]
    assert {c.call for c in frontier} == {"step", "summary"}
    assert {c.call for c in small} == {"compaction"}
    assert record.frontier_cost_usd == pytest.approx(sum(c.cost_usd for c in frontier))
    assert record.compaction_cost_usd == pytest.approx(sum(c.cost_usd for c in small))
    assert record.frontier_input_tokens == sum(c.prompt_tokens for c in frontier)
    assert record.compaction_input_tokens == sum(c.prompt_tokens for c in small)
    assert record.leaf_calls == len(record.calls)  # no fallback in the fakes
    assert record.cost_usd == pytest.approx(record.frontier_cost_usd + record.compaction_cost_usd)
    assert record.unattributed_cost_usd == pytest.approx(0.0, abs=1e-9)
    assert record.compactions == len(small)


def test_tier_labels() -> None:
    assert _tier_of("step") == "frontier"
    assert _tier_of("summary") == "frontier"  # the step-cap summary runs on frontier
    assert _tier_of("compaction") == "small"


class TestSuccessGate:
    def _record(self, status: RunStatus, output: str | None) -> RunRecord:
        (task,) = all_tasks(("ledger_sum_07",))
        now = datetime.now(UTC)
        run = Run(
            persona_id="p",
            task=task.prompt,
            status=status,
            steps=[],
            output=output,
            error=None,
            started_at=now,
            finished_at=now,
        )
        ctx = _RunContext(
            arm=Arm("4096", 4096),
            prune_ceiling=12_000,
            effective=4096,
            floor_tokens=0,
            repeat=0,
            mode="fake",
        )
        return _record(task, run, [], [], ctx, 0.0)

    def test_a_completed_run_with_the_right_answer_succeeds(self) -> None:
        expected = all_tasks(("ledger_sum_07",))[0].expected
        assert self._record(RunStatus.COMPLETED, f"ANSWER: {expected}").success

    def test_the_right_answer_outside_a_completed_run_fails(self) -> None:
        expected = all_tasks(("ledger_sum_07",))[0].expected
        assert not self._record(RunStatus.MAX_STEPS_REACHED, f"ANSWER: {expected}").success

    def test_the_answer_marker_is_required(self) -> None:
        expected = all_tasks(("ledger_sum_07",))[0].expected
        record = self._record(RunStatus.COMPLETED, f"The total is {expected}.")
        assert not record.success
        assert not record.answer_marker


def test_the_fakes_never_clamp_a_budget() -> None:
    (task,) = all_tasks(("ledger_sum_07",))
    registry = fake_registry(task)
    for budget in (4096, 8192, 16384):
        assert effective_budget(registry, budget, None) == budget


class TestArms:
    def test_parse(self) -> None:
        arms = parse_arms("4096, 8192,16384,16384:noprune")
        assert [(a.label, a.budget, a.prune_ceiling) for a in arms] == [
            ("4096", 4096, None),
            ("8192", 8192, None),
            ("16384", 16384, None),
            ("16384:noprune", 16384, 0),
        ]
        assert _config(*arms).ceiling_for(arms[3]) == 0
        assert _config(*arms).ceiling_for(arms[0]) == 12_000

    @pytest.mark.parametrize("text", ["", "abc", "0", "4096:prune", "4096,4096"])
    def test_bad_arms_are_refused(self, text: str) -> None:
        with pytest.raises(ValueError):  # noqa: PT011 - each message is its own case
            parse_arms(text)


def _failing_registry(task: EvalTask) -> TierRegistry:
    registry = fake_registry(task)

    async def explode(*_a: Any, **_kw: Any) -> Any:  # noqa: ANN401
        msg = (
            "provider rejected claude-sonnet-4-6 at https://example.invalid/v1 (vendor/sentinel-x)"
        )
        raise RuntimeError(msg)

    backend = registry.get("frontier")
    assert isinstance(backend, FakeAgentBackend)
    backend.chat = explode  # type: ignore[method-assign]
    return registry


@pytest.mark.asyncio
async def test_an_errored_run_stops_the_matrix_with_its_class_only() -> None:
    seen: list[RunRecord] = []
    with pytest.raises(RunErroredError) as raised:
        await run_matrix(
            all_tasks(("ledger_sum_07", "flagged_ids_06")),
            _config(Arm("4096", 4096), Arm("8192", 8192)),
            registry_for=_failing_registry,
            metadata_source=None,
            guard=None,
            estimate_run_usd=lambda _task, _arm: 0.0,
            on_record=seen.append,
        )
    assert raised.value.error_class == "RuntimeError"
    assert "sentinel" not in str(raised.value)
    (record,) = seen
    assert record.error_class == "RuntimeError"
    for leaked in ("sentinel", "claude-sonnet-4-6", "example.invalid"):
        assert leaked not in record.to_json()
    assert record.failures[0].error_class == "RuntimeError"
    assert record.failed_leaf_calls == 1  # the failed call was still charged


def test_the_command_line_stops_on_an_errored_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "fake_registry", _failing_registry)
    code = main(["--fake", "--tasks", "ledger_sum_07", "--out", str(tmp_path), *_FIXED])
    assert code == 4
    out = capsys.readouterr()
    assert "RuntimeError" in out.err
    assert "sentinel" not in out.err + out.out


def test_fake_mode_command_line_writes_results(tmp_path: Path) -> None:
    out = tmp_path / "run"
    arms = "4096,16384,16384:noprune"
    code = main(["--fake", "--tasks", "ledger_sum_07", "--arms", arms, "--out", str(out), *_FIXED])

    assert code == 0
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text("utf-8").splitlines()]
    assert [(r["arm"], r["prune_ceiling"]) for r in rows] == [
        ("4096", 12_000),
        ("16384", 12_000),
        ("16384:noprune", 0),
    ]
    assert rows[0]["compactions"] > rows[1]["compactions"]
    assert all("provider" not in c and "model" not in c for r in rows for c in r["calls"])
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "| 16384:noprune | 16384 | 0 |" in summary
    assert "prune ceiling 12000" in summary
    assert "fixed prompt padded to floor 0" in summary


def test_fake_mode_stops_at_the_spend_cap(tmp_path: Path) -> None:
    code = main(
        ["--fake", "--tasks", "ledger_sum_07", "--max-usd", "0.01", "--out", str(tmp_path), *_FIXED]
    )
    assert code == 3
    assert (tmp_path / "summary.md").exists()


def test_main_never_leaves_the_runtime_logs_switched_off(tmp_path: Path) -> None:
    from loguru import logger
    from persona.tools import Toolbox

    code = main(
        ["--fake", "--tasks", "ledger_sum_07", "--arms", "4096", "--out", str(tmp_path), *_FIXED],
        silence_logs=True,
    )
    assert code == 0
    seen: list[str] = []
    sink = logger.add(lambda message: seen.append(str(message)), level="WARNING")
    try:
        Toolbox([], allow_list=None)  # persona.tools.toolbox warns about a missing allow-list
    finally:
        logger.remove(sink)
    assert any("allow_list is None" in line for line in seen)


class TestArguments:
    def test_real_mode_requires_a_spend_cap(self) -> None:
        with pytest.raises(SystemExit) as raised:
            parse_args(["--real"])
        assert raised.value.code == 2

    def test_modes_are_exclusive_and_one_is_required(self) -> None:
        with pytest.raises(SystemExit):
            parse_args(["--fake", "--real", "--max-usd", "5"])
        with pytest.raises(SystemExit):
            parse_args([])

    @pytest.mark.parametrize("value", ["0", "-3", "inf", "nan"])
    def test_the_cap_must_be_positive_and_finite(self, value: str) -> None:
        with pytest.raises(SystemExit):
            parse_args(["--real", "--max-usd", value])

    def test_defaults_match_production(self) -> None:
        args = parse_args(["--fake"])
        assert args.max_steps == 20
        assert [a.label for a in args.arms] == ["4096", "8192", "16384"]
