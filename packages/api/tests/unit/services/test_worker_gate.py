"""The chat doors' worker gate: no live worker, no queued work, a plain sentence (R9-353).

R9-358 adds the approval's reading of the same check: asked after an approved action ran and
its leg was queued, it adds a note rather than refusing (the tests at the end).

``no_live_worker_refusal`` is the api's one reading of the shared, fail-open
``persona.jobs.worker_presence.worker_readiness``: the note a chat door hands back when no live
worker carries the job types its work needs, or ``None`` to queue as before (a live worker, or
a check that failed). Fake engines, no database; the integration test pins it to Postgres.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from loguru import logger
from persona.errors import BackgroundWorkUnavailableError
from persona.jobs.worker_presence import (
    APPROVAL_DONE_NO_LIVE_WORKER_NOTE,
    DECLINE_KEPT_NO_LIVE_WORKER_NOTE,
    NO_LIVE_WORKER_NOTE,
    PRESENCE_FRESHNESS_SECONDS,
    SEEN_RECENTLY_SQL,
    SQLITE_NO_WORKER_NOTE,
)
from persona_api.services.worker_gate import (
    APPROVAL_DONE_NO_LIVE_WORKER,
    DECLINE_KEPT_NO_LIVE_WORKER,
    SCHEDULED_TASK_WORK,
    TASK_LEG_WORK,
    no_live_worker_refusal,
    queued_leg_gate,
    queued_leg_note,
    require_worker_database,
    worker_gate,
)
from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
from persona_api.tasks.hold import (
    APPROVAL_HELD_AT_THE_CAP,
    APPROVAL_HELD_WHILE_PAUSED,
    APPROVAL_HOLD_FAILED,
)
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
    dialect: ClassVar[SimpleNamespace] = SimpleNamespace(name="postgresql")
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


# --- R9-469: SQLite, where no worker can ever run ------------------------------------------


class _SqliteEngine:
    """Has no ``begin``: a query here would fail the test."""

    dialect = SimpleNamespace(name="sqlite")


@pytest.mark.parametrize("work", [TASK_LEG_WORK, SCHEDULED_TASK_WORK])
def test_on_sqlite_every_gate_names_the_database_to_use(
    work: tuple[str, ...], warnings: list[str]
) -> None:
    assert worker_gate(_SqliteEngine(), work)() == SQLITE_NO_WORKER_NOTE  # type: ignore[arg-type]
    assert warnings == [], "nothing is broken, so nothing to warn the operator about"


def test_on_sqlite_an_approval_is_told_that_the_task_waits() -> None:
    assert queued_leg_note(_SqliteEngine()) == APPROVAL_DONE_NO_LIVE_WORKER  # type: ignore[arg-type]


def test_a_route_refuses_on_sqlite_and_never_asks_on_postgres() -> None:
    with pytest.raises(BackgroundWorkUnavailableError) as refused:
        require_worker_database(_SqliteEngine(), TASK_LEG_WORK)  # type: ignore[arg-type]
    assert refused.value.message == SQLITE_NO_WORKER_NOTE

    no_worker = _Engine(live=frozenset())
    require_worker_database(no_worker, TASK_LEG_WORK)  # type: ignore[arg-type]
    assert no_worker.asked == []


def test_the_sqlite_sentence_says_what_to_do() -> None:
    assert "Postgres" in SQLITE_NO_WORKER_NOTE
    assert "PERSONA_COMMUNITY_DB_MODE=auto" in SQLITE_NO_WORKER_NOTE
    assert "later" not in SQLITE_NO_WORKER_NOTE, "waiting never helps there"
    assert chr(0x2014) not in SQLITE_NO_WORKER_NOTE
    assert chr(0x2013) not in SQLITE_NO_WORKER_NOTE


# --- R9-358: an approval carried out while no worker runs task legs ------------------------


def test_an_approval_with_no_worker_on_record_gets_the_note_and_one_warning(
    warnings: list[str],
) -> None:
    """Asked after the action ran and the leg was queued: a note, never a refusal."""
    engine = _Engine(live=frozenset())
    assert queued_leg_note(engine) == APPROVAL_DONE_NO_LIVE_WORKER  # type: ignore[arg-type]
    assert [a["job_type"] for a in engine.asked] == list(TASK_LEG_WORK)
    assert {a["window_seconds"] for a in engine.asked} == {PRESENCE_FRESHNESS_SECONDS}
    assert len(warnings) == 1
    assert TASK_LEG_JOB_TYPE in warnings[0]
    assert "nothing is queued" not in warnings[0], "the leg was queued; the log must not deny it"


def test_an_approval_with_a_live_worker_adds_no_note(warnings: list[str]) -> None:
    engine = _Engine(live=frozenset({TASK_LEG_JOB_TYPE}))
    assert queued_leg_note(engine) is None  # type: ignore[arg-type]
    assert warnings == []


def test_an_approval_whose_check_fails_adds_no_note_and_warns_once(warnings: list[str]) -> None:
    error = ProgrammingError("SELECT", {}, Exception('relation "worker_job_types" does not exist'))
    engine = _Engine(error=error)
    assert queued_leg_note(engine) is None  # type: ignore[arg-type]
    assert len(warnings) == 1
    assert "readiness" in warnings[0]


def test_the_approval_gate_asks_only_when_called() -> None:
    engine = _Engine(live=frozenset())
    gate = queued_leg_gate(engine)  # type: ignore[arg-type]
    assert engine.asked == []
    assert gate() == APPROVAL_DONE_NO_LIVE_WORKER
    assert len(engine.asked) == 1


def test_the_note_is_a_code_apart_from_the_web_s_other_held_notes() -> None:
    assert APPROVAL_DONE_NO_LIVE_WORKER == "held_no_worker"
    assert DECLINE_KEPT_NO_LIVE_WORKER == "declined_no_worker"
    assert APPROVAL_DONE_NO_LIVE_WORKER not in {
        APPROVAL_HELD_WHILE_PAUSED,
        APPROVAL_HELD_AT_THE_CAP,
        APPROVAL_HOLD_FAILED,
    }


def test_the_web_shows_the_sentence_kept_beside_the_other_outage_wording() -> None:
    """The web renders the resolver's note codes from its own catalogue (``approvals.held``);
    its copy of this one is the core sentence, word for word."""
    import json

    import persona_api

    repo = Path(persona_api.__file__).resolve().parents[4]
    catalogue = json.loads(
        (repo / "packages/web/src/i18n/messages/en.json").read_text(encoding="utf-8")
    )
    held = catalogue["approvals"]["held"]
    assert held["heldNoWorker"] == APPROVAL_DONE_NO_LIVE_WORKER_NOTE
    assert held["declinedNoWorker"] == DECLINE_KEPT_NO_LIVE_WORKER_NOTE
    assert chr(0x2014) not in APPROVAL_DONE_NO_LIVE_WORKER_NOTE
    assert chr(0x2013) not in APPROVAL_DONE_NO_LIVE_WORKER_NOTE
    assert "done" in APPROVAL_DONE_NO_LIVE_WORKER_NOTE
    assert "background work" in APPROVAL_DONE_NO_LIVE_WORKER_NOTE
