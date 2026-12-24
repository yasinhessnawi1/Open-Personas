"""Turns saved through the Claude connector, told apart from the persona's own.

Such a turn was answered on the caller's own Claude plan and must not cost its owner anything
afterwards, so no background job may hand it to a paid model. It stays in full in the episodic
store and is found by similarity like any other memory.

One saved turn is several rows: the turn, and each fact the caller drew from it. The facts say
again what the turn says, so they take no part in "the newest memories", where ten of them
would push out ten ordinary turns.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection

    from persona.schema.chunks import PersonaChunk
    from persona.stores.backend import Backend

__all__ = [
    "CLAUDE_CONNECTOR_CHUNK_SOURCE",
    "CLAUDE_CONNECTOR_FACT_SOURCE",
    "CLAUDE_CONNECTOR_SOURCES",
    "recent_summarisable",
    "recent_with_sources",
    "recent_without_sources",
]

#: ``metadata["source"]`` of a saved turn, and of a fact saved with one.
CLAUDE_CONNECTOR_CHUNK_SOURCE = "claude_connector"
CLAUDE_CONNECTOR_FACT_SOURCE = "claude_connector_fact"
CLAUDE_CONNECTOR_SOURCES = frozenset({CLAUDE_CONNECTOR_CHUNK_SOURCE, CLAUDE_CONNECTOR_FACT_SOURCE})

_KIND = "episodic"


def recent_without_sources(
    backend: Backend, *, persona_id: str, sources: Collection[str], limit: int
) -> list[PersonaChunk]:
    """The newest ``limit`` episodic chunks that do not come from ``sources``, newest first.

    Postgres filters in the query. Another transport cannot hold connector turns (they need
    ``insert_once``), so there one read of ``limit`` rows is enough.
    """
    by_source = getattr(backend, "recent_by_source", None)
    if by_source is not None:
        found: list[PersonaChunk] = by_source(
            persona_id=persona_id, store_kind=_KIND, sources=sources, exclude=True, limit=limit
        )
        return found
    batch = backend.recent(persona_id=persona_id, store_kind=_KIND, limit=limit)
    return [c for c in batch if c.metadata.get("source") not in sources]


def recent_with_sources(
    backend: Backend, *, persona_id: str, sources: Collection[str], limit: int
) -> list[PersonaChunk]:
    """The newest ``limit`` episodic chunks from ``sources``. None where none can be stored."""
    by_source = getattr(backend, "recent_by_source", None)
    if by_source is None:
        return []
    found: list[PersonaChunk] = by_source(
        persona_id=persona_id, store_kind=_KIND, sources=sources, exclude=False, limit=limit
    )
    return found


def recent_summarisable(backend: Backend, *, persona_id: str, limit: int) -> list[PersonaChunk]:
    """The newest ``limit`` episodic chunks a paid background summary may read."""
    return recent_without_sources(
        backend, persona_id=persona_id, sources=CLAUDE_CONNECTOR_SOURCES, limit=limit
    )
