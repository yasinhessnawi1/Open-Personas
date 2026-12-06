"""Drive the real agentic loop over the eval tasks and record every run.

The loop is composed the way ``RuntimeFactory.build_agentic_loop`` composes it, minus the
parts that need a database or a persona on disk: the same :class:`AgenticLoop`, the
same :class:`PolicyRouter`, the cost-keyed :class:`ToolResultPruner` at the configured
ceiling, the same metadata chain for the window bound, and the budget under test as
``compaction_budget_tokens``. What differs is deliberate: an in-memory store (nothing to
recall, nothing persisted), a one-tool toolbox over the fixture records, and a plain
eval persona.

The usage callback (the loop's ``on_step_usage``, the same door the api bills through)
prices every call with the app's pricing path, records it, and feeds the spend cap.
"""

# ruff: noqa: ARG002 - the store double implements the MemoryStore protocol's signatures.

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector
from persona.tools import Toolbox
from persona_runtime.agentic.context_window import compaction_budget
from persona_runtime.agentic.loop import AgenticLoop
from persona_runtime.agentic.pruner import ToolResultPruner
from persona_runtime.agentic.run import RunStatus, StepUsage
from persona_runtime.prompt import PromptBuilder
from persona_runtime.routing import PolicyRouter, tier_for

from tools.compaction_eval.spend import SpendCapExceededError, price_usage
from tools.compaction_eval.summary import CallRecord, RunRecord
from tools.compaction_eval.tasks import OPEN_RECORD_TOOL, make_open_record_tool

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from persona.schema.chunks import PersonaChunk, WriteSource
    from persona.stores.protocol import MemoryStore
    from persona_runtime.agentic.run import Run
    from persona_runtime.cost import CostSource
    from persona_runtime.tier import TierRegistry

    from tools.compaction_eval.spend import SpendGuard
    from tools.compaction_eval.tasks import EvalTask

__all__ = [
    "EvalConfig",
    "build_loop",
    "effective_budget",
    "run_matrix",
    "run_task",
]

_ANSWER_KEEP_CHARS = 600
_STORE_NAMES = ("identity", "self_facts", "worldview", "episodic")


@dataclass(frozen=True)
class EvalConfig:
    """The matrix to run and the loop settings every run shares."""

    mode: str
    budgets: tuple[int, ...]
    repeats: int
    max_steps: int
    prune_ceiling: int

    def __post_init__(self) -> None:
        if not self.budgets or any(b <= 0 for b in self.budgets):
            msg = f"budgets must be positive token counts, got {self.budgets}"
            raise ValueError(msg)
        if self.repeats <= 0 or self.max_steps <= 0 or self.prune_ceiling < 0:
            msg = "repeats and max_steps must be positive and the prune ceiling non-negative"
            raise ValueError(msg)


class _EvalStore:
    """An empty in-memory store: no recall feeds the run, and what it writes stays here."""

    def __init__(self) -> None:
        self.chunks: list[PersonaChunk] = []

    def write(
        self,
        persona_id: str,
        chunks: list[PersonaChunk],
        *,
        source: WriteSource,
        written_by: str | None = None,
        reason: str | None = None,
        force: bool = False,
        retry_on_conflict: bool = True,
    ) -> None:
        self.chunks = [*self.chunks, *chunks]

    def query(
        self,
        persona_id: str,
        query: str,
        top_k: int,
        **filters: Any,  # noqa: ANN401 - mirrors the protocol
    ) -> list[PersonaChunk]:
        return []

    def get_all(self, persona_id: str, *, include_superseded: bool = False) -> list[PersonaChunk]:
        return []

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        return []

    def delete(self, persona_id: str) -> int:
        return 0

    def remove_documents(self, persona_id: str, doc_ids: list[str]) -> None:
        return None

    def history(self, persona_id: str, logical_id: str) -> list[PersonaChunk]:
        return []

    def rollback(
        self,
        persona_id: str,
        logical_id: str,
        to_version: int,
        *,
        source: WriteSource,
        written_by: str | None = None,
        reason: str | None = None,
        force: bool = False,
    ) -> None:
        return None


def _persona() -> Persona:
    return Persona(
        persona_id="compaction-eval",
        identity=PersonaIdentity(
            name="Archivist",
            role="careful research assistant",
            background="Works through long archives and reports exact findings.",
            constraints=["Report only what the records say."],
        ),
    )


def build_loop(
    task: EvalTask,
    registry: TierRegistry,
    *,
    budget: int,
    config: EvalConfig,
    metadata_source: CostSource | None,
) -> AgenticLoop:
    """The loop for one run, composed as production composes it (see the module doc)."""
    stores: dict[str, MemoryStore] = {name: _EvalStore() for name in _STORE_NAMES}
    return AgenticLoop(
        persona=_persona(),
        stores=stores,
        toolbox=Toolbox([make_open_record_tool(task)], allow_list=[OPEN_RECORD_TOOL]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        prompt_builder=PromptBuilder(),
        router=PolicyRouter(tier_registry=registry),
        tier_registry=registry,
        pruner=ToolResultPruner(ceiling_tokens=config.prune_ceiling),
        max_steps=config.max_steps,
        metadata_source=metadata_source,
        compaction_budget_tokens=budget,
    )


def effective_budget(registry: TierRegistry, budget: int, source: CostSource | None) -> int:
    """The budget the loop will really compact against: ``min(budget, window bound)``."""
    step_backend = registry.get(tier_for("agentic_step"))
    summariser = registry.get(tier_for("background"))
    return compaction_budget(step_backend, summariser, source=source, cost_budget=budget)


def _tier_of(call: str) -> str:
    return "small" if call == "compaction" else "frontier"


def _record(
    task: EvalTask,
    run: Run,
    calls: Sequence[CallRecord],
    *,
    mode: str,
    budget: int,
    effective: int,
    repeat: int,
    wall_time_s: float,
) -> RunRecord:
    frontier = [c for c in calls if c.tier == "frontier"]
    small = [c for c in calls if c.tier == "small"]
    success = run.status is RunStatus.COMPLETED and task.check(run.output)
    answer = run.output[:_ANSWER_KEEP_CHARS] if run.output is not None else None
    return RunRecord(
        mode=mode,
        task_id=task.task_id,
        budget=budget,
        effective_budget=effective,
        repeat=repeat,
        success=success,
        status=str(run.status),
        steps=len(run.steps),
        compactions=sum(1 for c in calls if c.call == "compaction"),
        frontier_input_tokens=sum(c.prompt_tokens for c in frontier),
        frontier_output_tokens=sum(c.completion_tokens for c in frontier),
        compaction_input_tokens=sum(c.prompt_tokens for c in small),
        compaction_output_tokens=sum(c.completion_tokens for c in small),
        cost_usd=sum(c.cost_usd for c in calls),
        frontier_cost_usd=sum(c.cost_usd for c in frontier),
        compaction_cost_usd=sum(c.cost_usd for c in small),
        conservative_calls=sum(1 for c in calls if c.basis == "conservative"),
        wall_time_s=round(wall_time_s, 3),
        expected=task.expected,
        answer=answer,
        # Only the class: a provider's error text can name the configured model.
        error_class=run.error_class,
        calls=tuple(calls),
    )


async def run_task(
    task: EvalTask,
    registry: TierRegistry,
    *,
    budget: int,
    repeat: int,
    config: EvalConfig,
    metadata_source: CostSource | None,
    guard: SpendGuard | None,
) -> RunRecord:
    """Run ``task`` once at ``budget`` and return its record.

    A call that passes the spend cap raises inside the usage callback; the loop ends the
    run there as an ``ERROR`` (no further call) and the record carries
    ``SpendCapExceededError`` as its error class.
    """
    effective = effective_budget(registry, budget, metadata_source)
    loop = build_loop(task, registry, budget=budget, config=config, metadata_source=metadata_source)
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
                reported_cost_usd=usage.cost_usd,
                cost_usd=priced.cost_usd,
                basis=priced.basis,
            )
        )
        if guard is not None:
            guard.record(priced.cost_usd)

    started = time.perf_counter()
    run = await loop.run(task.prompt, on_step_usage=on_step_usage)
    return _record(
        task,
        run,
        calls,
        mode=config.mode,
        budget=budget,
        effective=effective,
        repeat=repeat,
        wall_time_s=time.perf_counter() - started,
    )


async def run_matrix(
    tasks: Sequence[EvalTask],
    config: EvalConfig,
    *,
    registry_for: Callable[[EvalTask], TierRegistry],
    metadata_source: CostSource | None,
    guard: SpendGuard | None,
    estimate_run_usd: Callable[[EvalTask, int], float],
    on_record: Callable[[RunRecord], None],
) -> list[RunRecord]:
    """Every task at every budget, ``repeats`` times; each task's budgets back to back.

    Raises:
        SpendCapRefusedError: the guard refused to start the next run.
        SpendCapExceededError: a run passed the cap; its record was delivered first.
    """
    records: list[RunRecord] = []
    for repeat in range(config.repeats):
        for task in tasks:
            for budget in config.budgets:
                if guard is not None:
                    guard.check_can_start(estimate_run_usd(task, budget))
                    guard.begin_run()
                record = await run_task(
                    task,
                    registry_for(task),
                    budget=budget,
                    repeat=repeat,
                    config=config,
                    metadata_source=metadata_source,
                    guard=guard,
                )
                if guard is not None:
                    guard.end_run()
                records.append(record)
                on_record(record)
                if guard is not None and guard.tripped:
                    msg = "the spend cap was passed during the last run; the eval stops"
                    raise SpendCapExceededError(msg)
    return records
