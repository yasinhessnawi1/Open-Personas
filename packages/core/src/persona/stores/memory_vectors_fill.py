"""Give stored memories their second vector, a few rows at a time (R9-504).

It runs beside the live app. Each batch is one short transaction, so a crash keeps what was
done and the next run does the rest. The model runs before the transaction, and a row is
changed only if it still holds the text that was read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import bindparam, func, select

from persona.stores.memory_vectors import WIDE_DIM, made_from
from persona.stores.postgres import _memory_chunks, wide_is_missing

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy import Engine, Row

    from persona.stores.memory_vectors import WideModel

__all__ = ["DEFAULT_BATCH", "WideVectorFill"]

DEFAULT_BATCH = 16


class WideVectorFill:
    """Finds the rows without a wide vector and fills them. Needs a role that sees every tenant."""

    def __init__(self, engine: Engine, model: WideModel) -> None:
        self._engine = engine
        self._model = model

    def counts(self) -> tuple[int, int]:
        """How many rows have their wide vector, and how many wait. Old versions included."""
        missing = wide_is_missing(self._model.key)
        stmt = select(func.count(), func.count().filter(missing)).select_from(_memory_chunks)
        with self._engine.connect() as conn:
            rows, waiting = conn.execute(stmt).one()
        return int(rows) - int(waiting), int(waiting)

    def run(
        self, *, batch: int = DEFAULT_BATCH, on_batch: Callable[[int], None] | None = None
    ) -> int:
        """One pass in id order; return how many rows were filled. Safe to repeat.

        ``on_batch`` hears the number so far. A row whose text changed while the model ran is
        left for the next run.
        """
        filled = 0
        after = ""
        while rows := self._next(after, batch):
            after = str(rows[-1].id)
            filled += self._store(rows)
            if on_batch is not None:
                on_batch(filled)
        return filled

    def _next(self, after: str, batch: int) -> Sequence[Row[tuple[str, str, str]]]:
        row = _memory_chunks.c
        stmt = (
            select(row.id, row.text, row.content_hash)
            .where(wide_is_missing(self._model.key), row.id > after)
            .order_by(row.id)
            .limit(batch)
        )
        with self._engine.connect() as conn:
            return conn.execute(stmt).all()

    def _store(self, rows: Sequence[Row[tuple[str, str, str]]]) -> int:
        vectors = self._model.texts([str(row.text) for row in rows])
        if any(len(vector) != WIDE_DIM for vector in vectors):
            msg = f"the vectors of {self._model.key!r} do not have {WIDE_DIM} numbers"
            raise ValueError(msg)
        chunk = _memory_chunks.c
        stmt = (
            _memory_chunks.update()
            .where(chunk.id == bindparam("row_id"), chunk.content_hash == bindparam("read_hash"))
            .values(embedding_wide=bindparam("vector"), embedding_wide_of=bindparam("made"))
            .returning(chunk.id)
        )
        filled = 0
        # In id order, like every other writer of these rows, so two cannot wait in a circle.
        with self._engine.begin() as conn:
            for row, vector in zip(rows, vectors, strict=True):
                values = {
                    "row_id": row.id,
                    "read_hash": row.content_hash,
                    "vector": vector,
                    "made": made_from(self._model.key, str(row.content_hash)),
                }
                filled += conn.execute(stmt, values).first() is not None
        return filled
