"""One rate limiter for tests, with its window frozen (R9-282).

``RateLimiter`` counts per minute (a fixed window). A test that allows ``N`` requests and
expects the next one to answer 429 fails when the wall clock rolls into the next minute
between them: the late request lands in a fresh window. Every test that builds a limiter
builds it here, with the clock fixed mid-minute, so all of its requests share one window
however long the run takes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter

if TYPE_CHECKING:
    from persona_api.middleware.rate_limit import RateLimitStore

#: Mid-minute, so nothing near it is a boundary.
FROZEN_AT = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)


def _frozen() -> datetime:
    return FROZEN_AT


def frozen_rate_limiter(
    *,
    default_limit: int = 60,
    per_endpoint: dict[str, int] | None = None,
    store: RateLimitStore | None = None,
) -> RateLimiter:
    """A limiter whose every request falls in the window at :data:`FROZEN_AT`."""
    return RateLimiter(
        store or InMemoryRateLimitStore(),
        default_limit=default_limit,
        per_endpoint=per_endpoint,
        clock=_frozen,
    )


def frozen(limiter: RateLimiter) -> RateLimiter:
    """``limiter`` (an app's own, with its store and limits) with its window frozen."""
    return limiter.with_clock(_frozen)
