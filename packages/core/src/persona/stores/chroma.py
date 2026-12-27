"""ChromaDB-backed transport for the four typed stores.

Carries forward the Persona-RAG patterns documented in ``research.md`` §2.1:
- Single ``PersistentClient`` per persistence path.
- One Chroma collection per ``(persona_id, store_kind)`` pair.
- ``embedding_function=None`` — we compute embeddings ourselves and pass
  them in (Persona-RAG decision; avoids loading Chroma's default ONNX
  embedder).
- Cosine distance with L2-normalised vectors → similarity = 1 - distance.
- Query batch cap = 64 to dodge SQLite's host-parameter limit.

This module is the transport layer only. Policy, versioning, and audit
emission live in :class:`persona.stores.base.TypedStore`. The transport
exposes a narrow ``ChromaBackend`` that the typed stores compose with.

There is no head index here. Two updates racing on one chain in one process are still
caught, because an update names the version it supersedes and that is checked under the lock
below, so the loser re-reads and lands on top (R9-271). Two first writes to a new chain, or two
processes on one folder, both win, and the chain then needs ``persona repair --resolve-raced``.
See :mod:`persona.stores.backend` for the full list.

Every write and delete takes a lock per folder and persona (R9-271), shared by every backend in
the process on the same folder, so a forget cannot land between a write's check of what it read
and the one upsert that follows it.
"""

from __future__ import annotations

import contextlib
import json
import math
import threading
from datetime import datetime  # noqa: TC003 — reinforce() takes a runtime datetime
from pathlib import Path  # noqa: TC003 — used at runtime by ChromaBackend.__init__
from typing import TYPE_CHECKING, Any

from persona.errors import ChainConflictError
from persona.logging import get_logger
from persona.schema.chunks import (
    ChunkProvenance,
    PersonaChunk,
    WriteSource,
    verify_content_hash,
)
from persona.stores.chroma_pool import widen_index_pool
from persona.stores.guarded import check_requires_kinds, guarded_batch

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from persona.stores.embedder import Embedder

_log = get_logger("stores.chroma")

__all__ = ["CHROMA_QUERY_BATCH_CAP", "ChromaBackend", "collection_name_for"]

# Persona-RAG hedge against SQLite "too many SQL variables" on large query
# batches (~3,452 BEIR/NQ queries broke at scale). Not a problem at persona
# scale, but the constant survives so the constraint is in one place.
CHROMA_QUERY_BATCH_CAP: int = 64


_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _persona_lock(persist_path: Path, persona_id: str) -> threading.RLock:
    """The one lock for this folder and persona in this process, whichever backend asks.

    Keyed on the resolved folder rather than held by the backend, because the api and the
    connectors service each build their own backend on the same folder. Reentrant, because
    ``excise_versions`` deletes and relinks through the methods that take it too.
    """
    key = (str(persist_path.resolve()), persona_id)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.RLock()
        return lock


def collection_name_for(persona_id: str, store_kind: str) -> str:
    """Deterministic collection name per (persona, store_kind).

    Sanitises ``persona_id`` to Chroma's accepted character set (alphanumeric,
    ``_``, ``-``) by replacing other characters with ``_``. Spec 07's
    Postgres backend uses a different naming scheme; the convention here
    is local to Chroma.
    """
    safe = "".join(c if c.isalnum() or c in "_-" else "_" for c in persona_id)
    return f"persona__{safe}__{store_kind}"


class ChromaBackend:
    """Thin wrapper over a Chroma ``PersistentClient`` and its collections.

    One backend instance owns one persist path; collections inside are
    keyed by ``(persona_id, store_kind)``.
    """

    def __init__(self, *, persist_path: Path, embedder: Embedder) -> None:
        import chromadb

        self.persist_path = persist_path
        self.embedder = embedder
        self.persist_path.mkdir(parents=True, exist_ok=True)
        # Before the client: Chroma sizes its index pool each time it creates a System for a path
        # and its settings, which the first client on that path does (R9-345).
        widen_index_pool()
        self._client = chromadb.PersistentClient(path=str(self.persist_path))
        _log.info("ChromaBackend ready path={path}", path=str(self.persist_path))

    def close(self) -> None:
        """Release the persistence folder's open files (Spec WIN T2).

        Windows cannot rename or delete a folder while Chroma holds its files open,
        so a caller that moves the folder afterwards (the community auto-import's
        rename) closes the backend first. Chroma's close is reference-counted: other
        clients on the same path keep working until the last one closes.
        """
        # ``PersistentClient`` is typed as ``ClientAPI``, which omits ``close``; the
        # concrete ``Client`` it returns has it (chromadb 1.x).
        self._client.close()  # type: ignore[attr-defined]

    def _collection(self, persona_id: str, store_kind: str) -> Any:  # noqa: ANN401 — Chroma's API
        return self._client.get_or_create_collection(
            name=collection_name_for(persona_id, store_kind),
            configuration={"hnsw": {"space": "cosine"}},
            embedding_function=None,
        )

    # -- mutate -------------------------------------------------------------

    def upsert(
        self,
        *,
        persona_id: str,
        store_kind: str,
        chunks: list[PersonaChunk],
        supersedes: Mapping[str, tuple[int, str]] | None = None,
        requires: Sequence[str] = (),
        requires_kinds: Sequence[str] = (),
    ) -> None:
        """One ``collection.upsert``, after checking under the lock what the write read (R9-271).

        The superseded versions go into the same call with their links moved, as whole rows,
        because a link moved by a second call would tear the chain on a crash (Spec K13). Only
        the check and that call run under the lock. The new chunks are embedded before it is
        taken, so a slow embedder never holds off a forget, and a superseded version is written
        back with the vector already stored for it rather than embedded again.

        Chroma takes a limited number of rows in one call (5,461 is common). Only the chunks of
        a long document are more, and they have no links: those go in several calls.
        """
        if not chunks and not supersedes:
            return
        check_requires_kinds(requires, requires_kinds)
        # Before the embedder: a stale chunk must not be paid for, and must not land (R9-210).
        for chunk in chunks:
            verify_content_hash(chunk)
        fresh = self.embedder.encode([c.text for c in chunks]) if chunks else []
        with _persona_lock(self.persist_path, persona_id):
            batch = guarded_batch(
                lambda kind, ids: self.get_by_ids(persona_id=persona_id, store_kind=kind, ids=ids),
                persona_id=persona_id,
                store_kind=store_kind,
                chunks=chunks,
                supersedes=supersedes,
                requires=requires,
                requires_kinds=requires_kinds,
            )
            collection = self._collection(persona_id, store_kind)
            linked = batch[: len(batch) - len(chunks)]
            embeddings = [*self._stored_vectors(collection, linked), *fresh]
            size = self._client.get_max_batch_size()
            for start in range(0, len(batch), size):
                part = slice(start, start + size)
                collection.upsert(
                    ids=[c.id for c in batch[part]],
                    documents=[c.text for c in batch[part]],
                    embeddings=embeddings[part],
                    metadatas=[_chunk_to_metadata(c) for c in batch[part]],
                )

    @staticmethod
    def _stored_vectors(collection: Any, rows: list[PersonaChunk]) -> list[list[float]]:  # noqa: ANN401 - Chroma's API
        """The vectors already stored for ``rows``, in their order. Read under the caller's lock."""
        if not rows:
            return []
        raw = collection.get(ids=[c.id for c in rows], include=["embeddings"])
        stored = {
            str(chunk_id): [float(x) for x in vector]
            for chunk_id, vector in zip(raw.get("ids") or [], raw["embeddings"], strict=True)
        }
        missing = [c.id for c in rows if c.id not in stored]
        if missing:
            msg = "the version this write replaces has gone since it was checked"
            raise ChainConflictError(msg, context={"store": "chroma", "missing": str(len(missing))})
        return [stored[c.id] for c in rows]

    def reinforce(
        self,
        *,
        persona_id: str,
        store_kind: str,
        ids: list[str],
        recalled_at: datetime,
    ) -> None:
        """Metadata-only lifecycle bump (K8-D-5) — never a re-embed.

        Reads the current ``k8_*`` metadata for the listed ids and writes the
        bumped values via ``collection.update`` WITHOUT documents/embeddings,
        so Chroma keeps the stored vector untouched. Unknown ids are skipped.
        """
        if not ids:
            return
        with _persona_lock(self.persist_path, persona_id):
            collection = self._collection(persona_id, store_kind)
            raw = collection.get(ids=ids, include=["metadatas"])
            got_ids = raw.get("ids") or []
            metas = raw.get("metadatas") or []
            if not got_ids:
                return
            bumped = []
            for meta in metas:
                md = dict(meta or {})
                md["k8_strength"] = int(md.get("k8_strength", 1)) + 1
                md["k8_last_recalled_at"] = recalled_at.isoformat()
                bumped.append(md)
            collection.update(ids=list(got_ids), metadatas=bumped)

    def set_bands(
        self,
        *,
        persona_id: str,
        store_kind: str,
        bands: dict[str, int],
    ) -> None:
        """Batched band materialization (K8 T7) — metadata-only, never a re-embed."""
        if not bands:
            return
        with _persona_lock(self.persist_path, persona_id):
            collection = self._collection(persona_id, store_kind)
            ids = list(bands.keys())
            raw = collection.get(ids=ids, include=["metadatas"])
            got_ids = raw.get("ids") or []
            metas = raw.get("metadatas") or []
            if not got_ids:
                return
            updated = []
            for chunk_id, meta in zip(got_ids, metas, strict=False):
                md = dict(meta or {})
                md["k8_band"] = int(bands[str(chunk_id)])
                updated.append(md)
            collection.update(ids=list(got_ids), metadatas=updated)

    def band_histogram(
        self,
        *,
        persona_id: str,
        store_kind: str,
    ) -> dict[int, int]:
        """Band counts over current heads — in-process (documented Liskov)."""
        histogram: dict[int, int] = {}
        for chunk in self.get_all(persona_id=persona_id, store_kind=store_kind):
            if chunk.provenance is not None and chunk.provenance.superseded_by is not None:
                continue
            histogram[chunk.band] = histogram.get(chunk.band, 0) + 1
        return histogram

    def delete_persona(self, persona_id: str, store_kind: str) -> None:
        # Only "no such collection" is success (a delete is idempotent). Anything else, a locked
        # file on Windows or a broken store, has left the memory on disk and has to say so.
        from chromadb.errors import NotFoundError  # noqa: PLC0415 - optional dependency

        with (
            _persona_lock(self.persist_path, persona_id),
            contextlib.suppress(NotFoundError),
        ):
            self._client.delete_collection(collection_name_for(persona_id, store_kind))

    def relink(
        self,
        *,
        persona_id: str,
        store_kind: str,
        links: dict[str, str | None],
        versions: dict[str, int] | None = None,
    ) -> None:
        """Repair primitive (Spec K13, D-K13-6): rewrite ``prov_superseded_by``, nothing else.

        Metadata-only, exactly like :meth:`reinforce`: reads the current metadata for the
        listed ids and writes it back through ``collection.update`` with no documents and no
        embeddings, so Chroma keeps the stored vector untouched and no embedder is needed.
        Clearing a link needs care that is not obvious. ``collection.update`` MERGES the
        metadata it is given, so leaving ``prov_superseded_by`` out of the dict does NOT
        remove it: the old value survives and the repair silently does nothing while
        reporting success. Passing the key explicitly as ``None`` is what deletes it, which
        is the shape an unlinked chunk has on this transport (``_chunk_to_metadata`` omits
        the key entirely, and the read side treats absent as "current"). Measured against
        chromadb 1.5.9, not assumed. Unknown ids are skipped.
        """
        touched = [*links, *(i for i in (versions or {}) if i not in links)]
        if not touched:
            return
        with _persona_lock(self.persist_path, persona_id):
            collection = self._collection(persona_id, store_kind)
            raw = collection.get(ids=touched, include=["metadatas"])
            got_ids = [str(i) for i in (raw.get("ids") or [])]
            metas = raw.get("metadatas") or []
            if not got_ids:
                return
            updated: list[dict[str, Any]] = []
            for chunk_id, meta in zip(got_ids, metas, strict=False):
                md = dict(meta or {})
                # Explicit None deletes the key; omitting it would leave the old link in place.
                if chunk_id in links:
                    md["prov_superseded_by"] = links[chunk_id]
                if versions and chunk_id in versions:
                    md["prov_version"] = versions[chunk_id]
                updated.append(md)
            collection.update(ids=got_ids, metadatas=updated)

    def excise_versions(
        self,
        *,
        persona_id: str,
        store_kind: str,
        logical_id: str,
        expected: dict[str, tuple[int, str | None]],
        doomed_ids: list[str],
        links: dict[str, str | None],
        versions: dict[str, int],
    ) -> None:
        """Delete these versions and close the chain, in that order (R9-209).

        Two calls, because Chroma has no transaction (documented Liskov, see ``backend.py``).
        The delete goes first so a killed process cannot leave the forgotten text on disk. The
        chain is compared with ``expected`` under the folder's lock, which every write in this
        process also takes (R9-271), so no writer in the process lands between the check and
        the calls. One in another process on the same folder still can.
        """
        if not doomed_ids:
            return
        with _persona_lock(self.persist_path, persona_id):
            found = {
                c.id: (c.provenance.version, c.provenance.superseded_by)
                for c in self.get_by_logical_ids(
                    persona_id=persona_id, store_kind=store_kind, logical_ids=[logical_id]
                )
                if c.provenance is not None
            }
            if found != expected:
                msg = "the chain moved since the plan was made"
                raise ChainConflictError(
                    msg, context={"persona_id": persona_id, "store": store_kind}
                )
            self.delete_documents(persona_id=persona_id, store_kind=store_kind, ids=doomed_ids)
            self.relink(
                persona_id=persona_id, store_kind=store_kind, links=links, versions=versions
            )

    def delete_documents(self, *, persona_id: str, store_kind: str, ids: list[str]) -> None:
        if not ids:
            return
        with _persona_lock(self.persist_path, persona_id):
            collection = self._collection(persona_id, store_kind)
            collection.delete(ids=ids)

    # -- read ---------------------------------------------------------------

    def get_all(
        self,
        *,
        persona_id: str,
        store_kind: str,
        include_embeddings: bool = True,  # noqa: ARG002 - nothing to leave out here (R9-208)
    ) -> list[PersonaChunk]:
        """Every chunk of the kind, all versions.

        Chroma returns vectors only when ``include`` names them, and this read never does, so
        ``include_embeddings`` has nothing to leave out. It is accepted for the protocol.
        """
        collection = self._collection(persona_id, store_kind)
        raw = collection.get(include=["documents", "metadatas"])
        return _materialise_get(raw)

    def get_by_ids(
        self,
        *,
        persona_id: str,
        store_kind: str,
        ids: list[str],
    ) -> list[PersonaChunk]:
        """Chunks by physical id (Spec K13, T1). Ids that are not there are simply absent."""
        if not ids:
            return []
        collection = self._collection(persona_id, store_kind)
        raw = collection.get(ids=list(ids), include=["documents", "metadatas"])
        return _materialise_get(raw)

    def current_by_ids(
        self,
        *,
        persona_id: str,
        store_kinds: Sequence[str],
        ids: Sequence[str],
    ) -> list[PersonaChunk]:
        """The current chunks with these ids. Each kind is a collection of its own."""
        return [
            chunk
            for kind in store_kinds
            for chunk in self.get_by_ids(persona_id=persona_id, store_kind=kind, ids=list(ids))
            if chunk.provenance is None or chunk.provenance.superseded_by is None
        ]

    def get_by_logical_ids(
        self,
        *,
        persona_id: str,
        store_kind: str,
        logical_ids: list[str],
    ) -> list[PersonaChunk]:
        """All versions of the listed logical chains (K8-D-12).

        Uses Chroma's metadata ``$in`` filter over the serialised
        ``prov_logical_id`` key; chunks without provenance carry no such key
        and are correctly never returned.
        """
        if not logical_ids:
            return []
        collection = self._collection(persona_id, store_kind)
        raw = collection.get(
            where={"prov_logical_id": {"$in": list(logical_ids)}},
            include=["documents", "metadatas"],
        )
        return _materialise_get(raw)

    def count(
        self,
        *,
        persona_id: str,
        store_kind: str,
        include_superseded: bool = False,
    ) -> int:
        """Chunk count. All-versions is Chroma's O(1) ``count()``; heads filter in-process.

        Chroma's ``where`` cannot express "metadata key absent", so the
        current-heads count materialises and filters — acceptable at the
        local/community volumes this transport serves (documented Liskov;
        the Postgres transport pushes both variants down).
        """
        collection = self._collection(persona_id, store_kind)
        if include_superseded:
            return int(collection.count())
        return len(
            [
                c
                for c in self.get_all(persona_id=persona_id, store_kind=store_kind)
                if c.provenance is None or c.provenance.superseded_by is None
            ]
        )

    def recent(
        self,
        *,
        persona_id: str,
        store_kind: str,
        limit: int,
    ) -> list[PersonaChunk]:
        """Current heads, newest first — materialise + sort ``(created_at, id)`` in-process.

        Chroma has no ORDER BY; the in-process sort is the documented Liskov
        trade for the local/community transport. Never sorts by bare id
        (count-era and uuidv7-era formats mix, K8-D-6).
        """
        if limit <= 0:
            return []
        current = [
            c
            for c in self.get_all(persona_id=persona_id, store_kind=store_kind)
            if c.provenance is None or c.provenance.superseded_by is None
        ]
        current.sort(key=lambda c: (c.created_at, c.id), reverse=True)
        return current[:limit]

    def query(
        self,
        *,
        persona_id: str,
        store_kind: str,
        text: str,
        top_k: int,
        where: dict[str, Any] | None = None,
    ) -> list[PersonaChunk]:
        collection = self._collection(persona_id, store_kind)
        embeddings = self.embedder.encode([text])
        if not embeddings:
            return []
        # Stay below the SQLite variable cap even when callers ask for one
        # query at a time, because future batched queries (spec 05) will
        # come through the same code path.
        n_results = min(top_k, CHROMA_QUERY_BATCH_CAP)
        # Chroma rejects an empty ``where={}`` ("Expected where to have
        # exactly one operator"); pass ``where`` only when callers gave one.
        kwargs: dict[str, Any] = {
            "query_embeddings": embeddings,
            "n_results": n_results,
            "include": ["documents", "metadatas", "distances"],
        }
        if where:
            where = _chroma_where(where)
            kwargs["where"] = where
        found = _materialise_query(collection.query(**kwargs))
        if len(found) < n_results:
            found += self._skipped_by_the_index(collection, found, embeddings[0], where)
            found.sort(key=lambda c: c.distance if c.distance is not None else 0.0)
        return found[:n_results]

    def _skipped_by_the_index(
        self,
        collection: Any,  # noqa: ANN401 — Chroma's API
        found: list[PersonaChunk],
        query: list[float],
        where: dict[str, Any] | None,
    ) -> list[PersonaChunk]:
        """The matching rows a search that came back short left out, with their distance.

        Chroma's index is approximate and now and then skips a stored row, even among five. A
        search that found fewer than it was asked for should have found every match, so what is
        missing can be named exactly and read directly.

        Another process can have written to the same folder (the connectors run as their own).
        This one then sees those rows but not their vectors, and Chroma fails the whole read, so
        the texts are embedded again. That is slower, and right.
        """
        from chromadb.errors import InternalError  # noqa: PLC0415 - optional dependency

        seen = {c.id for c in found}
        stored = collection.get(where=where or None, include=[])["ids"]
        missing = [i for i in stored if i not in seen]
        if not missing:
            return []
        try:
            raw = collection.get(ids=missing, include=["documents", "metadatas", "embeddings"])
            vectors = raw["embeddings"]
        except InternalError as exc:
            _log.warning(
                "vectors not readable, {n} texts are embedded again: {err}",
                n=len(missing),
                err=str(exc),
            )
            raw = collection.get(ids=missing, include=["documents", "metadatas"])
            vectors = self.embedder.encode([str(text or "") for text in raw["documents"]])
        return [
            _meta_to_chunk(
                chunk_id=str(chunk_id),
                text=str(text or ""),
                meta=meta or {},
                distance=_cosine_distance(query, vector),
            )
            for chunk_id, text, meta, vector in zip(
                raw["ids"], raw["documents"], raw["metadatas"], vectors, strict=True
            )
        ]


def _cosine_distance(a: Iterable[float], b: Iterable[float]) -> float:
    """As the collections measure it (``space: cosine``)."""
    left, right = [float(x) for x in a], [float(x) for x in b]
    norm = math.hypot(*left) * math.hypot(*right)
    dot = sum(x * y for x, y in zip(left, right, strict=True))
    return 1.0 - dot / norm if norm else 1.0


def _chroma_where(where: dict[str, Any]) -> dict[str, Any]:
    """Several plain equality keys (the exact-match shape the Postgres backend takes, as
    ``{"doc_ref": ..., "file_version": ...}``) as Chroma's ``$and``: Chroma refuses a
    ``where`` with more than one key. Anything already an operator passes through."""
    if len(where) < 2 or any(key.startswith("$") for key in where):  # noqa: PLR2004
        return where
    return {"$and": [{key: value} for key, value in where.items()]}


# -- materialisation helpers -------------------------------------------------


def _chunk_to_metadata(chunk: PersonaChunk) -> dict[str, str | float | int | bool]:
    """Flatten ``PersonaChunk`` into Chroma's metadata-friendly shape.

    Chroma only accepts JSON-primitive metadata values. We serialise
    provenance into flat string keys (``prov_source``, ``prov_logical_id``,
    ``prov_version``, ...) so we can round-trip cleanly. ``metadata`` itself
    flows through as-is (str values per :class:`PersonaChunk`).
    """
    md: dict[str, str | float | int | bool] = {
        "content_hash": chunk.content_hash,
        "created_at": chunk.created_at.isoformat(),
    }
    md.update(chunk.metadata)
    if chunk.provenance is not None:
        prov = chunk.provenance
        md["prov_source"] = str(prov.source)
        md["prov_logical_id"] = prov.logical_id
        md["prov_version"] = prov.version
        md["prov_written_at"] = prov.written_at.isoformat()
        if prov.superseded_by is not None:
            md["prov_superseded_by"] = prov.superseded_by
        if prov.written_by is not None:
            md["prov_written_by"] = prov.written_by
        if prov.reason is not None:
            md["prov_reason"] = prov.reason
    # Spec K8 lifecycle state (K8-D-2): reserved ``k8_*`` keys, the prov_*
    # serialisation precedent. Hash-excluded model fields — they ride Chroma
    # metadata but are NEVER part of the user metadata or the content hash.
    md["k8_strength"] = chunk.strength
    md["k8_band"] = chunk.band
    md["k8_pinned"] = chunk.pinned
    if chunk.last_recalled_at is not None:
        md["k8_last_recalled_at"] = chunk.last_recalled_at.isoformat()
    if chunk.member_ids:
        md["k8_member_ids"] = json.dumps(list(chunk.member_ids))
    # Capture the user-supplied metadata keys so we can split them out on
    # read without confusing them with our reserved keys.
    md["__user_meta_keys"] = json.dumps(sorted(chunk.metadata.keys()))
    return md


def _materialise_get(raw: dict[str, Any]) -> list[PersonaChunk]:
    ids = raw.get("ids") or []
    docs = raw.get("documents") or []
    metas = raw.get("metadatas") or []
    chunks: list[PersonaChunk] = []
    for chunk_id, text, meta in zip(ids, docs, metas, strict=False):
        chunk = _meta_to_chunk(
            chunk_id=str(chunk_id),
            text=str(text or ""),
            meta=meta or {},
            distance=None,
        )
        chunks.append(chunk)
    return chunks


def _materialise_query(raw: dict[str, Any]) -> list[PersonaChunk]:
    # Chroma's query() returns each field as a list-of-batches; we always
    # send a single query, so batch index 0 is our row.
    ids_batch = raw.get("ids") or []
    docs_batch = raw.get("documents") or []
    meta_batch = raw.get("metadatas") or []
    dist_batch = raw.get("distances") or []
    if not ids_batch:
        return []
    ids = ids_batch[0]
    docs = docs_batch[0] if docs_batch else [None] * len(ids)
    metas = meta_batch[0] if meta_batch else [{}] * len(ids)
    dists = dist_batch[0] if dist_batch else [None] * len(ids)
    chunks: list[PersonaChunk] = []
    for chunk_id, text, meta, dist in zip(ids, docs, metas, dists, strict=False):
        if not meta:
            continue  # deleted by another process; this one's index still names it
        chunks.append(
            _meta_to_chunk(
                chunk_id=str(chunk_id),
                text=str(text or ""),
                meta=meta or {},
                distance=float(dist) if dist is not None else None,
            )
        )
    return chunks


def _meta_to_chunk(
    *,
    chunk_id: str,
    text: str,
    meta: dict[str, Any],
    distance: float | None,
) -> PersonaChunk:
    from datetime import datetime

    user_keys = json.loads(meta.get("__user_meta_keys", "[]"))
    user_metadata = {k: str(meta.get(k, "")) for k in user_keys if k in meta}

    provenance: ChunkProvenance | None = None
    if "prov_source" in meta:
        provenance = ChunkProvenance(
            source=WriteSource(meta["prov_source"]),
            logical_id=str(meta["prov_logical_id"]),
            version=int(meta["prov_version"]),
            superseded_by=(
                str(meta["prov_superseded_by"]) if "prov_superseded_by" in meta else None
            ),
            written_at=datetime.fromisoformat(str(meta["prov_written_at"])),
            written_by=(str(meta["prov_written_by"]) if "prov_written_by" in meta else None),
            reason=str(meta["prov_reason"]) if "prov_reason" in meta else None,
        )
    last_recalled_raw = meta.get("k8_last_recalled_at")
    member_ids_raw = meta.get("k8_member_ids")
    return PersonaChunk(
        id=chunk_id,
        text=text,
        metadata=user_metadata,
        distance=distance,
        content_hash=str(meta.get("content_hash", "")),
        provenance=provenance,
        created_at=datetime.fromisoformat(str(meta["created_at"])),
        strength=int(meta.get("k8_strength", 1)),
        last_recalled_at=(
            datetime.fromisoformat(str(last_recalled_raw)) if last_recalled_raw else None
        ),
        band=int(meta.get("k8_band", 0)),
        pinned=bool(meta.get("k8_pinned", False)),
        member_ids=tuple(json.loads(str(member_ids_raw))) if member_ids_raw else (),
    )
