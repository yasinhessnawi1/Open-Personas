"""Give stored memories their second vector, a few at a time, inside the app (R9-504).

:class:`WideVectorKeeper` is one thread of low priority in the process that has the model loaded
already. It does the memories from before the switch, the long ones a save leaves to it, and
those that were saved while the model was missing or by a process without it. So nothing has to
be started by hand, and no second copy of the model is needed. It rests as long as it works.

Each batch is one short transaction, so a crash keeps what was done. The model runs before the
transaction, and a row is changed only if it still holds the text that was read.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import TYPE_CHECKING, Final

from sqlalchemy import bindparam, select

from persona.logging import get_logger
from persona.stores.many_languages import ModelNotReadyError
from persona.stores.memory_vectors import WIDE_DIM, made_from
from persona.stores.postgres import _memory_chunks, wide_is_missing

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Engine, Row

    from persona.stores.memory_vectors import WideModel

__all__ = ["WideVectorFill", "WideVectorKeeper"]

_log = get_logger("stores.memory_vectors_fill")

_BATCH: Final = 4
#: How long the keeper waits when nothing is missing, and after something went wrong.
_IDLE_S: Final = 10.0
_TROUBLE_S: Final = 300.0
_NICENESS: Final = 19


class WideVectorFill:
    """Finds rows without a wide vector and fills them. Needs a role that sees every tenant."""

    def __init__(self, engine: Engine, model: WideModel) -> None:
        self._engine = engine
        self._model = model

    def step(self, batch: int = _BATCH) -> int:
        """Fill the newest ``batch`` of the missing ones; return how many were read.

        The newest first: they are what a person's next message is likely to need.
        """
        row = _memory_chunks.c
        stmt = (
            select(row.id, row.text, row.content_hash)
            .where(wide_is_missing(self._model.key))
            .order_by(row.created_at.desc(), row.id)
            .limit(batch)
        )
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).all()
        if rows:
            self._store(sorted(rows, key=lambda one: str(one.id)))
        return len(rows)

    def _store(self, rows: Sequence[Row[tuple[str, str, str]]]) -> None:
        vectors = self._model.texts([str(row.text) for row in rows])
        if any(len(vector) != WIDE_DIM for vector in vectors):
            msg = f"the vectors of {self._model.key!r} do not have {WIDE_DIM} numbers"
            raise ValueError(msg)
        chunk = _memory_chunks.c
        stmt = (
            _memory_chunks.update()
            .where(chunk.id == bindparam("row_id"), chunk.content_hash == bindparam("read_hash"))
            .values(embedding_wide=bindparam("vector"), embedding_wide_of=bindparam("made"))
        )
        # In id order, like every other writer of these rows, so two cannot wait in a circle.
        with self._engine.begin() as conn:
            for row, vector in zip(rows, vectors, strict=True):
                values = {
                    "row_id": row.id,
                    "read_hash": row.content_hash,
                    "vector": vector,
                    "made": made_from(self._model.key, str(row.content_hash)),
                }
                conn.execute(stmt, values)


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
        """Ask it to end; it does after the batch it is in. The process does not wait for it."""
        self._stop.set()

    def _run(self) -> None:
        _lower_priority()
        while not self._stop.is_set():
            self._stop.wait(self._once())

    def _once(self) -> float:
        """One batch; how long to rest now."""
        began = time.monotonic()
        try:
            read = self._fill.step()
        except Exception as exc:  # noqa: BLE001 - it tries again; searches stay whole without it
            why = str(exc) if isinstance(exc, ModelNotReadyError) else type(exc).__name__
            _log.warning("many-language vectors wait: {why}", why=why)
            return _TROUBLE_S
        return time.monotonic() - began if read else self._idle_s


def _lower_priority() -> None:
    if sys.platform.startswith("linux"):
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), _NICENESS)
        except OSError as exc:
            _log.warning("the memory vector thread keeps its priority: {err}", err=str(exc))
