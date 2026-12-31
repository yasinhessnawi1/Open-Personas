"""Compute the stored memory vectors again with another model, a few rows at a time (R9-504).

A vector says nothing about the text to anybody but its own model, so a new model needs every
row again. Nothing has to stop for it: a search finds rows of both models all along, and each
batch is one short transaction, so a crash keeps what was done and the next run goes on from
there. The way back is the same work with the old model as the goal.

The model runs before the transaction. A row is changed only if it still holds the text that
was read and is still of another model, so a save, a forget or a second run in between wins.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import bindparam, func, select

from persona.logging import get_logger
from persona.stores.postgres import EMBEDDING_DIM, _memory_chunks

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy import Engine, Row

    from persona.stores.memory_vectors import MemoryVectors

__all__ = ["DEFAULT_BATCH", "MemoryRevector"]

_log = get_logger("stores.revector")

DEFAULT_BATCH = 32


class MemoryRevector:
    """Brings every row to the model of ``vectors``. Needs a role that sees every tenant."""

    def __init__(self, engine: Engine, vectors: MemoryVectors) -> None:
        self._engine = engine
        self._vectors = vectors

    def counts(self) -> dict[str, int]:
        """How many rows each model has made, old versions included."""
        model = _memory_chunks.c.embedding_model
        stmt = select(model, func.count()).group_by(model).order_by(model)
        with self._engine.connect() as conn:
            return {str(name): int(rows) for name, rows in conn.execute(stmt).all()}

    def run(
        self, *, batch: int = DEFAULT_BATCH, on_batch: Callable[[int], None] | None = None
    ) -> int:
        """Compute what is left; return how many rows changed. Safe to repeat.

        ``on_batch`` hears the number so far. One pass in id order: a row that was saved again
        meanwhile is skipped, and the next run takes it.
        """
        changed = 0
        after = ""
        while rows := self._next(after, batch):
            after = str(rows[-1].id)
            changed += self._store(rows)
            if on_batch is not None:
                on_batch(changed)
        _log.info("memory vectors computed again rows={n} model={m}", n=changed, m=self._goal)
        return changed

    @property
    def _goal(self) -> str:
        return self._vectors.model

    def _next(self, after: str, batch: int) -> Sequence[Row[tuple[str, str, str]]]:
        row = _memory_chunks.c
        stmt = (
            select(row.id, row.text, row.content_hash)
            .where(row.embedding_model != self._goal, row.id > after)
            .order_by(row.id)
            .limit(batch)
        )
        with self._engine.connect() as conn:
            return conn.execute(stmt).all()

    def _store(self, rows: Sequence[Row[tuple[str, str, str]]]) -> int:
        vectors = self._vectors.embedder(self._goal).encode([str(row.text) for row in rows])
        if any(len(vector) != EMBEDDING_DIM for vector in vectors):
            msg = f"the vectors of {self._goal!r} do not have {EMBEDDING_DIM} numbers"
            raise ValueError(msg)
        chunk = _memory_chunks.c
        stmt = (
            _memory_chunks.update()
            .where(
                chunk.id == bindparam("row_id"),
                chunk.content_hash == bindparam("read_hash"),
                chunk.embedding_model != self._goal,
            )
            .values(embedding=bindparam("vector"), embedding_model=self._goal)
            .returning(chunk.id)
        )
        changed = 0
        # In id order, like every other writer of these rows, so two cannot wait in a circle.
        with self._engine.begin() as conn:
            for row, vector in zip(rows, vectors, strict=True):
                values = {"row_id": row.id, "read_hash": row.content_hash, "vector": vector}
                changed += conn.execute(stmt, values).first() is not None
        return changed
