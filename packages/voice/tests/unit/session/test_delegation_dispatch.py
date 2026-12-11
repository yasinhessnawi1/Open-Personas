"""Unit tests for the voice delegation dispatcher (Spec A9, T10 fail-soft; R9-347 readiness).

On a successful enqueue the dispatcher registers the delegation with the hand-back poller (so the
result comes back); on an enqueue FAILURE it fails soft: it does NOT track (no infinite poll) and
speaks the "couldn't set it up" line. No half-created state is possible either way: voice never
creates anything; the create is the worker's, keyed idempotently.

R9-347: before it enqueues, the dispatcher asks ``worker_job_types`` whether a worker that runs
``delegated_turn`` was seen recently. When none was, it does not enqueue and speaks the same
fail-soft line at once. When the check itself fails, it enqueues as before (fail open).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from loguru import logger
from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona.jobs.worker_presence import PRESENCE_FRESHNESS_SECONDS, SEEN_RECENTLY_SQL
from persona_voice.model.origination_gate import DelegatedTurnIntent
from persona_voice.session.delegation_dispatch import DelegationDispatcher
from sqlalchemy.exc import OperationalError, ProgrammingError

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.asyncio

_ASK = "remind me every morning"


@dataclass
class _FakePoller:
    tracked: list[str]

    def track(self, delegation_key: str) -> None:
        self.tracked.append(delegation_key)


class _RaisingEngine:
    """An engine whose ``begin()`` raises: the database is down for the check and the enqueue."""

    def begin(self) -> object:
        raise RuntimeError("db down")


@dataclass
class _R:
    value: object

    def first(self) -> tuple[object]:
        return (self.value,)

    def scalar(self) -> object:
        return self.value


@dataclass
class _Conn:
    """One transaction: answers the readiness check, records the enqueue."""

    seen: object
    check_error: Exception | None
    statements: list[object] = field(default_factory=list)
    params: list[object] = field(default_factory=list)

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, stmt: object, _params: object = None) -> _R:
        self.statements.append(stmt)
        self.params.append(_params)
        if stmt is SEEN_RECENTLY_SQL:
            if self.check_error is not None:
                raise self.check_error
            return _R(self.seen)
        return _R("job-1")


@dataclass
class _Engine:
    """Hands out a fresh transaction per ``begin()``, as a pooled engine does."""

    seen: object = True
    check_error: Exception | None = None
    opened: list[_Conn] = field(default_factory=list)

    def begin(self) -> _Conn:
        conn = _Conn(seen=self.seen, check_error=self.check_error)
        self.opened.append(conn)
        return conn

    def inserts(self) -> list[object]:
        return [s for c in self.opened for s in c.statements if s is not SEEN_RECENTLY_SQL]


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    """The WARNING-and-above lines logged while the test runs."""
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


def _intent() -> DelegatedTurnIntent:
    return DelegatedTurnIntent(conversation_id="call-1", verbatim_ask=_ASK, persona_id="p1")


async def _dispatch(engine: object) -> tuple[_FakePoller, list[bool]]:
    failed: list[bool] = []

    async def _on_failed() -> None:
        failed.append(True)

    poller = _FakePoller(tracked=[])
    dispatcher = DelegationDispatcher(
        engine=engine,  # type: ignore[arg-type]
        owner_id="owner-1",
        poller=poller,  # type: ignore[arg-type]
        on_failed=_on_failed,
    )
    dispatcher.dispatch(_intent())
    await dispatcher.join()  # awaits the in-flight dispatch task
    return poller, failed


async def test_successful_enqueue_tracks_the_hand_back() -> None:
    engine = _Engine(seen=True)
    poller, failed = await _dispatch(engine)
    # a worker is live and a job landed: tracked for the hand-back; the fail-soft never fired
    assert len(poller.tracked) == 1
    assert failed == []
    assert len(engine.inserts()) == 1


async def test_enqueue_failure_fails_soft_and_does_not_track() -> None:
    poller, failed = await _dispatch(_RaisingEngine())
    # the enqueue failed: the user is told (fail-soft) and NOTHING is tracked (no infinite poll);
    # no half-created state is possible (the durable job never landed).
    assert failed == [True]
    assert poller.tracked == []


async def test_no_live_worker_means_no_enqueue_and_the_caller_is_told_at_once(
    warnings: list[str],
) -> None:
    engine = _Engine(seen=False)
    poller, failed = await _dispatch(engine)
    assert engine.inserts() == [], "no job is written that nothing would run"
    assert failed == [True], "the spoken fail-soft line, not a promise"
    assert poller.tracked == []
    assert len(warnings) == 1
    assert "delegated_turn" in warnings[0]
    assert _ASK not in warnings[0], "no user content in the log"


async def test_the_check_asks_before_the_enqueue_in_its_own_transaction() -> None:
    engine = _Engine(seen=True)
    await _dispatch(engine)
    assert len(engine.opened) == 2, "the enqueue does not reuse the check's transaction"
    assert [c.statements[0] is SEEN_RECENTLY_SQL for c in engine.opened] == [True, False]


async def test_the_check_asks_about_the_delegated_turn_type_within_the_freshness_window() -> None:
    """The question is about the job voice is about to enqueue, not another type."""
    engine = _Engine(seen=True)
    await _dispatch(engine)
    check = engine.opened[0]
    assert check.statements[0] is SEEN_RECENTLY_SQL
    assert check.params[0] == {
        "job_type": DELEGATED_TURN_JOB_TYPE,
        "window_seconds": PRESENCE_FRESHNESS_SECONDS,
    }
    assert DELEGATED_TURN_JOB_TYPE == "delegated_turn"


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("SELECT", {}, Exception("server closed the connection")),
        ProgrammingError("SELECT", {}, Exception('relation "worker_job_types" does not exist')),
    ],
    ids=["database-error", "table-missing"],
)
async def test_a_failed_check_fails_open_and_enqueues_on_a_fresh_transaction(
    error: Exception, warnings: list[str]
) -> None:
    engine = _Engine(check_error=error)
    poller, failed = await _dispatch(engine)
    assert failed == []
    assert len(poller.tracked) == 1, "delegation is as available as before the check existed"
    assert len(engine.inserts()) == 1
    assert len(engine.opened) == 2
    assert engine.opened[1].statements[0] is not SEEN_RECENTLY_SQL, (
        "the enqueue runs in a new transaction, not the one the failed check aborted"
    )
    assert len(warnings) == 1
    assert "readiness" in warnings[0]
    assert _ASK not in warnings[0]
