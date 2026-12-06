"""Pricing each model call and the hard spend cap for the paid run.

**Pricing for the cap** (:func:`guard_price`) is deliberately the HIGHER of two numbers:

* the estimate the app itself would charge, from
  :func:`persona_runtime.cost.compute_turn_cost` with no actual (the static or catalog
  table for the model that served the call), and
* the actual the response reported (an OpenRouter ``usage.cost``), which can be about 0
  on a bring-your-own-key route and so must never be the only number.

A call the tables cannot price, or price at 0 for a model that is not a ``:free`` slot, is
counted at :data:`CONSERVATIVE_INPUT_USD_PER_MTOK` / :data:`CONSERVATIVE_OUTPUT_USD_PER_MTOK`
with a warning that never names the model. If pricing itself fails, the same conservative
rate applies. The reported actual is kept beside the counted cost for reporting.

**The cap** (:class:`SpendGuard`) trips at :data:`TRIP_FRACTION` of ``--max-usd``, which
leaves headroom for what cannot be seen until it is billed. Before each run it refuses
when spent + a reserve for the next run would pass that limit. Every metered call is
added as it returns (see :mod:`tools.compaction_eval.metering`); once the limit is
passed the guard is TRIPPED: no metered backend makes another provider call, the run in
flight ends at its next usage report, and the matrix stops.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from persona_runtime.cost import compute_turn_cost

if TYPE_CHECKING:
    from persona_runtime.agentic.run import StepUsage
    from persona_runtime.cost import CostSource

__all__ = [
    "CONSERVATIVE_INPUT_USD_PER_MTOK",
    "CONSERVATIVE_OUTPUT_USD_PER_MTOK",
    "TRIP_FRACTION",
    "PricedCall",
    "SpendCapExceededError",
    "SpendCapRefusedError",
    "SpendGuard",
    "conservative_cost_usd",
    "guard_price",
    "price_usage",
]

#: What an unpriced call is counted at: above any model the app routes to today.
CONSERVATIVE_INPUT_USD_PER_MTOK: Final = 15.0
CONSERVATIVE_OUTPUT_USD_PER_MTOK: Final = 75.0
#: The guard trips at this fraction of the cap.
TRIP_FRACTION: Final = 0.9
_TOKENS_PER_MTOK: Final = 1_000_000
_FREE_SUFFIX: Final = ":free"


class SpendCapRefusedError(RuntimeError):
    """The next run was not started: it could take the spend past the limit."""


class SpendCapExceededError(RuntimeError):
    """The spend passed the limit; no further provider call is made."""


@dataclass(frozen=True)
class PricedCall:
    """One call's counted cost in USD and how it was arrived at.

    Attributes:
        cost_usd: What the cap counts: max(actual, estimate), or conservative.
        basis: ``estimate_static``, ``estimate_catalog``, ``actual`` (the actual was the
            higher number) or ``conservative`` (no usable estimate).
        reported_usd: The actual the response reported, or ``None``; kept for reporting.
    """

    cost_usd: float
    basis: str
    reported_usd: float | None = None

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


def _estimate(
    provider: str, model: str, prompt: int, completion: int, source: CostSource | None
) -> tuple[float, str] | None:
    """The app's table estimate in USD and its basis, or ``None`` when it cannot price."""
    cents, basis = compute_turn_cost(
        provider=provider,
        model=model,
        prompt_tokens=prompt,
        completion_tokens=completion,
        actual_cost_usd=None,
        source=source,
    )
    if basis == "unpriced":
        return None
    if cents <= 0 and not model.endswith(_FREE_SUFFIX):
        return None  # a 0 price for a paid slot is a hole in the table, not a gift
    return cents / 100.0, str(basis)


def guard_price(
    *,
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    reported_usd: float | None,
    source: CostSource | None,
    label: str,
) -> PricedCall:
    """Price one call for the cap. Never prints the model's identity.

    ``label`` names the call in a warning (``step``, ``compaction``, ``leaf``...).
    """
    reported = reported_usd if reported_usd is not None and reported_usd >= 0 else None
    try:
        priced = _estimate(provider, model, prompt_tokens, completion_tokens, source)
    except Exception as exc:  # noqa: BLE001 - a pricing failure must not stop the metering
        _warn(f"pricing a {label} call failed ({type(exc).__name__}); counted conservatively")
        priced = None
    if priced is None:
        cost = max(reported or 0.0, conservative_cost_usd(prompt_tokens, completion_tokens))
        _warn(
            f"a {label} call has no usable price; counted conservatively at ${cost:.4f} "
            f"({prompt_tokens} in / {completion_tokens} out tokens)"
        )
        return PricedCall(cost_usd=cost, basis="conservative", reported_usd=reported)
    estimate, basis = priced
    if reported is not None and reported > estimate:
        return PricedCall(cost_usd=reported, basis="actual", reported_usd=reported)
    return PricedCall(cost_usd=estimate, basis=basis, reported_usd=reported)


def price_usage(usage: StepUsage, *, source: CostSource | None) -> PricedCall:
    """Price what the loop reported for one call, its failed tries included."""
    main = guard_price(
        provider=usage.provider,
        model=usage.model,
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        reported_usd=usage.cost_usd,
        source=source,
        label=usage.call,
    )
    tries = [
        guard_price(
            provider=attempt.provider,
            model=attempt.model,
            prompt_tokens=attempt.usage.prompt_tokens,
            completion_tokens=attempt.usage.completion_tokens,
            reported_usd=attempt.usage.cost_usd,
            source=source,
            label=f"failed {usage.call} try",
        )
        for attempt in usage.failed_tries
        if attempt.usage is not None
    ]
    if not tries:
        return main
    parts = [main, *tries]
    basis = "conservative" if any(p.conservative for p in parts) else main.basis
    return PricedCall(
        cost_usd=sum(p.cost_usd for p in parts), basis=basis, reported_usd=main.reported_usd
    )


class SpendGuard:
    """The hard cap on what the eval may spend, in USD.

    Args:
        max_usd: The cap. Must be positive and finite. The guard trips at
            :data:`TRIP_FRACTION` of it.
    """

    def __init__(self, max_usd: float) -> None:
        if not math.isfinite(max_usd) or max_usd <= 0:
            msg = f"the spend cap must be a positive number of USD, got {max_usd}"
            raise ValueError(msg)
        self.max_usd = max_usd
        self.limit_usd = max_usd * TRIP_FRACTION
        self.cumulative_usd = 0.0
        self.largest_run_usd = 0.0
        self.runs_finished = 0
        self.tripped = False
        self._current_run_usd = 0.0

    def reserve_for(self, next_run_estimate_usd: float) -> float:
        """What to hold back for the next run: the dearest run so far or its estimate."""
        return max(self.largest_run_usd, next_run_estimate_usd)

    def check_can_start(self, next_run_estimate_usd: float) -> None:
        """Refuse the next run when it could take the spend past the limit.

        Raises:
            SpendCapRefusedError: spent + reserve would pass the limit, or the guard
                has already tripped.
        """
        if self.tripped:
            msg = "the spend limit was already passed; no further run is started"
            raise SpendCapRefusedError(msg)
        reserve = self.reserve_for(next_run_estimate_usd)
        projected = self.cumulative_usd + reserve
        if projected > self.limit_usd:
            msg = (
                f"next run refused: spent ${self.cumulative_usd:.4f} + reserve "
                f"${reserve:.4f} = ${projected:.4f} would pass the limit "
                f"${self.limit_usd:.2f} ({TRIP_FRACTION:.0%} of ${self.max_usd:.2f})"
            )
            raise SpendCapRefusedError(msg)

    def begin_run(self) -> None:
        self._current_run_usd = 0.0

    def add(self, cost_usd: float) -> None:
        """Count one metered call; trips the guard once the limit is passed."""
        if cost_usd < 0 or not math.isfinite(cost_usd):
            msg = f"a call cost must be a non-negative number, got {cost_usd}"
            raise ValueError(msg)
        self.cumulative_usd += cost_usd
        self._current_run_usd += cost_usd
        if self.cumulative_usd > self.limit_usd:
            self.tripped = True

    def check_open(self) -> None:
        """Raise when the guard has tripped.

        Raises:
            SpendCapExceededError: the limit has been passed.
        """
        if self.tripped:
            msg = (
                f"spend limit passed: ${self.cumulative_usd:.4f} > ${self.limit_usd:.2f} "
                f"({TRIP_FRACTION:.0%} of ${self.max_usd:.2f}); stopping"
            )
            raise SpendCapExceededError(msg)

    def record(self, cost_usd: float) -> None:
        """:meth:`add`, then :meth:`check_open`."""
        self.add(cost_usd)
        self.check_open()

    def end_run(self) -> float:
        """Close the current run; returns its metered cost."""
        cost = self._current_run_usd
        self.largest_run_usd = max(self.largest_run_usd, cost)
        self.runs_finished += 1
        self._current_run_usd = 0.0
        return cost
