"""The worker-presence contract both sides share (R9-347).

The worker publishes the job types it carries; voice asks whether one was seen recently before
it enqueues. Both statements live here, in core, because persona_voice cannot import
persona_api. The api-side test ``test_worker_job_types_contract`` pins them to the real table.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona.jobs.worker_presence import (
    PRESENCE_FRESHNESS_SECONDS,
    PRESENCE_REFRESH_SECONDS,
    PUBLISH_SQL,
    SEEN_RECENTLY_SQL,
    WORKER_JOB_TYPES_TABLE,
    publish_job_types,
    worker_seen_recently,
)


@dataclass
class _Result:
    value: object

    def scalar(self) -> object:
        return self.value


@dataclass
class _Conn:
    answer: object = True
    calls: list[tuple[object, Any]] = field(default_factory=list)

    def execute(self, statement: object, params: Any = None) -> _Result:  # noqa: ANN401
        self.calls.append((statement, params))
        return _Result(self.answer)


def test_the_table_is_named_once() -> None:
    assert WORKER_JOB_TYPES_TABLE == "worker_job_types"
    assert f"INTO {WORKER_JOB_TYPES_TABLE} " in str(PUBLISH_SQL)
    assert f"FROM {WORKER_JOB_TYPES_TABLE} " in str(SEEN_RECENTLY_SQL)


def test_the_refresh_is_well_inside_the_freshness_window() -> None:
    """A live worker refreshes several times per window, so one slow beat never reads as dead."""
    assert PRESENCE_REFRESH_SECONDS == 60
    assert PRESENCE_FRESHNESS_SECONDS == 300
    assert PRESENCE_FRESHNESS_SECONDS >= 3 * PRESENCE_REFRESH_SECONDS


def test_both_statements_use_the_database_clock_only() -> None:
    """Written and compared with the database's ``now()``: two hosts' clocks never meet."""
    publish, seen = str(PUBLISH_SQL), str(SEEN_RECENTLY_SQL)
    assert "now()" in publish
    assert ":last_seen_at" not in publish
    assert "now()" in seen
    assert ":now" not in seen


def test_publish_upserts_one_row_per_job_type() -> None:
    conn = _Conn()
    publish_job_types(conn, ["title_refresh", DELEGATED_TURN_JOB_TYPE])  # type: ignore[arg-type]
    assert len(conn.calls) == 1
    statement, params = conn.calls[0]
    assert statement is PUBLISH_SQL
    assert params == [{"job_type": DELEGATED_TURN_JOB_TYPE}, {"job_type": "title_refresh"}]
    assert "ON CONFLICT (job_type) DO UPDATE" in str(PUBLISH_SQL)


def test_publish_with_no_job_types_writes_nothing() -> None:
    conn = _Conn()
    publish_job_types(conn, [])  # type: ignore[arg-type]
    assert conn.calls == []


@pytest.mark.parametrize("answer", [True, False])
def test_seen_recently_asks_for_one_job_type_within_the_window(answer: bool) -> None:  # noqa: FBT001
    conn = _Conn(answer=answer)
    assert worker_seen_recently(conn, DELEGATED_TURN_JOB_TYPE) is answer  # type: ignore[arg-type]
    statement, params = conn.calls[0]
    assert statement is SEEN_RECENTLY_SQL
    assert params == {
        "job_type": DELEGATED_TURN_JOB_TYPE,
        "window_seconds": PRESENCE_FRESHNESS_SECONDS,
    }


def test_seen_recently_treats_a_null_answer_as_not_seen() -> None:
    conn = _Conn(answer=None)
    assert worker_seen_recently(conn, DELEGATED_TURN_JOB_TYPE) is False  # type: ignore[arg-type]
