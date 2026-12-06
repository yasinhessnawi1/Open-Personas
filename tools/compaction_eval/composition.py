"""Composing one eval run's loop the way production composes an agentic run.

The loop is built as ``RuntimeFactory.build_agentic_loop`` builds it, minus what needs a
database or a persona on disk: the same :class:`AgenticLoop`, the same
:class:`PolicyRouter`, the cost-keyed :class:`ToolResultPruner` at the arm's ceiling, the
same metadata chain for the window bound, and the arm's budget as
``compaction_budget_tokens``. What differs is deliberate: an in-memory store (nothing to
recall, nothing persisted), a one-tool toolbox over the fixture records, and an eval
persona whose fixed prompt is padded to a production persona's size
(:mod:`tools.compaction_eval.floor`).
"""

# ruff: noqa: ARG002 - the store double implements the MemoryStore protocol's signatures.

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector
from persona.tools import Toolbox
from persona_runtime.agentic.context_window import compaction_budget
from persona_runtime.agentic.loop import AgenticLoop
from persona_runtime.agentic.pruner import ToolResultPruner
from persona_runtime.prompt import PromptBuilder
from persona_runtime.routing import PolicyRouter, tier_for

from tools.compaction_eval.floor import floor_tokens_of, padding_text, schema_tokens_of
from tools.compaction_eval.tasks import OPEN_RECORD_TOOL, make_open_record_tool

if TYPE_CHECKING:
    from persona.schema.chunks import PersonaChunk, WriteSource
    from persona.stores.protocol import MemoryStore
    from persona_runtime.cost import CostSource
    from persona_runtime.tier import TierRegistry

    from tools.compaction_eval.tasks import EvalTask

__all__ = [
    "FixedParts",
    "LoopSettings",
    "build_loop",
    "effective_budget",
    "eval_persona",
    "fixed_parts",
]

_STORE_NAMES: Final = ("identity", "self_facts", "worldview", "episodic")
_EVAL_PERSONA_ID: Final = "compaction-eval"
#: Padding stops once the floor is within this many tokens of its target.
_PAD_TOLERANCE: Final = 3
_PAD_ROUNDS: Final = 4


@dataclass(frozen=True)
class LoopSettings:
    """What one run's loop is built with."""

    budget: int
    prune_ceiling: int
    max_steps: int


@dataclass(frozen=True)
class FixedParts:
    """A task's padded persona and tool notes, and the fixed sizes they produce."""

    persona: Persona
    tool_notes: str
    floor_tokens: int
    schema_tokens: int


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


def eval_persona(padding: str = "") -> Persona:
    """The eval persona; ``padding`` extends its background (the top of the floor)."""
    background = "Works through long archives and reports exact findings."
    if padding:
        background = f"{background}\n{padding}"
    return Persona(
        persona_id=_EVAL_PERSONA_ID,
        identity=PersonaIdentity(
            name="Archivist",
            role="careful research assistant",
            background=background,
            constraints=["Report only what the records say."],
        ),
    )


def _toolbox(task: EvalTask, tool_notes: str) -> Toolbox:
    return Toolbox(
        [make_open_record_tool(task, description_notes=tool_notes)],
        allow_list=[OPEN_RECORD_TOOL],
    )


def build_loop(
    task: EvalTask,
    registry: TierRegistry,
    *,
    persona: Persona,
    tool_notes: str,
    settings: LoopSettings,
    metadata_source: CostSource | None,
) -> AgenticLoop:
    """The loop for one run, composed as production composes it (see the module doc)."""
    stores: dict[str, MemoryStore] = {name: _EvalStore() for name in _STORE_NAMES}
    return AgenticLoop(
        persona=persona,
        stores=stores,
        toolbox=_toolbox(task, tool_notes),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        prompt_builder=PromptBuilder(),
        router=PolicyRouter(tier_registry=registry),
        tier_registry=registry,
        pruner=ToolResultPruner(ceiling_tokens=settings.prune_ceiling),
        max_steps=settings.max_steps,
        metadata_source=metadata_source,
        compaction_budget_tokens=settings.budget,
    )


def effective_budget(registry: TierRegistry, budget: int, source: CostSource | None) -> int:
    """The budget the loop will really compact against: ``min(budget, window bound)``."""
    step_backend = registry.get(tier_for("agentic_step"))
    summariser = registry.get(tier_for("background"))
    return compaction_budget(step_backend, summariser, source=source, cost_budget=budget)


async def _floor_of(task: EvalTask, persona: Persona, registry: TierRegistry) -> int:
    loop = build_loop(
        task,
        registry,
        persona=persona,
        tool_notes="",
        settings=LoopSettings(budget=1, prune_ceiling=0, max_steps=1),
        metadata_source=None,
    )
    floor, _notes = await loop._build_initial_context(_EVAL_PERSONA_ID, task.prompt)  # noqa: SLF001
    return floor_tokens_of(floor[0])


def _schema_notes(task: EvalTask, target: int | None) -> tuple[str, int]:
    """Tool notes that bring the schema to ``target`` tokens (none when ``None``)."""
    notes = ""
    size = schema_tokens_of(_toolbox(task, notes).get_specs())
    if target is None:
        return notes, size
    pad = 0
    for _ in range(_PAD_ROUNDS):
        gap = target - size
        new_pad = max(0, pad + gap)
        if abs(gap) <= _PAD_TOLERANCE or new_pad == pad:
            break
        pad = new_pad
        notes = padding_text(pad)
        size = schema_tokens_of(_toolbox(task, notes).get_specs())
    return notes, size


async def fixed_parts(
    task: EvalTask,
    registry: TierRegistry,
    *,
    floor_target: int | None,
    schema_target: int | None,
) -> FixedParts:
    """Pad the eval persona and tool so the fixed prompt matches the targets.

    Padding only ever ADDS: a target smaller than the bare eval prompt leaves it as is.
    """
    notes, schema = _schema_notes(task, schema_target)
    persona = eval_persona()
    floor = await _floor_of(task, persona, registry)
    if floor_target is not None:
        pad = 0
        for _ in range(_PAD_ROUNDS):
            gap = floor_target - floor
            new_pad = max(0, pad + gap)
            if abs(gap) <= _PAD_TOLERANCE or new_pad == pad:
                break
            pad = new_pad
            persona = eval_persona(padding_text(pad))
            floor = await _floor_of(task, persona, registry)
    return FixedParts(persona=persona, tool_notes=notes, floor_tokens=floor, schema_tokens=schema)
