"""The core-memory block — builder, provenance, refresh, read (Spec K9, T7; K9-D-10).

Pins: the block is built from originals (gists rejected), token-budgeted, cites its sources in
metadata (never replaces), the refresh appends a version under a stable logical id, the read
side reconstructs it, and the store's ``current`` returns the head. Refresh is async/background
by construction; the read side does no summarisation (acceptance-7).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from persona.audit import MemoryAuditLogger
from persona.recall.core_memory import (
    CORE_SOURCE_IDS_KEY,
    CoreBlock,
    build_core_block,
    core_block_from_chunk,
    core_block_to_chunk,
    read_core_block,
    refresh_core_block,
)
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores.core_memory import CORE_MEMORY_KIND, CoreMemoryStore, core_logical_id
from persona.stores.guarded import guarded_batch
from persona.stores.summarizer import StubSummarizer, SummarizerError

from tests.unit.recall._fixtures import NOW, chunk, gist

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence


class _FakeStore:
    """A duck-typed CoreMemoryWriter — append-only (latest write is the current head)."""

    def __init__(self) -> None:
        self._head: dict[str, PersonaChunk] = {}
        self.writes = 0
        self.retired = 0

    def write(self, persona_id: str, chunks: list[PersonaChunk], **_kwargs: object) -> None:
        self.writes += 1
        self._head[persona_id] = chunks[-1]

    def current(self, persona_id: str) -> PersonaChunk | None:
        return self._head.get(persona_id)

    def missing_sources(self, persona_id: str, source_ids: Iterable[str]) -> list[str]:
        _ = (persona_id, source_ids)
        return []

    def forget_cited(
        self, persona_id: str, forgotten_ids: Sequence[str], *, written_by: str = "test"
    ) -> int:
        _ = (persona_id, forgotten_ids, written_by)
        return 0

    def orphaned_citations(self, persona_id: str) -> list[str]:
        _ = persona_id
        return []

    def retire(self, persona_id: str, *, written_by: str = "test") -> int:
        _ = written_by
        self.retired += 1
        self._head.pop(persona_id, None)
        return 1


# ---- build_core_block -----------------------------------------------------


@pytest.mark.asyncio
async def test_build_summarises_the_sources_and_cites_them() -> None:
    sources = [chunk("c0", text="Yasin moved to Oslo in 2023."), chunk("c1", text="He likes tea.")]
    block = await build_core_block(summarizer=StubSummarizer(), sources=sources, target_tokens=200)
    assert block is not None
    assert block.text  # non-empty summary
    assert block.source_ids == ("c0", "c1")  # cites its sources (provenance §0)


@pytest.mark.asyncio
async def test_build_with_no_sources_returns_none() -> None:
    block = await build_core_block(summarizer=StubSummarizer(), sources=[], target_tokens=200)
    assert block is None


@pytest.mark.asyncio
async def test_build_rejects_a_gist_source_from_originals_only() -> None:
    # assemble_summarizer_input refuses gists → never summary-of-summary (§0).
    with pytest.raises(SummarizerError):
        await build_core_block(
            summarizer=StubSummarizer(),
            sources=[gist("g", members=("m0", "m1"))],
            target_tokens=200,
        )


# ---- chunk round-trip -----------------------------------------------------


def test_to_chunk_uses_the_stable_logical_id_and_cites_sources() -> None:
    block = CoreBlock(text="a compact summary", source_ids=("c0", "c1"))
    row = core_block_to_chunk(block, "persona-1", now=NOW)
    assert row.text == "a compact summary"
    assert row.metadata[CORE_SOURCE_IDS_KEY] == "c0,c1"
    assert row.provenance is not None
    assert row.provenance.logical_id == core_logical_id("persona-1")  # append-only chain
    assert CORE_MEMORY_KIND in row.id


def test_from_chunk_reconstructs_the_block() -> None:
    block = CoreBlock(text="s", source_ids=("c0", "c1"))
    reconstructed = core_block_from_chunk(core_block_to_chunk(block, "p", now=NOW))
    assert reconstructed == block


def test_from_chunk_with_no_sources_is_empty_tuple() -> None:
    row = PersonaChunk(id="p::core_memory::x", text="s", metadata={}, created_at=NOW)
    assert core_block_from_chunk(row).source_ids == ()


# ---- refresh (background) + read (turn path) ------------------------------


@pytest.mark.asyncio
async def test_refresh_builds_and_appends_a_version() -> None:
    store = _FakeStore()
    block = await refresh_core_block(
        "p",
        summarizer=StubSummarizer(),
        sources=[chunk("c0", text="a fact")],
        store=store,
        target_tokens=200,
        now=NOW,
    )
    assert block is not None
    assert store.writes == 1
    assert read_core_block(store, "p") == block  # the read side sees the refreshed block


@pytest.mark.asyncio
async def test_refresh_with_no_sources_retires_the_block() -> None:
    """No evidence means no summary of it (K8-D-14, R9-209). This used to keep the block."""
    store = _FakeStore()
    block = await refresh_core_block(
        "p", summarizer=StubSummarizer(), sources=[], store=store, target_tokens=200, now=NOW
    )
    assert block is None
    assert store.writes == 0
    assert store.retired == 1


def test_read_before_any_refresh_is_none() -> None:
    assert read_core_block(_FakeStore(), "p") is None


# ---- CoreMemoryStore.current ----------------------------------------------


class _FakeBackend:
    """A minimal in-memory ``Backend`` — enough of the surface for both the
    read-only ``.current()`` tests below AND a real ``CoreMemoryStore.write()``
    round-trip (R9-031): ``upsert``/``get_by_logical_ids`` are what
    ``TypedStore.write``'s versioning path calls before it ever reaches
    ``_emit_audit`` — mirrors ``test_stores_backend.py``'s ``_FakeBackend``
    shape, scoped to just what this file's tests exercise."""

    def __init__(
        self,
        rows: list[PersonaChunk] | None = None,
        *,
        evidence: list[PersonaChunk] | None = None,
    ) -> None:
        self._rows = list(rows or [])
        self._evidence = list(evidence or [])

    def get_by_ids(self, *, persona_id: str, store_kind: str, ids: list[str]) -> list[PersonaChunk]:
        """Evidence the block cites, which lives in another kind than ``_rows``."""
        _ = (persona_id, store_kind)
        return [c for c in self._evidence if c.id in ids]

    def get_all(
        self,
        *,
        persona_id: str,  # noqa: ARG002
        store_kind: str,  # noqa: ARG002
        include_embeddings: bool = True,  # noqa: ARG002 - R9-208, a fake holds no vectors
    ) -> list[PersonaChunk]:
        return list(self._rows)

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
        chunks = guarded_batch(
            lambda kind, ids: [
                c for c in (self._rows if kind == store_kind else self._evidence) if c.id in ids
            ],
            persona_id=persona_id,
            store_kind=store_kind,
            chunks=chunks,
            supersedes=supersedes,
            requires=requires,
            requires_kinds=requires_kinds,
        )
        _ = (persona_id, store_kind)
        by_id = {c.id: c for c in self._rows}
        for new_chunk in chunks:
            by_id[new_chunk.id] = new_chunk
        self._rows = list(by_id.values())

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[PersonaChunk]:
        _ = (persona_id, store_kind)
        return [
            c
            for c in self._rows
            if c.provenance is not None and c.provenance.logical_id in logical_ids
        ]


def _versioned(cid: str, *, version: int, superseded_by: str | None) -> PersonaChunk:
    return PersonaChunk(
        id=cid,
        text=f"v{version}",
        metadata={},
        created_at=NOW,
        provenance=ChunkProvenance(
            source=WriteSource.SYSTEM,
            logical_id="p::core",
            version=version,
            superseded_by=superseded_by,
            written_at=NOW,
        ),
    )


def test_current_returns_the_unsuperseded_head() -> None:
    old = _versioned("v1", version=1, superseded_by="v2")
    head = _versioned("v2", version=2, superseded_by=None)
    store = CoreMemoryStore(backend=_FakeBackend([old, head]), audit_logger=MemoryAuditLogger())
    assert store.current("p") is not None
    assert store.current("p").id == "v2"  # type: ignore[union-attr]


def test_current_is_none_when_empty() -> None:
    store = CoreMemoryStore(backend=_FakeBackend([]), audit_logger=MemoryAuditLogger())
    assert store.current("p") is None


# ---- CoreMemoryStore.write — the real audit-emission path (R9-031) --------
#
# Every test above uses either `_FakeStore` (a duck-typed double that never
# goes near TypedStore._emit_audit at all) or CoreMemoryStore.current (a READ
# that never calls _emit_audit either) — so nothing in this file, pre-R9-031,
# ever actually drove a REAL CoreMemoryStore through a REAL write. That is
# exactly why `AuditEvent(store="core_memory")`'s pydantic literal_error went
# unnoticed: the owner's traceback came from a live core-block refresh, a path
# no existing test reached. These two tests close that gap directly.


def test_core_memory_store_write_emits_the_audit_event_cleanly() -> None:
    audit = MemoryAuditLogger()
    store = CoreMemoryStore(backend=_FakeBackend(), audit_logger=audit)
    chunk = PersonaChunk(
        id="p::core_memory::abc123",
        text="Yasin prefers concise answers; working on Open Persona.",
        metadata={CORE_SOURCE_IDS_KEY: "c0,c1"},
        created_at=NOW,
        provenance=ChunkProvenance(
            source=WriteSource.SYSTEM,
            logical_id=core_logical_id("p"),
            written_at=NOW,
        ),
    )

    store.write("p", [chunk], source=WriteSource.SYSTEM, written_by="core.refresh")

    events = audit.read("p")
    assert len(events) == 1
    assert events[0].store == "core_memory"  # would ValidationError pre-R9-031
    assert events[0].action.value == "write"
    assert events[0].written_by == "core.refresh"
    assert events[0].chunk_ids == ["p::core_memory::abc123"]
    assert store.current("p") is not None
    assert store.current("p").id == "p::core_memory::abc123"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_refresh_core_block_round_trips_through_a_real_core_memory_store() -> None:
    """The EXACT crash shape from the owner's traceback: a background
    core-block refresh (``refresh_core_block``) writing through the REAL
    ``CoreMemoryStore`` — not ``_FakeStore`` — so it actually reaches
    ``TypedStore._emit_audit`` -> ``AuditEvent(store="core_memory")``."""
    audit = MemoryAuditLogger()
    source = chunk("c0", text="Yasin moved to Oslo in 2023.")
    store = CoreMemoryStore(backend=_FakeBackend(evidence=[source]), audit_logger=audit)

    block = await refresh_core_block(
        "p",
        summarizer=StubSummarizer(),
        sources=[source],
        store=store,
        target_tokens=200,
        now=NOW,
    )

    assert block is not None
    assert read_core_block(store, "p") == block  # the turn-path read sees it
    events = audit.read("p")
    assert len(events) == 1
    assert events[0].store == "core_memory"
    assert events[0].written_by == "core.refresh"  # refresh_core_block's default
