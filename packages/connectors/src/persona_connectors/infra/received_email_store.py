"""The concrete ``ReceivedEmails`` over persona-api's ``connector_received_emails`` (R9-415).

**API-coupled** (the table and the RLS contextvar), so it lives in ``infra``. Taking and
finishing a mail are owner-scoped writes on the RLS engine. Looking for what a restart left
open, and deleting old rows, go across owners and run on the dispatch (BYPASSRLS) engine, like
the idle sweep.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from persona_api.db.models import connector_received_emails as received_t
from persona_api.middleware.rls_context import current_user_id
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from persona_connectors.email.inbox import OpenEmail

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import datetime

    from sqlalchemy.engine import Engine

__all__ = ["PostgresReceivedEmailStore"]


class PostgresReceivedEmailStore:
    """Remembers which emails were taken, and which of them have no answer yet."""

    def __init__(self, *, rls_engine: Engine, dispatch_engine: Engine) -> None:
        self._rls = rls_engine
        self._dispatch = dispatch_engine

    @contextlib.contextmanager
    def _owner_scope(self, owner_id: str) -> Iterator[None]:
        token = current_user_id.set(owner_id)
        try:
            yield
        finally:
            current_user_id.reset(token)

    def take(self, mail: OpenEmail, *, now: datetime) -> bool:
        """Write the mail down; ``False`` when it was written down before."""
        with self._owner_scope(mail.owner_id), self._rls.begin() as conn:
            taken = conn.execute(
                pg_insert(received_t)
                .values(
                    owner_id=mail.owner_id,
                    message_key=mail.message_key,
                    received_at=now,
                    reply_to=mail.reply_to,
                    # Postgres takes no NUL in a text.
                    subject=mail.subject.replace("\x00", ""),
                )
                .on_conflict_do_nothing(index_elements=["owner_id", "message_key"])
                # The returned row says whether it is new: ``rowcount`` is -1 after an INSERT.
                .returning(received_t.c.message_key)
            ).scalar_one_or_none()
            return taken is not None

    def finish(self, *, owner_id: str, message_key: str) -> None:
        """Close the mail: nothing more will be sent for it, so its address and subject go."""
        with self._owner_scope(owner_id), self._rls.begin() as conn:
            conn.execute(
                update(received_t)
                .where(received_t.c.owner_id == owner_id, received_t.c.message_key == message_key)
                .values(reply_to=None, subject=None)
            )

    def left_open(self, *, before: datetime) -> list[OpenEmail]:
        """Every owner's mails that were taken before ``before`` and are still open."""
        with self._dispatch.connect() as conn:
            rows = conn.execute(
                select(received_t)
                .where(received_t.c.received_at < before, received_t.c.reply_to.is_not(None))
                .order_by(received_t.c.received_at)
            ).all()
        return [
            OpenEmail(
                owner_id=row.owner_id,
                message_key=row.message_key,
                reply_to=row.reply_to,
                subject=row.subject or "",
            )
            for row in rows
        ]

    def forget(self, *, before: datetime) -> None:
        """Delete the rows of mails that were taken before ``before``."""
        with self._dispatch.begin() as conn:
            conn.execute(delete(received_t).where(received_t.c.received_at < before))
