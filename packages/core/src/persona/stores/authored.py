"""Which stored facts and views the owner wrote, and what makes them match the persona's text.

The self-facts and worldview stores hold two kinds of entry side by side: those written from the
persona's own text, and those that came later (a learned autonomy level, the record of a tool the
user allowed). Only the first kind follows the text, so a save has to tell them apart before it
retires anything (R9-390). Pure functions; :class:`persona.registry.PersonaRegistry` applies them.

**How an authored entry is told apart.** The OLDEST stored version of its chain was written with
source ``user`` and :data:`AUTHORED_REASON`, which every release of the registry has written and no
other writer does, and its newest version is the owner's too. Neither the source alone nor the
newest version alone is enough: a rollback of a learned chain is written with source ``user``.
Anything that does not match is left as it is.
"""

from __future__ import annotations

from itertools import count
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from persona.schema.chunks import PersonaChunk, WriteSource, authored_chunk_id
from persona.stores.versioning import current_version

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

__all__ = ["AUTHORED_REASON", "AuthoredPlan", "plan_authored"]

#: The reason on every entry the registry writes. It is how rows already stored are recognised,
#: so it must never change, although it is also written for an edit.
AUTHORED_REASON = "initial persona load"


class AuthoredPlan(BaseModel):
    """What to write so that the authored entries match the text.

    Attributes:
        writes: Entries to append, each under the chain it belongs to.
        retire: Current versions the text no longer holds and nothing replaces.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    writes: tuple[PersonaChunk, ...] = ()
    retire: tuple[PersonaChunk, ...] = ()

    @property
    def is_empty(self) -> bool:
        """True when the store already matches the text."""
        return not self.writes and not self.retire


def plan_authored(
    existing: Iterable[PersonaChunk],
    wanted: Sequence[PersonaChunk],
    *,
    persona_id: str,
    store_kind: str,
) -> AuthoredPlan:
    """Compare every stored version of one kind with what the text holds now.

    Entries are matched by content and never by position, so taking out the first line does not
    rewrite the others. In order: an entry already current stays untouched; a line whose wording
    is current but whose details changed continues that chain; a line that was retired continues
    its own old chain; each other new line replaces an entry that is gone, in order; what is left
    over is added or retired. Deterministic, so two identical saves plan identical rows.
    """
    rows = list(existing)
    chains = _authored_chains(rows)
    pending = {c.content_hash: c for c in wanted}  # a repeated line is one entry
    gone: dict[str, PersonaChunk] = {}
    resting: dict[str, PersonaChunk] = {}
    kept: set[str] = set()
    for logical_id, chain in chains.items():
        head = current_version(chain, logical_id)
        if head is None:
            resting[logical_id] = chain[-1]
        elif head.content_hash in pending and head.content_hash not in kept:
            kept.add(head.content_hash)
        else:
            # Not in the text, or a second copy of a line another chain already holds: older
            # releases matched lines by position, so removing the first left the last one twice.
            gone[logical_id] = head
    todo = [c for content_hash, c in pending.items() if content_hash not in kept]

    writes: list[PersonaChunk] = []

    def continue_chains(candidates: dict[str, PersonaChunk], *, same: str) -> None:
        """Give each line still to write the first candidate chain that agrees on ``same``."""
        for chunk in list(todo):
            match = next(
                (i for i, old in candidates.items() if getattr(old, same) == getattr(chunk, same)),
                None,
            )
            if match is not None:
                del candidates[match]
                todo.remove(chunk)
                writes.append(_in_chain(chunk, match))

    continue_chains(gone, same="text")
    continue_chains(resting, same="content_hash")
    for chunk, logical_id in zip(list(todo), list(gone), strict=False):
        del gone[logical_id]
        todo.remove(chunk)
        writes.append(_in_chain(chunk, logical_id))

    taken = {i for c in rows for i in (c.id, _logical_id(c))}
    for chunk in todo:
        # The first text a persona gets keeps its position ids. Later additions are named by
        # content: two saves adding different facts at once would share a position id, and the
        # second would overwrite the first row in place.
        new_id = chunk.id
        if chains or new_id in taken:
            new_id = _unused_id(persona_id, store_kind, chunk.content_hash, taken)
        taken.add(new_id)
        writes.append(_in_chain(chunk, new_id))
    return AuthoredPlan(writes=tuple(writes), retire=tuple(gone.values()))


def _authored_chains(rows: Iterable[PersonaChunk]) -> dict[str, list[PersonaChunk]]:
    """The authored chains, each oldest version first, in the order they were first written."""
    chains: dict[str, list[PersonaChunk]] = {}
    for chunk in rows:
        if chunk.provenance is not None:
            chains.setdefault(chunk.provenance.logical_id, []).append(chunk)
    for chain in chains.values():
        chain.sort(key=lambda c: c.provenance.version if c.provenance else 0)
    authored = [(i, chain) for i, chain in chains.items() if _is_authored(chain)]
    authored.sort(key=lambda item: (item[1][0].created_at, item[0]))
    return dict(authored)


def _is_authored(chain: Sequence[PersonaChunk]) -> bool:
    """Whether the registry started this chain and the owner still holds its newest version.

    The oldest row need not be version 1: until September 2026 an edit overwrote the row it
    replaced, so such a chain has lost its beginning.
    """
    first, newest = chain[0].provenance, chain[-1].provenance
    return (
        first is not None
        and newest is not None
        and first.source is WriteSource.USER
        and first.reason == AUTHORED_REASON
        and newest.source is WriteSource.USER
    )


def _unused_id(persona_id: str, store_kind: str, content_hash: str, taken: Collection[str]) -> str:
    """The first content id nothing stored uses, the same for two identical saves."""
    candidates = (authored_chunk_id(persona_id, store_kind, content_hash, n) for n in count())
    return next(i for i in candidates if i not in taken)


def _logical_id(chunk: PersonaChunk) -> str:
    return chunk.provenance.logical_id if chunk.provenance is not None else chunk.id


def _in_chain(chunk: PersonaChunk, logical_id: str) -> PersonaChunk:
    """``chunk`` as the next version of ``logical_id``. The store gives it its physical id."""
    assert chunk.provenance is not None  # the registry builds every chunk with provenance
    provenance = chunk.provenance.model_copy(update={"logical_id": logical_id})
    return chunk.model_copy(update={"id": logical_id, "provenance": provenance})
