"""How a live latency test holds a wall-clock budget (R9-327).

A spec budget (the K9 rerank deadlines: voice top-12 within 120 ms, chat top-20 within
800 ms) is the TARGET on every machine. What differs is what fails the test:

* **The reference machine** (any run that does not declare itself a shared runner, which
  includes every developer box) fails the moment the p95 reaches the target. The strict
  gate is the default, so nothing can loosen it by accident.
* **A shared runner** (``PERSONA_LATENCY_SHARED_RUNNER=1``, set only in ``ci.yml``) fails
  at ``target * SHARED_RUNNER_MARGIN``. A GitHub-hosted runner is a shared VM whose CPU
  generation and neighbours change run to run; on 2026-11-24 it measured voice top-12 at
  p50 100.4 ms / p95 120.4 ms (CI run 45316169850), about three times the K9 reference
  (p50 32 ms / p95 51 ms) and right on the 120 ms target, so a strict gate there flips red
  at random on PRs that never touched recall. The margin absorbs that runner spread. The
  gate is fixed at 1.5x the TARGET, not 1.5x the runner's own baseline, so it fails a 50%
  regression only relative to the recorded runner baseline (p95 about 120 ms, run
  45316169850). On a faster runner (p95 about 70 ms) even a doubling (about 140 ms) passes
  the gate and shows up only as the warning annotation below. The job-summary rows are the
  history needed to revisit the margin once more runner measurements exist.

A shared runner never hides a breach of the target: the test writes every measurement
into the CI log and the job summary, and raises a warning annotation whenever the p95 is
at or over the target, so a slow trend is visible long before it trips the wider gate.

Only the explicit opt-in counts. ``CI`` / ``GITHUB_ACTIONS`` alone do not loosen the
gate, so a self-hosted runner on the reference hardware keeps the strict one.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "SHARED_RUNNER_ENV",
    "SHARED_RUNNER_MARGIN",
    "BudgetVerdict",
    "judge",
    "nearest_rank_p95",
    "on_shared_runner",
    "write_step_summary",
]

SHARED_RUNNER_ENV = "PERSONA_LATENCY_SHARED_RUNNER"
# 1.5x: the one recorded ubuntu-latest measurement sits at the target (p95 120.4 ms vs
# 120 ms, max 128.5 ms), so 180 ms leaves room for a slower runner generation while a
# 50% regression from THAT baseline still fails (a faster runner hides more; see the
# module docstring). Changing this is a reviewed decision.
SHARED_RUNNER_MARGIN = 1.5

_SUMMARY_HEADER = (
    "\n### Live latency budgets (shared runner)\n\n"
    "| leg | p50 ms | p95 ms | target ms | gate ms | verdict |\n"
    "|---|---|---|---|---|---|\n"
)


@dataclass(frozen=True)
class BudgetVerdict:
    """One p95 measured against one target, on one kind of machine."""

    measured_ms: float
    target_ms: float
    gate_ms: float
    shared_runner: bool

    @property
    def passed(self) -> bool:
        return self.measured_ms < self.gate_ms

    @property
    def over_target(self) -> bool:
        return self.measured_ms >= self.target_ms

    def describe(self, leg: str) -> str:
        """One line (it doubles as a GitHub annotation, which must not wrap)."""
        if not self.shared_runner:
            return (
                f"{leg} p95 {self.measured_ms:.1f}ms breaches the {self.target_ms:.0f}ms "
                "budget on the reference machine; the K9 reference numbers do NOT hold "
                "here. Report, don't hide"
            )
        if not self.passed:
            return (
                f"{leg} p95 {self.measured_ms:.1f}ms breaches the {self.gate_ms:.0f}ms "
                f"shared-runner gate (the {self.target_ms:.0f}ms K9 target x "
                f"{SHARED_RUNNER_MARGIN}): too slow to be runner spread, treat it as a "
                "regression. Report, don't hide"
            )
        state = "is over" if self.over_target else "is within"
        return (
            f"{leg} p95 {self.measured_ms:.1f}ms {state} the {self.target_ms:.0f}ms K9 "
            f"target on a shared runner (gate {self.gate_ms:.0f}ms = target x "
            f"{SHARED_RUNNER_MARGIN}); the strict target is asserted on the reference machine"
        )


def nearest_rank_p95(samples: Sequence[float]) -> float:
    """The nearest-rank p95: the ``ceil(0.95 * n)``-th smallest sample (48th of 50)."""
    if not samples:
        raise ValueError("a p95 needs at least one sample")
    ordered = sorted(samples)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def on_shared_runner(environ: Mapping[str, str]) -> bool:
    """True only for the explicit opt-in; every other value is the reference machine."""
    return environ.get(SHARED_RUNNER_ENV) == "1"


def judge(measured_ms: float, target_ms: float, *, shared_runner: bool) -> BudgetVerdict:
    gate_ms = target_ms * SHARED_RUNNER_MARGIN if shared_runner else target_ms
    return BudgetVerdict(
        measured_ms=measured_ms,
        target_ms=target_ms,
        gate_ms=gate_ms,
        shared_runner=shared_runner,
    )


def write_step_summary(
    summary_path: str | None, leg: str, p50_ms: float, verdict: BudgetVerdict
) -> None:
    """Append one row to the GitHub job summary; a run without one is a no-op."""
    if not summary_path:
        return
    path = Path(summary_path)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if not verdict.passed:
        state = "FAILED gate"
    elif verdict.over_target:
        state = "over target"
    else:
        state = "within target"
    row = (
        f"| {leg} | {p50_ms:.1f} | {verdict.measured_ms:.1f} | {verdict.target_ms:.0f} "
        f"| {verdict.gate_ms:.0f} | {state} |\n"
    )
    with path.open("a", encoding="utf-8") as fh:
        if _SUMMARY_HEADER not in existing:
            fh.write(_SUMMARY_HEADER)
        fh.write(row)
