"""Per-token prices of the configured tiers, and run cost estimates from them.

Prices come from the same metadata lookup the pricer and the compaction window bound use
(:func:`persona_runtime.cost.served_model_metadata`), member by member through a tier's
fallback chain. A tier is priced at its DEAREST member (a fallback may serve any call); a
member with no price makes the whole tier fall back to the conservative constants.

Nothing here returns or prints a model id: in the paid run those are configured values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from persona.skills import count_tokens
from persona_runtime.cost import served_model_metadata
from persona_runtime.routing import tier_for

from tools.compaction_eval.spend import (
    CONSERVATIVE_INPUT_USD_PER_MTOK,
    CONSERVATIVE_OUTPUT_USD_PER_MTOK,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona.backends import ChatBackend
    from persona_runtime.cost import CostSource
    from persona_runtime.tier import TierRegistry

    from tools.compaction_eval.summary import RunRecord
    from tools.compaction_eval.tasks import EvalTask

__all__ = [
    "MemberPrice",
    "TierPrice",
    "estimate_from_records",
    "estimate_run_usd",
    "tier_prices",
]

#: cents per 1k tokens -> USD per million tokens.
_CENTS_PER_1K_TO_USD_PER_MTOK: Final = 10.0
_TOKENS_PER_MTOK: Final = 1_000_000
#: Margins of the before-a-run estimate (only used to reserve headroom under the cap).
_ESTIMATE_FLOOR_TOKENS: Final = 2_000
_ESTIMATE_STEP_OUTPUT_TOKENS: Final = 800
_ESTIMATE_COMPACTION_OUTPUT_TOKENS: Final = 600
_ESTIMATE_SAFETY: Final = 1.25


@dataclass(frozen=True)
class MemberPrice:
    """One chain member's price, or ``None`` prices when no table knows it."""

    position: int
    input_usd_per_mtok: float | None
    output_usd_per_mtok: float | None
    context_window: int | None


@dataclass(frozen=True)
class TierPrice:
    """A tier priced at its dearest member, conservative when any member is unknown."""

    tier: str
    members: tuple[MemberPrice, ...]
    input_usd_per_mtok: float
    output_usd_per_mtok: float

    @property
    def fully_priced(self) -> bool:
        return all(m.input_usd_per_mtok is not None for m in self.members)

    def cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * self.input_usd_per_mtok + output_tokens * self.output_usd_per_mtok
        ) / _TOKENS_PER_MTOK


def _members(backend: ChatBackend) -> list[ChatBackend]:
    subs = getattr(backend, "backends", None)
    if isinstance(subs, list | tuple) and subs:
        return list(subs)
    return [backend]


def _tier_price(tier: str, backend: ChatBackend, source: CostSource | None) -> TierPrice:
    members: list[MemberPrice] = []
    for position, member in enumerate(_members(backend)):
        metadata = served_model_metadata(member.provider_name, member.model_name, source=source)
        members.append(
            MemberPrice(
                position=position,
                input_usd_per_mtok=None
                if metadata is None
                else metadata.cost_input_per_1k_tokens * _CENTS_PER_1K_TO_USD_PER_MTOK,
                output_usd_per_mtok=None
                if metadata is None
                else metadata.cost_output_per_1k_tokens * _CENTS_PER_1K_TO_USD_PER_MTOK,
                context_window=None if metadata is None else metadata.context_length,
            )
        )
    known_in = [m.input_usd_per_mtok for m in members if m.input_usd_per_mtok is not None]
    known_out = [m.output_usd_per_mtok for m in members if m.output_usd_per_mtok is not None]
    if len(known_in) < len(members):
        return TierPrice(
            tier, tuple(members), CONSERVATIVE_INPUT_USD_PER_MTOK, CONSERVATIVE_OUTPUT_USD_PER_MTOK
        )
    return TierPrice(tier, tuple(members), max(known_in), max(known_out))


def tier_prices(registry: TierRegistry, source: CostSource | None) -> tuple[TierPrice, TierPrice]:
    """``(frontier, small)``: the step tier and the compaction (background) tier."""
    frontier = _tier_price("frontier", registry.get(tier_for("agentic_step")), source)
    small = _tier_price("small", registry.get(tier_for("background")), source)
    return frontier, small


def estimate_run_usd(
    task: EvalTask,
    budget: int,
    *,
    prune_ceiling: int,
    max_steps: int,
    frontier: TierPrice,
    small: TierPrice,
    fixed_tokens: int = _ESTIMATE_FLOOR_TOKENS,
) -> float:
    """A deliberately high estimate of one run, used only to reserve room under the cap.

    Assumes the run uses every step it may (``max_steps`` plus the step-cap summary), that
    every call carries the larger of the budget and the prune ceiling plus two whole
    records plus the fixed prompt, and that every step also compacts.
    """
    calls = max_steps + 1
    record_tokens = max(count_tokens(text) for text in task.records.values())
    step_input = max(budget, prune_ceiling) + 2 * record_tokens + max(fixed_tokens, 0)
    frontier_usd = frontier.cost_usd(calls * step_input, calls * _ESTIMATE_STEP_OUTPUT_TOKENS)
    small_usd = small.cost_usd(calls * budget, calls * _ESTIMATE_COMPACTION_OUTPUT_TOKENS)
    return (frontier_usd + small_usd) * _ESTIMATE_SAFETY


def estimate_from_records(
    records: Sequence[RunRecord], frontier: TierPrice, small: TierPrice
) -> dict[str, float]:
    """Each arm's total cost if ``records``' token counts were billed at these prices."""
    totals: dict[str, float] = {}
    for record in records:
        cost = frontier.cost_usd(
            record.frontier_input_tokens, record.frontier_output_tokens
        ) + small.cost_usd(record.compaction_input_tokens, record.compaction_output_tokens)
        totals[record.arm] = totals.get(record.arm, 0.0) + cost
    return totals
