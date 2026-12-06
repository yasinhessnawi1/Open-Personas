"""Per-run records and the per-budget summary of a compaction eval.

A :class:`RunRecord` is one task run at one budget: whether it succeeded, how many steps
and compactions it took, the frontier and compaction tokens and what they cost. A record
never carries a provider or model name: in the paid run those are configured values, and
the tier label (``frontier`` / ``small``) is all the analysis needs.

:func:`summarise` reduces records to one row per budget, and :func:`format_summary` /
:func:`format_per_task` render them as Markdown tables.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

__all__ = [
    "BudgetSummary",
    "CallRecord",
    "RunRecord",
    "format_per_task",
    "format_summary",
    "load_records",
    "summarise",
]


@dataclass(frozen=True)
class CallRecord:
    """One model call of a run.

    Attributes:
        call: ``step``, ``compaction`` or ``summary`` (the loop's own label).
        tier: ``frontier`` for steps and summaries, ``small`` for compactions.
        step: The step the call belongs to or follows.
        prompt_tokens: Input tokens, as the backend reported them.
        completion_tokens: Output tokens, as the backend reported them.
        reported_cost_usd: The backend's own cost (an OpenRouter actual), or ``None``.
        cost_usd: The cost counted, priced by the app's pricing path.
        basis: How ``cost_usd`` was arrived at (see :class:`spend.PricedCall`).
    """

    call: str
    tier: str
    step: int
    prompt_tokens: int
    completion_tokens: int
    reported_cost_usd: float | None
    cost_usd: float
    basis: str


@dataclass(frozen=True)
class RunRecord:
    """One task run at one budget."""

    mode: str
    task_id: str
    budget: int
    effective_budget: int
    repeat: int
    success: bool
    status: str
    steps: int
    compactions: int
    frontier_input_tokens: int
    frontier_output_tokens: int
    compaction_input_tokens: int
    compaction_output_tokens: int
    cost_usd: float
    frontier_cost_usd: float
    compaction_cost_usd: float
    conservative_calls: int
    wall_time_s: float
    expected: str
    answer: str | None
    error_class: str | None
    calls: tuple[CallRecord, ...]

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunRecord:
        calls = tuple(CallRecord(**call) for call in data.get("calls", []))
        fields = {key: value for key, value in data.items() if key != "calls"}
        return cls(**fields, calls=calls)


def load_records(path: Path) -> list[RunRecord]:
    """Read a results JSONL file written by the harness."""
    records: list[RunRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(RunRecord.from_dict(json.loads(line)))
    return records


@dataclass(frozen=True)
class BudgetSummary:
    """One budget's row of the summary table."""

    budget: int
    runs: int
    successes: int
    errors: int
    mean_steps: float
    mean_compactions: float
    mean_frontier_input_tokens: float
    mean_compaction_tokens: float
    mean_cost_usd: float
    total_cost_usd: float

    @property
    def success_rate(self) -> float:
        return self.successes / self.runs if self.runs else 0.0


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def summarise(records: Sequence[RunRecord]) -> list[BudgetSummary]:
    """One :class:`BudgetSummary` per budget present, in ascending budget order."""
    rows: list[BudgetSummary] = []
    for budget in sorted({r.budget for r in records}):
        group = [r for r in records if r.budget == budget]
        rows.append(
            BudgetSummary(
                budget=budget,
                runs=len(group),
                successes=sum(1 for r in group if r.success),
                errors=sum(1 for r in group if r.error_class is not None),
                mean_steps=_mean([r.steps for r in group]),
                mean_compactions=_mean([r.compactions for r in group]),
                mean_frontier_input_tokens=_mean([r.frontier_input_tokens for r in group]),
                mean_compaction_tokens=_mean(
                    [r.compaction_input_tokens + r.compaction_output_tokens for r in group]
                ),
                mean_cost_usd=_mean([r.cost_usd for r in group]),
                total_cost_usd=sum(r.cost_usd for r in group),
            )
        )
    return rows


def format_summary(rows: Sequence[BudgetSummary]) -> str:
    """The per-budget table, Markdown."""
    lines = [
        "| budget | runs | success | errors | mean steps | mean compactions "
        "| mean frontier input tok | mean compaction tok | mean cost USD | total cost USD |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    lines.extend(
        f"| {row.budget} | {row.runs} | {row.successes}/{row.runs} "
        f"({row.success_rate:.0%}) | {row.errors} | {row.mean_steps:.1f} "
        f"| {row.mean_compactions:.1f} | {row.mean_frontier_input_tokens:,.0f} "
        f"| {row.mean_compaction_tokens:,.0f} | {row.mean_cost_usd:.4f} "
        f"| {row.total_cost_usd:.4f} |"
        for row in rows
    )
    return "\n".join(lines)


def format_per_task(records: Sequence[RunRecord]) -> str:
    """Successes per task and budget, with mean compactions, Markdown."""
    budgets = sorted({r.budget for r in records})
    task_ids = list(dict.fromkeys(r.task_id for r in records))
    header = "| task | " + " | ".join(f"{b}: ok / compactions" for b in budgets) + " |"
    lines = [header, "|---|" + "---:|" * len(budgets)]
    for task_id in task_ids:
        cells: list[str] = []
        for budget in budgets:
            group = [r for r in records if r.task_id == task_id and r.budget == budget]
            ok = sum(1 for r in group if r.success)
            cells.append(f"{ok}/{len(group)} / {_mean([r.compactions for r in group]):.1f}")
        lines.append(f"| {task_id} | " + " | ".join(cells) + " |")
    return "\n".join(lines)
