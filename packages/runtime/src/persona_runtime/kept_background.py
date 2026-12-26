"""What earlier messages of a chat brought, made again for the next prompt.

The reply of each turn keeps what its prompt brought by id (:class:`~.background.Brought`). Here
those ids become the same blocks again, from one bounded read of what is stored now. So a memory
that was deleted, corrected or forgotten since is not in the next prompt.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from persona.logging import get_logger
from persona.skills import count_tokens
from persona.stores.pyramid import GIST_KIND

from persona_runtime.background import Brought, Opening
from persona_runtime.graph_selection import project_node
from persona_runtime.prompt import GraphContext, GraphKnowledgeItem, GraphRecency, RetrievedContext

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from persona.graph.models import ConceptNode
    from persona.graph.protocol import GraphStore
    from persona.schema.chunks import PersonaChunk
    from persona.schema.conversation import ConversationMessage
    from persona.stores.backend import Backend

__all__ = [
    "KEPT_BACKGROUND_SHARE",
    "BackgroundReader",
    "Standing",
    "StoredItems",
    "make_background_reader",
    "standing_openings",
]

_log = get_logger("runtime.kept_background")

#: The stores a block can hold a chunk of. A summary of old memories has a kind of its own.
_CHUNK_KINDS = ("self_facts", "worldview", "episodic", GIST_KIND)

#: What earlier messages brought may take one part in this many of the whole prompt.
KEPT_BACKGROUND_SHARE = 2

#: The most items one prompt reads again. The oldest blocks past it are dropped.
_MOST_ITEMS = 200


@dataclass(frozen=True)
class StoredItems:
    """What is stored now under the ids that were asked for."""

    chunks: Mapping[str, PersonaChunk] = field(default_factory=dict)
    nodes: Mapping[str, ConceptNode] = field(default_factory=dict)


@dataclass(frozen=True)
class Standing:
    """What stands in the next prompt.

    Attributes:
        openings: What each user message opens with, oldest first.
        carried: The codes of the blocks that would stand but could not be read.
    """

    openings: tuple[Opening, ...]
    carried: tuple[str, ...] = ()


class BackgroundReader(Protocol):
    """Reads what is still stored under some ids, for one persona and its owner."""

    def __call__(self, chunk_ids: Sequence[str], node_ids: Sequence[str]) -> StoredItems: ...


def make_background_reader(
    *,
    backend: Backend,
    persona_id: str,
    graph_store: GraphStore | None,
    owner_provider: Callable[[], str | None],
) -> BackgroundReader:
    """The reader over the edition's stores: one query for the chunks, one for the graph.

    The ids come from a stored row, so they are no permission: a chunk must belong to
    ``persona_id`` and a graph node to the owner of the request. Without an owner nothing is
    read from the graph.
    """

    def read(chunk_ids: Sequence[str], node_ids: Sequence[str]) -> StoredItems:
        chunks = (
            backend.current_by_ids(
                persona_id=persona_id, store_kinds=_CHUNK_KINDS, ids=list(chunk_ids)
            )
            if chunk_ids
            else []
        )
        owner_id = owner_provider()
        nodes = (
            graph_store.get_nodes(owner_id, node_ids)
            if graph_store is not None and owner_id and node_ids
            else []
        )
        return StoredItems({c.id: c for c in chunks}, {n.id: n for n in nodes})

    return read


def standing_openings(
    history: Sequence[ConversationMessage],
    *,
    session_id: str,
    reader: BackgroundReader | None,
    render: Callable[[RetrievedContext], str],
    budget: int,
) -> Standing:
    """What each user message of ``history`` opens with in the next prompt, oldest first.

    Args:
        history: The messages of the prompt, with the metadata of the replies.
        session_id: The opaque name of the chat, for the code of a message without a record.
        reader: Reads what is stored under the ids. ``None``: nothing stands.
        render: Writes what a block holds, as the prompt builder does for a new one.
        budget: The most tokens all blocks together may take.

    Returns:
        One opening for each user message. Every one has a mark, also when nothing stands, so
        that a mark the person typed is never the one at the start of a message.
    """
    records = _records(history)
    bare = tuple(
        Opening(record.code if record is not None else _code(session_id, message))
        for message, record in records
    )
    if reader is None:
        return Standing(bare)
    standing = _standing(record for _, record in records)
    wanted = [record for _, record in records if record is not None and record.code in standing]
    if not wanted:
        return Standing(bare)
    try:
        stored = _read(reader, wanted)
        blocks = _blocks(wanted, stored, render)
    except Exception as exc:  # noqa: BLE001 - the turn goes on without; the type only, no text
        _log.warning("kept background not read: {error}", error=type(exc).__name__)
        return Standing(bare, carried=tuple(record.code for record in wanted))
    return Standing(_within(tuple(blocks.get(o.code, o) for o in bare), budget))


def _records(
    history: Sequence[ConversationMessage],
) -> list[tuple[ConversationMessage, Brought | None]]:
    """Each user message with what its reply keeps, oldest first."""
    found: list[tuple[ConversationMessage, Brought | None]] = []
    for message in history:
        if message.role == "user":
            found.append((message, None))
        elif message.role == "assistant" and found:
            record = Brought.read(message.metadata)
            if record is not None:
                found[-1] = (found[-1][0], record)
    return found


def _standing(records: Iterable[Brought | None]) -> frozenset[str]:
    """The codes of the blocks that stood in the newest prompt, its own included.

    At most :data:`_MOST_ITEMS` items, the newest first.
    """
    known = [r for r in records if r is not None]
    if not known:
        return frozenset()
    in_prompt = {known[-1].code, *known[-1].stands}
    codes: set[str] = set()
    items = 0
    for record in reversed(known):
        items += len(record.ids)
        if items > _MOST_ITEMS:
            break
        if record.code in in_prompt and record.ids:
            codes.add(record.code)
    return frozenset(codes)


def _read(reader: BackgroundReader, wanted: Sequence[Brought]) -> StoredItems:
    chunks = dict.fromkeys(i for r in wanted for i in (*r.self_facts, *r.worldview, *r.episodic))
    nodes = dict.fromkeys(node_id for r in wanted for node_id, _, _ in r.graph)
    return reader(list(chunks), list(nodes))


def _blocks(
    wanted: Sequence[Brought], stored: StoredItems, render: Callable[[RetrievedContext], str]
) -> dict[str, Opening]:
    """The block of each record by its code.

    An item can be in two of them: it was brought again while the older one could not be read.
    It stays in the newer one, which stands longer.
    """
    blocks: dict[str, Opening] = {}
    given: frozenset[str] = frozenset()
    for record in reversed(wanted):
        left = StoredItems(
            {i: c for i, c in stored.chunks.items() if i not in given},
            {i: n for i, n in stored.nodes.items() if i not in given},
        )
        blocks[record.code] = _opening(record, left, render)
        given |= blocks[record.code].ids
    return blocks


def _opening(
    record: Brought, stored: StoredItems, render: Callable[[RetrievedContext], str]
) -> Opening:
    """The block of ``record``, with what of it is still stored."""

    def chunks(ids: Sequence[str]) -> list[PersonaChunk]:
        return [stored.chunks[i] for i in ids if i in stored.chunks]

    context = RetrievedContext(
        self_facts=chunks(record.self_facts),
        worldview=chunks(record.worldview),
        episodic=chunks(record.episodic),
        graph=GraphContext(
            items=tuple(
                _item(stored.nodes[node_id], recency, source)
                for node_id, recency, source in record.graph
                if node_id in stored.nodes
                # Marked as sensitive since: it may no longer stand without its care note.
                and stored.nodes[node_id].wellbeing_category is None
            )
        ),
    )
    ids = frozenset(
        [
            *(c.id for c in (*context.self_facts, *context.worldview, *context.episodic)),
            *(i.node_id for i in context.graph.items if i.node_id),
        ]
    )
    return Opening(record.code, render(context), ids) if ids else Opening(record.code)


def _item(node: ConceptNode, recency: str, source: str) -> GraphKnowledgeItem:
    """``node`` with the age it had when it was brought, and the persona it came from then.

    A persona that is no longer among its sources, because it was erased, is not named.
    """
    item = project_node(node, relevance=None, now=datetime.now(UTC))
    known = not source or any(entry.persona_id == source for entry in node.provenance)
    return item.model_copy(
        update={
            "recency": GraphRecency(recency),
            "source_persona": (source or None) if known else item.source_persona,
        }
    )


def _within(openings: tuple[Opening, ...], budget: int) -> tuple[Opening, ...]:
    """``openings`` in at most ``budget`` tokens.

    Over it, the oldest go until half is free. Changing an old message costs the cache of
    everything after it, so this must not happen with every message. The newest block that
    fits stays, also when it takes more than half.
    """
    sizes = [count_tokens(o.text) for o in openings]
    if sum(sizes) <= budget:
        return openings
    kept: set[int] = set()
    total = 0
    for i in reversed(range(len(openings))):
        if sizes[i] > budget:
            continue
        total += sizes[i]
        if kept and total > budget // 2:
            break
        if sizes[i]:
            kept.add(i)
    return tuple(o if i in kept else o.bare() for i, o in enumerate(openings))


def _code(session_id: str, message: ConversationMessage) -> str:
    """The code of a message without a record, the same in every prompt."""
    said = f"{session_id}\n{message.created_at.isoformat()}"
    return hashlib.sha256(said.encode()).hexdigest()[:8]
