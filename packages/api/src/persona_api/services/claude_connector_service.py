"""What the Claude connector can do: list personas, prepare a turn, save a turn.

The page asks Claude itself, on the viewer's own plan. This side says who the persona is and
what it remembers, and stores the turn afterwards. Nothing here calls a paid model, queues a
job or touches credits.

**What a saved turn costs later.** It is only episodic memory: one chunk for the turn and one
per fact. There is no ``conversations`` or ``messages`` row, and those rows are where synthesis,
the title jobs, the chat list and the wellbeing gate find their work. The two background jobs
that read episodic memory itself, the consolidation engine and the core block refresh, skip a
chunk that came from here (:mod:`persona.stores.connector_chunks`). What the user asks for in
our own chat may still recall it, and is charged as any chat is: a reply, or a file made from
what the persona remembers.

**Saving twice.** Each chunk id is built from the owner, the persona and the turn id, and the
database takes the first write only. The owner is in the id, so nobody can guess or block
another person's turn. A second save with the same turn id and other content changes nothing.

**Deleting.** A turn takes its facts with it (:func:`forget_chunks`); a fact goes alone. The
deleted turn's id is marked in ``forgotten_conversations``, so a late retry does not bring it
back. A turn that is still there needs no mark for a deleted fact: its id is taken.

Everything runs as the user named in ``current_user_id``, so row level security applies. The
functions are synchronous and touch the database: call them off the event loop.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from contextlib import suppress
from datetime import UTC, datetime
from itertools import pairwise
from typing import TYPE_CHECKING, Literal, Protocol

from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores.connector_chunks import (
    CLAUDE_CONNECTOR_CHUNK_SOURCE,
    CLAUDE_CONNECTOR_FACT_SOURCE,
)
from persona_runtime.emotional.converter import convert_text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from persona_api.db.models import forgotten_conversations
from persona_api.services import persona_service
from persona_api.services.conversation_memory_forget import is_forgotten

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from persona.stores.episodic import EpisodicStore
    from persona_runtime.turn_preparer import PreparedTurn, TurnPreparer
    from sqlalchemy import Engine

    from persona_api.services.prepared_memory_watch import PreparedMemoryWatch

__all__ = [
    "MAX_FACTS",
    "EmptyTextError",
    "TurnSource",
    "fact_ids",
    "forget_chunks",
    "list_personas",
    "prepare_turn",
    "save_turn",
    "turn_id_of",
]

#: More personas than anyone keeps; the list is one page.
MAX_PERSONAS = 200

#: Facts one turn can carry. Also how many ids :func:`fact_ids` names.
MAX_FACTS = 10

_WRITTEN_BY = "claude.connector"
_CHUNK_MARK = "::episodic::claude_"
_CHUNK_TAIL = re.compile(r"([0-9a-f]{32})(?:_[0-9]{1,3})?")


class EmptyTextError(ValueError):
    """A message, reply or fact holds nothing once control characters are gone."""


class TurnSource(Protocol):
    """The two things this needs from ``RuntimeFactory``. Both 404 on a persona not the caller's."""

    def build_turn_preparer(
        self, persona_id: str, *, own_turns: Collection[str] = ()
    ) -> TurnPreparer: ...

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
    watch: PreparedMemoryWatch | None = None,
) -> PreparedTurn:
    """The instructions for one message, or the crisis gate's fixed reply. Reads only.

    What was already saved of this chat is not recalled: ``earlier`` has it. ``watch`` counts
    the turns that got no memory although the persona has some, and those with a failed search.
    """
    turns = [(role, _printable(text)) for role, text in earlier]
    own = _own_turns(turns)
    preparer = factory.build_turn_preparer(persona_id, own_turns=own)
    turn = preparer.prepare(_required(_printable(message)), turns)

    def has_memories() -> bool:
        newest = factory.episodic_store_for(persona_id).recent(persona_id, 2 * len(own) + 1)
        return any(chunk.text not in own for chunk in newest)

    if watch is not None:
        watch.saw(turn.memory, failed=turn.recall_failed, has_memories=has_memories)
    return turn


def _own_turns(
    earlier: Sequence[tuple[Literal["user", "assistant"], str]],
) -> frozenset[str]:
    """The finished turns of this chat, as :func:`save_turn` stores them."""
    found = set()
    for (asked_by, asked), (answered_by, answer) in pairwise(earlier):
        if (asked_by, answered_by) == ("user", "assistant"):
            with suppress(EmptyTextError):  # such a turn cannot be saved
                found.add(_turn_text(asked, answer))
    return frozenset(found)


def _turn_text(message: str, reply: str) -> str:
    """One turn as it is stored: no blank lines, and feeling tags as emoji, as in our own chat."""
    said = _required(_no_blank_lines(message))
    answered = _required(_no_blank_lines(convert_text(reply)))
    return f"USER: {said}\nASSISTANT: {answered}"


def save_turn(
    factory: TurnSource,
    *,
    engine: Engine,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    turn_id: str,
    message: str,
    reply: str,
    facts: Sequence[str],
) -> bool:
    """Store one turn and its facts together. ``False`` when this turn id was used before.

    The text is not ours, so it is stored as plain text that cannot look like a section of a
    later prompt: sections are parted by a blank line, and no stored text keeps one.
    """
    store = factory.episodic_store_for(persona_id)
    turn = _digest(owner_id, persona_id, turn_id)
    now = datetime.now(UTC)
    conversation = f"claude_{_digest(owner_id, persona_id, conversation_id)}"

    def chunk(suffix: str, text: str, source: WriteSource, origin: str) -> PersonaChunk:
        chunk_id = f"{persona_id}::episodic::claude_{turn}{suffix}"
        return PersonaChunk(
            id=chunk_id,
            text=text,
            metadata={
                "importance": "0.5",
                "conversation_id": conversation,
                "source": origin,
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

    chunks = [
        chunk("", _turn_text(message, reply), WriteSource.SYSTEM, CLAUDE_CONNECTOR_CHUNK_SOURCE)
    ]
    for n, fact in enumerate(facts):
        line = _required(" ".join(_printable(fact).split()))
        chunks.append(chunk(f"_{n}", line, WriteSource.PERSONA_SELF, CLAUDE_CONNECTOR_FACT_SOURCE))

    def deleted() -> bool:
        with engine.connect() as conn:
            return is_forgotten(
                conn, owner_id=owner_id, persona_id=persona_id, conversation_id=chunks[0].id
            )

    if deleted() or not store.write_once(persona_id, chunks):
        return False
    if deleted():
        # The user deleted it while this retry was writing. The mark is set before the chunks
        # go, so either that delete removed ours or this look finds the mark.
        store.remove_documents(persona_id, [c.id for c in chunks])
        return False
    return True


def turn_id_of(chunk_id: str) -> str | None:
    """The chunk id of the saved turn this chunk is, or is a fact of. ``None`` for any other."""
    # Split first: the id comes from the request, and one pattern over all of it gets slow on a
    # long id that repeats the mark.
    owner, mark, tail = chunk_id.rpartition(_CHUNK_MARK)
    match = _CHUNK_TAIL.fullmatch(tail)
    return f"{owner}{mark}{match[1]}" if owner and match else None


def fact_ids(turn_chunk_id: str) -> list[str]:
    """Every id a fact of this turn can have, in order. Not all of them need to exist."""
    return [f"{turn_chunk_id}_{n}" for n in range(MAX_FACTS)]


def forget_chunks(
    store: EpisodicStore,
    engine: Engine,
    *,
    owner_id: str,
    persona_id: str,
    chunk_ids: Sequence[str],
) -> None:
    """Remove episodic chunks the user asked to forget, from here or not.

    ``persona_id`` must be known to be the caller's. A saved turn takes its facts with it and is
    marked, so a late retry of the save stays refused.
    """
    turns = [i for i in chunk_ids if turn_id_of(i) == i and i.startswith(f"{persona_id}::")]
    if turns:
        owner = {"owner_id": owner_id, "persona_id": persona_id}
        with engine.begin() as conn:
            conn.execute(
                pg_insert(forgotten_conversations).on_conflict_do_nothing(
                    index_elements=["conversation_id"]
                ),
                [{"conversation_id": turn, **owner} for turn in turns],
            )
    facts = [fact for turn in turns for fact in fact_ids(turn)]
    store.remove_documents(persona_id, [*chunk_ids, *facts])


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
