"""Per-user, per-endpoint, per-minute rate limiting (spec 08, T09, §6).

Rate limiting exists from the first endpoint (architecture §9.9 — not a week-15
task). A counter keyed by ``(user_id, endpoint, minute)``, where the minute before
still weighs in, so the turn of a minute does not hand out a second full limit
(R9-362, see :class:`RateLimiter`):

- ``InMemoryRateLimitStore``: dict-based, for dev/tests.
- ``PostgresRateLimitStore``: the ``rate_limit_buckets`` table (spec 07), on
  Postgres and on a self-hosted SQLite. NOT
  under RLS (spec-07 rls.py: it's the platform limiter's table, not tenant
  data), so it uses a plain engine connection, not the RLS scope.

Per-endpoint limits (§6): messages 20, runs 5, author 3, else the default 60.
Every response carries ``X-RateLimit-Limit/Remaining/Reset``; over-limit raises
:class:`RateLimitExceededError` (429) with those headers + ``Retry-After``.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable  # runtime: used in a FastAPI dep signature
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from fastapi import Request, Response
from sqlalchemy import text

from persona_api.errors import RateLimitExceededError

if TYPE_CHECKING:
    from sqlalchemy import Engine

    from persona_api.config import APIConfig

__all__ = [
    "MESSAGE_CHECK",
    "InMemoryRateLimitStore",
    "PostgresRateLimitStore",
    "RateLimitDecision",
    "RateLimitStore",
    "RateLimiter",
    "build_rate_limiter",
    "enforce_rate_limit",
    "rate_limit",
]

_WINDOW_SECONDS = 60
_WINDOW = timedelta(seconds=_WINDOW_SECONDS)
_WINDOW_MS = _WINDOW_SECONDS * 1000


def _carried(previous: int, *, limit: int, left_ms: int) -> int:
    """How much of the previous minute's count still weighs in (R9-362).

    Its share by the part of the current minute that is left, always rounded down to less
    than the exact share: so one request fits as soon as a full minute has turned, and
    someone pacing requests exactly at the limit is never refused. ``PostgresRateLimitStore``
    does the same sum in SQL.
    """
    return max(0, (min(previous, limit) * left_ms - 1) // _WINDOW_MS)


#: Messages scored by the crisis encoder in front of a turn (R9-403). Its own key: that check comes
#: before the ``messages`` limit, and only the scoring stops here, never the message.
MESSAGE_CHECK = "message_check"


@runtime_checkable
class RateLimitStore(Protocol):
    """Port for the per-minute counter (CQS-bending: counts AND returns)."""

    def take(
        self, user_id: str, endpoint: str, window_start: datetime, *, limit: int, left_ms: int
    ) -> int | None:
        """Count one request if it fits; return how much of ``limit`` is used then.

        ``left_ms`` is what is left of the minute that began at ``window_start``. ``None``
        when the request does not fit; a refused request is not counted, so someone who
        keeps trying gets through as the previous minute fades.
        """
        ...


class InMemoryRateLimitStore:
    """Dict-based store for dev/tests. Thread-safe; unbounded (fine for a worker)."""

    def __init__(self) -> None:
        self._counts: dict[tuple[str, str, datetime], int] = {}
        self._lock = threading.Lock()

    def take(
        self, user_id: str, endpoint: str, window_start: datetime, *, limit: int, left_ms: int
    ) -> int | None:
        key = (user_id, endpoint, window_start)
        with self._lock:
            previous = self._counts.get((user_id, endpoint, window_start - _WINDOW), 0)
            new = self._counts.get(key, 0) + 1
            used = new + _carried(previous, limit=limit, left_ms=left_ms)
            if used > limit:
                return None
            self._counts[key] = new
            return used


#: :func:`_carried` in SQL. BIGINT because a count times the milliseconds outgrows an integer.
_CARRIED_SQL = (
    "COALESCE((SELECT (CAST(CASE WHEN p.request_count < :limit THEN p.request_count "
    f"ELSE :limit END AS BIGINT) * :left_ms - 1) / {_WINDOW_MS} "
    "FROM rate_limit_buckets AS p "
    "WHERE p.user_id = :u AND p.endpoint = :e AND p.window_start = :previous), 0)"
)

#: One statement, so one round trip: read the previous minute, count this request only if it
#: fits, and answer. Two requests at once queue on the row, and the second sees the first.
#: No row comes back for a refused one.
_TAKE = text(
    "INSERT INTO rate_limit_buckets (user_id, endpoint, window_start, request_count) "  # noqa: S608 (constants only)
    "SELECT CAST(:u AS TEXT), CAST(:e AS TEXT), :w, 1 "
    f"WHERE 1 + {_CARRIED_SQL} <= :limit "
    "ON CONFLICT (user_id, endpoint, window_start) "
    "DO UPDATE SET request_count = rate_limit_buckets.request_count + 1 "
    f"WHERE rate_limit_buckets.request_count + 1 + {_CARRIED_SQL} <= :limit "
    f"RETURNING request_count + {_CARRIED_SQL}"
)


class PostgresRateLimitStore:
    """Backed by the ``rate_limit_buckets`` table (spec 07). Not RLS-scoped.

    The statement is one text for Postgres and SQLite, which a self-hosted install may use.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def take(
        self, user_id: str, endpoint: str, window_start: datetime, *, limit: int, left_ms: int
    ) -> int | None:
        with self._engine.begin() as conn:
            used = conn.execute(
                _TAKE,
                {
                    "u": user_id,
                    "e": endpoint,
                    "w": window_start,
                    "previous": window_start - _WINDOW,
                    "limit": limit,
                    "left_ms": left_ms,
                },
            ).scalar_one_or_none()
        return None if used is None else int(used)


class RateLimitDecision:
    """The headers + verdict for one limit check."""

    def __init__(self, *, limit: int, remaining: int, reset_epoch: int) -> None:
        self.limit = limit
        self.remaining = remaining
        self.reset_epoch = reset_epoch

    def headers(self) -> dict[str, str]:
        return {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(self.remaining),
            "X-RateLimit-Reset": str(self.reset_epoch),
        }


def _wall_clock() -> datetime:
    return datetime.now(UTC)


class RateLimiter:
    """Per-user, per-endpoint, per-minute limiter over a sliding count (§6).

    Requests are counted per calendar minute of ``clock()``. The minute before weighs in
    with the part of it that the last 60 seconds still cover, as if its requests had been
    spread evenly (R9-362). Without it a burst across the turn of a minute was counted in
    two minutes and reached twice the limit. Now a used up limit comes back evenly over
    the next minute: one request at its start, all of it by its end. ``Reset`` and
    ``Retry-After`` name the end of the current minute, when a refused caller can go on.
    ``clock`` defaults to the
    wall clock; tests hold it still (R9-356) so a request count cannot be split
    by the minute turning mid-test.
    """

    def __init__(
        self,
        store: RateLimitStore,
        *,
        default_limit: int = 60,
        per_endpoint: dict[str, int] | None = None,
        clock: Callable[[], datetime] = _wall_clock,
    ) -> None:
        self._store = store
        self._default = default_limit
        self._limits = dict(per_endpoint or {})
        self._clock = clock

    def limit_for(self, endpoint: str) -> int:
        return self._limits.get(endpoint, self._default)

    def with_clock(self, clock: Callable[[], datetime]) -> RateLimiter:
        """A new limiter with the same store and limits that reads ``clock``."""
        return RateLimiter(
            self._store,
            default_limit=self._default,
            per_endpoint=self._limits,
            clock=clock,
        )

    def check(
        self, user_id: str, endpoint: str, *, now: datetime | None = None
    ) -> RateLimitDecision:
        """Count this request; raise :class:`RateLimitExceededError` if over limit.

        Returns the :class:`RateLimitDecision` (headers) when allowed. ``now``
        overrides the limiter's clock for this one check.
        """
        moment = now or self._clock()
        window_start = moment.replace(second=0, microsecond=0)
        reset_epoch = int(window_start.timestamp()) + _WINDOW_SECONDS
        limit = self.limit_for(endpoint)
        left_ms = (window_start + _WINDOW - moment) // timedelta(milliseconds=1)
        used = self._store.take(user_id, endpoint, window_start, limit=limit, left_ms=left_ms)
        if used is None:
            raise RateLimitExceededError(
                "rate limit exceeded",
                context={
                    "limit": str(limit),
                    "remaining": "0",
                    "reset": str(reset_epoch),
                    "retry_after": str(max(0, reset_epoch - int(moment.timestamp()))),
                },
            )
        return RateLimitDecision(limit=limit, remaining=limit - used, reset_epoch=reset_epoch)


def build_rate_limiter(
    config: APIConfig, engine: Engine | None, *, per_endpoint: dict[str, int] | None = None
) -> RateLimiter:
    """The §6 limiter: Postgres-backed when an engine exists + configured, else in-memory.

    One builder for every process that takes messages, so they have the same limits, and on
    Postgres count in the same buckets. ``per_endpoint`` adds limits of a surface's own.
    """
    limits = {
        "messages": config.rate_limit_messages,
        MESSAGE_CHECK: 3 * config.rate_limit_messages,
        "runs": config.rate_limit_runs,
        "author": config.rate_limit_author,
        **(per_endpoint or {}),
    }
    store: RateLimitStore
    if config.rate_limit_backend == "postgres" and engine is not None:
        store = PostgresRateLimitStore(engine)
    else:
        store = InMemoryRateLimitStore()
    return RateLimiter(store, default_limit=config.rate_limit_default, per_endpoint=limits)


def enforce_rate_limit(request: Request, user_id: str, endpoint_key: str) -> RateLimitDecision:
    """Count this request against ``endpoint_key``, or refuse it (429) over the limit.

    For a route that has to look at the request first: a person in crisis is answered over
    the message limit too (R9-403). Every other route uses :func:`rate_limit`.
    """
    decision: RateLimitDecision | None = getattr(request.state, "rate_limit_decision", None)
    if decision is None or getattr(request.state, "rate_limit_counted", None) != (
        user_id,
        endpoint_key,
    ):
        # Not counted yet. A route that must refuse before reading its body (the upload
        # route) counts the request earlier and leaves the decision here.
        limiter: RateLimiter = request.app.state.rate_limiter
        decision = limiter.check(user_id, endpoint_key)
    # A route that returns its OWN StreamingResponse copies the headers on from here.
    request.state.rate_limit_decision = decision
    return decision


def rate_limit(endpoint_key: str) -> Callable[..., Awaitable[None]]:
    """Build a FastAPI dependency that enforces the limit for ``endpoint_key``.

    Depends on ``get_current_user`` so authentication (which sets the RLS
    contextvar) is guaranteed to run first. On allow, sets ``X-RateLimit-*``
    headers on the response; on exceed, raises :class:`RateLimitExceededError`
    (429 + headers, via the handler). The limiter is ``app.state.rate_limiter``.
    """
    # Imported here to avoid a circular import (auth.deps → errors → ...).
    from fastapi import Depends

    from persona_api.auth import AuthenticatedUser, get_current_user

    async def _dep(
        request: Request,
        response: Response,
        user: AuthenticatedUser = Depends(get_current_user),
    ) -> None:
        decision = enforce_rate_limit(request, user.id, endpoint_key)
        # For normal (JSON) responses, headers on the injected Response merge into
        # the final response. For a route that returns its OWN StreamingResponse,
        # they DON'T (FastAPI doesn't merge into a route-constructed Response).
        for key, value in decision.headers().items():
            response.headers[key] = value

    return _dep
