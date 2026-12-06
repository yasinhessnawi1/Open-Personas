"""Pricing each model call and the hard spend cap for the paid run.

Pricing goes through :func:`persona_runtime.cost.price_rounds`, the function the api's
run watcher charges an agentic run with (``run_worker._BillingWatcher._charge``): an
OpenRouter actual when the response reports one, otherwise the static or catalog
estimate for the model that SERVED the call, failed tries included. A call that path
cannot price (``unpriced``) is counted here at :data:`CONSERVATIVE_INPUT_USD_PER_MTOK` /
:data:`CONSERVATIVE_OUTPUT_USD_PER_MTOK`, never at zero, and a warning says so.

:class:`SpendGuard` is the cap. Before each run it refuses when the cumulative spend plus
a reserve for the next run would pass the cap; the reserve is the larger of the most
expensive run so far and the next run's conservative estimate. During a run every priced
call is recorded at once, and the call that takes the cumulative spend past the cap
raises :class:`SpendCapExceededError`. Raised from the loop's usage callback, it ends the
run on the spot (the loop records it as an ``ERROR`` step and makes no further call), and
the harness then stops the whole matrix.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from persona_runtime.cost import PricedRound, price_rounds

if TYPE_CHECKING:
    from persona_runtime.agentic.run import StepUsage
    from persona_runtime.cost import CostSource

__all__ = [
    "CONSERVATIVE_INPUT_USD_PER_MTOK",
    "CONSERVATIVE_OUTPUT_USD_PER_MTOK",
    "PricedCall",
    "SpendCapExceededError",
    "SpendCapRefusedError",
    "SpendGuard",
    "conservative_cost_usd",
    "price_usage",
]

#: What an unpriced call is counted at: above any model the app routes to today.
CONSERVATIVE_INPUT_USD_PER_MTOK: Final = 15.0
CONSERVATIVE_OUTPUT_USD_PER_MTOK: Final = 75.0
_TOKENS_PER_MTOK: Final = 1_000_000


class SpendCapRefusedError(RuntimeError):
    """The next run was not started: it could take the spend past the cap."""


class SpendCapExceededError(RuntimeError):
    """A call took the cumulative spend past the cap; the run stops here."""


@dataclass(frozen=True)
class PricedCall:
    """One call's cost in USD and how it was arrived at.

    Attributes:
        cost_usd: The cost counted against the cap.
        basis: ``actual_openrouter``, ``estimate_static``, ``estimate_catalog`` or
            ``conservative`` (the app could not price it; counted high on purpose).
    """

    cost_usd: float
    basis: str

    @property
    def conservative(self) -> bool:
        return self.basis == "conservative"


def conservative_cost_usd(prompt_tokens: int, completion_tokens: int) -> float:
    """A deliberately high price for tokens nobody could price."""
    return (
        prompt_tokens * CONSERVATIVE_INPUT_USD_PER_MTOK
        + completion_tokens * CONSERVATIVE_OUTPUT_USD_PER_MTOK
    ) / _TOKENS_PER_MTOK


def _warn(message: str) -> None:
    print(f"WARNING: {message}", file=sys.stderr, flush=True)


def price_usage(usage: StepUsage, *, source: CostSource | None) -> PricedCall:
    """Price one reported call the way the api prices an agentic run's step.

    Never prints the model's identity: in the paid run that is a configured value.
    """
    priced_round = PricedRound(
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        cost_usd=usage.cost_usd,
        provider=usage.provider,
        model=usage.model,
        failed_tries=usage.failed_tries,
    )
    cents, basis = price_rounds([priced_round], source=source, surface="compaction_eval")
    if basis == "unpriced":
        tried = [t.usage for t in usage.failed_tries if t.usage is not None]
        prompt = usage.prompt_tokens + sum(u.prompt_tokens for u in tried)
        completion = usage.completion_tokens + sum(u.completion_tokens for u in tried)
        cost = conservative_cost_usd(prompt, completion)
        _warn(
            f"a {usage.call} call reported no cost and its model has no price; counted "
            f"conservatively at ${cost:.4f} ({prompt} in / {completion} out tokens)"
        )
        return PricedCall(cost_usd=cost, basis="conservative")
    return PricedCall(cost_usd=cents / 100.0, basis=basis)


class SpendGuard:
    """The hard cap on what the eval may spend, in USD.

    Args:
        max_usd: The cap. Must be positive and finite.
    """

    def __init__(self, max_usd: float) -> None:
        if not math.isfinite(max_usd) or max_usd <= 0:
            msg = f"the spend cap must be a positive number of USD, got {max_usd}"
            raise ValueError(msg)
        self.max_usd = max_usd
        self.cumulative_usd = 0.0
        self.largest_run_usd = 0.0
        self.runs_finished = 0
        self.tripped = False
        self._current_run_usd = 0.0

    def reserve_for(self, next_run_estimate_usd: float) -> float:
        """What to hold back for the next run: the dearest run so far or its estimate."""
        return max(self.largest_run_usd, next_run_estimate_usd)

    def check_can_start(self, next_run_estimate_usd: float) -> None:
        """Refuse the next run when it could take the spend past the cap.

        Raises:
            SpendCapRefusedError: cumulative + reserve would exceed the cap, or the cap
                has already been passed.
        """
        if self.tripped:
            msg = "the spend cap was already passed; no further run is started"
            raise SpendCapRefusedError(msg)
        reserve = self.reserve_for(next_run_estimate_usd)
        projected = self.cumulative_usd + reserve
        if projected > self.max_usd:
            msg = (
                f"next run refused: spent ${self.cumulative_usd:.4f} + reserve "
                f"${reserve:.4f} = ${projected:.4f} would exceed the cap ${self.max_usd:.2f}"
            )
            raise SpendCapRefusedError(msg)

    def begin_run(self) -> None:
        self._current_run_usd = 0.0

    def record(self, cost_usd: float) -> None:
        """Count one call. Raises once the cumulative spend passes the cap.

        Raises:
            SpendCapExceededError: the cumulative spend is now above the cap.
        """
        if cost_usd < 0 or not math.isfinite(cost_usd):
            msg = f"a call cost must be a non-negative number, got {cost_usd}"
            raise ValueError(msg)
        self.cumulative_usd += cost_usd
        self._current_run_usd += cost_usd
        if self.cumulative_usd > self.max_usd:
            self.tripped = True
            msg = (
                f"spend cap passed mid-run: ${self.cumulative_usd:.4f} > "
                f"${self.max_usd:.2f}; stopping"
            )
            raise SpendCapExceededError(msg)

    def end_run(self) -> float:
        """Close the current run; returns its cost."""
        cost = self._current_run_usd
        self.largest_run_usd = max(self.largest_run_usd, cost)
        self.runs_finished += 1
        self._current_run_usd = 0.0
        return cost
