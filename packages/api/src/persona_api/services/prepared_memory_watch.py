"""Counts the connector's turns that got no memory although the persona has some.

Such a turn looks fine from here: the answer comes, and only the person notices that the persona
has forgotten them. Beside it stands the number of turns with a failed search, also those that
another search still gave a memory: the newest turns can hide that nothing else is found.

Each UTC day is counted in this process, as the searches of :mod:`persona.stores.memory_vectors`
are: no table, and a restart starts the day again. The log gets the numbers of a day with the
first turn of a later one, and for each number one warning on a day that is much worse than the
last. Numbers only: no text, name or id.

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


class _Tally:
    """One number of a day, beside the same number of the day before."""

    def __init__(self, what: str) -> None:
        self.what = what
        self.now = self.before = 0

    def add(self) -> bool:
        """One more. Whether that makes the day a jump: each number comes once, so it warns once."""
        self.now += 1
        return self.now == max(_JUMP_FROM, _JUMP_TIMES * self.before)

    def end_day(self) -> int:
        self.before, self.now = self.now, 0
        return self.before


class PreparedMemoryWatch:
    """The counts of one server. Safe to use from many threads."""

    def __init__(self, today: Callable[[], date] = _today) -> None:
        self._today = today
        self._lock = threading.Lock()
        self._day = today()
        self._turns = 0
        self._missed = _Tally("got no memory although the persona has some")
        self._failed = _Tally("had a search of the memory that failed")

    def saw(
        self, memory: MemoryState | None, *, failed: bool, has_memories: Callable[[], bool]
    ) -> None:
        """Count one prepared turn. ``has_memories`` is asked only when nothing was found.

        After an error in recall it is not asked: the database may be what failed, and the turn
        would wait for it twice. That turn counts as one that missed something.

        Args:
            memory: What the turn's instructions hold; ``None`` in a crisis, which is no turn.
            failed: Whether a search raised an error, also when the turn has a memory.
            has_memories: Whether the persona has any from another chat.
        """
        if memory is None:
            return
        try:
            missed = memory == "unavailable" or (memory == "none" and has_memories())
            self._add([*([self._missed] if missed else []), *([self._failed] if failed else [])])
        except Exception as exc:  # noqa: BLE001 - a count never costs anybody their turn
            _log.warning("a prepared turn was not counted error={kind}", kind=type(exc).__name__)

    def _add(self, tallies: list[_Tally]) -> None:
        with self._lock:
            ended = self._end_day()
            self._turns += 1
            jumps = [(t.now, t.what, t.before) for t in tallies if t.add()]
        if ended is not None:
            day, turns, missed, failed = ended
            _log.info(
                "{turns} prepared turns on {day}: {missed} {what_missed}, {failed} {what_failed}",
                turns=turns,
                day=day.isoformat(),
                missed=missed,
                what_missed=self._missed.what,
                failed=failed,
                what_failed=self._failed.what,
            )
        for now, what, before in jumps:
            _log.warning(
                "{now} prepared turns today {what}; the last day had {before}",
                now=now,
                what=what,
                before=before,
            )

    def _end_day(self) -> tuple[date, int, int, int] | None:
        """Start a new day when there is one, and return the numbers of the last."""
        today = self._today()
        if today == self._day:
            return None
        ended = (self._day, self._turns, self._missed.end_day(), self._failed.end_day())
        self._day, self._turns = today, 0
        return ended
