"""Give memories their second vector, one at a time, inside the app (R9-504).

:class:`WideVectorKeeper` is one thread of low priority in the api, and the only place that
computes these vectors. It does the memories from before the switch and each new one, a moment
after it was saved. So no save waits for the model, nothing has to be started by hand, no second
copy of the model is needed, and what was missed while the model was gone comes back by itself.
It rests as long as it works.

Each memory is one short transaction, so a crash keeps what was done. The model runs before the
transaction, and a row is changed only if it is still there with the text that was read: a memory
that was forgotten meanwhile stays forgotten.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from typing import TYPE_CHECKING, Final

from sqlalchemy import select

from persona.logging import get_logger
from persona.stores.many_languages import ModelNotReadyError, WrongProcessorError
from persona.stores.memory_vectors import WIDE_DIM, made_from, memory_was_saved
from persona.stores.postgres import _memory_chunks, last_saved, wide_is_missing

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy import Engine, Row

    from persona.stores.memory_vectors import WideModel

__all__ = ["WideVectorFill", "WideVectorKeeper"]

_log = get_logger("stores.memory_vectors_fill")

#: How long the keeper waits for a save it is not told about, and after something went wrong.
_IDLE_S: Final = 10.0
_TROUBLE_S: Final = 300.0
#: How long a row that could not be done is left out, so that the others go on.
_SKIP_S: Final = 3600.0
_MOST_SKIPPED: Final = 1000
_NICENESS: Final = 19


class WideVectorFill:
    """Finds rows without a wide vector and fills them. Needs a role that sees every tenant."""

    def __init__(
        self, engine: Engine, model: WideModel, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._engine = engine
        self._model = model
        self._clock = clock
        self._skipped: dict[str, float] = {}

    def load(self) -> None:
        """Load the model, if it is not there yet."""
        self._model.questions(["warm up"])

    def step(self) -> bool:
        """Do the newest memory that waits; return whether there was one.

        One at a time and the newest first, so that a new memory waits for one other at most. One
        that fails is left out for an hour and stays missing, so the hourly check counts it.
        """
        now = self._clock()
        self._skipped = {row: until for row, until in self._skipped.items() if until > now}
        row = _memory_chunks.c
        stmt = (
            select(row.id, row.text, row.content_hash)
            .where(wide_is_missing(self._model.key), row.id.not_in(list(self._skipped)))
            .order_by(last_saved().desc(), row.id)
            .limit(1)
        )
        with self._engine.connect() as conn:
            found = conn.execute(stmt).first()
        if found is None:
            return False
        try:
            self._store(found)
        except ModelNotReadyError:
            raise
        except Exception as exc:
            if len(self._skipped) >= _MOST_SKIPPED:
                raise  # not one memory but something general: the keeper rests and tries again
            self._skipped[str(found.id)] = self._clock() + _SKIP_S
            _log.warning(
                "a memory got no many-language vector; again in an hour ({n} so far, {why})",
                n=len(self._skipped),
                why=type(exc).__name__,
            )
        return True

    def _store(self, row: Row[tuple[str, str, str]]) -> None:
        [vector] = self._model.texts([str(row.text)])
        if len(vector) != WIDE_DIM:
            msg = f"the vectors of {self._model.key!r} do not have {WIDE_DIM} numbers"
            raise ValueError(msg)
        chunk = _memory_chunks.c
        stmt = (
            _memory_chunks.update()
            .where(chunk.id == row.id, chunk.content_hash == row.content_hash)
            .values(
                embedding_wide=vector,
                embedding_wide_of=made_from(self._model.key, str(row.content_hash)),
            )
        )
        with self._engine.begin() as conn:
            conn.execute(stmt)


class WideVectorKeeper:
    """Runs :class:`WideVectorFill` in the background until :meth:`close`."""

    def __init__(self, fill: WideVectorFill, *, idle_s: float = _IDLE_S) -> None:
        self._fill = fill
        self._idle_s = idle_s
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="memory-vectors", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        """Ask it to end; it does after the memory it is at. The process does not wait for it."""
        self._stop.set()
        memory_was_saved.set()

    def _run(self) -> None:
        # Loaded before the priority goes down: others may wait for the model meanwhile. If it
        # fails, the first memory meets the same and says why.
        with contextlib.suppress(Exception):
            self._fill.load()
        _lower_priority()
        while not self._stop.is_set():
            rest = self._once()
            if rest is None:
                return
            if rest == _TROUBLE_S:
                self._stop.wait(rest)
            else:  # a save ends the rest, so a chat does not wait for it
                memory_was_saved.wait(rest)
                memory_was_saved.clear()

    def _once(self) -> float | None:
        """One memory; how long to rest now, or ``None`` to end for good."""
        began = time.monotonic()
        try:
            did_one = self._fill.step()
        except WrongProcessorError:
            return None  # this machine never can; the model has said so
        except Exception as exc:  # noqa: BLE001 - it tries again; searches stay whole without it
            why = str(exc) if isinstance(exc, ModelNotReadyError) else type(exc).__name__
            _log.warning("many-language vectors wait: {why}", why=why)
            return _TROUBLE_S
        return time.monotonic() - began if did_one else self._idle_s


def _lower_priority() -> None:
    if sys.platform.startswith("linux"):
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), _NICENESS)
        except OSError as exc:
            _log.warning("the memory vector thread keeps its priority: {err}", err=str(exc))
