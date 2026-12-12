"""Spec K8 T4 — the pyramid surface (K8-D-2/8/11/14; acceptance 2/3-structural/4).

The centerpiece (§0): drill-down bottoms out at the UNTOUCHED 100% original.
Proven here structurally, not asserted:

- the gist write path can only address the gist kind (spy: zero episodic-kind
  calls) — no pyramid path can mutate/delete a raw chunk's text or embedding;
- a gist may never be another gist's member (``GistMembershipError``) — no
  summary-of-summary can even be STORED;
- gist ids are deterministic (uuid5 over the sorted member set) — regeneration
  is idempotent by construction;
- the privacy cascade removes intersecting gists (derived artifacts never
  outlive their evidence) and the rebuild covers survivors only;
- band-resolved display renders the EXACT constant marker, dedupes sibling
  hits, fails soft to raw, and never mutates a stored row.
"""

# ruff: noqa: ARG002 — spy doubles ignore protocol args by design.
from __future__ import annotations

from collections.abc import Mapping, Sequence  # noqa: TC003 - fake signature
from datetime import UTC, datetime, timedelta

import pytest
from persona.audit import AuditAction, MemoryAuditLogger
from persona.errors import GistMembershipError
from persona.schema.chunks import PersonaChunk, mint_chunk_id
from persona.stores.episodic import EpisodicStore
from persona.stores.guarded import guarded_batch
from persona.stores.pyramid import (
    GIST_KIND,
    OLDER_MEMORY_MARKER,
    EpisodicPyramid,
    make_gist_id,
    resolve_display,
)

_NOW = datetime(2026, 7, 4, 12, 0, tzinfo=UTC)


class _SpyBackend:
    """In-memory Backend recording every (method, store_kind) touch."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, PersonaChunk]] = {}
        self.touches: list[tuple[str, str]] = []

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
                c for i, c in self.rows.get((persona_id, kind), {}).items() if i in ids
            ],
            persona_id=persona_id,
            store_kind=store_kind,
            chunks=chunks,
            supersedes=supersedes,
            requires=requires,
            requires_kinds=requires_kinds,
        )
        self.touches.append(("upsert", store_kind))
        bucket = self.rows.setdefault((persona_id, store_kind), {})
        for c in chunks:
            bucket[c.id] = c

    def get_all(
        self,
        *,
        persona_id: str,
        store_kind: str,
        include_embeddings: bool = True,  # noqa: ARG002 - R9-208, a fake holds no vectors
    ) -> list[PersonaChunk]:
        self.touches.append(("get_all", store_kind))
        return list(self.rows.get((persona_id, store_kind), {}).values())

    def get_by_ids(self, *, persona_id: str, store_kind: str, ids: list[str]) -> list[PersonaChunk]:
        self.touches.append(("get_by_ids", store_kind))
        bucket = self.rows.get((persona_id, store_kind), {})
        return [bucket[i] for i in ids if i in bucket]

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[PersonaChunk]:
        self.touches.append(("get_by_logical_ids", store_kind))
        wanted = set(logical_ids)
        return [
            c
            for c in self.rows.get((persona_id, store_kind), {}).values()
            if c.provenance is not None and c.provenance.logical_id in wanted
        ]

    def delete_documents(self, *, persona_id: str, store_kind: str, ids: list[str]) -> None:
        self.touches.append(("delete_documents", store_kind))
        bucket = self.rows.get((persona_id, store_kind), {})
        for cid in ids:
            bucket.pop(cid, None)

    def delete_persona(self, persona_id: str, store_kind: str) -> None:
        self.touches.append(("delete_persona", store_kind))
        self.rows.pop((persona_id, store_kind), None)

    # Unused-by-pyramid Backend surface (present for EpisodicStore composition).
    def query(self, **_: object) -> list[PersonaChunk]:
        return []

    def count(self, *, persona_id: str, store_kind: str, include_superseded: bool = False) -> int:
        return len(self.rows.get((persona_id, store_kind), {}))

    def recent(self, *, persona_id: str, store_kind: str, limit: int) -> list[PersonaChunk]:
        return []

    def reinforce(self, **_: object) -> None:
        return

    def set_bands(self, *, persona_id: str, store_kind: str, bands: dict[str, int]) -> None:
        self.touches.append(("set_bands", store_kind))
        bucket = self.rows.get((persona_id, store_kind), {})
        for cid, band in bands.items():
            if cid in bucket:
                bucket[cid] = bucket[cid].model_copy(update={"band": band})

    def band_histogram(self, *, persona_id: str, store_kind: str) -> dict[int, int]:
        return {}

    def write_raw(self, persona_id: str, chunk: PersonaChunk) -> None:
        self.rows.setdefault((persona_id, "episodic"), {})[chunk.id] = chunk


def _raw(cid: str | None = None, *, minutes: int = 0, band: int = 0) -> PersonaChunk:
    from persona.schema.chunks import ChunkProvenance, WriteSource

    chunk_id = cid or mint_chunk_id("p1", "episodic")
    created = _NOW + timedelta(minutes=minutes)
    return PersonaChunk(
        id=chunk_id,
        text=f"raw text of {chunk_id[-8:]}",
        created_at=created,
        band=band,
        provenance=ChunkProvenance(
            source=WriteSource.SYSTEM,
            logical_id=chunk_id,
            version=1,
            written_at=created,
            written_by="test",
        ),
    )


def _members(backend: _SpyBackend, *ids: str) -> None:
    """Seed the raw chunks a gist covers: a gist over members that are not there is refused."""
    for chunk_id in ids:
        backend.write_raw("p1", _raw(chunk_id))


def _pyramid(backend: _SpyBackend | None = None) -> tuple[EpisodicPyramid, _SpyBackend]:
    b = backend or _SpyBackend()
    return EpisodicPyramid(backend=b, audit_logger=MemoryAuditLogger()), b


# --- the marker is EXACT and CONSTANT (K8-D-11 gate bar) ----------------------


def test_the_older_memory_marker_is_the_exact_constant() -> None:
    assert OLDER_MEMORY_MARKER == "[older memory — summarized]"


# --- gist identity (K8-D-8) ----------------------------------------------------


def test_gist_id_is_deterministic_and_order_insensitive() -> None:
    a = make_gist_id("p1", ["m1", "m2", "m3"])
    b = make_gist_id("p1", ["m3", "m1", "m2"])
    c = make_gist_id("p1", ["m1", "m2"])
    assert a == b  # same member SET ⇒ same identity (idempotent regen)
    assert a != c
    assert a.startswith(f"p1::{GIST_KIND}::")


# --- write_gist: structural §0 -------------------------------------------------


def test_write_gist_touches_only_the_gist_kind_never_raw_rows() -> None:
    pyramid, backend = _pyramid()
    raw = _raw()
    backend.write_raw("p1", raw)
    pyramid.write_gist("p1", text="a summary", member_ids=[raw.id], created_at=_NOW)

    episodic_mutations = [
        t for t in backend.touches if t[1] == "episodic" and t[0] != "get_by_logical_ids"
    ]
    assert episodic_mutations == []  # the raw base is structurally unreachable
    stored_raw = backend.rows[("p1", "episodic")][raw.id]
    assert stored_raw.text == raw.text
    assert stored_raw.content_hash == raw.content_hash  # untouched 100% original


def test_write_gist_rejects_a_gist_as_member() -> None:
    pyramid, _ = _pyramid()
    gist_id = make_gist_id("p1", ["m1"])
    with pytest.raises(GistMembershipError, match="from-originals"):
        pyramid.write_gist("p1", text="s", member_ids=[gist_id], created_at=_NOW)


def test_write_gist_rejects_empty_members_and_empty_text() -> None:
    pyramid, _ = _pyramid()
    with pytest.raises(GistMembershipError, match="at least one member"):
        pyramid.write_gist("p1", text="s", member_ids=[], created_at=_NOW)
    with pytest.raises(GistMembershipError, match="non-empty"):
        pyramid.write_gist("p1", text="   ", member_ids=["m1"], created_at=_NOW)


def test_write_gist_regeneration_is_idempotent() -> None:
    pyramid, backend = _pyramid()
    _members(backend, "a", "b")
    g1 = pyramid.write_gist("p1", text="summary v1", member_ids=["a", "b"], created_at=_NOW)
    g2 = pyramid.write_gist("p1", text="summary v2", member_ids=["b", "a"], created_at=_NOW)
    assert g1.id == g2.id  # same members ⇒ same identity ⇒ replace, not duplicate
    stored = backend.rows[("p1", GIST_KIND)]
    assert len(stored) == 1
    assert stored[g1.id].text == "summary v2"


def test_write_gist_is_audited_with_the_gist_store_kind() -> None:
    audit = MemoryAuditLogger()
    backend = _SpyBackend()
    _members(backend, "a")
    pyramid = EpisodicPyramid(backend=backend, audit_logger=audit)
    pyramid.write_gist("p1", text="s", member_ids=["a"], created_at=_NOW)
    assert [e.action for e in audit.events] == [AuditAction.WRITE]
    assert audit.events[0].store == GIST_KIND


# --- drill-down: bottoms out at the untouched original (§0 centerpiece) --------


def test_drill_returns_ordered_originals_with_hashes_intact() -> None:
    pyramid, backend = _pyramid()
    first, second = _raw(minutes=0), _raw(minutes=1)
    backend.write_raw("p1", first)
    backend.write_raw("p1", second)
    gist = pyramid.write_gist(
        "p1", text="both events", member_ids=[second.id, first.id], created_at=_NOW
    )

    drilled = pyramid.drill("p1", gist.id)
    assert [c.id for c in drilled] == [second.id, first.id]  # gist order, not time order
    assert [c.content_hash for c in drilled] == [second.content_hash, first.content_hash]
    assert drilled[0].text == second.text  # the 100% original, byte-for-byte


def test_drill_skips_privacy_deleted_members_without_error() -> None:
    pyramid, backend = _pyramid()
    kept, deleted = _raw(minutes=0), _raw(minutes=1)
    backend.write_raw("p1", kept)
    backend.write_raw("p1", deleted)
    gist = pyramid.write_gist("p1", text="s", member_ids=[kept.id, deleted.id], created_at=_NOW)
    del backend.rows[("p1", "episodic")][deleted.id]
    assert [c.id for c in pyramid.drill("p1", gist.id)] == [kept.id]


def test_drill_unknown_gist_returns_empty() -> None:
    pyramid, _ = _pyramid()
    assert pyramid.drill("p1", "p1::episodic_gist::nope") == []


# --- the privacy cascade (K8-D-14), both directions -----------------------------


def test_deleting_a_member_removes_the_covering_gist_and_reports_count() -> None:
    pyramid, backend = _pyramid()
    a, b, c = _raw(), _raw(minutes=1), _raw(minutes=2)
    for r in (a, b, c):
        backend.write_raw("p1", r)
    doomed = pyramid.write_gist("p1", text="ab", member_ids=[a.id, b.id], created_at=_NOW)
    survivor = pyramid.write_gist("p1", text="c", member_ids=[c.id], created_at=_NOW)

    removed = pyramid.remove_gists_for_members("p1", [a.id])
    assert removed == 1  # the honest report
    remaining = {g.id for g in pyramid.gists("p1")}
    assert remaining == {survivor.id}
    assert doomed.id not in remaining


def test_cascade_with_no_intersection_returns_zero_and_audits_nothing() -> None:
    audit = MemoryAuditLogger()
    backend = _SpyBackend()
    _members(backend, "a")
    pyramid = EpisodicPyramid(backend=backend, audit_logger=audit)
    pyramid.write_gist("p1", text="s", member_ids=["a"], created_at=_NOW)
    events_before = len(audit.events)
    assert pyramid.remove_gists_for_members("p1", ["unrelated"]) == 0
    assert len(audit.events) == events_before  # zero is a valid answer, not a silent skip


def test_rebuild_after_cascade_covers_survivors_only() -> None:
    # The second direction: members updated on rebuild — the regenerated gist
    # has a NEW identity covering exactly the surviving originals.
    pyramid, backend = _pyramid()
    a, b = _raw(), _raw(minutes=1)
    backend.write_raw("p1", a)
    backend.write_raw("p1", b)
    old = pyramid.write_gist("p1", text="ab", member_ids=[a.id, b.id], created_at=_NOW)

    del backend.rows[("p1", "episodic")][a.id]  # the privacy delete of a's row
    pyramid.remove_gists_for_members("p1", [a.id])
    rebuilt = pyramid.write_gist("p1", text="b alone", member_ids=[b.id], created_at=_NOW)

    assert rebuilt.id != old.id
    assert rebuilt.member_ids == (b.id,)
    assert [c.id for c in pyramid.drill("p1", rebuilt.id)] == [b.id]


# --- EpisodicStore rides the sanctioned delete paths ----------------------------


def test_store_remove_documents_cascades_to_gists() -> None:
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())
    raw = _raw()
    backend.write_raw("p1", raw)
    gist = store.pyramid.write_gist("p1", text="s", member_ids=[raw.id], created_at=_NOW)

    store.remove_documents("p1", [raw.id])
    assert backend.rows.get(("p1", "episodic"), {}) == {}
    assert gist.id not in backend.rows.get(("p1", GIST_KIND), {})


def test_store_delete_wipes_the_gist_layer_too() -> None:
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())
    raw = _raw()
    backend.write_raw("p1", raw)
    store.pyramid.write_gist("p1", text="s", member_ids=[raw.id], created_at=_NOW)
    store.delete("p1")
    assert ("p1", GIST_KIND) not in backend.rows


# --- band-resolved display (K8-D-11) --------------------------------------------


def test_store_delete_says_how_many_rows_of_each_kind_went() -> None:
    """The erase door records counts, and only the store knows what was on disk (R9-284)."""
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())  # type: ignore[arg-type]
    pyramid = store.pyramid
    raws = [_raw(minutes=i) for i in range(3)]
    for raw in raws:
        backend.write_raw("p1", raw)
    pyramid.write_gist("p1", text="gist", member_ids=[raws[0].id, raws[1].id], created_at=_NOW)

    counts = store.delete_by_kind("p1")

    assert counts == {"episodic": 3, "episodic_gist": 1, "core_memory": 0}
    assert store.delete_by_kind("p1") == {"episodic": 0, "episodic_gist": 0, "core_memory": 0}


def test_store_delete_returns_the_total() -> None:
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())  # type: ignore[arg-type]
    raws = [_raw(minutes=i) for i in range(2)]
    for raw in raws:
        backend.write_raw("p1", raw)
    store.pyramid.write_gist("p1", text="gist", member_ids=[raws[0].id], created_at=_NOW)

    assert store.delete("p1") == 3
    assert store.delete("p1") == 0


def _gist_row(member_ids: tuple[str, ...], text: str = "the gist") -> PersonaChunk:
    return PersonaChunk(
        id=make_gist_id("p1", list(member_ids)),
        text=text,
        created_at=_NOW,
        band=1,
        member_ids=member_ids,
    )


def test_full_chunks_pass_through_untouched() -> None:
    raw = _raw()
    assert resolve_display([raw], covering={}) == [raw]


def test_demoted_chunk_renders_its_gist_with_the_exact_marker() -> None:
    demoted = _raw(band=1)
    gist = _gist_row((demoted.id,), text="They discussed the move.")
    out = resolve_display([demoted], covering={demoted.id: gist})
    assert len(out) == 1
    assert out[0].text == f"{OLDER_MEMORY_MARKER} They discussed the move."
    assert out[0].id == gist.id
    assert demoted.text.startswith("raw text")  # the stored row object untouched


def test_sibling_demoted_hits_dedupe_to_one_rendered_gist() -> None:
    d1, d2 = _raw(band=1), _raw(minutes=1, band=1)
    gist = _gist_row((d1.id, d2.id))
    out = resolve_display([d1, d2], covering={d1.id: gist, d2.id: gist})
    assert len(out) == 1
    assert out[0].id == gist.id


def test_demoted_chunk_with_no_gist_stays_raw_fail_soft() -> None:
    demoted = _raw(band=1)
    out = resolve_display([demoted], covering={})
    assert out == [demoted]  # never display nothing (K8-D-3)


def test_store_resolve_display_fetches_covering_gists() -> None:
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())
    demoted = _raw(band=1)
    backend.write_raw("p1", demoted)
    gist = store.pyramid.write_gist(
        "p1", text="summary here", member_ids=[demoted.id], created_at=_NOW
    )
    out = store.resolve_display("p1", [demoted])
    assert out[0].id == gist.id
    assert out[0].text.startswith(OLDER_MEMORY_MARKER)


def test_store_resolve_display_with_no_demoted_hits_is_a_passthrough() -> None:
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())
    raw = _raw()
    out = store.resolve_display("p1", [raw])
    assert out == [raw]
    assert ("get_all", GIST_KIND) not in backend.touches  # no gist fetch needed


# --- gists are never versioned, and the repair scanner relies on that (Spec K13, T1/T3) ----


def test_no_gist_row_is_ever_versioned() -> None:
    """The invariant `persona repair` skips the gist kind ON, asserted rather than assumed.

    ``write_gist`` writes version 1 under a deterministic id and never supersedes anything,
    so a gist cannot hold a broken version chain and the repair scanner has nothing to do
    there. That is a property of today's writer, not a law, and a scanner with a silent blind
    spot is exactly the shape that bites later: if something starts superseding gists,
    ``persona repair`` would go on reporting every chain intact while missing a whole kind.
    This is the test that goes red on the day that changes.
    """
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())
    first, second = _raw(), _raw(minutes=1)
    backend.write_raw("p1", first)
    backend.write_raw("p1", second)

    # Every way a gist gets written: a fresh one, the same membership again (regeneration,
    # which is an idempotent upsert onto the same id), and a different membership.
    store.pyramid.write_gist("p1", text="one", member_ids=[first.id], created_at=_NOW)
    store.pyramid.write_gist("p1", text="one again", member_ids=[first.id], created_at=_NOW)
    store.pyramid.write_gist("p1", text="both", member_ids=[first.id, second.id], created_at=_NOW)

    gists = list(backend.rows.get(("p1", GIST_KIND), {}).values())
    assert gists, "no gists were written; this guard would pass on an empty store"
    for gist in gists:
        assert gist.provenance is not None
        assert gist.provenance.version == 1, (
            f"gist {gist.id} is at version {gist.provenance.version}: gists are now versioned, "
            "so `persona repair` must stop skipping the episodic_gist kind"
        )
        assert gist.provenance.superseded_by is None, (
            f"gist {gist.id} has been superseded: gists now form chains, so they can break "
            "like any other chain and the repair scanner no longer covers them"
        )


def test_the_repair_scanner_covers_every_kind_that_can_hold_a_chain() -> None:
    """The other half of the same guard, from the scanner's side."""
    from persona.cli.repair_cmd import VERSIONED_KINDS

    assert GIST_KIND not in VERSIONED_KINDS, (
        "the scanner claims to check gists but there is no versioned gist store to check"
    )
    assert "identity" not in VERSIONED_KINDS, "identity is immutable at runtime"
    assert set(VERSIONED_KINDS) == {"self_facts", "worldview", "episodic", "core_memory"}


def test_the_cascade_reaches_a_gist_built_over_a_superseded_version() -> None:
    """Spec K13, T1: the cascade gets the EXPANDED id set, not the ids the caller named.

    A gist's members are physical ids, so a gist built before an edit points at the version
    that edit superseded. Cascading on the requested id alone would delete the gist covering
    the version the user saw and leave the older gist, which still carries the forgotten text,
    sitting on top of evidence that has just been deleted.
    """
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())

    original = _raw("p1::episodic::0001")
    backend.write_raw("p1", original)
    old_gist = store.pyramid.write_gist(
        "p1", text="a gist quoting the original", member_ids=[original.id], created_at=_NOW
    )

    # The fact is edited: version 2 lands under a new id in the same chain.
    # A fresh chunk, not ``model_copy(update={"text": ...})``: model_copy skips validation and
    # would keep the hash of the old text, writing a row that cannot be read back.
    store.write(
        "p1",
        [
            PersonaChunk(
                id="p1::episodic::0001::v0002",
                text="the edited version",
                created_at=original.created_at,
                provenance=original.provenance,
            )
        ],
    )
    head = store.get_all("p1")[0]
    new_gist = store.pyramid.write_gist(
        "p1", text="a gist quoting the edit", member_ids=[head.id], created_at=_NOW
    )

    store.remove_documents("p1", [head.id])

    remaining = backend.rows.get(("p1", GIST_KIND), {})
    assert new_gist.id not in remaining
    assert old_gist.id not in remaining, (
        "the gist built over the superseded version survived the forget, still holding the "
        "text, with its evidence deleted underneath it"
    )
    assert backend.rows.get(("p1", "episodic"), {}) == {}


def test_a_forget_does_not_take_an_unrelated_gist() -> None:
    """The cascade widened to whole chains; it must not widen to the neighbours."""
    backend = _SpyBackend()
    store = EpisodicStore(backend=backend, audit_logger=MemoryAuditLogger())
    doomed, kept = _raw(), _raw(minutes=1)
    backend.write_raw("p1", doomed)
    backend.write_raw("p1", kept)
    doomed_gist = store.pyramid.write_gist(
        "p1", text="about the doomed one", member_ids=[doomed.id], created_at=_NOW
    )
    kept_gist = store.pyramid.write_gist(
        "p1", text="about the kept one", member_ids=[kept.id], created_at=_NOW
    )

    store.remove_documents("p1", [doomed.id])

    remaining = backend.rows.get(("p1", GIST_KIND), {})
    assert doomed_gist.id not in remaining
    assert kept_gist.id in remaining
    assert list(backend.rows.get(("p1", "episodic"), {})) == [kept.id]
