"""Per-run records and the per-arm summary of a compaction eval.

A :class:`RunRecord` is one task run on one ARM (a compaction budget and a prune ceiling):
whether it succeeded, how many steps, compactions and prunes it took, the frontier and
compaction tokens and what everything cost. A record never carries a provider or model
name: in the paid run those are configured values, and the tier label is all the analysis
needs.

Two cost views are kept on purpose:

* ``cost_usd`` is what the spend cap counted: every LEAF call the metered backends saw,
  failed tries and failed calls included (see :mod:`tools.compaction_eval.metering`).
* ``frontier_cost_usd`` / ``compaction_cost_usd`` split the calls the loop itself reported
  by kind. ``unattributed_cost_usd`` is the difference: spend the loop never reported (a
  call that failed inside a fallback chain, retries counted conservatively).

:func:`summarise` reduces records to one row per arm, in the order the arms ran.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from tools.compaction_eval.metering import FailureRecord

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

__all__ = [
    "SUMMARY_FAILED",
    "ArmSummary",
    "CallRecord",
    "RunRecord",
    "format_per_task",
    "format_summary",
    "load_records",
    "summarise",
]


#: A run that used every step and then failed only on the step-cap summary call.
SUMMARY_FAILED = "summary_failed"


@dataclass(frozen=True)
class CallRecord:
    """One model call the loop reported.

    Attributes:
        call: ``step``, ``compaction`` or ``summary`` (the loop's own label).
        tier: ``frontier`` for steps and summaries, ``small`` for compactions.
        step: The step the call belongs to or follows.
        prompt_tokens: Input tokens, as the backend reported them.
        completion_tokens: Output tokens, as the backend reported them.
        reported_cost_usd: The backend's own cost (an OpenRouter actual), or ``None``.
        cost_usd: The cost counted (see :func:`spend.guard_price`), failed tries included.
        basis: How ``cost_usd`` was arrived at.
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
    """One task run on one arm."""

    mode: str
    task_id: str
    arm: str
    budget: int
    effective_budget: int
    prune_ceiling: int
    repeat: int
    success: bool
    answer_marker: bool
    status: str
    steps: int
    compactions: int
    prunes: int
    floor_tokens: int
    frontier_input_tokens: int
    frontier_output_tokens: int
    compaction_input_tokens: int
    compaction_output_tokens: int
    cost_usd: float
    frontier_cost_usd: float
    compaction_cost_usd: float
    unattributed_cost_usd: float
    reported_cost_usd: float
    leaf_calls: int
    failed_leaf_calls: int
    conservative_calls: int
    wall_time_s: float
    expected: str
    answer: str | None
    error_class: str | None
    calls: tuple[CallRecord, ...]
    #: Attempts that returned a billed completion with no text and no tool call.
    empty_leaf_calls: int = 0
    #: Every failure in the run, printable (no model id, URL or key).
    failures: tuple[FailureRecord, ...] = ()

    @property
    def key(self) -> tuple[str, str, int]:
        """What identifies a run in a matrix: task, arm, repeat."""
        return (self.task_id, self.arm, self.repeat)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunRecord:
        calls = tuple(CallRecord(**call) for call in data.get("calls", []))
        failures = tuple(FailureRecord(**f) for f in data.get("failures", []))
        fields = {k: v for k, v in data.items() if k not in ("calls", "failures")}
        return cls(**fields, calls=calls, failures=failures)


def load_records(path: Path) -> list[RunRecord]:
    """Read a results JSONL file written by the harness."""
    records: list[RunRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(RunRecord.from_dict(json.loads(line)))
    return records


@dataclass(frozen=True)
class ArmSummary:
    """One arm's row of the summary table."""

    arm: str
    budget: int
    prune_ceiling: int
    runs: int
    successes: int
    no_marker: int
    errors: int
    summary_failures: int
    mean_steps: float
    mean_compactions: float
    mean_prunes: float
    mean_frontier_input_tokens: float
    mean_compaction_tokens: float
    mean_cost_usd: float
    total_cost_usd: float

    @property
    def success_rate(self) -> float:
        return self.successes / self.runs if self.runs else 0.0


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _arms_in_order(records: Sequence[RunRecord]) -> list[str]:
    return list(dict.fromkeys(r.arm for r in records))


def summarise(records: Sequence[RunRecord]) -> list[ArmSummary]:
    """One :class:`ArmSummary` per arm present, in the order the arms first ran."""
    rows: list[ArmSummary] = []
    for arm in _arms_in_order(records):
        group = [r for r in records if r.arm == arm]
        rows.append(
            ArmSummary(
                arm=arm,
                budget=group[0].budget,
                prune_ceiling=group[0].prune_ceiling,
                runs=len(group),
                successes=sum(1 for r in group if r.success),
                no_marker=sum(1 for r in group if not r.answer_marker),
                errors=sum(1 for r in group if r.status == "error"),
                summary_failures=sum(1 for r in group if r.status == SUMMARY_FAILED),
                mean_steps=_mean([r.steps for r in group]),
                mean_compactions=_mean([r.compactions for r in group]),
                mean_prunes=_mean([r.prunes for r in group]),
                mean_frontier_input_tokens=_mean([r.frontier_input_tokens for r in group]),
                mean_compaction_tokens=_mean(
                    [r.compaction_input_tokens + r.compaction_output_tokens for r in group]
                ),
                mean_cost_usd=_mean([r.cost_usd for r in group]),
                total_cost_usd=sum(r.cost_usd for r in group),
            )
        )
    return rows


def format_summary(rows: Sequence[ArmSummary]) -> str:
    """The per-arm table, Markdown."""
    lines = [
        "| arm | budget | prune ceiling | runs | success | no ANSWER | errors "
        "| step-cap summary failed | mean steps "
        "| mean compactions | mean prunes | mean frontier input tok | mean compaction tok "
        "| mean cost USD | total cost USD |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    lines.extend(
        f"| {row.arm} | {row.budget} | {row.prune_ceiling} | {row.runs} "
        f"| {row.successes}/{row.runs} ({row.success_rate:.0%}) | {row.no_marker} "
        f"| {row.errors} | {row.summary_failures} | {row.mean_steps:.1f} "
        f"| {row.mean_compactions:.1f} "
        f"| {row.mean_prunes:.1f} | {row.mean_frontier_input_tokens:,.0f} "
        f"| {row.mean_compaction_tokens:,.0f} | {row.mean_cost_usd:.4f} "
        f"| {row.total_cost_usd:.4f} |"
        for row in rows
    )
    return "\n".join(lines)


def format_per_task(records: Sequence[RunRecord]) -> str:
    """Successes per task and arm, with mean compactions and prunes, Markdown."""
    arms = _arms_in_order(records)
    header = "| task | " + " | ".join(f"{a}: ok / compactions / prunes" for a in arms) + " |"
    lines = [header, "|---|" + "---:|" * len(arms)]
    for task_id in dict.fromkeys(r.task_id for r in records):
        cells: list[str] = []
        for arm in arms:
            group = [r for r in records if r.task_id == task_id and r.arm == arm]
            ok = sum(1 for r in group if r.success)
            compactions = _mean([r.compactions for r in group])
            prunes = _mean([r.prunes for r in group])
            cells.append(f"{ok}/{len(group)} / {compactions:.1f} / {prunes:.1f}")
        lines.append(f"| {task_id} | " + " | ".join(cells) + " |")
    return "\n".join(lines)
