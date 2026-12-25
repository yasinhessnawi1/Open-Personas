"""Rate limiter unit tests (spec 08, T09, §6).

The RateLimiter window/limit logic, its clock and the ``rate_limit`` route dependency over
the InMemory store, and the table's store on a self-hosted SQLite file. The same statement
on Postgres is exercised in the integration suite (it needs a real DB).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from _rate_limit import FROZEN_AT, frozen
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.errors import RateLimitExceededError, register_exception_handlers
from persona_api.middleware.rate_limit import (
    InMemoryRateLimitStore,
    PostgresRateLimitStore,
    RateLimiter,
    RateLimitStore,
    rate_limit,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_T0 = datetime(2026, 5, 28, 12, 0, 30, tzinfo=UTC)  # mid-minute


def test_inmemory_store_satisfies_protocol() -> None:
    assert isinstance(InMemoryRateLimitStore(), RateLimitStore)


def test_under_limit_allows_and_decrements_remaining() -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=3)
    d1 = limiter.check("u", "messages", now=_T0)
    assert d1.limit == 3
    assert d1.remaining == 2
    d2 = limiter.check("u", "messages", now=_T0)
    assert d2.remaining == 1
    d3 = limiter.check("u", "messages", now=_T0)
    assert d3.remaining == 0


def test_over_limit_raises_429_with_headers() -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=2)
    limiter.check("u", "messages", now=_T0)
    limiter.check("u", "messages", now=_T0)
    with pytest.raises(RateLimitExceededError) as exc:
        limiter.check("u", "messages", now=_T0)
    ctx = exc.value.context
    assert ctx["limit"] == "2"
    assert ctx["remaining"] == "0"
    assert "reset" in ctx
    assert "retry_after" in ctx


def test_per_endpoint_limits_override_default() -> None:
    limiter = RateLimiter(
        InMemoryRateLimitStore(), default_limit=60, per_endpoint={"messages": 20, "author": 3}
    )
    assert limiter.limit_for("messages") == 20
    assert limiter.limit_for("author") == 3
    assert limiter.limit_for("anything_else") == 60


def test_separate_users_have_separate_buckets() -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=1)
    limiter.check("user_a", "messages", now=_T0)  # a uses its bucket
    # b still has headroom
    d = limiter.check("user_b", "messages", now=_T0)
    assert d.remaining == 0  # b's first (and only) request


def test_window_rolls_over_at_the_next_minute() -> None:
    store = InMemoryRateLimitStore()
    limiter = RateLimiter(store, default_limit=1)
    limiter.check("u", "messages", now=_T0)
    with pytest.raises(RateLimitExceededError):
        limiter.check("u", "messages", now=_T0)
    # next minute → fresh bucket
    next_minute = _T0.replace(minute=1)
    d = limiter.check("u", "messages", now=next_minute)
    assert d.remaining == 0  # first request of the new window


def test_separate_endpoints_have_separate_buckets() -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=1)
    limiter.check("u", "messages", now=_T0)
    # a different endpoint for the same user is independent
    d = limiter.check("u", "runs", now=_T0)
    assert d.remaining == 0


# R9-356: the limiter reads its clock on every check. A test that sends
# limit + 1 requests against the wall clock fails whenever the minute turns
# between the last allowed request and the one that should be refused.

_LAST_SECOND = datetime(2026, 5, 28, 12, 0, 59, 900_000, tzinfo=UTC)
_NEXT_MINUTE = datetime(2026, 5, 28, 12, 1, 0, 100_000, tzinfo=UTC)
_T0_RESET = int(datetime(2026, 5, 28, 12, 1, 0, tzinfo=UTC).timestamp())


def _stepping_clock(*moments: datetime) -> Callable[[], datetime]:
    """A clock that answers each moment in turn (one per check)."""
    pending = iter(moments)
    return lambda: next(pending)


def _crossing_clock() -> Callable[[], datetime]:
    """Three reads in the last tenth of a minute, the fourth just after it turns."""
    return _stepping_clock(_LAST_SECOND, _LAST_SECOND, _LAST_SECOND, _NEXT_MINUTE)


def test_a_minute_turning_before_the_fourth_request_lets_it_through() -> None:
    """The R9-356 cause: the fourth of four requests falls in the next minute."""
    limiter = RateLimiter(
        InMemoryRateLimitStore(), per_endpoint={"messages": 3}, clock=_crossing_clock()
    )
    for _ in range(3):
        limiter.check("u", "messages")
    fourth = limiter.check("u", "messages")  # allowed: the one that fits at the turn
    assert fourth.remaining == 0  # R9-362: the minute before still weighs in


def test_a_held_clock_refuses_exactly_the_fourth_request() -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), per_endpoint={"messages": 3}, clock=lambda: _T0)
    remaining = [limiter.check("u", "messages").remaining for _ in range(3)]
    assert remaining == [2, 1, 0]
    with pytest.raises(RateLimitExceededError) as exc:
        limiter.check("u", "messages")
    assert exc.value.context["reset"] == str(_T0_RESET)
    assert exc.value.context["retry_after"] == "30"


def test_an_explicit_now_still_wins_over_the_clock() -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=3, clock=lambda: _T0)
    decision = limiter.check("u", "messages", now=_NEXT_MINUTE)
    next_reset = int(datetime(2026, 5, 28, 12, 2, 0, tzinfo=UTC).timestamp())
    assert decision.reset_epoch == next_reset


def test_with_clock_keeps_the_store_and_the_limits() -> None:
    # 45, not the constructor's own default of 60: a copy that dropped it would show.
    original = RateLimiter(InMemoryRateLimitStore(), default_limit=45, per_endpoint={"messages": 3})
    original.check("u", "messages", now=_T0)
    original.check("u", "messages", now=_T0)
    held = original.with_clock(lambda: _T0)
    assert held is not original
    assert held.limit_for("messages") == 3
    assert held.limit_for("anything_else") == 45
    assert held.check("u", "messages").remaining == 0  # third in the shared bucket
    with pytest.raises(RateLimitExceededError):
        held.check("u", "messages")


# R9-362: the turn of a minute used to hand out a second full limit at once.


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[RateLimitStore]:
    if request.param == "memory":
        yield InMemoryRateLimitStore()
        return
    engine = make_community_engine(tmp_path / "limits.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id="u", email="u@example.test")
    yield PostgresRateLimitStore(engine)
    engine.dispose()


def _allowed(limiter: RateLimiter, tries: int, *, now: datetime) -> int:
    """How many of ``tries`` requests at ``now`` get through."""
    through = 0
    for _ in range(tries):
        try:
            limiter.check("u", "messages", now=now)
        except RateLimitExceededError:
            continue
        through += 1
    return through


def test_a_burst_across_the_turn_of_a_minute_does_not_reach_twice_the_limit(
    store: RateLimitStore,
) -> None:
    limiter = RateLimiter(store, default_limit=20)
    assert _allowed(limiter, 25, now=_LAST_SECOND) == 20
    assert _allowed(limiter, 25, now=_NEXT_MINUTE) == 1  # it was 20


def test_a_used_up_limit_comes_back_evenly_over_the_next_minute(store: RateLimitStore) -> None:
    """Refused tries are not counted, so trying again and again costs nothing."""
    limiter = RateLimiter(store, default_limit=20)
    minute = _T0.replace(second=0)
    _allowed(limiter, 20, now=minute + timedelta(seconds=59))
    got = [_allowed(limiter, 25, now=minute + timedelta(seconds=s)) for s in (61, 75, 90, 119)]
    assert got == [1, 5, 5, 9]
    assert sum(got) == 20
    assert _allowed(limiter, 25, now=minute + timedelta(minutes=3)) == 20  # an idle minute


def test_requests_paced_at_the_limit_are_never_refused(store: RateLimitStore) -> None:
    limiter = RateLimiter(store, default_limit=20)
    minute = _T0.replace(second=0)
    for i in range(60):  # one every three seconds, for three minutes
        limiter.check("u", "messages", now=minute + timedelta(seconds=3 * i))


def test_a_refused_caller_can_go_on_after_the_named_wait(store: RateLimitStore) -> None:
    limiter = RateLimiter(store, default_limit=3)
    _allowed(limiter, 3, now=_T0)
    with pytest.raises(RateLimitExceededError) as exc:
        limiter.check("u", "messages", now=_T0)
    wait = timedelta(seconds=int(exc.value.context["retry_after"]))
    assert limiter.check("u", "messages", now=_T0 + wait).remaining == 0


def test_a_count_above_the_limit_from_before_an_upgrade_does_not_lock_anyone_out(
    tmp_path: Path,
) -> None:
    """The table still holds minutes in which every refused request was counted."""
    engine = make_community_engine(tmp_path / "limits.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id="u", email="u@example.test")
    old = PostgresRateLimitStore(engine)
    for _ in range(50):
        old.take("u", "messages", _T0.replace(second=0), limit=1000, left_ms=0)
    assert _allowed(RateLimiter(old, default_limit=3), 5, now=_NEXT_MINUTE) == 1
    engine.dispose()


def _limited_app(limiter: RateLimiter) -> TestClient:
    """A bare app with one route behind the real ``rate_limit`` dependency."""
    app = FastAPI()
    register_exception_handlers(app)
    app.state.rate_limiter = limiter

    @app.post("/limited", dependencies=[Depends(rate_limit("messages"))])
    async def _limited() -> dict[str, bool]:
        return {"ok": True}

    async def _user() -> AuthenticatedUser:
        return AuthenticatedUser(id="u", email=None)

    app.dependency_overrides[get_current_user] = _user
    return TestClient(app)


def test_route_answers_200_to_the_fourth_request_when_the_minute_turns() -> None:
    """The CI symptom of R9-356, reproduced through the route dependency."""
    limiter = RateLimiter(
        InMemoryRateLimitStore(), per_endpoint={"messages": 3}, clock=_crossing_clock()
    )
    with _limited_app(limiter) as c:
        codes = [c.post("/limited").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 200]


def test_route_refuses_exactly_the_fourth_request_on_a_held_clock() -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), per_endpoint={"messages": 3}, clock=lambda: _T0)
    with _limited_app(limiter) as c:
        allowed = [c.post("/limited") for _ in range(3)]
        refused = c.post("/limited")
    assert [r.status_code for r in allowed] == [200, 200, 200]
    assert [r.headers["X-RateLimit-Remaining"] for r in allowed] == ["2", "1", "0"]
    assert refused.status_code == 429
    assert refused.json()["error"] == "rate_limit_exceeded"
    assert refused.headers["X-RateLimit-Limit"] == "3"
    assert refused.headers["X-RateLimit-Remaining"] == "0"
    assert refused.headers["X-RateLimit-Reset"] == str(_T0_RESET)
    assert refused.headers["Retry-After"] == "30"


def test_freezing_an_apps_limiter_keeps_its_store_and_limits() -> None:
    store = InMemoryRateLimitStore()
    limiter = frozen(RateLimiter(store, default_limit=60, per_endpoint={"messages": 1}))
    assert limiter.limit_for("messages") == 1
    limiter.check("u", "messages")
    with pytest.raises(RateLimitExceededError):
        limiter.check("u", "messages")
    window = FROZEN_AT.replace(second=0)
    assert store.take("u", "messages", window, limit=9, left_ms=0) == 2  # the same store
