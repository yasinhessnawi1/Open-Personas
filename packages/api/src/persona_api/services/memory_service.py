"""Memory (knowledge-graph UI) read projections over the K0 graph store (Spec K5).

Pure projection: shapes the K0 graph types (:class:`ConceptNode`, :class:`TypedLink`,
:class:`NodeProvenance`) into the Memory API response models. **No graph logic lives
here** — the store owns structure, retrieval, and policy (criterion 12). The owner is
always the authenticated caller (RLS-scoped); every function is a read (CQS — no writes).

Windowing (K5-D-2): the seed (no focus) or a one-hop focus neighbourhood — never the
whole graph. The constants below are the provisional sizes (B1-tuned later; config in a
follow-up — YAGNI for the read batch).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from persona.extraction import InteractionKind
from persona.graph.config import GraphSettings
from persona.graph.merge import RESTATED_REASON
from persona.graph.models import LinkType, NodeProvenance, TypedLink, make_edge_id
from persona.graph.retrieval import HybridRetriever
from persona.logging import get_logger
from persona.stores.connector_chunks import (
    CLAUDE_CONNECTOR_CHUNK_SOURCE,
    CLAUDE_CONNECTOR_FACT_SOURCE,
    recent_with_sources,
)
from persona.stores.episodic import EpisodicStore
from persona.stores.postgres import PostgresBackend
from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import or_, select

from persona_api.db.models import persona_complete, shared_copy
from persona_api.db.models import personas as personas_t
from persona_api.schemas.responses import (
    EpisodicGistView,
    EpisodicMembersResponse,
    EpisodicMemberView,
    EpisodicWindowResponse,
    ForgetCandidate,
    MemoryEvolutionEntry,
    MemoryLinkEdge,
    MemoryLinkView,
    MemoryNodeDetail,
    MemoryNodeSummary,
    MemoryProvenanceView,
    MemorySearchResponse,
    MemorySearchResult,
    MemoryWindowResponse,
    PersonaMemoryItem,
)
from persona_api.services import claude_connector_service
from persona_api.services.persona_service import persona_name_from_yaml

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from persona.audit import AuditLogger
    from persona.graph.models import ConceptNode
    from persona.graph.protocol import GraphStore
    from persona.schema.chunks import PersonaChunk
    from persona.stores.backend import Backend
    from sqlalchemy import Engine

_LOG = get_logger("services.memory")

#: How many connector turns, each with its facts, the episodic browser lists without a search.
_CONNECTOR_WINDOW = 1000

# Provisional window sizes (K5-D-2 — B1-tuned; config later).
_SEED_LIMIT = 200
_NEIGHBOR_LIMIT = 60

# Spec K11: how many episodic candidates to pull per persona before floor-filtering.
# Generous — the forget-preview is an off-turn action (D-K11-8: latency is a
# non-constraint), so wide recall beats a tight budget that might miss evidence.
_FORGET_QUERY_TOP_K = 20
# Spec K11, T2: the episodic browser's ``q`` search budget — same generous, off-turn
# recall as the forget-preview above (a browse/search click, not a chat turn).
_EPISODIC_QUERY_TOP_K = 20
# Page size for paging through the owner's personas (below) — NOT a cap: every page
# is fetched, so an owner with more personas than this is still scanned exhaustively.
_PERSONA_SCAN_PAGE_SIZE = 500


class ForgetSettings(BaseSettings):
    """Cross-layer forget tunables (Spec K11), read from ``PERSONA_FORGET_*`` env vars.

    Mirrors the ``GraphSettings``/``EpisodicSettings`` precedent (env-driven, never
    hardcoded thresholds).

    Attributes:
        similarity_floor: A forget-preview candidate's cosine similarity
            (``1 - distance``) to the concept node's content must be at least this to
            surface (D-K11-1). The hybrid semantic + confirm design: wide recall, a
            confirmable floor, never a silent auto-delete.
    """

    model_config = SettingsConfigDict(env_prefix="PERSONA_FORGET_", extra="ignore")

    similarity_floor: float = Field(default=0.80, ge=0.0, le=1.0)


def _conversation_id(origin: NodeProvenance) -> str | None:
    """The conversation this memory can be opened at, or ``None`` if it isn't a conversation.

    ``interaction_id`` is a conversation id for chat/voice-sourced memories but a run id
    for agentic-run-sourced ones (R-K5-OPEN-CONV) — routing to ``/chat/{run_id}`` would
    404. We expose the id as ``conversation_id`` ONLY when the source is a conversation.
    Synthesis stamps ``conversation``; a direct write stamps the interaction bound around
    it (R9-253): ``conversation``, ``agentic_run`` (a run id) or ``task`` (a task id). An
    absent ``interaction_kind`` (an older entry) is treated as a conversation. So only a
    conversation, or an entry with no kind, is linkable here; any other kind is not a chat
    (the panel routes a run or a task leg by ``interaction_kind`` instead, R9-328).

    An episodic consolidation entry names no interaction, only the conversations its window
    was made from (``conversation_ids``, R9-325). That list counts only the window's chunks
    stamped with a conversation id: an agentic run's summary chunk and an older unstamped
    chunk add nothing to it. When it names exactly one conversation, the fact links there
    (R9-330), even if the window also held such unstamped chunks; with two or more there is no
    single source, so no link rather than a guess.
    """
    if origin.interaction_kind not in (None, InteractionKind.CONVERSATION.value):
        return None
    if origin.interaction_id is not None:
        return origin.interaction_id
    window = origin.conversation_ids or ()
    return window[0] if len(window) == 1 and window[0] else None


def _origin(trail: Sequence[NodeProvenance]) -> NodeProvenance:
    """The entry Memory shows as where a fact came from: the first one with grounding.

    Usually the first entry. A conversation forget can strip the entry that created the fact
    and leave a slim restatement (no grounding, so none of its words are stored) first; showing
    that would show no reason the fact is believed (R9-311). With no grounded entry at all (the
    SELF node's bookkeeping, say), the first entry.
    """
    return next((p for p in trail if p.grounding), trail[0])


def _stored_trail(provenance: object, *, node_id: str) -> list[NodeProvenance] | None:
    """A trail read straight from ``graph_nodes.provenance``, or ``None`` if it can't be read.

    A row whose trail is not a list, is empty, or holds an entry that is not a
    :class:`NodeProvenance` has no origin to show. The caller then lists the memory without a
    source link instead of failing the whole list, and the bad row is logged.

    The log names only where each entry failed and why (its location and error type), never
    the error's message: pydantic repeats the bad input there, and an entry's grounding is the
    user's own words, which must not outlive a forget or an erasure in a log sink.
    """
    if not isinstance(provenance, list) or not provenance:
        _LOG.warning("memory origin unreadable", node_id=node_id, reason="no provenance entries")
        return None
    trail: list[NodeProvenance] = []
    for index, entry in enumerate(provenance):
        try:
            trail.append(NodeProvenance.model_validate(entry))
        except ValidationError as exc:
            errors = [
                {"loc": err["loc"], "type": err["type"]}
                for err in exc.errors(include_input=False, include_url=False, include_context=False)
            ]
            _LOG.warning(
                "memory origin unreadable",
                node_id=node_id,
                reason="invalid entry",
                entry_index=index,
                errors=errors,
            )
            return None
    return trail


def _persona_origin(trail: Sequence[NodeProvenance], persona_id: str) -> NodeProvenance:
    """The origin a persona's own Memories list shows: its own first grounded entry.

    A node can carry entries from several personas, and the node's origin (:func:`_origin`)
    may be another persona's conversation, run or task. In persona X's list the source should
    be where X learned it, so X's first grounded entry is preferred, and the node's origin is
    the fallback when X has none (R9-331). The Memory panel keeps the node's origin.
    """
    own = next((p for p in trail if p.persona_id == persona_id and p.grounding), None)
    return own if own is not None else _origin(trail)


def persona_memory_item(row: Mapping[Any, Any], *, persona_id: str) -> PersonaMemoryItem:
    """One row of persona ``persona_id``'s Memories modal, its origin read as Memory reads it.

    The modal used to call an origin a conversation when its id started with ``"conv"``
    (R9-331). It now picks the persona's own first grounded entry (:func:`_persona_origin`),
    applies the Memory panel's conversation rule (:func:`_conversation_id`), and passes
    ``interaction_id`` and ``interaction_kind`` through so the web routes a run or a task leg
    to its page as the panel does (R9-328).
    """
    node_id = str(row["id"])
    trail = _stored_trail(row["provenance"], node_id=node_id)
    origin = None if trail is None else _persona_origin(trail, persona_id)
    return PersonaMemoryItem(
        id=node_id,
        name=str(row["concept_name"]),
        content=str(row["content"]),
        created_at=row["created_at"],
        conversation_id=None if origin is None else _conversation_id(origin),
        interaction_id=None if origin is None else origin.interaction_id,
        interaction_kind=None if origin is None else origin.interaction_kind,
    )


def _summary(node: ConceptNode, *, degree: int = 0) -> MemoryNodeSummary:
    """Project a node to its canvas summary (no content/provenance — that's detail)."""
    return MemoryNodeSummary(
        id=node.id,
        kind=str(node.node_kind),
        label=node.concept_name,
        wellbeing_category=node.wellbeing_category,
        degree=degree,
    )


def build_window(
    store: GraphStore,
    owner_id: str,
    *,
    focus_id: str | None = None,
    seed_limit: int = _SEED_LIMIT,
    neighbor_limit: int = _NEIGHBOR_LIMIT,
) -> MemoryWindowResponse:
    """A windowed slice of the owner's graph — the seed, or a focus neighbourhood.

    No focus → the seed window (most-connected, most-recent; K5-D-8). A focus →
    that node plus its one-hop neighbours. ``total_nodes`` is the owner's full tally
    (the header), but ``nodes``/``links`` are only the loaded window (K5-D-2).
    """
    total = store.count_nodes(owner_id)
    if focus_id is None:
        nodes = store.seed_nodes(owner_id, limit=seed_limit)
        return _assemble_window(store, owner_id, nodes, focus_id=None, is_seed=True, total=total)

    focus = store.get_node(owner_id, focus_id)
    if focus is None:
        return MemoryWindowResponse(
            focus_id=focus_id, is_seed=False, total_nodes=total, nodes=[], links=[]
        )
    nodes = [focus]
    seen = {focus.id}
    # The focus's own edges (incl. on-the-fly ENTITY links) come from ``neighbors``;
    # neighbour↔neighbour stored edges come from ``edges_among`` below.
    focus_edges = store.neighbors(owner_id, focus_id, limit=neighbor_limit)
    for _edge, neighbor in focus_edges:
        if neighbor.id not in seen:
            seen.add(neighbor.id)
            nodes.append(neighbor)
    return _assemble_window(
        store,
        owner_id,
        nodes,
        focus_id=focus_id,
        is_seed=False,
        total=total,
        extra_edges=[edge for edge, _node in focus_edges],
    )


def _temporal_key(node: ConceptNode) -> datetime:
    """The node's asserted-time anchor for before/after ordering (D-K12-B).

    The earliest :attr:`NodeProvenance.written_at` across the node's
    provenance trail — when the fact was FIRST established, which is the
    natural before/after anchor. Falls back to :attr:`ConceptNode.created_at`
    when the trail is empty or carries no ``written_at`` (never crashes,
    never returns ``None``). Used by both the cluster sort and the
    consecutive-pair tie check in :func:`_derive_temporal_edges` so they
    agree on the same value.
    """
    return min((p.written_at for p in node.provenance), default=node.created_at)


def _derive_temporal_edges(nodes: list[ConceptNode], edges: list[TypedLink]) -> list[TypedLink]:
    """Read-time TEMPORAL edges among window nodes that SHARE CONTEXT (D-K12-B).

    Two nodes share context when they concern the same canonical entity (an
    ENTITY edge already present in ``edges``, on-the-fly per D-K0-9) OR were
    written from the same source interaction (any ``provenance.interaction_id``
    in common). Shared-context is unioned across BOTH signals (a node can
    belong to more than one group) via a plain union-find, so overlapping
    entity/interaction pairs merge into one cluster rather than fragmenting.

    Each resulting cluster is ordered by the node's asserted time — the
    EARLIEST :attr:`NodeProvenance.written_at` across its provenance trail
    (when the fact was first established), falling back to
    :attr:`ConceptNode.created_at` only when a node has no provenance
    ``written_at`` to read (never ``None``, never a crash) — see
    :func:`_temporal_key`. Per D-K12-B this is the ASSERTED time, not the DB
    row's creation time: a consolidated/backfilled node's ``created_at`` can
    postdate the event it describes, which would give a wrong before/after
    order if ``created_at`` were used directly. Ties are broken by id, for
    determinism. Ordered clusters get CONSECUTIVE TEMPORAL edges — A→B→C for
    a 3-node cluster, never all-pairs and never a chain across unrelated
    clusters. Direction is older → newer; a consecutive pair with the EXACT
    same temporal key (a true tie — no real before/after to assert) is
    skipped rather than given an arbitrary direction. Computed fresh on every
    read (like ENTITY edges) — no materialisation, no migration.

    An LLM-asserted TEMPORAL edge (materialised in ``graph_edges`` via ``merge.py``)
    runs newer → older (the just-merged candidate points at its chronologically
    earlier target) — the OPPOSITE order from a derived edge's older → newer. Because
    :func:`make_edge_id` is order-dependent, the two would mint DIFFERENT ids for the
    same node pair and both would render as contradictory duplicate temporal arrows.
    The asserted edge carries real LLM-judged semantic order, so it wins: derivation
    is SUPPRESSED for any pair that already has a TEMPORAL edge among ``edges`` in
    EITHER direction, and only fills pairs with no asserted temporal relation.
    """
    if len(nodes) < 2:  # noqa: PLR2004 — an edge needs two distinct endpoints
        return []
    node_ids = {n.id for n in nodes}
    asserted_temporal_pairs = {
        frozenset((edge.src_node_id, edge.dst_node_id))
        for edge in edges
        if edge.link_type == LinkType.TEMPORAL
    }
    parent: dict[str, str] = {n.id: n.id for n in nodes}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for edge in edges:
        if (
            edge.link_type == LinkType.ENTITY
            and edge.src_node_id in node_ids
            and edge.dst_node_id in node_ids
        ):
            union(edge.src_node_id, edge.dst_node_id)

    by_interaction: dict[str, list[str]] = {}
    for node in nodes:
        interaction_ids = {
            p.interaction_id for p in node.provenance if p.interaction_id is not None
        }
        for interaction_id in interaction_ids:
            by_interaction.setdefault(interaction_id, []).append(node.id)
    for group in by_interaction.values():
        for other in group[1:]:
            union(group[0], other)

    clusters: dict[str, list[ConceptNode]] = {}
    for node in nodes:
        clusters.setdefault(find(node.id), []).append(node)

    now = datetime.now(UTC)
    derived: list[TypedLink] = []
    for cluster in clusters.values():
        if len(cluster) < 2:  # noqa: PLR2004 — a chain needs at least two nodes
            continue
        ordered = sorted(cluster, key=lambda n: (_temporal_key(n), n.id))
        for older, newer in zip(ordered, ordered[1:], strict=False):
            if _temporal_key(older) == _temporal_key(newer):
                # Simultaneous — no real before/after to assert (a same-instant tie
                # in the test/seed data, or two facts written in the same batch).
                continue
            if frozenset((older.id, newer.id)) in asserted_temporal_pairs:
                # An LLM-asserted TEMPORAL edge already relates this pair (in either
                # direction) — it wins over the derived one (see docstring above).
                continue
            derived.append(
                TypedLink(
                    id=make_edge_id(older.id, newer.id, LinkType.TEMPORAL),
                    src_node_id=older.id,
                    dst_node_id=newer.id,
                    link_type=LinkType.TEMPORAL,
                    created_at=now,
                )
            )
    return derived


def _assemble_window(
    store: GraphStore,
    owner_id: str,
    nodes: list[ConceptNode],
    *,
    focus_id: str | None,
    is_seed: bool,
    total: int,
    extra_edges: list[TypedLink] | None = None,
) -> MemoryWindowResponse:
    node_ids = [n.id for n in nodes]
    # Entity relations (D-K12-A) are captured in the join table but never materialised
    # as ``graph_edges`` rows (D-K0-9) — union the on-the-fly ENTITY edges in so they
    # surface on this window too, not only via ``neighbors`` on the focus/detail path.
    # ``seen_edges`` below (keyed by the deterministic edge id) dedupes any overlap.
    edges = [*store.edges_among(owner_id, node_ids), *store.entity_edges_among(owner_id, node_ids)]
    if extra_edges:
        edges.extend(extra_edges)
    # Temporal relations (D-K12-B) are derived read-time from timestamps + shared
    # context (never materialised either). An LLM-asserted TEMPORAL edge runs the
    # OPPOSITE direction from a derived one (newer → older vs. older → newer), so a
    # same-pair collision does NOT collapse via the by-id dedup below — suppression
    # happens inside ``_derive_temporal_edges`` itself (skips any pair already
    # asserted, in either direction) before the edges are ever merged here.
    edges.extend(_derive_temporal_edges(nodes, edges))
    degree: dict[str, int] = dict.fromkeys(node_ids, 0)
    seen_edges: set[str] = set()
    # ENTITY edges are synthesised on-the-fly by TWO independent sources that disagree on the
    # edge id for the SAME relationship: ``neighbors`` (feeding ``extra_edges``) anchors the id
    # at the focus node (``{focus_id}::entity::{neighbor_id}``), while ``entity_edges_among``
    # canonicalises lexicographically (``make_edge_id`` is order-dependent) — so the two sources
    # can mint different ids for one A-B relationship. Dedup ENTITY edges by their UNORDERED
    # node-pair + link_type instead, so the relationship collapses to one edge regardless of
    # which source produced it or which direction its id encodes (no double-counted degree).
    # Non-entity edges (semantic/temporal/causal) carry a stable, deterministic (src, type, dst)
    # id (``make_edge_id``) whether sourced from a ``graph_edges`` row or derived read-time
    # (D-K12-B temporal), so id-based dedup applies to them unchanged either way.
    seen_entity_pairs: set[tuple[frozenset[str], str]] = set()
    link_views: list[MemoryLinkEdge] = []
    for edge in edges:
        link_type = str(edge.link_type)
        if edge.link_type == LinkType.ENTITY:
            entity_key = (frozenset((edge.src_node_id, edge.dst_node_id)), link_type)
            if entity_key in seen_entity_pairs:
                continue
            seen_entity_pairs.add(entity_key)
        else:
            if edge.id in seen_edges:
                continue
            seen_edges.add(edge.id)
        degree[edge.src_node_id] = degree.get(edge.src_node_id, 0) + 1
        degree[edge.dst_node_id] = degree.get(edge.dst_node_id, 0) + 1
        link_views.append(
            MemoryLinkEdge(
                src_node_id=edge.src_node_id,
                dst_node_id=edge.dst_node_id,
                link_type=link_type,
                weight=edge.weight,
            )
        )
    node_views = [_summary(n, degree=degree.get(n.id, 0)) for n in nodes]
    return MemoryWindowResponse(
        focus_id=focus_id,
        is_seed=is_seed,
        total_nodes=total,
        nodes=node_views,
        links=link_views,
    )


def node_detail(
    store: GraphStore,
    owner_id: str,
    node_id: str,
    *,
    neighbor_limit: int = _NEIGHBOR_LIMIT,
    persona_name_resolver: Callable[[str], str | None] | None = None,
) -> MemoryNodeDetail | None:
    """The node's full detail — content, provenance-as-story, evolution, typed links.

    Returns ``None`` when the node is not the owner's (the route 404s). The evolution
    is the node's full accumulation trail (D-K0-4); ``origin`` is its first grounded
    contribution (where it came from, :func:`_origin`). Typed links come from
    ``neighbors`` so the four relationships, including on-the-fly ENTITY threads, are all
    traversable.

    ``persona_name_resolver`` resolves the origin's ``persona_id`` to a display name so
    the panel reads "learned by <persona>" instead of a bare "system" (R-K5-PROV-PERSONA);
    the route binds it to the request's RLS engine (owner-scoped). ``origin.conversation_id``
    is the openable conversation link, set only for conversation-sourced memories
    (R-K5-OPEN-CONV).
    """
    node = store.get_node(owner_id, node_id)
    if node is None:
        return None
    trail = node.provenance  # at least one entry (ConceptNode invariant)
    origin = _origin(trail)
    persona_name = (
        persona_name_resolver(origin.persona_id)
        if persona_name_resolver is not None and origin.persona_id is not None
        else None
    )
    links: list[MemoryLinkView] = []
    for edge, neighbor in store.neighbors(owner_id, node_id, limit=neighbor_limit):
        direction: Literal["out", "in"] = "out" if edge.src_node_id == node_id else "in"
        links.append(
            MemoryLinkView(
                link_type=str(edge.link_type),
                weight=edge.weight,
                direction=direction,
                neighbor=_summary(neighbor),
            )
        )
    return MemoryNodeDetail(
        id=node.id,
        kind=str(node.node_kind),
        label=node.concept_name,
        content=node.content,
        wellbeing_category=node.wellbeing_category,
        created_at=node.created_at,
        origin=MemoryProvenanceView(
            source=str(origin.source),
            persona_id=origin.persona_id,
            persona_name=persona_name,
            interaction_id=origin.interaction_id,
            interaction_kind=origin.interaction_kind,
            conversation_id=_conversation_id(origin),
            written_at=origin.written_at,
            reason=origin.reason,
            grounding=origin.grounding,
        ),
        evolution=[
            MemoryEvolutionEntry(
                source=str(p.source),
                written_at=p.written_at,
                reason=p.reason,
                superseded_content=p.superseded_content,
            )
            for p in trail
            # R9-304 review round 2: a restatement records support and changes nothing.
            if p.reason != RESTATED_REASON
        ],
        links=links,
    )


def search(
    store: GraphStore,
    owner_id: str,
    query: str,
    *,
    settings: GraphSettings | None = None,
    top_k: int | None = None,
) -> MemorySearchResponse:
    """Search-to-navigate over the owner's graph — K1 hybrid (criterion 5).

    Exact-term and paraphrase both surface; ``dense_rank``/``sparse_rank`` are passed
    through so the UI can show *why* a node matched. **No K4 subtraction** here
    (``allowlist=None``): this is the user's own view and they see + control their
    flagged nodes (criterion 8), unlike persona retrieval which gates them (D-K1-7).
    """
    retriever = HybridRetriever(store=store, settings=settings or GraphSettings())
    results = retriever.retrieve(owner_id, query, allowlist=None, top_k=top_k)
    return MemorySearchResponse(
        query=query,
        results=[
            MemorySearchResult(
                node_id=r.node.id,
                label=r.node.concept_name,
                kind=str(r.node.node_kind),
                score=r.score,
                dense_rank=r.dense_rank,
                sparse_rank=r.sparse_rank,
            )
            for r in results
        ],
    )


def correct(
    store: GraphStore,
    owner_id: str,
    node_id: str,
    new_content: str,
    *,
    interaction_id: str | None = None,
) -> MemoryNodeDetail:
    """Apply a user's correction, then return the node's fresh detail (criterion 6).

    The write (re-embed, re-index, semantic links re-evaluated, provenance → user-edited)
    is the store's :meth:`correct_node`; this re-queries the corrected node so the caller
    (the ``PATCH`` route) returns the updated detail. Propagates
    ``GraphNodeNotFoundError`` (the route maps it to 404) when the node is not the owner's.
    """
    store.correct_node(owner_id, node_id, new_content, interaction_id=interaction_id)
    detail = node_detail(store, owner_id, node_id)
    if detail is None:  # pragma: no cover — correct_node already raised if absent
        from persona.graph.errors import GraphNodeNotFoundError

        raise GraphNodeNotFoundError(
            "memory vanished after correction", context={"node_id": node_id, "owner_id": owner_id}
        )
    return detail


def delete(store: GraphStore, owner_id: str, node_id: str) -> bool:
    """Delete a node — gone from Postgres AND the index in the same path (criterion 7).

    Returns ``True`` if the node existed (and is now removed everywhere — including from
    every persona's retrieval, via K0's same-path sync), ``False`` if it was not the
    owner's (the route 404s). The trust-critical action: a deletion that doesn't truly
    delete is the worst breach in the product (K5 §7). CQS — returns confirmation only.
    """
    return store.delete_node(owner_id, node_id)


def _list_all_owner_personas(rls_engine: Engine) -> list[dict[str, object]]:
    """Every persona of the owner's that can hold episodic memory: paged, never truncated.

    Spec K11: a forget is a privacy action, and a privacy action must never silently skip data.
    So the person's copies of personas shared with them are here too, ended ones as well: what
    they told those is theirs, though ``list_personas`` leaves a copy out. A read filters by row
    security, so these are the caller's rows only.
    """
    query = (
        select(personas_t.c.id, personas_t.c.yaml)
        .where(or_(persona_complete, shared_copy))
        .order_by(personas_t.c.id)
        .limit(_PERSONA_SCAN_PAGE_SIZE)
    )
    found: list[dict[str, object]] = []
    after = ""
    while True:
        with rls_engine.connect() as conn:
            page = conn.execute(query.where(personas_t.c.id > after)).mappings().all()
        found.extend(dict(row) for row in page)
        if len(page) < _PERSONA_SCAN_PAGE_SIZE:
            return found
        after = str(page[-1]["id"])


def forget_preview(
    *,
    graph_store: GraphStore,
    memory_backend: Backend,
    audit_logger: AuditLogger,
    rls_engine: Engine,
    owner_id: str,
    node_id: str,
    floor: float,
    shared_names: Mapping[str, str] | None = None,
) -> list[ForgetCandidate]:
    """Cross-persona episodic evidence for a concept node, ready for owner confirmation.

    Spec K11, D-K11-1 (hybrid semantic + confirm): embeds the node's content — via
    ``episodic.query``, so the SAME embedder the episodic store writes with does the
    matching — then queries every one of the owner's personas' episodic stores
    (D-K11-3: the concept graph is user-wide but episodic is per-persona, so a forget
    must scan across all of them). Only **raw** evidence at/above ``floor`` similarity
    is returned: deleting it is what starves re-distillation (D-K11-2) and it already
    cascades the gists it covers on delete (K8-D-14), so no separate gist candidate is
    needed here. Nothing is deleted — a pure preview (CQS). Returns ``[]`` when the
    node is not the owner's (the route 404s via ``node_detail``, mirroring K5).

    ``memory_backend``/``audit_logger``/``rls_engine`` are threaded in (not rebuilt
    here) so the SAME process-shared embedder and audit routing the rest of the app
    uses apply — construction, not a fresh env-config each call (D-K11-8 makes
    latency a non-constraint for the request itself, not for reloading an ML model
    from disk on every preview click).

    ``shared_names`` holds the name by id for personas others share with this person. Their own
    copy of the text can be older than a renaming, so it is not used for those.
    """
    current = shared_names or {}
    node = graph_store.get_node(owner_id, node_id)
    if node is None:
        return []
    # R9-287 round 2 LOW-1: the forget takes every node merged into this one, so their own
    # evidence is offered too.
    texts = [node.content, *_member_texts(rls_engine, owner_id, node_id)]
    episodic = _store_for_forgetting(memory_backend, audit_logger)
    personas = _list_all_owner_personas(rls_engine)
    candidates: list[ForgetCandidate] = []
    for row in personas:
        persona_id = str(row["id"])
        persona_name = (
            current.get(persona_id)
            or persona_name_from_yaml(str(row.get("yaml") or ""))
            or persona_id
        )
        for chunk, similarity in _match_episodic_chunks(
            episodic, persona_id, texts, floor, top_k=_FORGET_QUERY_TOP_K
        ):
            candidates.append(
                ForgetCandidate(
                    persona_id=persona_id,
                    persona_name=persona_name,
                    chunk_id=chunk.id,
                    kind="raw",
                    text=chunk.text,
                    score=similarity,
                )
            )
    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates


def _member_texts(rls_engine: Engine, owner_id: str, node_id: str) -> list[str]:
    """The content of the nodes merged into ``node_id`` (owner-scoped, on the RLS engine)."""
    from persona_api.services.forget_graph import merged_member_texts  # noqa: PLC0415

    with rls_engine.connect() as conn:
        return merged_member_texts(conn, owner_id, node_id)


def _store_for_forgetting(backend: Backend, audit_logger: AuditLogger) -> EpisodicStore:
    """The episodic store for a search that says what to delete.

    ``similarity_floor`` was chosen for the distances of the English model. With the search in
    many languages on, that floor would mean something else, and deleting a conversation
    removes what it matches without asking. So these searches keep to the first model (R9-504).
    """
    if isinstance(backend, PostgresBackend):
        backend = backend.with_english_search()
    return EpisodicStore(backend=backend, audit_logger=audit_logger)


def _match_episodic_chunks(
    store: EpisodicStore,
    persona_id: str,
    texts: list[str],
    floor: float,
    *,
    top_k: int,
) -> list[tuple[PersonaChunk, float]]:
    """Query ``texts`` against a persona's episodic store; keep hits at/above ``floor``.

    The one similarity-matching primitive behind both :func:`forget_preview` (content-
    match a concept node's content against every owned persona) and
    :func:`match_episodic_by_text` (content-match a deleted conversation's message
    texts against ONE persona, Spec K11 T3, D-K11-9) — factored out so the two forget
    paths share the exact same matcher instead of two independently-drifting
    implementations of "similarity = 1 - distance, at/above the floor."

    Runs one ``store.query(persona_id, text, top_k)`` per text in ``texts`` and keeps
    each hit whose similarity clears ``floor``, deduplicated by chunk id in first-hit
    order across ``texts`` (a chunk matching two different candidate texts is reported
    once, at its first — not necessarily highest — score).
    """
    seen: set[str] = set()
    matched: list[tuple[PersonaChunk, float]] = []
    for text in texts:
        for chunk in store.query(persona_id, text, top_k):
            if chunk.id in seen:
                continue
            similarity = 0.0 if chunk.distance is None else 1.0 - float(chunk.distance)
            if similarity < floor:
                continue
            seen.add(chunk.id)
            matched.append((chunk, similarity))
    return matched


def match_episodic_by_text(
    memory_backend: Backend,
    audit_logger: AuditLogger,
    persona_id: str,
    texts: list[str],
    floor: float,
    *,
    top_k: int = _FORGET_QUERY_TOP_K,
) -> list[str]:
    """Content-match one persona's episodic chunk ids against candidate texts.

    Spec K11, T3 (D-K11-9): the LEGACY half of conversation-delete's forget cascade —
    a pre-stamp chunk carries no ``metadata["conversation_id"]``, so
    ``chat_service.delete_conversation`` falls back to this semantic match over the
    deleted conversation's own message texts (the exact-match half is a plain metadata
    filter, no store call needed). Reuses :func:`_match_episodic_chunks`, the SAME
    matcher :func:`forget_preview` uses — one similarity formula for both forget paths.
    Returns bare chunk ids (not full :class:`ForgetCandidate`\\ s): the caller only
    needs ids to feed ``episodic.remove_documents``.
    """
    store = _store_for_forgetting(memory_backend, audit_logger)
    return [
        chunk.id
        for chunk, _similarity in _match_episodic_chunks(
            store, persona_id, texts, floor, top_k=top_k
        )
    ]


def forget(
    *,
    graph_store: GraphStore,
    memory_backend: Backend,
    audit_logger: AuditLogger,
    rls_engine: Engine,
    owner_id: str,
    node_id: str,
    episodic: list[tuple[str, str]],
) -> None:
    """Commit a cross-layer forget (Spec K11, D-K11-2): the node, then its episodic evidence.

    The concept node goes first (R9-287 review LOW-4): its delete may wait on the owner's graph
    lock and give up (``GraphNodeBusyError``, a 409), and a forget that gives up must leave
    nothing half forgotten. Then the confirmed ``episodic`` pairs (``(persona_id, chunk_id)``,
    grouped per persona) go via ``episodic.remove_documents``, which cascades every gist the
    raw chunk covers (K8-D-14) and starves the sleep-time engine's re-distillation (the
    resurrection guard).

    Idempotent (round 2 MEDIUM-1): a node already gone is no error, so a forget whose
    evidence delete failed after the node went is retried with the same body and removes
    the evidence then.

    ``rls_engine`` re-derives the owner's persona-id set, copies included, and any
    pair naming a persona outside it is dropped before deletion — defense in depth
    on top of RLS (which already fails a foreign ``persona_id`` closed at the
    ``memory_backend`` connection, matching zero rows, never an error, never a leak —
    the K5-proven pattern): a bad id is silently dropped here rather than issuing a
    DELETE the database would no-op anyway.
    """
    owned_persona_ids = {str(row["id"]) for row in _list_all_owner_personas(rls_engine)}
    delete(graph_store, owner_id, node_id)
    store = EpisodicStore(backend=memory_backend, audit_logger=audit_logger)
    by_persona: dict[str, list[str]] = {}
    for persona_id, chunk_id in episodic:
        if persona_id not in owned_persona_ids:
            continue
        by_persona.setdefault(persona_id, []).append(chunk_id)
    for persona_id, chunk_ids in by_persona.items():
        claude_connector_service.forget_chunks(
            store, rls_engine, owner_id=owner_id, persona_id=persona_id, chunk_ids=chunk_ids
        )


def _connector_entries(chunks: Sequence[PersonaChunk]) -> dict[str, EpisodicGistView]:
    """Browser entries for turns saved through the Claude connector, by chunk id.

    Nothing summarises these turns, so no gist covers them. The turn stands where a gist would,
    with its facts as its members. Each chunk's id leads to the entry it is shown in.
    """
    by_id = {c.id: c for c in chunks}
    facts: dict[str, list[str]] = {}
    for chunk_id in by_id:
        turn = claude_connector_service.turn_id_of(chunk_id)
        if turn is not None and turn != chunk_id and turn in by_id:
            facts.setdefault(turn, []).append(chunk_id)
    entries: dict[str, EpisodicGistView] = {}
    for turn_or_fact, chunk in by_id.items():
        turn = claude_connector_service.turn_id_of(turn_or_fact)
        if turn != turn_or_fact and turn in by_id:
            continue
        entry = EpisodicGistView(
            id=chunk.id,
            text=chunk.text,
            member_ids=sorted(facts.get(chunk.id, [])),
            created_at=chunk.created_at,
            source=CLAUDE_CONNECTOR_CHUNK_SOURCE,
        )
        entries.update(dict.fromkeys((chunk.id, *entry.member_ids), entry))
    return entries


def _newest_turns(backend: Backend, persona_id: str) -> list[PersonaChunk]:
    """The newest connector turns, each with all of its facts.

    A fact has its turn's time, so the facts of the newest turns are among the newest facts.
    A fact whose turn is past the window is left out: alone it would look like a turn.
    """
    turns = recent_with_sources(
        backend,
        persona_id=persona_id,
        sources={CLAUDE_CONNECTOR_CHUNK_SOURCE},
        limit=_CONNECTOR_WINDOW,
    )
    if not turns:
        return []
    facts = recent_with_sources(
        backend,
        persona_id=persona_id,
        sources={CLAUDE_CONNECTOR_FACT_SOURCE},
        limit=_CONNECTOR_WINDOW * claude_connector_service.MAX_FACTS,
    )
    listed = {t.id for t in turns}
    return turns + [f for f in facts if claude_connector_service.turn_id_of(f.id) in listed]


def _connector_entries_for(
    backend: Backend, persona_id: str, hits: Sequence[PersonaChunk]
) -> dict[str, EpisodicGistView]:
    """The entries of the connector turns that ``hits`` belong to."""
    turns = {claude_connector_service.turn_id_of(c.id) for c in hits} - {None}
    ids = [i for turn in turns if turn for i in (turn, *claude_connector_service.fact_ids(turn))]
    if not ids:
        return {}
    return _connector_entries(
        backend.get_by_ids(persona_id=persona_id, store_kind="episodic", ids=ids)
    )


def episodic_window(
    memory_backend: Backend,
    audit_logger: AuditLogger,
    persona_id: str,
    *,
    q: str | None = None,
    top_k: int = _EPISODIC_QUERY_TOP_K,
) -> EpisodicWindowResponse:
    """The episodic browser's gist-layer window for one persona (Spec K11, D-K11-5).

    No ``q``: every gist for the persona, newest-first. With ``q``: a semantic search
    over the RAW layer (``episodic.query`` — the exact recall method the chat/voice
    loop calls), reported at gist granularity by resolving each hit to its covering
    gist (``pyramid.covering_gists``), deduplicated in hit order. A turn saved through the
    Claude connector has no gist and is its own entry, marked by ``source``, with its facts as
    members; the newest :data:`_CONNECTOR_WINDOW` of these turns are listed, and a search
    reaches all of them. Any other raw hit with no
    covering gist yet (not consolidated) has no browser entry — the browser is
    gist-layer by default (D-K11-5, for scale); the standalone raw layer is reached
    via drill-down (``GET .../members``), not via this window.

    ``memory_backend``/``audit_logger`` are threaded in (not rebuilt here) so the SAME
    process-shared embedder applies (mirrors :func:`forget_preview`'s D-K11-8 rationale).
    """
    store = EpisodicStore(backend=memory_backend, audit_logger=audit_logger)
    entries: list[EpisodicGistView] = []
    if q:
        hits = store.query(persona_id, q, top_k)
        covering = store.pyramid.covering_gists(persona_id, [c.id for c in hits])
        connector = _connector_entries_for(memory_backend, persona_id, hits)
        seen: set[str] = set()
        for chunk in hits:
            gist = covering.get(chunk.id)
            entry = connector.get(chunk.id) if gist is None else _gist_entry(gist)
            if entry is None or entry.id in seen:
                continue
            seen.add(entry.id)
            entries.append(entry)
    else:
        saved = _connector_entries(_newest_turns(memory_backend, persona_id))
        by_id = {e.id: e for e in saved.values()}
        entries = [*map(_gist_entry, store.pyramid.gists(persona_id)), *by_id.values()]
        entries.sort(key=lambda e: e.created_at, reverse=True)
    return EpisodicWindowResponse(available=True, gists=entries)


def _gist_entry(gist: PersonaChunk) -> EpisodicGistView:
    return EpisodicGistView(
        id=gist.id, text=gist.text, member_ids=list(gist.member_ids), created_at=gist.created_at
    )


def episodic_members(
    memory_backend: Backend,
    audit_logger: AuditLogger,
    persona_id: str,
    gist_id: str,
) -> EpisodicMembersResponse:
    """A gist's raw members, in gist order (drill-down; Spec K11, D-K11-5).

    Empty when the gist id is unknown/not the persona's (RLS already scopes
    ``persona_id``) — the route never errors on a stale/foreign gist id, it just
    shows nothing (mirrors :meth:`persona.stores.pyramid.EpisodicPyramid.drill`).
    """
    if claude_connector_service.turn_id_of(gist_id) == gist_id:
        members = sorted(
            memory_backend.get_by_ids(
                persona_id=persona_id,
                store_kind="episodic",
                ids=claude_connector_service.fact_ids(gist_id),
            ),
            key=lambda c: c.id,
        )
    else:
        store = EpisodicStore(backend=memory_backend, audit_logger=audit_logger)
        members = store.pyramid.drill(persona_id, gist_id)
    return EpisodicMembersResponse(
        members=[EpisodicMemberView(id=m.id, text=m.text, created_at=m.created_at) for m in members]
    )


def episodic_delete(
    memory_backend: Backend,
    audit_logger: AuditLogger,
    persona_id: str,
    chunk_id: str,
    *,
    rls_engine: Engine,
    owner_id: str,
    is_gist: bool,
) -> bool:
    """Delete one episodic node in the browser (Spec K11, D-K11-6).

    A **raw chunk** deletes itself via ``remove_documents([id])`` (cascades its
    covering gist, K8-D-14). A **gist** deletes its cluster's raw members via
    ``remove_documents(gist.member_ids)`` — the cascade then removes the gist
    itself, so the browser never leaves an orphaned gist pointing at nothing.
    A turn saved through the Claude connector stands as an entry without being a gist: it goes
    with its facts, whichever way ``is_gist`` is set.
    Concept-graph facts are untouched either way (D-K11-6: episodic-initiated
    deletes do not reach the concept graph — facts are managed in the concept view).

    Returns ``False`` (the route 404s) when the id is not found on the persona's
    (RLS-scoped) episodic store — existence-disclosure-safe, mirroring
    :func:`delete`'s ``bool`` return for the K5 ``delete_node`` route.
    """
    store = EpisodicStore(backend=memory_backend, audit_logger=audit_logger)
    if is_gist and claude_connector_service.turn_id_of(chunk_id) is None:
        gist = next((g for g in store.pyramid.gists(persona_id) if g.id == chunk_id), None)
        if gist is None:
            return False
        store.remove_documents(persona_id, list(gist.member_ids))
        return True
    # By PHYSICAL id, which is what the browser hands us (Spec K13, T1). This asked
    # ``get_by_logical_ids`` with a physical id, which is the same string only while a
    # chunk has never been updated: the head of a longer chain has a different id from its
    # logical id, so the check found nothing and the route 404d a chunk that exists.
    existing = memory_backend.get_by_ids(
        persona_id=persona_id, store_kind="episodic", ids=[chunk_id]
    )
    if not existing:
        return False
    claude_connector_service.forget_chunks(
        store, rls_engine, owner_id=owner_id, persona_id=persona_id, chunk_ids=[chunk_id]
    )
    return True


__all__ = [
    "ForgetSettings",
    "build_window",
    "correct",
    "delete",
    "episodic_delete",
    "episodic_members",
    "episodic_window",
    "forget",
    "forget_preview",
    "match_episodic_by_text",
    "node_detail",
    "search",
]
