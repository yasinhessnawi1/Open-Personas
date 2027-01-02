"""Counts the connector's turns that got no memory although the persona has some.

Such a turn looks fine from here: the answer comes, and only the person notices that the persona
has forgotten them. So each UTC day is counted in this process, as the searches of
:mod:`persona.stores.memory_vectors` are: no table, and a restart starts the day again. The log
gets the numbers of a day with the first turn of a later one, and one warning on a day that is
much worse than the last. Numbers only: no text, name or id.

What it costs a turn: nothing when the turn has a memory. Otherwise one read of one row, after
the turn is prepared. An error in here never reaches the turn.
"""

from __future__ import annotations

import threading
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Final

from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona_runtime.prompt import MemoryState

__all__ = ["PreparedMemoryWatch"]

_log = get_logger("api.prepared_memory")

#: A day is a jump from this many on, and only when it has this many times the last day's.
_JUMP_FROM: Final = 10
_JUMP_TIMES: Final = 3


def _today() -> date:
    return datetime.now(UTC).date()


class PreparedMemoryWatch:
    """The count of one server. Safe to use from many threads."""

    def __init__(self, today: Callable[[], date] = _today) -> None:
        self._today = today
        self._lock = threading.Lock()
        self._day = today()
        self._turns = self._missed = self._missed_before = 0

    def saw(self, memory: MemoryState | None, *, has_memories: Callable[[], bool]) -> None:
        """Count one prepared turn. ``has_memories`` is asked only when nothing was found.

        After an error in recall it is not asked: the database may be what failed, and the turn
        would wait for it twice. That turn counts as one that missed something.
        """
        if memory is None:
            return
        try:
            self._add(missed=memory == "unavailable" or (memory == "none" and has_memories()))
        except Exception as exc:  # noqa: BLE001 - a count never costs anybody their turn
            _log.warning("a prepared turn was not counted error={kind}", kind=type(exc).__name__)

    def _add(self, *, missed: bool) -> None:
        with self._lock:
            ended = self._end_day()
            self._turns += 1
            self._missed += missed
            missed_now, before = self._missed, self._missed_before
            limit = max(_JUMP_FROM, _JUMP_TIMES * before)
        if ended is not None:
            _log.info(
                "{missed} of {turns} prepared turns on {day} got no memory although the persona "
                "has some",
                missed=ended[1],
                turns=ended[0],
                day=ended[2].isoformat(),
            )
        # Each number comes once a day, so the warning does too.
        if missed and missed_now == limit:
            _log.warning(
                "{missed} prepared turns today got no memory although the persona has some; the "
                "last day had {before}. Look for failed recalls in this log.",
                missed=missed_now,
                before=before,
            )

    def _end_day(self) -> tuple[int, int, date] | None:
        """Start a new day when there is one, and return the numbers of the last."""
        today = self._today()
        if today == self._day:
            return None
        ended = (self._turns, self._missed, self._day)
        self._missed_before = self._missed
        self._day, self._turns, self._missed = today, 0, 0
        return ended
