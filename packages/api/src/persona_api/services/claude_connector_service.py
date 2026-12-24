"""What the Claude connector can do: list personas, prepare a turn, save a turn.

The page asks Claude itself, on the viewer's own plan. This side says who the persona is and
what it remembers, and stores the turn afterwards. Nothing here calls a paid model, queues a
job or touches credits.

**How a saved turn stays free.** It is only episodic memory: one chunk for the turn and one per
fact. There is no ``conversations`` or ``messages`` row, and those rows are where synthesis, the
title jobs, the chat list and the wellbeing gate find their work. The two jobs that read
episodic memory itself, the consolidation engine and the core block refresh, skip a chunk whose
``source`` says it came from here (``persona.stores.engine.recent_summarisable``).

**Saving twice.** Each chunk id is built from the owner, the persona and the turn id, and the
database takes the first write only. The owner is in the id, so nobody can guess or block
another person's turn. A second save with the same turn id and other content changes nothing.

Everything runs as the user named in ``current_user_id``, so row level security applies. The
functions are synchronous and touch the database: call them off the event loop.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, Protocol

from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores.engine import CLAUDE_CONNECTOR_CHUNK_SOURCE
from persona_runtime.emotional.converter import convert_text

from persona_api.services import persona_service

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona.stores.episodic import EpisodicStore
    from persona_runtime.turn_preparer import PreparedTurn, TurnPreparer
    from sqlalchemy import Engine

__all__ = ["EmptyTextError", "TurnSource", "list_personas", "prepare_turn", "save_turn"]

#: More personas than anyone keeps; the list is one page.
MAX_PERSONAS = 200

_WRITTEN_BY = "claude.connector"


class EmptyTextError(ValueError):
    """A message, reply or fact holds nothing once control characters are gone."""


class TurnSource(Protocol):
    """The two things this needs from ``RuntimeFactory``. Both 404 on a persona not the caller's."""

    def build_turn_preparer(self, persona_id: str) -> TurnPreparer: ...

    def episodic_store_for(self, persona_id: str) -> EpisodicStore: ...


def list_personas(engine: Engine) -> list[dict[str, str]]:
    """The caller's personas: id, name and role."""
    rows = persona_service.list_personas(rls_engine=engine, limit=MAX_PERSONAS, offset=0)
    found = [persona_service.summary_of(row) for row in rows]
    return [{"id": p.id, "name": p.name, "role": p.role} for p in found]


def prepare_turn(
    factory: TurnSource,
    *,
    persona_id: str,
    message: str,
    earlier: Sequence[tuple[Literal["user", "assistant"], str]],
) -> PreparedTurn:
    """The instructions for one message, or the crisis gate's fixed reply. Reads only."""
    turns = [(role, _printable(text)) for role, text in earlier]
    return factory.build_turn_preparer(persona_id).prepare(_required(_printable(message)), turns)


def save_turn(
    factory: TurnSource,
    *,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    turn_id: str,
    message: str,
    reply: str,
    facts: Sequence[str],
) -> bool:
    """Store one turn and its facts together. ``False`` when this turn was already stored.

    The text is not ours, so it is stored as plain text that cannot look like a section of a
    later prompt: sections are parted by a blank line, and no stored text keeps one.
    """
    store = factory.episodic_store_for(persona_id)
    turn = _digest(owner_id, persona_id, turn_id)
    now = datetime.now(UTC)
    conversation = f"claude_{_digest(owner_id, persona_id, conversation_id)}"

    def chunk(suffix: str, text: str, source: WriteSource) -> PersonaChunk:
        chunk_id = f"{persona_id}::episodic::claude_{turn}{suffix}"
        return PersonaChunk(
            id=chunk_id,
            text=text,
            metadata={
                "importance": "0.5",
                "conversation_id": conversation,
                "source": CLAUDE_CONNECTOR_CHUNK_SOURCE,
            },
            created_at=now,
            provenance=ChunkProvenance(
                source=source,
                logical_id=chunk_id,
                version=1,
                written_at=now,
                written_by=_WRITTEN_BY,
            ),
        )

    # The feeling tags become emoji, as in our own chat.
    said = _required(_no_blank_lines(message))
    answered = _required(_no_blank_lines(convert_text(reply)))
    chunks = [chunk("", f"USER: {said}\nASSISTANT: {answered}", WriteSource.SYSTEM)]
    chunks += [
        chunk(f"_{n}", _required(" ".join(_printable(fact).split())), WriteSource.PERSONA_SELF)
        for n, fact in enumerate(facts)
    ]
    return store.write_once(persona_id, chunks)


def _digest(*parts: str) -> str:
    """A stable name for ``parts``. JSON keeps ("a", "bc") and ("ab", "c") apart."""
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def _printable(text: str) -> str:
    """``text`` without control characters and broken surrogates, which Postgres refuses."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cs"))


def _no_blank_lines(text: str) -> str:
    # splitlines also breaks on the Unicode line and paragraph separators.
    lines = (line.rstrip() for line in _printable(text).splitlines())
    return "\n".join(line for line in lines if line).strip()


def _required(text: str) -> str:
    if not text.strip():
        raise EmptyTextError
    return text
