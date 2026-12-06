"""The fixed part of every step's prompt, measured on a shipped persona and matched.

Every agentic step sends two fixed things besides the step history: the floor
(``context[0]``: the persona block, the agentic instructions and the task, which the
compactor never summarises and counts against the budget) and the tool schemas (sent with
every call, billed, but not counted by the compactor). A bare eval persona would make both
far smaller than production's, which flatters every budget equally and hides how soon a
real run compacts. So the eval measures them on a shipped example persona and pads its own
to match:

* the floor: :func:`measure_production_fixed_prompt` builds Kai's (``kai_research.yaml``,
  the research persona whose work an agentic run resembles) the way
  ``AgenticLoop._build_initial_context`` builds it in production, over the typed-store
  chunks the persona registry would index (identity, self facts, worldview) and the
  builtin skills Kai declares;
* the schemas: Kai's toolbox from :func:`persona.tools.build_default_toolbox` plus
  ``use_skill``. The api can add more tools behind flags, so this is a LOWER bound.

The eval floor is padded through the persona background (rendered verbatim at the top of
the system block), the schema through the eval tool's description. Both pads are
deterministic. No network: no MCP server is configured and nothing is fetched.
"""

# ruff: noqa: ARG002 - the store double implements the MemoryStore protocol's signatures.

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from persona.schema.chunks import PersonaChunk, make_chunk_id
from persona.schema.persona import Persona
from persona.skills import BUILTIN_ROOT, SkillInjector, SkillScanner, count_tokens

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona.backends.types import ToolSpec
    from persona.schema.chunks import WriteSource
    from persona.schema.conversation import ConversationMessage

__all__ = [
    "PRODUCTION_PERSONA",
    "FixedPrompt",
    "floor_tokens_of",
    "measure_production_fixed_prompt",
    "padding_text",
    "schema_tokens_of",
]

#: The shipped example persona the production floor is measured on.
PRODUCTION_PERSONA: Final = (
    Path(__file__).resolve().parents[2] / "packages" / "core" / "examples" / "kai_research.yaml"
)
#: A representative agentic task for the measurement (its length is a few dozen tokens).
_MEASURE_TASK: Final = (
    "Research the current evidence on four-day work weeks and productivity, compare at "
    "least three independent sources, and give me a cited summary."
)
_PAD_SENTENCES: Final = (
    "Keeps careful working notes and checks each figure against its source.",
    "Prefers a short exact answer to a long approximate one.",
    "Reads every document to the end before drawing a conclusion.",
    "Records identifiers exactly as written, without reformatting them.",
    "States plainly when a value could not be found.",
)


@dataclass(frozen=True)
class FixedPrompt:
    """Tokens of the floor (``context[0]``) and of the tool schemas sent per step."""

    floor_tokens: int
    schema_tokens: int


def floor_tokens_of(floor: ConversationMessage) -> int:
    """Count the floor the way the compactor and pruner count a message."""
    return count_tokens(f"{floor.role}: {floor.content}")


def schema_tokens_of(specs: Sequence[ToolSpec]) -> int:
    """Count the tool schemas as the fakes and the cost estimate count them."""
    return count_tokens(json.dumps([spec.model_dump(mode="json") for spec in specs]))


def padding_text(tokens: int) -> str:
    """Deterministic, harmless prose of roughly ``tokens`` tokens (empty for <= 0)."""
    if tokens <= 0:
        return ""
    words: list[str] = []
    index = 0
    while count_tokens(" ".join(words)) < tokens:
        words.extend(_PAD_SENTENCES[index % len(_PAD_SENTENCES)].split())
        index += 1
    while words and count_tokens(" ".join(words)) > tokens:
        words.pop()
    return " ".join(words)


class _ChunkStore:
    """A read-only store serving fixed chunks, as the registry would have indexed them."""

    def __init__(self, chunks: list[PersonaChunk]) -> None:
        self._chunks = chunks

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
        return None

    def query(
        self,
        persona_id: str,
        query: str,
        top_k: int,
        **filters: Any,  # noqa: ANN401 - mirrors the protocol
    ) -> list[PersonaChunk]:
        return list(self._chunks[:top_k])

    def get_all(self, persona_id: str, *, include_superseded: bool = False) -> list[PersonaChunk]:
        return list(self._chunks)

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        return list(self._chunks[:limit])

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


def _chunks(persona: Persona, kind: str, texts: list[str]) -> list[PersonaChunk]:
    now = datetime.now(UTC)
    pid = persona.persona_id or ""
    return [
        PersonaChunk(id=make_chunk_id(pid, kind, i), text=text, created_at=now)
        for i, text in enumerate(texts)
    ]


def _stores(persona: Persona) -> dict[str, _ChunkStore]:
    """The texts ``persona.registry`` indexes for each typed store."""
    ident = persona.identity
    identity = [
        f"name: {ident.name}",
        f"role: {ident.role}",
        f"background: {ident.background}",
        f"language_default: {ident.language_default}",
        *(f"constraint: {c}" for c in ident.constraints),
    ]
    return {
        "identity": _ChunkStore(_chunks(persona, "identity", identity)),
        "self_facts": _ChunkStore(
            _chunks(persona, "self_facts", [f"self_fact: {s.fact}" for s in persona.self_facts])
        ),
        "worldview": _ChunkStore(
            _chunks(persona, "worldview", [f"worldview: {w.claim}" for w in persona.worldview])
        ),
        "episodic": _ChunkStore([]),
    }


async def measure_production_fixed_prompt(path: Path = PRODUCTION_PERSONA) -> FixedPrompt:
    """Kai's floor and tool schema tokens, composed as production composes them."""
    from persona.config import PersonaCoreConfig
    from persona.skills import make_use_skill_tool
    from persona.tools import build_default_toolbox
    from persona_runtime.agentic.loop import AgenticLoop
    from persona_runtime.prompt import PromptBuilder
    from persona_runtime.routing import PolicyRouter
    from persona_runtime.tier import TierRegistry

    persona = Persona.from_yaml(path)
    tool_names = list(persona.tools) if persona.tools else None
    scanned = SkillScanner(skill_paths=[BUILTIN_ROOT]).scan(
        declared_skills=persona.skills, tool_allow_list=tool_names
    )
    toolbox, _clients = await build_default_toolbox(
        PersonaCoreConfig(mcp_servers=""), persona, extra_tools=[make_use_skill_tool(scanned)]
    )
    registry = TierRegistry({})
    loop = AgenticLoop(
        persona=persona,
        stores=_stores(persona),  # type: ignore[arg-type]
        toolbox=toolbox,
        skill_injector=SkillInjector(),
        scanned_skills=scanned,
        prompt_builder=PromptBuilder(),
        router=PolicyRouter(tier_registry=registry),
        tier_registry=registry,
    )
    floor, _notes = await loop._build_initial_context(persona.persona_id or "", _MEASURE_TASK)  # noqa: SLF001
    return FixedPrompt(
        floor_tokens=floor_tokens_of(floor[0]), schema_tokens=schema_tokens_of(toolbox.get_specs())
    )
