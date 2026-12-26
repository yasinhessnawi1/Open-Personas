"""The user-scoped graph store — assembly + same-path index sync (Spec K0, T8).

``PostgresGraphStore`` is the concrete :class:`~persona.graph.protocol.GraphStore`:
the K1+K2 surface that composes the Postgres transport (T3), the dense index (T7,
pgvector default / turbovec opt-in), the merge engine (T6), an embedder, and the
audit logger. It owns the cross-cutting guarantees:

- **Same-path index sync (criterion 8):** every ``merge``/``delete_node`` writes
  Postgres (the authoritative source, inside the merge engine / transport) AND
  updates the index in the *same call*. **Postgres is written first**; if the
  index update then fails, it RAISES (``GraphIndexError``) rather than silently
  drifting — Postgres is intact and the index is recoverable via
  :meth:`rebuild_index`. For pgvector the index ops are no-ops (the table IS the
  index → atomic). A stale turbovec entry after a delete is benign (hydration
  drops surrogates absent from Postgres); a missing add surfaces as the raise.
- **Exactly one ``AuditEvent`` per mutation (Spec 01):** ``merge`` → one ``WRITE``,
  ``delete_node`` → one ``DELETE``; reads emit none.
- **Allowlist scoping from owner_id (criterion 6):** ``search_dense`` ALWAYS passes
  the user's surrogate set (∩ any K4 subtraction) to the index — isolation never
  relies on ``None``. Postgres RLS is the second layer (pgvector).
- **Rebuildable from Postgres (criterion 9):** :meth:`rebuild_index` re-syncs the
  user's vectors from the durable embeddings — also the cold-start mechanism
  (pgvector under ``turbovec_calibration_min`` nodes → rebuild turbovec once).
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from persona.audit import AuditAction, AuditEvent
from persona.graph.entities import normalize_surface
from persona.graph.errors import (
    STALE_WRITE_ATTEMPTS,
    GraphProtectedNodeError,
    GraphStaleWriteError,
    NodeMergeError,
)
from persona.graph.models import (
    CanonicalEntity,
    ConceptNode,
    EntityAlias,
    LinkType,
    NodeKind,
    NodeProvenance,
    TypedLink,
    make_edge_id,
    make_entity_id,
    make_self_node_id,
)
from persona.graph.protocol import MergeAction
from persona.schema.chunks import WriteSource

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Engine

    from persona.audit import AuditLogger
    from persona.graph.config import GraphSettings
    from persona.graph.models import NodeVersion
    from persona.graph.postgres import NodeReleaser
    from persona.graph.protocol import GraphIndex, KnowledgeCandidate, MergeOutcome
    from persona.stores.embedder import Embedder

#: Placeholder ``concept_name`` for a self node whose user has not set a name yet
#: (Spec K6 — the name is optional/skippable; the anchor still exists, generically
#: labelled, until a name is captured and synced in).
_UNNAMED_SELF_LABEL = "the user"

__all__ = ["PostgresGraphStore", "build_graph_store"]


class _StoreBackend(Protocol):
    """The transport surface the store composes (PostgresGraphBackend satisfies it)."""

    def surrogate_for(self, owner_id: str, node_id: str) -> int | None: ...
    def get_embeddings(self, owner_id: str, node_ids: Sequence[str]) -> dict[str, list[float]]: ...
    def get_nodes_by_surrogates(
        self, owner_id: str, surrogates: Sequence[int]
    ) -> dict[int, ConceptNode]: ...
    def get_node(self, owner_id: str, node_id: str) -> ConceptNode | None: ...
    def get_nodes(self, owner_id: str, node_ids: Sequence[str]) -> list[ConceptNode]: ...
    def get_node_versions(self, owner_id: str, node_id: str) -> list[NodeVersion]: ...
    def read_version_for_restore(
        self, owner_id: str, version_id: str
    ) -> tuple[NodeVersion, list[float]] | None: ...
    def delete_node_and_members(self, owner_id: str, node_id: str) -> dict[str, int]: ...
    def insert_node_if_absent(
        self, owner_id: str, node: ConceptNode, embedding: Sequence[float]
    ) -> int | None: ...
    def update_node(
        self,
        owner_id: str,
        node: ConceptNode,
        embedding: Sequence[float],
        *,
        expected_content_hash: str,
        expected_provenance: Sequence[NodeProvenance],
    ) -> int | None: ...
    def surrogates_for_owner(self, owner_id: str) -> list[int]: ...
    def surrogates_for_nodes(self, owner_id: str, node_ids: Sequence[str]) -> list[int]: ...
    def flagged_nodes(self, owner_id: str) -> list[ConceptNode]: ...
    def node_ids_for_owner(self, owner_id: str) -> list[str]: ...
    def count_nodes(self, owner_id: str) -> int: ...
    def count_entities(self, owner_id: str) -> int: ...
    def find_entity_by_text(
        self, owner_id: str, normalized_name: str
    ) -> CanonicalEntity | None: ...
    def insert_entity(
        self, owner_id: str, entity: CanonicalEntity, name_embedding: Sequence[float]
    ) -> None: ...
    def associate_entities(
        self, owner_id: str, node_id: str, entity_ids: Sequence[str]
    ) -> None: ...
    def seed_nodes(self, owner_id: str, *, limit: int) -> list[ConceptNode]: ...
    def edges_among(self, owner_id: str, node_ids: Sequence[str]) -> list[TypedLink]: ...
    def entity_edges_among(self, owner_id: str, node_ids: Sequence[str]) -> list[TypedLink]: ...
    def recent_nodes(self, owner_id: str, *, limit: int) -> list[ConceptNode]: ...
    def fts_query(self, owner_id: str, query: str, top_k: int) -> list[ConceptNode]: ...
    def neighbors(
        self,
        owner_id: str,
        node_id: str,
        *,
        link_types: set[LinkType] | None,
        limit: int,
        as_of: datetime | None = None,
    ) -> list[tuple[TypedLink, ConceptNode]]: ...
    def entity_neighbors(self, owner_id: str, node_id: str) -> list[ConceptNode]: ...
    def iter_embeddings(self, owner_id: str) -> list[tuple[int, list[float]]]: ...
    def current_epoch(self, owner_id: str) -> int: ...
    def record_recall(
        self,
        owner_id: str,
        node_ids: Sequence[str],
        *,
        delta: float,
        epoch: int,
        floor: float,
        cap: float,
    ) -> int: ...


class _MergeRunner(Protocol):
    def merge(self, owner_id: str, candidate: KnowledgeCandidate) -> MergeOutcome: ...
    def correct_node(
        self, owner_id: str, node_id: str, new_content: str, *, interaction_id: str | None = None
    ) -> None: ...


class PostgresGraphStore:
    """Concrete ``GraphStore``: transport + index + merge engine + audit (T8)."""

    def __init__(
        self,
        *,
        backend: _StoreBackend,
        index: GraphIndex,
        merge_engine: _MergeRunner,
        embedder: Embedder,
        audit_logger: AuditLogger,
        settings: GraphSettings | None = None,
    ) -> None:
        from persona.graph.config import GraphSettings as _Settings

        self._backend = backend
        self._index = index
        self._merge = merge_engine
        self._embedder = embedder
        self._audit = audit_logger
        self._settings = settings or _Settings()

    # ===== write (K2) ======================================================

    def merge(self, owner_id: str, candidate: KnowledgeCandidate) -> MergeOutcome:
        outcome = self._merge.merge(owner_id, candidate)  # Postgres (authoritative)
        self._emit_audit(
            owner_id,
            AuditAction.WRITE,
            source=candidate.provenance.source,
            node_id=outcome.node_id,
            provenance=candidate.provenance,
            metadata={"action": outcome.action.value},
        )
        # Same-path index sync — raises (not silent) on failure; Postgres is intact.
        surrogate = self._backend.surrogate_for(owner_id, outcome.node_id)
        embedding = self._backend.get_embeddings(owner_id, [outcome.node_id]).get(outcome.node_id)
        if surrogate is None or embedding is None:  # pragma: no cover - defensive
            raise NodeMergeError(
                "merged node not found for index sync",
                context={"node_id": outcome.node_id, "owner_id": owner_id},
            )
        if outcome.action is MergeAction.CREATED:
            self._index.add(surrogate=surrogate, vector=embedding)
        else:
            self._index.replace(surrogate=surrogate, vector=embedding)
        return outcome

    def correct_node(
        self, owner_id: str, node_id: str, new_content: str, *, interaction_id: str | None = None
    ) -> None:
        """Apply a user's correction to one node, in place (K5-D-7) — the most trustworthy write.

        Routes through K0's update path (re-embed, re-evaluate semantic links, append a
        ``WriteSource.USER`` provenance entry with the superseded content), then syncs the
        dense index from the durable embedding (same-path, mirroring :meth:`merge`).
        Entity/temporal/causal links are preserved (only SEMANTIC re-evaluates). A CQS
        command: returns confirmation by not raising; the caller re-queries ``get_node``
        for the fresh state, never this method.

        Raises:
            GraphNodeNotFoundError: the node is not the owner's (no silent no-op/create).
        """
        self._merge.correct_node(owner_id, node_id, new_content, interaction_id=interaction_id)
        self._emit_audit(
            owner_id,
            AuditAction.WRITE,
            source=WriteSource.USER,
            node_id=node_id,
            metadata={"action": "corrected"},
        )
        # Same-path index sync — the corrected embedding is the durable truth in Postgres.
        surrogate = self._backend.surrogate_for(owner_id, node_id)
        embedding = self._backend.get_embeddings(owner_id, [node_id]).get(node_id)
        if surrogate is None or embedding is None:  # pragma: no cover - defensive
            raise NodeMergeError(
                "corrected node not found for index sync",
                context={"node_id": node_id, "owner_id": owner_id},
            )
        self._index.replace(surrogate=surrogate, vector=embedding)

    def delete_node(self, owner_id: str, node_id: str) -> bool:
        # The SELF anchor is not deletable (K7-D-7): a rename flows through K6-D-9's
        # provenance-append path; K7 owns the invalidate-vs-true-delete boundary and
        # the anchor sits outside it. delete_node remains the ONLY deletion primitive,
        # behind the explicit user/privacy policy (K5's surface).
        if node_id == make_self_node_id(owner_id):
            raise GraphProtectedNodeError(
                "the SELF node is not deletable",
                context={"node_id": node_id, "op": "delete"},
            )
        # Postgres (authoritative): the node and every node merged into it (R9-287).
        gone = self._backend.delete_node_and_members(owner_id, node_id)
        if node_id not in gone:
            return False
        # One DELETE event per node that went, the forgotten one first (round 2 LOW-2).
        order = [node_id, *sorted(set(gone) - {node_id})]
        for deleted in order:
            self._emit_audit(owner_id, AuditAction.DELETE, source=WriteSource.USER, node_id=deleted)
        # Every entry that went (round 3 nit): a member usually left the index when it was
        # merged, and removing an absent surrogate is a no-op.
        for deleted in order:
            self._index.remove(gone[deleted])  # same path; raises on failure
        return True

    # ===== the user's self node (Spec K6) =================================

    def get_self_node(self, owner_id: str) -> ConceptNode | None:
        """Read the user's central self node (Spec K6), or ``None`` if not yet created."""
        return self._backend.get_node(owner_id, make_self_node_id(owner_id))

    def get_or_create_self_node(
        self, owner_id: str, *, display_name: str | None = None
    ) -> ConceptNode:
        """Ensure the user's central self node exists, sync its name, and return it (K6).

        The single central per-user node (``NodeKind.SELF``, reserved id
        ``{owner_id}::self``), named with the user's name — the anchor everything the
        persona learns about them can connect to (Option C / K6-D-2: an ordinary
        node, no forced star). Idempotent and race-safe (K6-D-5): the reserved id
        makes concurrent first-writes collapse to one node via the unique
        constraint (the loser re-reads the winner), never a duplicate or a crash.

        ``display_name`` is the caller-resolved name (the runtime supplies it from
        the ``users`` table — K6-D-6). ``None`` means "ensure it exists, do NOT touch
        the name" (e.g. a graph write with no name in hand must not clobber a name
        already set). A name change (K6-D-9) updates ``concept_name`` and APPENDS a
        provenance entry recording the prior name (``superseded_content``) — no
        silent overwrite (K0-D-4). Same-path index sync (the K0 invariant): the node
        lives in Postgres AND the dense index; intentional retrieval treatment of the
        self node is the deferred K1/K3 follow-on (K6-D-10).
        """
        self_id = make_self_node_id(owner_id)
        existing = self._backend.get_node(owner_id, self_id)
        desired_name = display_name if display_name is not None else _UNNAMED_SELF_LABEL

        if existing is not None:
            # Rename only when the caller knows a name AND it actually changed.
            if display_name is None or existing.concept_name == desired_name:
                return existing
            return self._rename_self_node(owner_id, existing, desired_name)
        return self._create_self_node(owner_id, self_id, desired_name)

    def _create_self_node(self, owner_id: str, self_id: str, name: str) -> ConceptNode:
        now = datetime.now(UTC)
        node = ConceptNode(
            id=self_id,
            node_kind=NodeKind.SELF,
            concept_name=name,
            content=name,
            provenance=(
                NodeProvenance(
                    source=WriteSource.SYSTEM, written_at=now, reason="self node created"
                ),
            ),
            created_at=now,
        )
        vector = self._embedder.encode([node.content])[0]
        surrogate = self._backend.insert_node_if_absent(owner_id, node, vector)
        if surrogate is None:
            # Lost the create race — another writer won; return the persisted winner.
            winner = self._backend.get_node(owner_id, self_id)
            if winner is None:  # pragma: no cover - the conflict proves a row exists
                raise NodeMergeError(
                    "self node vanished after insert conflict", context={"owner_id": owner_id}
                )
            return winner
        self._index.add(surrogate=surrogate, vector=list(vector))
        # The user IS a canonical entity (the graph's most important one): register it
        # and associate the SELF node so a later name variant of the user ("Yasin" vs
        # "yasin hessnawi") resolves ONTO them instead of minting a fragment. Only the
        # create-race winner reaches here, so the registration is never double-run.
        self._ensure_self_entity(owner_id, self_id, name)
        self._emit_audit(
            owner_id,
            AuditAction.WRITE,
            source=WriteSource.SYSTEM,
            node_id=self_id,
            provenance=node.provenance[0],
            metadata={"action": "self_created"},
        )
        return node

    def _rename_self_node(self, owner_id: str, existing: ConceptNode, new_name: str) -> ConceptNode:
        """Rename the SELF node, read afresh and tried again if it changed meanwhile (node CAS)."""
        for attempt in range(STALE_WRITE_ATTEMPTS):
            try:
                return self._rename_self_node_once(owner_id, existing, new_name)
            except GraphStaleWriteError:
                if attempt == STALE_WRITE_ATTEMPTS - 1:
                    raise
                fresh = self._backend.get_node(owner_id, existing.id)
                if fresh is None:  # pragma: no cover - SELF is never deleted
                    raise
                existing = fresh
        raise AssertionError  # pragma: no cover - the loop returns or raises

    def _rename_self_node_once(
        self, owner_id: str, existing: ConceptNode, new_name: str
    ) -> ConceptNode:
        now = datetime.now(UTC)
        provenance = (
            *existing.provenance,
            NodeProvenance(
                source=WriteSource.USER,
                written_at=now,
                reason="name updated",
                superseded_content=existing.concept_name,
            ),
        )
        renamed = ConceptNode(
            id=existing.id,
            node_kind=NodeKind.SELF,
            concept_name=new_name,
            content=new_name,
            metadata=existing.metadata,
            wellbeing_category=existing.wellbeing_category,
            provenance=provenance,
            created_at=existing.created_at,
        )
        vector = self._embedder.encode([renamed.content])[0]
        surrogate = self._backend.update_node(
            owner_id,
            renamed,
            vector,
            expected_content_hash=existing.content_hash,
            expected_provenance=existing.provenance,
        )
        if surrogate is None:  # pragma: no cover - existing was just read
            raise NodeMergeError("self node vanished before rename", context={"owner_id": owner_id})
        self._index.replace(surrogate=surrogate, vector=list(vector))
        # Keep the user's canonical entity in step with the new name (K6-D-9): the
        # renamed surface becomes resolvable to the user (idempotent — an existing
        # entity for the name is reused, else registered).
        self._ensure_self_entity(owner_id, existing.id, new_name, alias_of=existing.concept_name)
        self._emit_audit(
            owner_id,
            AuditAction.WRITE,
            source=WriteSource.USER,
            node_id=existing.id,
            provenance=provenance[-1],
            metadata={"action": "self_renamed"},
        )
        return renamed

    def _ensure_self_entity(
        self, owner_id: str, self_id: str, name: str, *, alias_of: str | None = None
    ) -> None:
        """Register the user as a canonical entity + associate the SELF node (idempotent).

        The graph's entity registry is what unifies name variants ("Yasin" ⇒ "yasin
        hessnawi") — content-embedding similarity of bare names is too weak to cross the
        semantic-link / consolidation bars, and the SELF anchor is (by K7-D-7) outside
        consolidation entirely. Registering the user as an entity closes that gap at the
        root: a later mention of a name variant now resolves ONTO the user (exact/MERGE
        or the AMBIGUOUS review band), and any node concerning them shares this entity, so
        the ENTITY thread connects them. No-op while the name is the placeholder label.
        """
        if name == _UNNAMED_SELF_LABEL:
            return
        existing = self._backend.find_entity_by_text(owner_id, normalize_surface(name))
        if existing is not None:
            entity_id = existing.id
        else:
            aliases = (
                (EntityAlias(surface=alias_of),)
                if alias_of and alias_of != _UNNAMED_SELF_LABEL
                else ()
            )
            entity = CanonicalEntity(
                id=make_entity_id(owner_id, self._backend.count_entities(owner_id)),
                canonical_name=name,
                aliases=aliases,
                provenance=NodeProvenance(
                    source=WriteSource.SYSTEM,
                    written_at=datetime.now(UTC),
                    reason="self entity",
                ),
                created_at=datetime.now(UTC),
            )
            self._backend.insert_entity(owner_id, entity, self._embedder.encode([name])[0])
            entity_id = entity.id
        self._backend.associate_entities(owner_id, self_id, [entity_id])

    # ===== read: the K1 legs ==============================================

    def get_node(
        self, owner_id: str, node_id: str, *, as_of: datetime | None = None
    ) -> ConceptNode | None:
        current = self._backend.get_node(owner_id, node_id)
        if as_of is None:
            return current
        # Point-in-time read (K7-D-1): the account valid at ``as_of``. Closed windows
        # live in version rows; the current account runs from the latest close (or the
        # creation event time) to now.
        versions = self._backend.get_node_versions(owner_id, node_id)
        for version in versions:
            if version.valid_at <= as_of < version.invalid_at:
                return self._version_to_node(version, current)
        if current is not None:
            current_start = (
                versions[-1].invalid_at if versions else current.provenance[0].written_at
            )
            if as_of >= current_start:
                return current
        return None

    def get_node_versions(self, owner_id: str, node_id: str) -> list[NodeVersion]:
        """A node's window-closed prior accounts, oldest→newest (K7-D-1 point-in-time)."""
        return self._backend.get_node_versions(owner_id, node_id)

    def restore_node_version(self, owner_id: str, node_id: str, version_id: str) -> ConceptNode:
        """:meth:`_restore_once`, read afresh and tried again if the node changed (node CAS)."""
        for attempt in range(STALE_WRITE_ATTEMPTS):
            try:
                return self._restore_once(owner_id, node_id, version_id)
            except GraphStaleWriteError:
                if attempt == STALE_WRITE_ATTEMPTS - 1:
                    raise
        raise AssertionError  # pragma: no cover - the loop returns or raises

    def _restore_once(self, owner_id: str, node_id: str, version_id: str) -> ConceptNode:
        """Re-apply a version's content + embedding as the current account (K7-D-1 restore).

        The reversibility primitive: reads the window-closed version row (byte-exact
        content + embedding) and re-applies it through the existing update path with a
        provenance entry recording the restore (source=SYSTEM) — never a silent
        overwrite (§0). A NEW version row is NOT written here; restore is itself an
        evolve the caller can re-version if it later supersedes. Raises
        ``NodeMergeError`` if the node or version is missing.
        """
        current = self._backend.get_node(owner_id, node_id)
        if current is None:
            raise NodeMergeError(
                "restore target node not found", context={"node_id": node_id, "owner_id": owner_id}
            )
        loaded = self._backend.read_version_for_restore(owner_id, version_id)
        if loaded is None:
            raise NodeMergeError(
                "version not found for restore",
                context={"node_id": node_id, "version_id": version_id},
            )
        version, embedding = loaded
        restored = ConceptNode(
            id=node_id,
            node_kind=version.node_kind,
            concept_name=version.concept_name,
            content=version.content,
            metadata=dict(version.metadata),
            wellbeing_category=version.wellbeing_category,
            provenance=(
                *current.provenance,
                NodeProvenance(
                    source=WriteSource.SYSTEM,
                    written_at=datetime.now(UTC),
                    reason=f"restored version {version_id}",
                    superseded_content=current.content,
                ),
            ),
            created_at=current.created_at,
        )
        surrogate = self._backend.update_node(
            owner_id,
            restored,
            embedding,
            expected_content_hash=current.content_hash,
            expected_provenance=current.provenance,
        )
        if surrogate is None:  # pragma: no cover - current was just read
            raise NodeMergeError(
                "node vanished before restore", context={"node_id": node_id, "owner_id": owner_id}
            )
        self._index.replace(surrogate=surrogate, vector=embedding)
        self._emit_audit(
            owner_id,
            AuditAction.WRITE,
            source=WriteSource.SYSTEM,
            node_id=node_id,
            provenance=restored.provenance[-1],
            metadata={"action": "version_restored", "version_id": version_id},
        )
        return restored

    @staticmethod
    def _version_to_node(version: NodeVersion, current: ConceptNode | None) -> ConceptNode:
        """Reconstruct the historical account as a ``ConceptNode`` (point-in-time read)."""
        created_at = current.created_at if current is not None else version.valid_at
        return ConceptNode(
            id=version.node_id,
            node_kind=version.node_kind,
            concept_name=version.concept_name,
            content=version.content,
            metadata=dict(version.metadata),
            wellbeing_category=version.wellbeing_category,
            content_hash=version.content_hash,
            provenance=version.provenance,
            created_at=created_at,
        )

    def search_dense(
        self,
        owner_id: str,
        query: str,
        top_k: int,
        *,
        allowlist: set[str] | None = None,
    ) -> list[ConceptNode]:
        vector = self._embedder.encode([query])[0]
        search_owner = getattr(self._index, "search_owner", None)
        if allowlist is None and search_owner is not None:
            # K7-D-9 common path: owner-predicate scoped, NO positive IN-list — the
            # per-query surrogate enumeration leaves the hot path (pgvector only).
            hits = search_owner(owner_id=owner_id, query_vector=vector, top_k=top_k)
        else:
            # K4-gated (positive allowlist) or turbovec: the allowlist path, unchanged.
            allowed = self._effective_allowlist(owner_id, allowlist)
            hits = self._index.search(query_vector=vector, top_k=top_k, allowlist=allowed)
        nodes = self._backend.get_nodes_by_surrogates(owner_id, [s for s, _ in hits])
        out: list[ConceptNode] = []
        for surrogate, score in hits:
            node = nodes.get(surrogate)
            if node is not None:
                out.append(node.model_copy(update={"distance": 1.0 - score}))
        return out

    def search_fts(self, owner_id: str, query: str, top_k: int) -> list[ConceptNode]:
        return self._backend.fts_query(owner_id, query, top_k)

    def get_nodes(self, owner_id: str, node_ids: Sequence[str]) -> list[ConceptNode]:
        """The owner's nodes with these ids, in one read. A merged or deleted one is absent."""
        return self._backend.get_nodes(owner_id, node_ids)

    def flagged_nodes(self, owner_id: str) -> list[ConceptNode]:
        """The owner's wellbeing-tagged nodes — the K4 gate-eligible flagged read.

        Returns every node carrying a ``wellbeing_category`` (with its full
        provenance trail, so K4 can compute recency). RLS-scoped like all
        Postgres access; a read (CQS — no writes).
        """
        return self._backend.flagged_nodes(owner_id)

    def node_ids_for_owner(self, owner_id: str) -> list[str]:
        """The owner's full node-id set — the K4 positive-allowlist enumeration.

        Returns every durable node-id the owner holds, the basis K4 subtracts
        the flagged set from to build the positive allowlist. RLS-scoped; a read
        (CQS — no writes).
        """
        return self._backend.node_ids_for_owner(owner_id)

    def count_nodes(self, owner_id: str) -> int:
        """The owner's total node count — the Memory header tally (K5-D-8). A read."""
        return self._backend.count_nodes(owner_id)

    def seed_nodes(self, owner_id: str, *, limit: int) -> list[ConceptNode]:
        """The first-paint seed window — the owner's most-recent nodes (K5-D-8, B1-refined).

        The Memory view's no-focus opening: a bounded, recency-ordered set (index-served,
        O(limit)), never the whole graph. RLS-scoped; a read (CQS — no writes).
        """
        return self._backend.seed_nodes(owner_id, limit=limit)

    def edges_among(self, owner_id: str, node_ids: Sequence[str]) -> list[TypedLink]:
        """The stored typed edges induced by a node set — the window's links (K5-D-2).

        Semantic/temporal/causal edges among ``node_ids`` (ENTITY links resolve
        on-the-fly via :meth:`neighbors`, not here). RLS-scoped; a read (CQS).
        """
        return self._backend.edges_among(owner_id, node_ids)

    def entity_edges_among(self, owner_id: str, node_ids: Sequence[str]) -> list[TypedLink]:
        """On-the-fly ENTITY links induced by a node set (D-K12-A).

        The seed-window counterpart of ``entity_neighbors``: expands the
        ``graph_node_entities`` association table across ``node_ids`` so entity
        relations surface on the overview window too, not only via ``neighbors``
        on the focus/detail path. RLS-scoped; a read (CQS).
        """
        return self._backend.entity_edges_among(owner_id, node_ids)

    def recent_nodes(self, owner_id: str, *, limit: int) -> list[ConceptNode]:
        """The A5 noticing pool — salience+recency ordered, subject-safe at the read.

        Delegates to the transport, which owns the exclusions (SELF anchor,
        merged members, EVERY wellbeing-tagged node — the initiative
        subject-exclusion born at the read, A5-D-X-k4-initiative-side) and the
        ordering (salience DESC, updated_at DESC — an ordering use of K7's
        column, never a retrieval gate). RLS-scoped; a read (CQS — no writes).
        """
        return self._backend.recent_nodes(owner_id, limit=limit)

    def neighbors(
        self,
        owner_id: str,
        node_id: str,
        *,
        link_types: set[LinkType] | None = None,
        limit: int,
        as_of: datetime | None = None,
    ) -> list[tuple[TypedLink, ConceptNode]]:
        types = link_types if link_types is not None else set(LinkType)
        out: list[tuple[TypedLink, ConceptNode]] = []
        edge_types = types - {LinkType.ENTITY}
        if edge_types:
            out.extend(
                self._backend.neighbors(
                    owner_id, node_id, link_types=edge_types, limit=limit, as_of=as_of
                )
            )
        # ENTITY threads resolve through the (un-windowed) association table, so they
        # are a CURRENT-state relationship only — excluded from point-in-time reads
        # (K7-D-1: as_of covers the valid-time edge windows, not entity associations).
        if as_of is None and LinkType.ENTITY in types and len(out) < limit:
            for node in self._backend.entity_neighbors(owner_id, node_id)[: limit - len(out)]:
                # ENTITY links are resolved on-the-fly (D-K0-9) — synthesise the edge.
                edge = TypedLink(
                    id=make_edge_id(node_id, node.id, LinkType.ENTITY),
                    src_node_id=node_id,
                    dst_node_id=node.id,
                    link_type=LinkType.ENTITY,
                    created_at=datetime.now(UTC),
                )
                out.append((edge, node))
        return out[:limit]

    def get_embeddings(self, owner_id: str, node_ids: Sequence[str]) -> dict[str, list[float]]:
        return self._backend.get_embeddings(owner_id, node_ids)

    # ===== salience (K7-D-6) ==============================================

    def record_recall(self, owner_id: str, node_ids: Sequence[str]) -> None:
        """Reinforce recalled nodes' evidence-salience — fail-soft, OFF the token path (K7-D-6).

        The recall-side hook: **invoked AFTER K3's injection selection** (the nodes that
        actually entered the prompt), NEVER on the reply stream. A single clamped
        ``+δ_r`` UPDATE stamped at the owner's current evidence epoch. Fail-soft by
        contract — a salience write must never break retrieval or the turn — so any
        error is swallowed (best-effort, like metering). v1 wires salience into NO
        retrieval gate (K9 owns recall-side *use*); this only records the dynamics.
        """
        if not node_ids:
            return
        # Fail-soft: a salience write must never break retrieval or the turn.
        with contextlib.suppress(Exception):
            self._backend.record_recall(
                owner_id,
                node_ids,
                delta=self._settings.salience_delta_recall,
                epoch=self._backend.current_epoch(owner_id),
                floor=self._settings.salience_floor,
                cap=self._settings.salience_cap,
            )

    # ===== lifecycle =======================================================

    def rebuild_index(self, owner_id: str) -> None:
        """Re-sync the user's vectors into the index from Postgres (criterion 9 / cold-start).

        Per-owner re-add over the shared index (drop the user's entries, re-add from
        the durable embeddings). No-op on pgvector (the table IS the index); on
        turbovec this both repairs drift and performs the cold-start warm-up
        (pgvector → turbovec once the user crosses ``turbovec_calibration_min``).
        """
        items = self._backend.iter_embeddings(owner_id)
        for surrogate, _ in items:
            self._index.remove(surrogate)
        for surrogate, vector in items:
            self._index.add(surrogate=surrogate, vector=vector)

    # ===== helpers =========================================================

    def _effective_allowlist(self, owner_id: str, allowlist: set[str] | None) -> list[int]:
        """The user's surrogate set (∩ any K4 subtraction) — never ``None`` to the index."""
        if allowlist is None:
            return self._backend.surrogates_for_owner(owner_id)
        return self._backend.surrogates_for_nodes(owner_id, list(allowlist))

    def _emit_audit(
        self,
        owner_id: str,
        action: AuditAction,
        *,
        source: WriteSource,
        node_id: str,
        provenance: NodeProvenance | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        event = AuditEvent(
            timestamp=datetime.now(UTC),
            persona_id=owner_id,  # the scope id (CSA-1): owner_id rides the persona_id slot
            action=action,
            store="knowledge_graph",
            source=source,
            written_by=provenance.persona_id if provenance is not None else None,
            reason=provenance.reason if provenance is not None else None,
            chunk_ids=[node_id],
            metadata=metadata or {},
        )
        self._audit.emit(event)


def build_graph_store(
    *,
    engine: Engine,
    embedder: Embedder,
    audit_logger: AuditLogger,
    settings: GraphSettings | None = None,
    persona_guard: bool,
    node_releaser: NodeReleaser | None,
) -> PostgresGraphStore:
    """Composition root: wire the transport, index, merge engine, and store.

    Wires the turbovec rerank's ``float32_fetch`` to the transport's
    ``embeddings_by_surrogate`` (the mandatory-rerank + criterion-6 source). The
    index backend is config-selected (pgvector default).
    """
    from persona.graph.config import GraphSettings as _Settings
    from persona.graph.index import make_graph_index
    from persona.graph.merge import MergeEngine
    from persona.graph.postgres import PostgresGraphBackend

    resolved = settings or _Settings()
    backend = PostgresGraphBackend(
        engine=engine, persona_guard=persona_guard, node_releaser=node_releaser
    )
    index = make_graph_index(
        settings=resolved, engine=engine, float32_fetch=backend.embeddings_by_surrogate
    )
    merge_engine = MergeEngine(backend=backend, embedder=embedder, settings=resolved)
    return PostgresGraphStore(
        backend=backend,
        index=index,
        merge_engine=merge_engine,
        embedder=embedder,
        audit_logger=audit_logger,
        settings=resolved,
    )
