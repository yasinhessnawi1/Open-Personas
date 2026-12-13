"""The deferred-digest sink: the concrete :class:`DigestSink` (Spec A6, A6-D-10).

Captures the over-cap PROGRESS chatter that ``CadenceGate`` routes to ``DIGEST`` (the seam A3
defined + named A6 to implement). Three operations:

- :meth:`defer`: the ``DigestSink`` Protocol write: park one chatter line (owner-scoped, RLS).
- :meth:`read_undelivered`: the review's read: the owner's undelivered lines, oldest first,
  WITHOUT marking them.
- :meth:`mark_delivered`: called by the review only after its digest was built: marks the
  lines it showed, by id, in one short statement, and only those still undelivered.

R9-360: the review used to claim the lines (one ``UPDATE ... RETURNING``) before it built the
digest, so a build error answered 500 and the claimed lines were lost. Read, build, then mark
means a failed build loses nothing, and a line deferred during the build is not in the shown
set, so it stays undelivered. The trade: two reviews at once (two tabs) can both read a line
before either marks it, so both show it; the second mark then changes nothing. Showing a
secondary chatter line twice is accepted; losing one is not.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 (a runtime Pydantic field type)
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict
from sqlalchemy import insert, select, update

from persona_api.db.engine import rls_connection
from persona_api.db.models import deferred_digest as deferred_digest_t

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Engine

__all__ = ["DeferredDigestItem", "DeferredDigestStore"]


class DeferredDigestItem(BaseModel):
    """One undelivered chatter line the review folds in (a secondary digest input)."""

    model_config = ConfigDict(frozen=True)

    id: str
    persona_id: str
    content: str
    created_at: datetime
    deferred_reason: str


class DeferredDigestStore:
    """The concrete :class:`~persona_api.approvals.cadence.DigestSink` over ``deferred_digest``."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def defer(self, owner_id: str, persona_id: str, content: str, *, now: datetime) -> None:
        """Park one over-cap chatter line for the morning review (the ``DigestSink`` write)."""
        with rls_connection(self._engine, owner_id) as conn:
            conn.execute(
                insert(deferred_digest_t).values(
                    owner_id=owner_id,
                    persona_id=persona_id,
                    content=content,
                    deferred_reason="progress",
                    created_at=now,
                )
            )

    def read_undelivered(self, owner_id: str) -> list[DeferredDigestItem]:
        """The owner's undelivered chatter, oldest first; nothing is marked (R9-360)."""
        with rls_connection(self._engine, owner_id) as conn:
            rows = (
                conn.execute(
                    select(
                        deferred_digest_t.c.id,
                        deferred_digest_t.c.persona_id,
                        deferred_digest_t.c.content,
                        deferred_digest_t.c.created_at,
                        deferred_digest_t.c.deferred_reason,
                    ).where(
                        deferred_digest_t.c.owner_id == owner_id,
                        deferred_digest_t.c.delivered_at.is_(None),
                    )
                )
                .mappings()
                .all()
            )
        items = [
            DeferredDigestItem(
                id=str(r["id"]),
                persona_id=str(r["persona_id"]),
                content=str(r["content"]),
                created_at=r["created_at"],
                deferred_reason=str(r["deferred_reason"]),
            )
            for r in rows
        ]
        # A stable sort in Python, as before: lines deferred in the same instant keep
        # their stored order.
        return sorted(items, key=lambda i: i.created_at)

    def mark_delivered(self, owner_id: str, ids: Sequence[str], *, now: datetime) -> int:
        """Mark the given lines delivered, by id; returns how many this call marked.

        Only lines still undelivered are touched, so a second review that showed the same
        lines changes nothing (the first delivery time stays), and a line that is not in
        ``ids`` (one deferred while the review was being built) stays undelivered.
        """
        if not ids:
            return 0
        with rls_connection(self._engine, owner_id) as conn:
            result = conn.execute(
                update(deferred_digest_t)
                .where(
                    deferred_digest_t.c.owner_id == owner_id,
                    deferred_digest_t.c.id.in_(list(ids)),
                    deferred_digest_t.c.delivered_at.is_(None),
                )
                .values(delivered_at=now)
            )
        return int(result.rowcount or 0)
