"""The real cost of a persona recommender call, from its collected usage (R9-339).

The tool and capability recommenders are blocking calls (one model call, plus one
retry when the reply is not JSON), so they never see a streamed cost event the way
the authoring draft does. The route runs them through a
:class:`~persona_api.services.llm_usage_collector.UsageCollectingBackend` inside
:func:`~persona_api.services.llm_usage_collector.collect_llm_usage` and prices the
summed usage here, with the same per-round pricing every other surface uses. The
result feeds the authoring deduct, which applies the one credit formula and its
floor.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona_runtime.cost import CENTS_ROUND_DECIMALS, PricedRound, price_rounds

from persona_api.services.authoring_service import AuthoringCost

if TYPE_CHECKING:
    from persona_runtime.cost import CostSource

    from persona_api.services.llm_usage_collector import UsageTotals

__all__ = ["recommender_cost"]

_SURFACE = "persona_recommend"


def recommender_cost(totals: UsageTotals, *, cost_source: CostSource | None) -> AuthoringCost:
    """Price the recommender's calls: the served model's tokens, or its OpenRouter actual.

    No recorded call (a backend that reported no usage) or an unknown model prices as
    ``(0.0, "unpriced")``, which the deduct turns into the bare floor: a priceless call
    is never guessed at. Failed tries that reported tokens are charged at the model
    that made them, like every other surface (D-ORCH-11-18-s).

    Known limitation (R9-297, shared by every ``collect_llm_usage`` surface): the sink
    sums the tokens of both calls (the first try and the JSON retry) under ONE
    provider/model pair, the last one that served. When the two calls were served by
    different models (a primary, then a fallback), the whole is priced at the last.
    The OpenRouter actual, when every call reported one, is the exact sum.
    """
    cost_cents, basis = price_rounds(
        [
            PricedRound(
                prompt_tokens=totals.prompt_tokens,
                completion_tokens=totals.completion_tokens,
                cost_usd=totals.cost_usd,
                provider=totals.provider,
                model=totals.model,
                failed_tries=totals.failed_tries,
            )
        ],
        source=cost_source,
        surface=_SURFACE,
    )
    failed = [a.usage for a in totals.failed_tries if a.usage is not None]
    return AuthoringCost(
        cost_cents=round(cost_cents, CENTS_ROUND_DECIMALS),
        cost_basis=basis,
        prompt_tokens=totals.prompt_tokens + sum(u.prompt_tokens for u in failed),
        completion_tokens=totals.completion_tokens + sum(u.completion_tokens for u in failed),
    )
