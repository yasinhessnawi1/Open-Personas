"""Episodic store — runtime-writable; usage-reinforced decay ranking (Spec K8).

The flat-24h decay (D-01-4) is GONE — replaced by the K8-D-4 ranking:
``score = similarity · max(retention, ranking_floor)`` where retention is
MemoryBank's usage-reinforced ``R = exp(−Δt/(tau0·strength))`` from
:mod:`persona.stores.lifecycle` (Δt counts from the last recall). The floor
guarantees decay down-ranks but never rank-kills: old-but-relevant memory
stays findable (keep-all-embeddings makes it reachable; the floor makes it
rankable). K9 owns the final composite scoring; this is the interim
store-level ranking only.

Reinforcement (K8-D-5) is the EXPLICIT :meth:`EpisodicStore.reinforce`
command — MemoryBank's rule (``strength += 1``, clock reset), one batched
backend UPDATE per turn. It is called by the chat loop synchronously after
retrieval and by the voice path inside its already-off-loop retrieval thread
(the event-loop-starvation rule); ``retrieve_context`` itself stays pure (CQS).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar

from persona.audit import AuditAction
from persona.schema.chunks import PersonaChunk, WriteSource
from persona.stores.base import TypedStore
from persona.stores.connector_chunks import (
    CLAUDE_CONNECTOR_FACT_SOURCE,
    recent_without_sources,
)
from persona.stores.core_memory import CORE_MEMORY_KIND, CoreMemoryStore
from persona.stores.lifecycle import EpisodicSettings, retention
from persona.stores.policy import (
    PolicyDecision,
    PolicyRule,
    PolicyTable,
    evaluate_write_policy,
)
from persona.stores.pyramid import GIST_KIND, EpisodicPyramid, resolve_display

__all__ = ["EpisodicStore"]


class EpisodicStore(TypedStore):
    """Runtime-writable; ranked by usage-reinforced retention at query time."""

    STORE_KIND: ClassVar[str] = "episodic"
    _POLICY: ClassVar[PolicyTable] = {
        WriteSource.SYSTEM: PolicyRule(decision=PolicyDecision.ACCEPT),
        WriteSource.USER: PolicyRule(decision=PolicyDecision.ACCEPT),
        WriteSource.PERSONA_SELF: PolicyRule(decision=PolicyDecision.ACCEPT),
    }

    def __init__(
        self,
        *,
        backend: Any,  # noqa: ANN401 — composes via the base
        audit_logger: Any,  # noqa: ANN401
        settings: EpisodicSettings | None = None,
    ) -> None:
        super().__init__(backend=backend, audit_logger=audit_logger)
        self._settings = settings if settings is not None else EpisodicSettings()
        # The pyramid surface over the SAME transport (Spec K8 T4): gist rows,
        # drill-down, the privacy cascade, and band-resolved display.
        self._pyramid = EpisodicPyramid(backend=backend, audit_logger=audit_logger)
        # The summary of this store (K9-D-10), which a forget has to reach (K8-D-14, R9-209).
        self._core = CoreMemoryStore(backend=backend, audit_logger=audit_logger)

    @property
    def settings(self) -> EpisodicSettings:
        return self._settings

    @property
    def pyramid(self) -> EpisodicPyramid:
        """The gist/drill surface (the engine writes it; K9 reads it)."""
        return self._pyramid

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        """The newest chunks, without the facts saved beside a Claude connector turn.

        The turn itself is there and says the same. Everything else is as in the base store.
        """
        if limit <= 0:
            return []
        return recent_without_sources(
            self._backend,
            persona_id=persona_id,
            sources=(CLAUDE_CONNECTOR_FACT_SOURCE,),
            limit=limit,
        )

    def query(
        self,
        persona_id: str,
        query: str,
        top_k: int,
        **filters: Any,  # noqa: ANN401
    ) -> list[PersonaChunk]:
        # Pull more candidates than top_k so retention-reranking can pick a
        # different top set than the raw nearest neighbours. 3x is
        # conventional; bounded by the SQLite cap upstream.
        n_candidates = max(top_k * 3, top_k)
        candidates = super().query(persona_id, query, n_candidates, **filters)
        now = datetime.now(UTC)
        ranked = sorted(
            candidates,
            key=lambda c: self._ranking_score(c, now=now),
            reverse=True,
        )
        return ranked[:top_k]

    def _ranking_score(self, chunk: PersonaChunk, *, now: datetime) -> float:
        # Cosine distance -> similarity (1 - distance) for L2-normalised
        # embeddings, scaled by floored retention (K8-D-4): decay can
        # down-rank a memory but never rank-kill it.
        similarity = 0.0 if chunk.distance is None else 1.0 - float(chunk.distance)
        r = retention(chunk, now=now, settings=self._settings)
        return similarity * max(r, self._settings.ranking_floor)

    def resolve_display(self, persona_id: str, chunks: list[PersonaChunk]) -> list[PersonaChunk]:
        """Band-resolved display for recalled chunks (K8-D-11).

        Demoted hits (band 1) render as their covering gist prefixed with the
        exact, constant ``OLDER_MEMORY_MARKER``; FULL chunks and chunks with no
        covering gist pass through raw (fail-soft). The retrieval SET is
        unchanged — display fidelity only; stored rows are never mutated.
        """
        demoted = [c.id for c in chunks if c.band == 1 and not c.member_ids]
        if not demoted:
            return list(chunks)
        covering = self._pyramid.covering_gists(persona_id, demoted)
        return resolve_display(chunks, covering)

    # ----- write once ---------------------------------------------------------

    def write_once(self, persona_id: str, chunks: list[PersonaChunk]) -> bool:
        """Write new ``chunks`` together, or nothing when the first is already stored.

        For a caller that may send the same thing twice and builds each id from what it was
        sent. A plain :meth:`write` would append a second version. Every chunk carries its own
        provenance, so one call can hold chunks from different sources. Returns whether this
        call wrote them. Needs a backend with ``insert_once`` (Postgres).
        """
        if not chunks:
            return False
        by_source: dict[WriteSource, list[PersonaChunk]] = {}
        for chunk in chunks:
            if chunk.provenance is None:
                msg = "write_once needs provenance on every chunk"
                raise ValueError(msg)
            by_source.setdefault(chunk.provenance.source, []).append(chunk)
        for source, group in by_source.items():
            evaluate_write_policy(
                policy=self._POLICY,
                source=source,
                force=False,
                chunks=group,
                reason=None,
                store_kind=self.STORE_KIND,
                persona_id=persona_id,
            )
        insert_once = getattr(self._backend, "insert_once", None)
        if insert_once is None:
            msg = "this memory backend cannot write once"
            raise NotImplementedError(msg)
        if not insert_once(persona_id=persona_id, store_kind=self.STORE_KIND, chunks=chunks):
            return False
        for source, group in by_source.items():
            provenance = [c.provenance for c in group if c.provenance is not None]
            self._emit_audit(
                persona_id=persona_id,
                action=AuditAction.WRITE,
                source=source,
                written_by=provenance[0].written_by,
                chunk_ids=[c.id for c in group],
                logical_ids=[p.logical_id for p in provenance],
            )
        return True

    # ----- delete (the K8-D-14 privacy cascade rides the sanctioned paths) ----

    def remove_documents(self, persona_id: str, doc_ids: list[str]) -> None:
        """True-delete raw chunks and every other version of them, then cascade to gists.

        The only sanctioned raw-delete path besides :meth:`delete` (privacy /
        correction). A derived gist must not outlive its evidence (K8-D-14);
        survivors regenerate from originals on the next engine pass.

        The cascade is handed the EXPANDED id set, not the ids the caller asked for (Spec
        K13, T1). A gist's members are physical ids, so a gist built before an edit points
        at the superseded version: cascading on the requested ids alone would delete the
        gist covering the version the user saw and leave the older gist, which still carries
        the text, sitting on top of evidence that has just been deleted.

        The core block is derived text too, so it goes the same way, and it goes LAST, after the
        evidence. That order is what a refresh in flight relies on (R9-271). Its write requires
        the evidence it cites and holds it while it lands. If the write commits first, this waits
        for it, then sees the block and removes it. If this commits first, the write finds its
        evidence gone and lands nothing. A gist is written the same way
        (:meth:`persona.stores.pyramid.EpisodicPyramid.write_gist`).
        """
        if not doc_ids:
            return
        doomed = self.chain_ids(persona_id, doc_ids)
        super().remove_documents(persona_id, doomed)
        self._pyramid.remove_gists_for_members(persona_id, doomed)
        self._core.forget_cited(persona_id, doomed)

    def delete(self, persona_id: str) -> int:
        """Wipe the persona's episodic store, gists and core block; return the rows removed."""
        return sum(self.delete_by_kind(persona_id).values())

    def delete_by_kind(self, persona_id: str) -> dict[str, int]:
        """Wipe this store and everything derived from it, and say what went, kind by kind.

        Evidence first, then what was written from it (K8-D-14): the raw chunks, the gists, the
        core block last. The counts are for the erase record, ids and numbers and no content.
        """
        episodic = super().delete(persona_id)
        gists = self._pyramid.delete_all(persona_id)
        core = self._core.retire(persona_id)
        return {self.STORE_KIND: episodic, GIST_KIND: gists, CORE_MEMORY_KIND: core}

    def reinforce(self, persona_id: str, chunk_ids: list[str]) -> None:
        """Reinforce recalled chunks: ``strength += 1``, decay clock reset (K8-D-5).

        MemoryBank's exact rule, batched — ONE backend UPDATE per turn for the
        whole recalled id-set (no per-chunk write amplification). Explicit
        command (CQS): retrieval stays pure; the turn paths call this after
        retrieval (chat: sync on the request engine; voice: inside its
        off-loop retrieval thread). Empty input is a no-op.
        """
        if not chunk_ids:
            return
        now = datetime.now(UTC)
        self._backend.reinforce(
            persona_id=persona_id,
            store_kind=self.STORE_KIND,
            ids=list(chunk_ids),
            recalled_at=now,
        )
        self._emit_audit(
            persona_id=persona_id,
            action=AuditAction.REINFORCE,
            source=WriteSource.SYSTEM,
            written_by="episodic.reinforce",
            chunk_ids=list(chunk_ids),
        )
