"""The episodic memories of a connector persona without the turns of the chat that is open.

The caller sends the chat so far with every message, and has saved most of it already. Without
this, a turn of this very chat comes back as an earlier conversation, and takes the place of a
real one.

Our own chat knows its turns by the id of the conversation and the time
(:class:`persona_runtime.retrieval.OwnChat`). ``prepare_turn`` is given neither, so here a saved
turn is one of this chat when both of its sides read the same, after the cleaning that a save
does. A fact goes with the turn it was saved with.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from persona.stores import EpisodicStore

from persona_api.services.claude_connector_service import MAX_FACTS, turn_id_of

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from persona.audit import AuditLogger
    from persona.schema.chunks import PersonaChunk
    from persona.stores.backend import Backend

__all__ = ["OtherChatsStore"]


class OtherChatsStore(EpisodicStore):
    """An episodic store whose searches skip the turns with the texts ``own_turns``.

    What is skipped gives its place to the next best memory.
    """

    def __init__(
        self, *, backend: Backend, audit_logger: AuditLogger, own_turns: Collection[str]
    ) -> None:
        super().__init__(backend=backend, audit_logger=audit_logger)
        self._own_turns = frozenset(own_turns)

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        # Twice: the same words can have been saved in two chats.
        found = super().recent(persona_id, limit + 2 * len(self._own_turns))
        return self._from_others(persona_id, found)[:limit]

    def query(
        self,
        persona_id: str,
        query: str,
        top_k: int,
        **filters: Any,  # noqa: ANN401 - the store's own signature
    ) -> list[PersonaChunk]:
        spare = 2 * len(self._own_turns)
        found = super().query(persona_id, query, top_k + spare, **filters)
        others = self._from_others(persona_id, found)
        if len(others) < top_k and len(found) == top_k + spare:
            # The facts of these turns filled the places. Now room for all of them too.
            found = super().query(persona_id, query, top_k + spare * (1 + MAX_FACTS), **filters)
            others = self._from_others(persona_id, found)
        return others[:top_k]

    def _from_others(self, persona_id: str, found: Sequence[PersonaChunk]) -> list[PersonaChunk]:
        if not self._own_turns:
            return list(found)
        turn_of = {c.id: turn_id_of(c.id) for c in found}
        words = {c.id: c.text for c in found}
        elsewhere = sorted({t for t in turn_of.values() if t is not None and t not in words})
        if elsewhere:
            turns = self._backend.current_by_ids(
                persona_id=persona_id, store_kinds=("episodic",), ids=elsewhere
            )
            words |= {c.id: c.text for c in turns}
        return [c for c in found if words.get(turn_of[c.id] or "") not in self._own_turns]
