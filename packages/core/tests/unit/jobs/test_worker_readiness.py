"""The fail-open readiness check every producer asks before it queues worker work (R9-353).

Voice asked it first, for ``delegated_turn`` (R9-347). The web chat and the connectors now ask
the same question before a chat turn hands work to the worker, so the answer lives once, here:

* every job type the work needs was seen within the freshness window: ``SEEN``;
* any of them was not: ``NOT_SEEN`` (the producer does not queue, and says so);
* the check itself failed (database error, table missing, an edition without it):
  ``UNKNOWN``, logged once as a warning. The producer queues as before.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger
from persona.jobs.worker_presence import (
    NO_LIVE_WORKER_NOTE,
    PRESENCE_FRESHNESS_SECONDS,
    SEEN_RECENTLY_SQL,
    TASK_NOT_SET_UP_SPOKEN_INSTRUCTION,
    WorkerReadiness,
    worker_readiness,
)
from sqlalchemy.exc import OperationalError, ProgrammingError

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass
class _Result:
    value: object

    def scalar(self) -> object:
        return self.value


@dataclass
class _Conn:
    seen: frozenset[str]
    error: Exception | None
    asked: list[dict[str, Any]] = field(default_factory=list)

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, statement: object, params: dict[str, Any]) -> _Result:
        assert statement is SEEN_RECENTLY_SQL
        self.asked.append(params)
        if self.error is not None:
            raise self.error
        return _Result(params["job_type"] in self.seen)


@dataclass
class _Engine:
    """Answers the presence query from a set of live job types; one transaction per begin()."""

    seen: frozenset[str] = frozenset()
    error: Exception | None = None
    opened: list[_Conn] = field(default_factory=list)

    def begin(self) -> _Conn:
        conn = _Conn(seen=self.seen, error=self.error)
        self.opened.append(conn)
        return conn


class _DownEngine:
    def begin(self) -> object:
        raise RuntimeError("database down")


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


def test_every_needed_job_type_seen_is_seen() -> None:
    engine = _Engine(seen=frozenset({"task_leg", "task_scheduled_fire", "title_refresh"}))
    assert worker_readiness(engine, ("task_scheduled_fire", "task_leg")) is WorkerReadiness.SEEN  # type: ignore[arg-type]
    assert len(engine.opened) == 1, "one short transaction for the whole question"
    assert [a["job_type"] for a in engine.opened[0].asked] == ["task_scheduled_fire", "task_leg"]


def test_no_worker_on_record_is_not_seen(warnings: list[str]) -> None:
    engine = _Engine(seen=frozenset())
    assert worker_readiness(engine, ("task_leg",)) is WorkerReadiness.NOT_SEEN  # type: ignore[arg-type]
    assert warnings == [], "the producer logs its own refusal; the check logs only its failure"


def test_a_live_worker_without_one_of_the_job_types_is_not_seen() -> None:
    """Alive, but it does not run the handler this work needs: nothing would run it."""
    engine = _Engine(seen=frozenset({"task_leg", "title_refresh"}))
    assert (
        worker_readiness(engine, ("task_scheduled_fire", "task_leg"))  # type: ignore[arg-type]
        is WorkerReadiness.NOT_SEEN
    )


def test_each_job_type_is_asked_within_the_one_freshness_window() -> None:
    engine = _Engine(seen=frozenset({"task_leg"}))
    worker_readiness(engine, ("task_leg",))  # type: ignore[arg-type]
    assert engine.opened[0].asked == [
        {"job_type": "task_leg", "window_seconds": PRESENCE_FRESHNESS_SECONDS}
    ]


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("SELECT", {}, Exception("server closed the connection")),
        ProgrammingError("SELECT", {}, Exception('relation "worker_job_types" does not exist')),
    ],
    ids=["database-error", "table-missing"],
)
def test_a_failed_check_is_unknown_and_logs_one_warning(
    error: Exception, warnings: list[str]
) -> None:
    engine = _Engine(error=error)
    assert worker_readiness(engine, ("task_leg",)) is WorkerReadiness.UNKNOWN  # type: ignore[arg-type]
    assert len(warnings) == 1
    assert "readiness" in warnings[0]
    assert "task_leg" in warnings[0]


def test_a_database_that_cannot_open_a_transaction_is_unknown(warnings: list[str]) -> None:
    assert worker_readiness(_DownEngine(), ("task_leg",)) is WorkerReadiness.UNKNOWN  # type: ignore[arg-type]
    assert len(warnings) == 1


def test_asking_about_nothing_is_a_mistake() -> None:
    with pytest.raises(ValueError, match="job type"):
        worker_readiness(_Engine(), ())  # type: ignore[arg-type]


def test_the_chat_and_voice_wordings_live_side_by_side() -> None:
    """One place for what a user is told when background work cannot be set up."""
    assert "background work" in NO_LIVE_WORKER_NOTE.lower()
    assert "try again" in NO_LIVE_WORKER_NOTE.lower()
    assert chr(0x2014) not in NO_LIVE_WORKER_NOTE, "no em dash in user copy"
    assert chr(0x2013) not in NO_LIVE_WORKER_NOTE, "no en dash in user copy"
    assert "could not be set up" in TASK_NOT_SET_UP_SPOKEN_INSTRUCTION
