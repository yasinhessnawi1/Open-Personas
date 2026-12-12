"""The chat doors' worker gate: no live worker, no queued work, a plain sentence (R9-353).

``no_live_worker_refusal`` is the api's one reading of the shared, fail-open
``persona.jobs.worker_presence.worker_readiness``: the note a chat door hands back when no live
worker carries the job types its work needs, or ``None`` to queue as before (a live worker, or
a check that failed). Fake engines, no database; the integration test pins it to Postgres.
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
)
from persona_api.services.worker_gate import (
    SCHEDULED_TASK_WORK,
    TASK_LEG_WORK,
    no_live_worker_refusal,
    worker_gate,
)
from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
from persona_api.tasks.scheduled_fire import TASK_SCHEDULED_FIRE_JOB_TYPE
from sqlalchemy.exc import ProgrammingError

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass
class _Result:
    value: object

    def scalar(self) -> object:
        return self.value


@dataclass
class _Conn:
    engine: _Engine

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, statement: object, params: dict[str, Any]) -> _Result:
        assert statement is SEEN_RECENTLY_SQL
        self.engine.asked.append(params)
        if self.engine.error is not None:
            raise self.engine.error
        return _Result(params["job_type"] in self.engine.live)


@dataclass
class _Engine:
    live: frozenset[str] = frozenset()
    error: Exception | None = None
    asked: list[dict[str, Any]] = field(default_factory=list)

    def begin(self) -> _Conn:
        return _Conn(self)


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


def test_the_work_each_door_needs_is_named_by_its_job_types() -> None:
    """A leg runs on ``task_leg``; a booked or originated task also needs the fire bridge."""
    assert TASK_LEG_WORK == (TASK_LEG_JOB_TYPE,)
    assert SCHEDULED_TASK_WORK == (TASK_SCHEDULED_FIRE_JOB_TYPE, TASK_LEG_JOB_TYPE)


def test_no_worker_on_record_refuses_with_the_note_and_one_warning(warnings: list[str]) -> None:
    engine = _Engine(live=frozenset())
    assert no_live_worker_refusal(engine, TASK_LEG_WORK) == NO_LIVE_WORKER_NOTE  # type: ignore[arg-type]
    assert len(warnings) == 1
    assert TASK_LEG_JOB_TYPE in warnings[0]


def test_a_live_worker_that_does_not_run_the_job_type_refuses() -> None:
    engine = _Engine(live=frozenset({TASK_LEG_JOB_TYPE, "title_refresh"}))
    assert no_live_worker_refusal(engine, SCHEDULED_TASK_WORK) == NO_LIVE_WORKER_NOTE  # type: ignore[arg-type]


def test_a_live_worker_for_every_job_type_lets_the_work_queue(warnings: list[str]) -> None:
    engine = _Engine(live=frozenset({TASK_LEG_JOB_TYPE, TASK_SCHEDULED_FIRE_JOB_TYPE}))
    assert no_live_worker_refusal(engine, SCHEDULED_TASK_WORK) is None  # type: ignore[arg-type]
    assert [a["job_type"] for a in engine.asked] == list(SCHEDULED_TASK_WORK)
    assert {a["window_seconds"] for a in engine.asked} == {PRESENCE_FRESHNESS_SECONDS}
    assert warnings == []


def test_a_failed_check_lets_the_work_queue_and_warns_once(warnings: list[str]) -> None:
    error = ProgrammingError("SELECT", {}, Exception('relation "worker_job_types" does not exist'))
    engine = _Engine(error=error)
    assert no_live_worker_refusal(engine, TASK_LEG_WORK) is None  # type: ignore[arg-type]
    assert len(warnings) == 1
    assert "readiness" in warnings[0]


def test_a_gate_asks_only_when_called() -> None:
    """Built once per door; the query runs only when a turn is about to queue work."""
    engine = _Engine(live=frozenset({TASK_LEG_JOB_TYPE}))
    gate = worker_gate(engine, TASK_LEG_WORK)  # type: ignore[arg-type]
    assert engine.asked == []
    assert gate() is None
    assert len(engine.asked) == 1
