"""Run the eval matrix: every task on every arm, metered, recorded, and stopped safely.

An ARM is a compaction budget and a prune ceiling (``16384:noprune`` is budget 16,384 with
the pruner off). For each run the harness pads the fixed prompt
(:func:`composition.fixed_parts`), builds the loop (:func:`composition.build_loop`) over a
registry whose every leaf backend is metered (:func:`metering.wrap_registry`), and records
the outcome.

Two meters, on purpose. The leaf meter (:class:`metering.LeafMeter`) is the spend cap's
source: every provider call, whatever the fallback chain does with it. The loop's own usage
callback (``on_step_usage``, the door the api bills through) gives the per-kind breakdown
(step, compaction, summary) and ends a run as soon as the guard has tripped.

The matrix stops at the first run that ERRORED for any reason other than the cap
(:class:`RunErroredError`, carrying only the error's class name): an error in a paid run
means something is wrong, and repeating it costs money.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from persona_runtime.agentic.run import RunStatus, StepUsage
from persona_runtime.agentic.step import ContextPrunedNote

from tools.compaction_eval.checkers import has_answer_marker
from tools.compaction_eval.composition import (
    LoopSettings,
    build_loop,
    effective_budget,
    fixed_parts,
)
from tools.compaction_eval.metering import LeafMeter, wrap_registry
from tools.compaction_eval.spend import SpendCapExceededError, price_usage
from tools.compaction_eval.summary import SUMMARY_FAILED, CallRecord, RunRecord

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from persona_runtime.agentic.run import Run
    from persona_runtime.cost import CostSource
    from persona_runtime.tier import TierRegistry

    from tools.compaction_eval.failures import RetryPolicy
    from tools.compaction_eval.metering import FailureRecord, LeafCall
    from tools.compaction_eval.spend import SpendGuard
    from tools.compaction_eval.tasks import EvalTask

__all__ = [
    "Arm",
    "EvalConfig",
    "RunErroredError",
    "parse_arms",
    "run_matrix",
    "run_task",
]

_ANSWER_KEEP_CHARS = 600
_NOPRUNE = "noprune"


class RunErroredError(RuntimeError):
    """A run ended in ERROR for a reason other than the cap; the matrix stops.

    The message is the error's CLASS only: a provider's error text can name a model.
    """

    def __init__(self, error_class: str) -> None:
        super().__init__(error_class)
        self.error_class = error_class


@dataclass(frozen=True)
class Arm:
    """One arm: a compaction budget and a prune ceiling (``None``: the config default)."""

    label: str
    budget: int
    prune_ceiling: int | None = None


def parse_arms(text: str) -> tuple[Arm, ...]:
    """``"4096,8192,16384:noprune"`` -> arms. Raises ``ValueError`` on anything else."""
    arms: list[Arm] = []
    for raw in (part.strip() for part in text.split(",")):
        if not raw:
            continue
        budget_text, _, modifier = raw.partition(":")
        if modifier not in ("", _NOPRUNE):
            msg = f"unknown arm modifier {modifier!r} in {raw!r}; only {_NOPRUNE!r} exists"
            raise ValueError(msg)
        try:
            budget = int(budget_text)
        except ValueError:
            msg = f"an arm's budget is an integer, got {budget_text!r}"
            raise ValueError(msg) from None
        if budget <= 0:
            msg = f"an arm's budget must be positive, got {budget}"
            raise ValueError(msg)
        arms.append(Arm(label=raw, budget=budget, prune_ceiling=0 if modifier else None))
    if not arms:
        msg = "at least one arm is needed"
        raise ValueError(msg)
    if len({a.label for a in arms}) != len(arms):
        msg = "arm labels must be unique"
        raise ValueError(msg)
    return tuple(arms)


@dataclass(frozen=True)
class EvalConfig:
    """The matrix to run and the loop settings every run shares."""

    mode: str
    arms: tuple[Arm, ...]
    repeats: int
    max_steps: int
    prune_ceiling: int
    floor_tokens: int | None = None
    schema_tokens: int | None = None

    def __post_init__(self) -> None:
        if not self.arms:
            msg = "at least one arm is needed"
            raise ValueError(msg)
        if self.repeats <= 0 or self.max_steps <= 0 or self.prune_ceiling < 0:
            msg = "repeats and max_steps must be positive and the prune ceiling non-negative"
            raise ValueError(msg)

    def ceiling_for(self, arm: Arm) -> int:
        return self.prune_ceiling if arm.prune_ceiling is None else arm.prune_ceiling


def _tier_of(call: str) -> str:
    return "small" if call == "compaction" else "frontier"


def _prunes(run: Run) -> int:
    return sum(
        1 for step in run.steps for note in step.notes if isinstance(note, ContextPrunedNote)
    )


@dataclass(frozen=True)
class _RunContext:
    arm: Arm
    prune_ceiling: int
    effective: int
    floor_tokens: int
    repeat: int
    mode: str


def _status(run: Run, failures: Sequence[FailureRecord]) -> str:
    """The run's status, with a failed step-cap summary told apart from a broken run.

    A run that used every step and then failed only on the summary that closes it at the
    cap has done its work: the task was not finished, which is an outcome, not a provider
    outage. It is recorded as :data:`SUMMARY_FAILED` and the matrix carries on.
    """
    tier_failures = [f for f in failures if f.level == "tier"]
    if (
        run.status is RunStatus.ERROR
        and tier_failures
        and tier_failures[-1].call == "summary"
        and run.error_class != SpendCapExceededError.__name__
    ):
        return SUMMARY_FAILED
    return str(run.status)


def _record(
    task: EvalTask,
    run: Run,
    calls: Sequence[CallRecord],
    leaf_calls: Sequence[LeafCall],
    ctx: _RunContext,
    wall_time_s: float,
    failures: Sequence[FailureRecord] = (),
) -> RunRecord:
    frontier = [c for c in calls if c.tier == "frontier"]
    small = [c for c in calls if c.tier == "small"]
    marker = has_answer_marker(run.output)
    success = run.status is RunStatus.COMPLETED and marker and task.check(run.output)
    cost = sum(c.cost_usd for c in leaf_calls)
    frontier_cost = sum(c.cost_usd for c in frontier)
    compaction_cost = sum(c.cost_usd for c in small)
    return RunRecord(
        mode=ctx.mode,
        task_id=task.task_id,
        arm=ctx.arm.label,
        budget=ctx.arm.budget,
        effective_budget=ctx.effective,
        prune_ceiling=ctx.prune_ceiling,
        repeat=ctx.repeat,
        success=success,
        answer_marker=marker,
        status=_status(run, failures),
        steps=len(run.steps),
        compactions=sum(1 for c in calls if c.call == "compaction"),
        prunes=_prunes(run),
        floor_tokens=ctx.floor_tokens,
        frontier_input_tokens=sum(c.prompt_tokens for c in frontier),
        frontier_output_tokens=sum(c.completion_tokens for c in frontier),
        compaction_input_tokens=sum(c.prompt_tokens for c in small),
        compaction_output_tokens=sum(c.completion_tokens for c in small),
        cost_usd=cost,
        frontier_cost_usd=frontier_cost,
        compaction_cost_usd=compaction_cost,
        unattributed_cost_usd=round(cost - frontier_cost - compaction_cost, 9),
        reported_cost_usd=sum(c.reported_cost_usd or 0.0 for c in leaf_calls),
        leaf_calls=len(leaf_calls),
        failed_leaf_calls=sum(1 for c in leaf_calls if c.failed),
        conservative_calls=sum(1 for c in leaf_calls if c.basis == "conservative"),
        wall_time_s=round(wall_time_s, 3),
        expected=task.expected,
        answer=run.output[:_ANSWER_KEEP_CHARS] if run.output is not None else None,
        # Only the class: a provider's error text can name the configured model.
        error_class=run.error_class,
        calls=tuple(calls),
        empty_leaf_calls=sum(1 for c in leaf_calls if c.outcome == "empty"),
        failures=tuple(failures),
    )


async def run_task(
    task: EvalTask,
    registry: TierRegistry,
    *,
    arm: Arm,
    repeat: int,
    config: EvalConfig,
    metadata_source: CostSource | None,
    meter: LeafMeter,
    guard: SpendGuard | None,
) -> RunRecord:
    """Run ``task`` once on ``arm`` over the (already metered) ``registry``."""
    parts = await fixed_parts(
        task, registry, floor_target=config.floor_tokens, schema_target=config.schema_tokens
    )
    ceiling = config.ceiling_for(arm)
    ctx = _RunContext(
        arm=arm,
        prune_ceiling=ceiling,
        effective=effective_budget(registry, arm.budget, metadata_source),
        floor_tokens=parts.floor_tokens,
        repeat=repeat,
        mode=config.mode,
    )
    loop = build_loop(
        task,
        registry,
        persona=parts.persona,
        tool_notes=parts.tool_notes,
        settings=LoopSettings(budget=arm.budget, prune_ceiling=ceiling, max_steps=config.max_steps),
        metadata_source=metadata_source,
    )
    calls: list[CallRecord] = []

    async def on_step_usage(usage: StepUsage) -> None:
        priced = price_usage(usage, source=metadata_source)
        calls.append(
            CallRecord(
                call=usage.call,
                tier=_tier_of(usage.call),
                step=usage.step,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                reported_cost_usd=priced.reported_usd,
                cost_usd=priced.cost_usd,
                basis=priced.basis,
            )
        )
        if guard is not None:
            guard.check_open()  # tripped: the run ends here, as an ERROR step

    meter.begin_run()
    started = time.perf_counter()
    run = await loop.run(task.prompt, on_step_usage=on_step_usage)
    elapsed = time.perf_counter() - started
    return _record(task, run, calls, meter.calls, ctx, elapsed, meter.failures)


async def run_matrix(
    tasks: Sequence[EvalTask],
    config: EvalConfig,
    *,
    registry_for: Callable[[EvalTask], TierRegistry],
    metadata_source: CostSource | None,
    guard: SpendGuard | None,
    estimate_run_usd: Callable[[EvalTask, Arm], float],
    on_record: Callable[[RunRecord], None],
    skip: frozenset[tuple[str, str, int]] = frozenset(),
    pause_s: float = 0.0,
    retry: RetryPolicy | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> list[RunRecord]:
    """Every task on every arm, ``repeats`` times; each task's arms back to back.

    ``skip`` holds the (task, arm, repeat) keys already done (``--resume``); they are not
    run again. ``pause_s`` is waited between two runs. ``retry`` is the leaf retry policy
    for transient provider errors; ``sleep`` is injectable for tests.

    Raises:
        SpendCapRefusedError: the guard refused to start the next run.
        SpendCapExceededError: a run passed the limit; its record was delivered first.
        RunErroredError: a run errored for another reason; its record was delivered first.
    """
    meter = LeafMeter(guard=guard, source=metadata_source)
    # Keyed by id, so the raw registry is kept alive beside its wrapper (no id reuse).
    wrapped: dict[int, tuple[TierRegistry, TierRegistry]] = {}
    records: list[RunRecord] = []
    for repeat in range(config.repeats):
        for task in tasks:
            for arm in config.arms:
                if (task.task_id, arm.label, repeat) in skip:
                    continue
                if records and pause_s > 0:
                    await sleep(pause_s)
                if guard is not None:
                    guard.check_can_start(estimate_run_usd(task, arm))
                    guard.begin_run()
                raw = registry_for(task)
                if id(raw) not in wrapped:
                    wrapped[id(raw)] = (
                        raw,
                        wrap_registry(raw, meter, retry=retry, sleep=sleep),
                    )
                record = await run_task(
                    task,
                    wrapped[id(raw)][1],
                    arm=arm,
                    repeat=repeat,
                    config=config,
                    metadata_source=metadata_source,
                    meter=meter,
                    guard=guard,
                )
                if guard is not None:
                    guard.end_run()
                records.append(record)
                on_record(record)
                if guard is not None and guard.tripped:
                    msg = "the spend limit was passed during the last run; the eval stops"
                    raise SpendCapExceededError(msg)
                if record.status == "error":
                    raise RunErroredError(record.error_class or "unknown")
    return records
