"""The daily count of prepared turns without a memory: when it speaks, and that it costs nothing."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

import pytest
from loguru import logger as loguru_logger
from persona_api.services.prepared_memory_watch import PreparedMemoryWatch

if TYPE_CHECKING:
    from collections.abc import Iterator

_DAY = date(2027, 1, 2)


class _Days:
    def __init__(self) -> None:
        self.today = _DAY

    def __call__(self) -> date:
        return self.today


@pytest.fixture
def lines() -> Iterator[list[str]]:
    seen: list[str] = []
    sink = loguru_logger.add(
        lambda line: seen.append(f"{line.record['level'].name} {line.record['message']}"),
        level="INFO",
    )
    yield seen
    loguru_logger.remove(sink)


def _miss(watch: PreparedMemoryWatch, times: int) -> None:
    for _ in range(times):
        watch.saw("none", has_memories=lambda: True)


def test_a_jump_warns_once_and_the_next_day_reports_the_numbers(lines: list[str]) -> None:
    days = _Days()
    watch = PreparedMemoryWatch(days)
    _miss(watch, 9)
    assert lines == []
    _miss(watch, 20)
    assert [line.split(" ")[:2] for line in lines] == [["WARNING", "10"]]

    days.today += timedelta(days=1)
    _miss(watch, 86)  # three times 29 is 87
    assert lines[1:] == [
        "INFO 29 of 29 prepared turns on 2027-01-02 got no memory although the persona has some"
    ]
    _miss(watch, 5)
    assert [line.split(" ")[:2] for line in lines[2:]] == [["WARNING", "87"]]


def test_what_counts_as_missed(lines: list[str]) -> None:
    def never() -> bool:
        pytest.fail("asked although there was no need to")

    days = _Days()
    watch = PreparedMemoryWatch(days)
    watch.saw("found", has_memories=never)
    watch.saw(None, has_memories=never)  # a crisis is no prepared turn
    watch.saw("unavailable", has_memories=never)
    watch.saw("none", has_memories=lambda: False)
    watch.saw("none", has_memories=lambda: True)
    days.today += timedelta(days=1)
    watch.saw("found", has_memories=never)
    assert [line[:28] for line in lines] == ["INFO 2 of 4 prepared turns o"]


def test_a_count_that_fails_never_reaches_the_turn_and_quotes_nothing(lines: list[str]) -> None:
    def broken() -> bool:
        msg = "persona p1 said something private"
        raise RuntimeError(msg)

    PreparedMemoryWatch().saw("none", has_memories=broken)
    assert len(lines) == 1
    assert "RuntimeError" in lines[0]
    assert "private" not in lines[0]
