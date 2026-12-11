"""Deleting the synthesis markers of conversations that are going (R9-303).

``synthesis_markers`` has no persona column and no foreign key to the interaction it marks, so
no cascade reaches it: whatever deletes a conversation deletes its marker by name. A marker
holds a conversation id and a message count, never content. Cloud only; the community SQLite
schema has no such table, and there this deletes nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, inspect

from persona_api.db.models import synthesis_markers as synthesis_markers_t

if TYPE_CHECKING:
    from collections.abc import Collection

    from sqlalchemy import Select
    from sqlalchemy.engine import Connection

__all__ = ["delete_conversation_markers"]

#: The ``interaction_kind`` of a conversation's marker.
CONVERSATION_KIND = "conversation"


def delete_conversation_markers(
    conn: Connection,
    *,
    owner_id: str,
    conversation_ids: Collection[str] | Select[Any],
) -> int:
    """Delete ``owner_id``'s markers of these conversations in ``conn``'s transaction.

    Owner scoped: a conversation id is never taken as proof of whose marker it is. Returns the
    markers deleted (0 where the table does not exist).
    """
    if not inspect(conn).has_table(synthesis_markers_t.name):
        return 0
    markers = synthesis_markers_t.c
    result = conn.execute(
        delete(synthesis_markers_t).where(
            markers.owner_id == owner_id,
            markers.interaction_kind == CONVERSATION_KIND,
            markers.interaction_id.in_(conversation_ids),
        )
    )
    return int(result.rowcount)
