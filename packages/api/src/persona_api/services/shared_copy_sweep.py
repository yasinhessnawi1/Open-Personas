"""What an owner takes out of a shared persona leaves every member's copy within a day.

A copy follows its owner with the member's next turn (:mod:`persona_api.services.shared_turns`).
Someone who never writes again would keep the older text for as long as the sharing goes on, so
the worker's maintenance looks at every copy once an hour. One that is behind goes back to the
state of a copy just joined: the owner's text of now and nothing indexed from it. The next turn
indexes it again. What the member told it is not touched.

This runs on the worker's event loop, so it never waits and stays small: a few copies a call, no
embedding, and a copy some turn is using is left for the next round (the turn itself has just
taken over the newest text). It holds the same member row a turn holds.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from persona.logging import get_logger
from sqlalchemy import delete, select, update

from persona_api.db.models import (
    memory_chunks,
    persona_share_members,
    persona_shares,
    personas,
    shared_copy,
)
from persona_api.services.shared_definition import NOT_INDEXED, shared_definition_of
from persona_api.services.shared_persona_service import AUTHORED_KINDS

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy import Engine

__all__ = ["COPIES_PER_CALL", "REST_SECONDS", "SharedCopySweep"]

_log = get_logger("api.shared_copies")

#: The maintenance calls every half minute, so a day has room for tens of thousands of copies.
COPIES_PER_CALL = 20
#: From the end of one round over all copies to the start of the next.
REST_SECONDS = 3600.0

_members = persona_share_members.c


class SharedCopySweep:
    """A maintenance hook. Each call looks at the next few copies; safe beside other workers."""

    def __init__(self, platform: Engine, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._platform = platform
        self._clock = clock
        self._after = ""
        self._rest_until: float | None = None

    def __call__(self) -> int:
        """How many copies were behind and have been emptied."""
        if self._rest_until is not None and self._clock() < self._rest_until:
            return 0
        with self._platform.connect() as conn:
            found = conn.execute(
                select(_members.id)
                .where(_members.id > self._after)
                .order_by(_members.id)
                .limit(COPIES_PER_CALL)
            )
            ids = [str(member_id) for member_id in found.scalars()]
        emptied = 0
        for member_id in ids:
            try:
                emptied += self._empty_if_behind(member_id)
            except Exception as exc:  # noqa: BLE001 - one bad copy must not stop the others
                # The kind only: a validation error quotes the persona.
                _log.error(
                    "shared copy not checked membership={mid} error={kind}",
                    mid=member_id,
                    kind=type(exc).__name__,
                )
        if len(ids) < COPIES_PER_CALL:
            self._after, self._rest_until = "", self._clock() + REST_SECONDS
        else:
            self._after, self._rest_until = ids[-1], None
        if emptied:
            _log.info("shared copies emptied of older text count={n}", n=emptied)
        return emptied

    def _empty_if_behind(self, member_id: str) -> bool:
        with self._platform.begin() as conn:
            member = conn.execute(
                select(_members.share_id, _members.copy_id)
                .where(_members.id == member_id)
                .with_for_update(skip_locked=True)
            ).first()
            if member is None:
                return False  # in use, or ended meanwhile
            source = conn.execute(
                select(personas.c.yaml)
                .join(persona_shares, persona_shares.c.persona_id == personas.c.id)
                .where(persona_shares.c.id == member.share_id)
            ).scalar_one()
            held = conn.execute(
                select(personas.c.yaml, personas.c.shared_revision).where(
                    personas.c.id == member.copy_id, shared_copy
                )
            ).one()
            newest = shared_definition_of(source)
            if held.shared_revision == newest.revision:
                return False
            removed = conn.execute(
                delete(memory_chunks).where(
                    memory_chunks.c.persona_id == member.copy_id,
                    memory_chunks.c.kind.in_(AUTHORED_KINDS),
                )
            ).rowcount
            if held.shared_revision == NOT_INDEXED and held.yaml == newest.document:
                # Waiting for its next turn. Rows are only here when a take-over died half way.
                return removed > 0
            conn.execute(
                update(personas)
                .where(personas.c.id == member.copy_id, shared_copy)
                .values(yaml=newest.document, shared_revision=NOT_INDEXED)
            )
        return True
