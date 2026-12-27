"""Integration tests: the four typed stores backed by PostgresBackend (T07).

Mirrors ``packages/core/tests/integration/test_stores_chroma.py`` against
Postgres + pgvector. These prove the transport reuse works: policy, versioning,
audit, history/rollback, and episodic decay all come from the unchanged
``TypedStore``/``EpisodicStore`` above ``PostgresBackend``.

Spec §8 acceptance: #1 (CRUD), #2 (identity rejects / episodic accepts),
#3 (decay ordering).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from persona.audit import AuditAction, MemoryAuditLogger
from persona.errors import RuntimeWriteForbiddenError
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores.episodic import EpisodicStore
from persona.stores.identity import IdentityStore
from persona.stores.postgres import PostgresBackend
from persona.stores.self_facts import SelfFactsStore

if TYPE_CHECKING:
    from sqlalchemy import Engine
    from tests.conftest import HashEmbedder384

pytestmark = pytest.mark.integration

UTC_NOW = datetime(2026, 5, 28, 12, 0, 0, tzinfo=UTC)


def _versioned_chunk(text: str, *, chunk_id: str, logical_id: str | None = None) -> PersonaChunk:
    """A write; ``logical_id`` set means this is an update to that chain."""
    provenance = None
    if logical_id is not None:
        provenance = ChunkProvenance(
            source=WriteSource.USER, logical_id=logical_id, version=1, written_at=UTC_NOW
        )
    return PersonaChunk(id=chunk_id, text=text, created_at=UTC_NOW, provenance=provenance)


@pytest.fixture
def backend(pg_engine: Engine, embedder: HashEmbedder384) -> PostgresBackend:
    # memory_chunks.persona_id FK-references personas(id); seed the owner + a
    # persona "p1" so writes satisfy the constraint.
    from sqlalchemy import text

    with pg_engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, email) VALUES ('u1', 'u1@example.com')"))
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES ('p1', 'u1', 'name: p1')")
        )
    return PostgresBackend(engine=pg_engine, embedder=embedder)


@pytest.fixture
def audit() -> MemoryAuditLogger:
    return MemoryAuditLogger()


def _chunk(
    *,
    chunk_id: str = "p1::self_facts::0001",
    text: str = "I specialise in Norwegian tenancy.",
    created_at: datetime = UTC_NOW,
    metadata: dict[str, str] | None = None,
) -> PersonaChunk:
    return PersonaChunk(id=chunk_id, text=text, metadata=metadata or {}, created_at=created_at)


# --- CRUD round-trip (acceptance #1) ----------------------------------------


def test_write_query_get_all_delete_remove(
    backend: PostgresBackend, audit: MemoryAuditLogger
) -> None:
    store = SelfFactsStore(backend=backend, audit_logger=audit)
    store.write("p1", [_chunk(text="I like strong coffee.")], source=WriteSource.USER)

    got = store.get_all("p1")
    assert len(got) == 1
    assert got[0].text == "I like strong coffee."

    hits = store.query("p1", "coffee preference", top_k=3)
    assert len(hits) == 1
    assert hits[0].distance is not None  # populated from cosine <=>

    store.remove_documents("p1", [got[0].id])
    assert store.get_all("p1") == []

    store.write("p1", [_chunk()], source=WriteSource.USER)
    store.delete("p1")
    assert store.get_all("p1") == []


# --- policy (acceptance #2) -------------------------------------------------


def test_identity_store_rejects_runtime_write(
    backend: PostgresBackend, audit: MemoryAuditLogger
) -> None:
    store = IdentityStore(backend=backend, audit_logger=audit)
    with pytest.raises(RuntimeWriteForbiddenError):
        store.write("p1", [_chunk(chunk_id="p1::identity::0001")], source=WriteSource.SYSTEM)


def test_episodic_store_accepts_runtime_write(
    backend: PostgresBackend, audit: MemoryAuditLogger
) -> None:
    store = EpisodicStore(backend=backend, audit_logger=audit)
    store.write("p1", [_chunk(chunk_id="p1::episodic::0001")], source=WriteSource.SYSTEM)
    assert len(store.get_all("p1")) == 1
    assert any(e.action == AuditAction.WRITE for e in audit.events)


# --- versioning + history (acceptance #1 / spec-01 contract) ----------------


def test_two_writes_same_logical_id_version_and_supersede(
    backend: PostgresBackend, audit: MemoryAuditLogger
) -> None:
    store = SelfFactsStore(backend=backend, audit_logger=audit)
    v1 = PersonaChunk(
        id="lg::v1",
        text="v1",
        created_at=UTC_NOW,
        provenance=ChunkProvenance(
            source=WriteSource.USER, logical_id="lg", version=1, written_at=UTC_NOW
        ),
    )
    store.write("p1", [v1], source=WriteSource.USER)
    v2 = PersonaChunk(
        id="lg::v2",
        text="v2",
        created_at=UTC_NOW,
        provenance=ChunkProvenance(
            source=WriteSource.USER, logical_id="lg", version=1, written_at=UTC_NOW
        ),
    )
    store.write("p1", [v2], source=WriteSource.USER)

    chain = store.history("p1", "lg")
    assert [c.provenance.version for c in chain if c.provenance] == [1, 2]
    # get_all default returns only the current head.
    heads = store.get_all("p1")
    assert len(heads) == 1
    assert heads[0].text == "v2"


def test_rollback_appends_new_head(backend: PostgresBackend, audit: MemoryAuditLogger) -> None:
    store = SelfFactsStore(backend=backend, audit_logger=audit)
    for v, txt in ((1, "first"), (1, "second")):
        store.write(
            "p1",
            [
                PersonaChunk(
                    id=f"lg::{txt}",
                    text=txt,
                    created_at=UTC_NOW,
                    provenance=ChunkProvenance(
                        source=WriteSource.USER, logical_id="lg", version=v, written_at=UTC_NOW
                    ),
                )
            ],
            source=WriteSource.USER,
        )
    store.rollback("p1", "lg", to_version=1, source=WriteSource.USER, reason="revert")
    head = store.get_all("p1")
    assert len(head) == 1
    assert head[0].text == "first"  # rolled back to v1's content


def test_a_rollback_on_a_shared_logical_id_stays_in_its_own_persona(
    backend: PostgresBackend, pg_engine: Engine, audit: MemoryAuditLogger
) -> None:
    """The primary key is ``id`` alone, and ``autonomy`` is the same logical id for everyone.

    A rollback id built from the logical id alone made two personas one row, and ``upsert``
    updates every column on conflict, so the second rollback took the first persona's row.
    """
    from sqlalchemy import text

    with pg_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES ('p2', 'u1', 'name: p2')")
        )
    store = SelfFactsStore(backend=backend, audit_logger=audit)
    for persona_id in ("p1", "p2"):
        for n in (1, 2):
            store.write(
                persona_id,
                [
                    PersonaChunk(
                        id=f"{persona_id}::autonomy::{n}",
                        text=f"{persona_id} v{n}",
                        created_at=UTC_NOW,
                        provenance=ChunkProvenance(
                            source=WriteSource.USER, logical_id="autonomy", written_at=UTC_NOW
                        ),
                    )
                ],
                source=WriteSource.USER,
            )
        store.rollback(persona_id, "autonomy", to_version=1, source=WriteSource.USER)

    for persona_id in ("p1", "p2"):
        assert [c.text for c in store.history(persona_id, "autonomy")] == [
            f"{persona_id} v1",
            f"{persona_id} v2",
            f"{persona_id} v1",
        ]


# --- episodic decay ordering (acceptance #3) --------------------------------


def test_episodic_decay_ranks_recent_above_stale(
    backend: PostgresBackend, audit: MemoryAuditLogger
) -> None:
    # Two equally-relevant chunks (identical text → identical embedding), one
    # 1h old and one 48h old. Under K8-D-4 retention (tau0 168h, strength 1)
    # the recent one still ranks first — the ordering property survives the
    # Spec K8 re-baseline off the flat-24h decay.
    store = EpisodicStore(backend=backend, audit_logger=audit)
    now = datetime.now(UTC)
    recent = _chunk(
        chunk_id="p1::episodic::recent",
        text="mould complaint about the landlord",
        created_at=now - timedelta(hours=1),
    )
    stale = _chunk(
        chunk_id="p1::episodic::stale",
        text="mould complaint about the landlord",
        created_at=now - timedelta(hours=48),
    )
    store.write("p1", [stale], source=WriteSource.SYSTEM)
    store.write("p1", [recent], source=WriteSource.SYSTEM)

    results = store.query("p1", "mould complaint about the landlord", top_k=1)
    assert len(results) == 1
    assert results[0].id == "p1::episodic::recent"


# --- the current view really is current, on the production transport ---------------------


def test_a_similarity_query_never_returns_a_superseded_version(
    backend: PostgresBackend,
) -> None:
    """The pushdown, asserted at the BACKEND so it cannot be satisfied by the store's filter.

    ``TypedStore.query`` filters superseded rows and over-fetches to survive them, but on the
    production transport the exclusion belongs in SQL: a post-filter alone let dead versions
    occupy slots in the window, so a much-edited fact could crowd out everything else or
    vanish entirely. Deleting the ``superseded_by IS NULL`` clause must turn this red.
    """
    store = SelfFactsStore(backend=backend, audit_logger=MemoryAuditLogger())
    first = "p1::self_facts::0000"
    store.write("p1", [_versioned_chunk("I drink tea", chunk_id=first)], source=WriteSource.USER)
    for n in range(2, 7):
        store.write(
            "p1",
            [_versioned_chunk(f"I drink tea variant {n}", chunk_id=first, logical_id=first)],
            source=WriteSource.USER,
            reason="edit",
        )

    rows = backend.query(persona_id="p1", store_kind="self_facts", text="what do I drink", top_k=10)

    assert rows, "the backend returned nothing at all"
    superseded = [
        r.id for r in rows if r.provenance is not None and r.provenance.superseded_by is not None
    ]
    assert superseded == [], f"the backend handed back dead versions: {superseded}"


def test_an_edited_fact_survives_a_narrow_window(backend: PostgresBackend) -> None:
    """Six versions, a window of three: the current one still comes back."""
    store = SelfFactsStore(backend=backend, audit_logger=MemoryAuditLogger())
    first = "p1::self_facts::0000"
    store.write("p1", [_versioned_chunk("I drink tea", chunk_id=first)], source=WriteSource.USER)
    for n in range(2, 7):
        store.write(
            "p1",
            [_versioned_chunk(f"I drink coffee take {n}", chunk_id=first, logical_id=first)],
            source=WriteSource.USER,
            reason="edit",
        )

    got = store.query("p1", "what do I drink", top_k=3)

    assert [c.text for c in got] == ["I drink coffee take 6"]
    chain = store.history("p1", first)
    assert [c.provenance.version for c in chain if c.provenance] == [1, 2, 3, 4, 5, 6]


def test_current_by_ids_reads_one_persona_and_only_what_is_current(
    backend: PostgresBackend, audit: MemoryAuditLogger
) -> None:
    def version(chunk_id: str) -> PersonaChunk:
        return PersonaChunk(
            id=chunk_id,
            text=chunk_id,
            created_at=UTC_NOW,
            provenance=ChunkProvenance(
                source=WriteSource.USER, logical_id="lg", version=1, written_at=UTC_NOW
            ),
        )

    facts = SelfFactsStore(backend=backend, audit_logger=audit)
    facts.write("p1", [version("lg::v1")], source=WriteSource.USER)
    facts.write("p1", [version("lg::v2")], source=WriteSource.USER)
    episodic = EpisodicStore(backend=backend, audit_logger=audit)
    episodic.write("p1", [_chunk(chunk_id="e1"), _chunk(chunk_id="e2")], source=WriteSource.SYSTEM)
    episodic.write("p2", [_chunk(chunk_id="other")], source=WriteSource.SYSTEM)

    def read(persona_id: str, kinds: tuple[str, ...]) -> set[str]:
        ids = ["lg::v1", "lg::v2", "e1", "other", "never"]
        found = backend.current_by_ids(persona_id=persona_id, store_kinds=kinds, ids=ids)
        return {c.id for c in found}

    kinds = ("self_facts", "worldview", "episodic", "episodic_gist")
    assert read("p1", kinds) == {"lg::v2", "e1"}
    assert read("p1", ("self_facts",)) == {"lg::v2"}
    assert read("p2", kinds) == {"other"}
    episodic.remove_documents("p1", ["e1"])
    assert read("p1", kinds) == {"lg::v2"}
    assert backend.current_by_ids(persona_id="p1", store_kinds=kinds, ids=[]) == []
