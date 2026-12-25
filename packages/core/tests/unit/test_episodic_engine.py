"""Spec K8 T6 — the sleep-time engine (K8-D-8/9; acceptance 3/6/7 unit halves).

Pins the T6 bars at the unit level (the real-merge idempotency leg lives in the
Postgres integration suite):

2. Clustering is pure + deterministic: temporal windows, the open trailing
   window deferred, topic splits via the injected embedder, size caps.
3. Idempotency by construction: a re-run over the same store converges to
   ZERO new gists and ZERO new candidates (existing gist ids skip windows).
4. Gists are built ONLY through the T5 assembly seam — the summarizer spy
   receives byte-identical ``assemble_summarizer_input`` output.
5. Fail-soft: a failing summarizer/merge isolates per window with an honest
   skip reason; raw chunks stay untouched; the run never raises.
6. One engine, two outputs, distinct layers: gist-kind upserts + merge-port
   candidates, ZERO episodic-kind writes (layer separation holds).
"""

# ruff: noqa: ARG002 — spy doubles ignore protocol args by design.
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence  # noqa: TC003 - fake signature
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from persona.audit import MemoryAuditLogger
from persona.backends.errors import BackendTimeoutError, ProviderError
from persona.backends.multi_model import ProviderFailure
from persona.errors import SummarizerError
from persona.graph.models import NodeKind
from persona.graph.protocol import UpdateIntent
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource, mint_chunk_id
from persona.schema.conversation import ORIGINATED_METADATA_KEY
from persona.stores.connector_chunks import (
    CLAUDE_CONNECTOR_CHUNK_SOURCE,
    recent_summarisable,
)
from persona.stores.engine import EpisodicConsolidationEngine, _episode_label
from persona.stores.guarded import guarded_batch
from persona.stores.lifecycle import EpisodicSettings
from persona.stores.pyramid import EpisodicPyramid
from persona.stores.summarizer import StubSummarizer, TierSummarizer, assemble_summarizer_input

_NOW = datetime(2026, 7, 4, 12, 0, tzinfo=UTC)
_SETTINGS = EpisodicSettings(
    min_chunks_per_run=2,
    cluster_gap_minutes=45.0,
    cluster_split_threshold=0.70,
    max_cluster_chunks=40,
    gist_target_tokens=64,
    engine_max_batch=500,
)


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

    def recent(self, *, persona_id: str, store_kind: str, limit: int) -> list[PersonaChunk]:
        self.touches.append(("recent", store_kind))
        current = list(self.rows.get((persona_id, store_kind), {}).values())
        current.sort(key=lambda c: (c.created_at, c.id), reverse=True)
        return current[:limit]

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[PersonaChunk]:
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

    def query(self, **_: object) -> list[PersonaChunk]:
        return []

    def count(self, **_: object) -> int:
        return 0

    def reinforce(self, **_: object) -> None:
        return

    def set_bands(self, *, persona_id: str, store_kind: str, bands: dict[str, int]) -> None:
        self.touches.append(("set_bands", store_kind))
        bucket = self.rows.get((persona_id, store_kind), {})
        for cid, band in bands.items():
            if cid in bucket:
                bucket[cid] = bucket[cid].model_copy(update={"band": band})

    def band_histogram(self, *, persona_id: str, store_kind: str) -> dict[int, int]:
        histogram: dict[int, int] = {}
        for c in self.rows.get((persona_id, store_kind), {}).values():
            histogram[c.band] = histogram.get(c.band, 0) + 1
        return histogram

    def seed_raw(self, persona_id: str, chunk: PersonaChunk) -> None:
        self.rows.setdefault((persona_id, "episodic"), {})[chunk.id] = chunk


class _RecordingMerge:
    def __init__(self, *, explode: bool = False) -> None:
        self.candidates: list[tuple[str, Any]] = []
        self._explode = explode

    def merge(self, owner_id: str, candidate: Any) -> Any:  # noqa: ANN401
        if self._explode:
            msg = "graph down"
            raise RuntimeError(msg)
        self.candidates.append((owner_id, candidate))
        return object()


class _RecordingSummarizer:
    """Wraps the stub, recording exactly what content it was fed (bar 4)."""

    def __init__(self, *, fail_on: str | None = None) -> None:
        self._stub = StubSummarizer()
        self.contents: list[str] = []
        self._fail_on = fail_on

    async def summarize(self, content: str, *, target_tokens: int) -> str:
        if self._fail_on is not None and self._fail_on in content:
            raise SummarizerError("injected failure", context={})
        self.contents.append(content)
        return await self._stub.summarize(content, target_tokens=target_tokens)


def _chunk(
    *, hours_ago: float, text: str | None = None, metadata: dict[str, str] | None = None
) -> PersonaChunk:
    cid = mint_chunk_id("p1", "episodic")
    created = _NOW - timedelta(hours=hours_ago)
    return PersonaChunk(
        id=cid,
        text=text or f"USER: at {hours_ago}h\nASSISTANT: noted",
        metadata=metadata or {},
        created_at=created,
        provenance=ChunkProvenance(
            source=WriteSource.SYSTEM,
            logical_id=cid,
            version=1,
            written_at=created,
            written_by="test",
        ),
    )


def _engine(
    backend: _SpyBackend,
    *,
    summarizer: Any = None,  # noqa: ANN401
    merge: _RecordingMerge | None = None,
    embedder: Any = None,  # noqa: ANN401
) -> tuple[EpisodicConsolidationEngine, EpisodicPyramid, _RecordingMerge]:
    pyramid = EpisodicPyramid(backend=backend, audit_logger=MemoryAuditLogger())
    graph = merge or _RecordingMerge()
    engine = EpisodicConsolidationEngine(
        backend=backend,
        pyramid=pyramid,
        summarizer=summarizer or StubSummarizer(),
        graph=graph,
        settings=_SETTINGS,
        embedder=embedder,
    )
    return engine, pyramid, graph


def _seed_two_sessions(backend: _SpyBackend) -> tuple[list[PersonaChunk], list[PersonaChunk]]:
    """Two closed sessions (3h and 2h ago) separated by > the 45m gap."""
    older = [_chunk(hours_ago=3.0), _chunk(hours_ago=2.9), _chunk(hours_ago=2.8)]
    newer = [_chunk(hours_ago=2.0), _chunk(hours_ago=1.9)]
    for c in [*older, *newer]:
        backend.seed_raw("p1", c)
    return older, newer


# --- bar 2: deterministic clustering -------------------------------------------


def test_temporal_windows_split_on_the_gap_and_defer_the_open_tail() -> None:
    backend = _SpyBackend()
    older, newer = _seed_two_sessions(backend)
    live = _chunk(hours_ago=0.2)  # within 45m of now — the session may continue
    backend.seed_raw("p1", live)
    engine, pyramid, graph = _engine(backend)

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.windows_formed == 2  # noqa: PLR2004 — the two CLOSED sessions
    assert report.windows_deferred_open == 1  # the live tail is never summarised
    assert report.gists_written == 2  # noqa: PLR2004
    gist_members = {g.member_ids for g in pyramid.gists("p1")}
    assert tuple(c.id for c in older) in gist_members
    assert tuple(c.id for c in newer) in gist_members
    assert not any(live.id in m for m in gist_members)


def test_below_min_batch_the_run_is_a_reported_noop() -> None:
    backend = _SpyBackend()
    backend.seed_raw("p1", _chunk(hours_ago=3.0))
    engine, pyramid, _ = _engine(backend)
    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.chunks_considered == 1
    assert report.gists_written == 0
    assert pyramid.gists("p1") == []


def test_topic_split_fires_on_an_embedding_dip() -> None:
    class _TwoTopicEmbedder:
        dimension = 2

        def encode(self, texts: list[str]) -> list[list[float]]:
            # First topic → x-axis, second topic → y-axis (orthogonal ⇒ sim 0).
            return [[0.0, 1.0] if "TOPIC-B" in t else [1.0, 0.0] for t in texts]

    backend = _SpyBackend()
    chunks = [
        _chunk(hours_ago=3.0, text="TOPIC-A one"),
        _chunk(hours_ago=2.95, text="TOPIC-A two"),
        _chunk(hours_ago=2.9, text="TOPIC-B one"),
        _chunk(hours_ago=2.85, text="TOPIC-B two"),
    ]
    for c in chunks:
        backend.seed_raw("p1", c)
    engine, pyramid, _ = _engine(backend, embedder=_TwoTopicEmbedder())

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.windows_formed == 2  # noqa: PLR2004 — one temporal window, topic-split in two
    members = sorted(len(g.member_ids) for g in pyramid.gists("p1"))
    assert members == [2, 2]


# --- bar 3 (unit half): idempotent re-run --------------------------------------


def test_second_run_converges_to_zero_new_writes() -> None:
    backend = _SpyBackend()
    _seed_two_sessions(backend)
    engine, pyramid, graph = _engine(backend)

    first = asyncio.run(engine.run("u1", "p1", now=_NOW))
    gists_after_first = {g.id for g in pyramid.gists("p1")}
    second = asyncio.run(engine.run("u1", "p1", now=_NOW))

    assert first.gists_written == 2  # noqa: PLR2004
    assert second.gists_written == 0
    assert second.candidates_emitted == 0  # no duplicate candidates emitted at all
    assert {g.id for g in pyramid.gists("p1")} == gists_after_first
    assert len(graph.candidates) == 2  # noqa: PLR2004 — first run only


# --- bar 4: the T5 assembly seam is the ONLY input path -------------------------


def test_summarizer_receives_exactly_the_assembly_output() -> None:
    backend = _SpyBackend()
    older, newer = _seed_two_sessions(backend)
    spy = _RecordingSummarizer()
    engine, _, _ = _engine(backend, summarizer=spy)

    asyncio.run(engine.run("u1", "p1", now=_NOW))
    expected = {assemble_summarizer_input(older), assemble_summarizer_input(newer)}
    assert set(spy.contents) == expected  # byte-identical — the mechanism, not a claim


# --- bar 5: fail-soft, per-window isolation, honest report -----------------------


def test_a_failing_window_is_skipped_with_reason_and_the_run_continues() -> None:
    backend = _SpyBackend()
    older, newer = _seed_two_sessions(backend)
    spy = _RecordingSummarizer(fail_on=older[0].text)  # first session's window fails
    engine, pyramid, graph = _engine(backend, summarizer=spy)

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.gists_written == 1  # the healthy window landed
    assert len(report.skipped) == 1
    assert "summarize" in report.skipped[0].reason  # honest, never silent
    raw_rows = backend.rows[("p1", "episodic")]
    assert len(raw_rows) == 5  # noqa: PLR2004 — raw chunks untouched (the §0 floor)


@pytest.mark.parametrize(
    ("error", "told"),
    [
        (BackendTimeoutError("down"), ProviderFailure.OUTAGE),
        (ProviderError("no", context={"status_code": "422"}), ProviderFailure.REFUSED),
        (None, None),
    ],
    ids=["down", "refuses", "answers with nothing"],
)
def test_the_report_tells_why_a_summary_failed(
    error: Exception | None, told: ProviderFailure | None
) -> None:
    """R9-094: only the first is worth waiting for. Uses the real summarizer."""

    class _Provider:
        provider_name = "p"

        async def chat(self, **_: object) -> object:
            if error is not None:
                raise error
            return SimpleNamespace(content="")

    backend = _SpyBackend()
    _seed_two_sessions(backend)
    engine, _, _ = _engine(backend, summarizer=TierSummarizer(backend=_Provider()))  # type: ignore[arg-type]

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))

    assert [s.provider_failure for s in report.skipped] == [told] * 2


def test_a_merge_failure_keeps_the_gist_and_reports_the_candidate_skip() -> None:
    backend = _SpyBackend()
    _seed_two_sessions(backend)
    engine, pyramid, _ = _engine(backend, merge=_RecordingMerge(explode=True))

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.gists_written == 2  # noqa: PLR2004 — the episodic layer landed
    assert report.candidates_emitted == 0
    assert len(report.skipped) == 2  # noqa: PLR2004
    assert all("merge" in s.reason for s in report.skipped)


# --- bar 6: one engine, two outputs, distinct layers ------------------------------


def test_layer_separation_gists_and_candidates_never_double_write() -> None:
    backend = _SpyBackend()
    _seed_two_sessions(backend)
    engine, pyramid, graph = _engine(backend)

    asyncio.run(engine.run("u1", "p1", now=_NOW))
    upserts = [kind for method, kind in backend.touches if method == "upsert"]
    assert all(kind == "episodic_gist" for kind in upserts)  # NEVER the raw kind
    assert len(upserts) == 2  # noqa: PLR2004 — one gist per window, no extras
    assert len(graph.candidates) == 2  # noqa: PLR2004 — one candidate per window


def test_candidate_shape_is_the_minimal_k8_d9_contract() -> None:
    backend = _SpyBackend()
    older, _ = _seed_two_sessions(backend)
    engine, _, graph = _engine(backend)
    asyncio.run(engine.run("u1", "p1", now=_NOW))

    owner, candidate = graph.candidates[0]
    assert owner == "u1"
    assert candidate.node_kind == NodeKind.CONCEPT
    assert candidate.update_intent == UpdateIntent.NONE
    assert candidate.target_node_id is None
    assert candidate.close_link_ids == ()
    assert candidate.valid_at is not None  # the window end (world event time)
    assert candidate.provenance.source == WriteSource.PERSONA_SELF  # learned in conversation (R4)
    assert candidate.provenance.persona_id == "p1"
    # R4: named from the gist's first sentence (a memory item), never a bare timestamp.
    assert not candidate.concept_name.startswith("episode ")
    assert candidate.concept_name == _episode_label(candidate.content, _NOW)


def test_episode_label_reads_from_the_gist_not_a_timestamp() -> None:
    """R4: the episode node's name is the gist's first sentence, capped; blank ⇒ timestamp."""
    when = datetime(2026, 7, 5, 9, 20, tzinfo=UTC)
    assert (
        _episode_label("User is training with their husky dog named Balto. Assistant nods.", when)
        == "User is training with their husky dog named Balto"
    )
    assert _episode_label("Short note", when) == "Short note"
    # blank gist ⇒ the timestamp fallback, so a node always has a name.
    assert _episode_label("   ", when) == "episode 2026-07-05 09:20"
    # over-long first sentence is capped with an ellipsis.
    long = "x" * 80 + ". tail"
    label = _episode_label(long, when)
    assert len(label) == 60  # noqa: PLR2004 — the 60-char label cap
    assert label.endswith("…")


# --- D-K12-F: transient assistant-action/system-event windows never graduate ----


def test_an_agentic_run_window_emits_no_graph_candidate() -> None:
    """A window entirely of agentic-run task-completion chunks stays episodic only."""
    backend = _SpyBackend()
    chunks = [
        _chunk(
            hours_ago=3.0,
            text="TASK: check inbox\n\nOUTCOME: no unread mail",
            metadata={"source": "agentic_run", "run_id": "run-1"},
        ),
        _chunk(
            hours_ago=2.9,
            text="TASK: check inbox\n\nOUTCOME: two unread mails",
            metadata={"source": "agentic_run", "run_id": "run-2"},
        ),
    ]
    for c in chunks:
        backend.seed_raw("p1", c)
    engine, pyramid, graph = _engine(backend)

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.gists_written == 1  # the episodic gist still lands (recall untouched)
    assert report.candidates_emitted == 0  # but nothing graduates to the graph
    assert report.candidates_excluded_transient == 1
    assert graph.candidates == []
    assert len(pyramid.gists("p1")) == 1  # noqa: PLR2004 — the §0 floor: episodic is untouched


def test_a_task_milestone_window_emits_no_graph_candidate() -> None:
    """A window of task-milestone notices ('completed the task') stays episodic only."""
    backend = _SpyBackend()
    chunks = [
        _chunk(
            hours_ago=3.0,
            text="Task started: weekly report",
            metadata={"source": "task_milestone", "milestone": "task_started"},
        ),
        _chunk(
            hours_ago=2.9,
            text="The assistant completed the task: weekly report",
            metadata={"source": "task_milestone", "milestone": "completed"},
        ),
    ]
    for c in chunks:
        backend.seed_raw("p1", c)
    engine, _, graph = _engine(backend)

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.candidates_emitted == 0
    assert report.candidates_excluded_transient == 1
    assert graph.candidates == []


def test_an_originated_window_emits_no_graph_candidate() -> None:
    """A window of proactive/originated assistant reports stays episodic only."""
    backend = _SpyBackend()
    chunks = [
        _chunk(
            hours_ago=3.0,
            text="ASSISTANT (originated): Scheduled reminder fired on 2026-07-07 at 09:00",
            metadata={ORIGINATED_METADATA_KEY: "true", "conversation_id": "conv-1"},
        ),
        _chunk(
            hours_ago=2.9,
            text="ASSISTANT (originated): reported completing the daily check",
            metadata={ORIGINATED_METADATA_KEY: "true", "conversation_id": "conv-1"},
        ),
    ]
    for c in chunks:
        backend.seed_raw("p1", c)
    engine, _, graph = _engine(backend)

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.candidates_emitted == 0
    assert report.candidates_excluded_transient == 1
    assert graph.candidates == []


def test_a_real_user_fact_window_still_graduates() -> None:
    """Durable user/world knowledge is unaffected — the existing behaviour holds."""
    backend = _SpyBackend()
    chunks = [
        _chunk(
            hours_ago=3.0,
            text="USER: I want a recurring email check every morning\nASSISTANT: got it",
        ),
        _chunk(hours_ago=2.9, text="USER: my dog is named Balto\nASSISTANT: noted"),
    ]
    for c in chunks:
        backend.seed_raw("p1", c)
    engine, _, graph = _engine(backend)

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.candidates_emitted == 1
    assert report.candidates_excluded_transient == 0
    assert len(graph.candidates) == 1


def test_a_mixed_window_with_any_durable_chunk_still_graduates() -> None:
    """A window is excluded only when EVERY chunk is transient — never drop real knowledge."""
    backend = _SpyBackend()
    chunks = [
        _chunk(
            hours_ago=3.0,
            text="TASK: check inbox\n\nOUTCOME: done",
            metadata={"source": "agentic_run"},
        ),
        _chunk(hours_ago=2.9, text="USER: I prefer dark mode\nASSISTANT: switched it on"),
    ]
    for c in chunks:
        backend.seed_raw("p1", c)
    engine, _, graph = _engine(backend)

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.candidates_emitted == 1
    assert report.candidates_excluded_transient == 0
    assert len(graph.candidates) == 1


# --- R9-325: a consolidation entry names the conversations its window came from ---------


def _seed_window(backend: _SpyBackend, *stamps: str | None) -> None:
    """One closed window (3h ago, a minute apart), a chunk per stamp (``None``: legacy)."""
    for i, stamp in enumerate(stamps):
        metadata = {"conversation_id": stamp} if stamp is not None else {}
        backend.seed_raw("p1", _chunk(hours_ago=3.0 - i / 60, metadata=metadata))


def _the_candidate(backend: _SpyBackend) -> Any:  # noqa: ANN401
    engine, _, graph = _engine(backend)
    asyncio.run(engine.run("u1", "p1", now=_NOW))
    ((_, candidate),) = graph.candidates
    return candidate


def test_the_candidate_names_every_conversation_its_window_came_from() -> None:
    """Forgetting any of them removes the gist, so the graph entry made from it must go too."""
    backend = _SpyBackend()
    _seed_window(backend, "conv-d", "conv-c", "conv-d", None)

    assert _the_candidate(backend).provenance.conversation_ids == ("conv-c", "conv-d")


def test_a_window_of_unstamped_chunks_names_no_conversation() -> None:
    """A legacy chunk carries no conversation id, and the engine does not guess one."""
    backend = _SpyBackend()
    _seed_window(backend, None, None)

    candidate = _the_candidate(backend)
    assert candidate.provenance.conversation_ids is None
    assert candidate.provenance.interaction_id is None, "a window is not one interaction"


# --- turns from the Claude connector are never paid for --------------------------


def _connector_chunk(hours_ago: float) -> PersonaChunk:
    return _chunk(
        hours_ago=hours_ago,
        text="USER: CONNECTOR\nASSISTANT: noted",
        metadata={"source": CLAUDE_CONNECTOR_CHUNK_SOURCE},
    )


def test_connector_turns_never_reach_the_summarizer() -> None:
    """Alone they form no window; between normal turns only the normal ones are summarised."""
    backend = _SpyBackend()
    for hours in (3.05, 2.95, 2.85):
        backend.seed_raw("p1", _connector_chunk(hours))
    summarizer = _RecordingSummarizer()
    engine, pyramid, graph = _engine(backend, summarizer=summarizer)

    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.chunks_considered == 0
    assert summarizer.contents == []

    _seed_two_sessions(backend)
    report = asyncio.run(engine.run("u1", "p1", now=_NOW))
    assert report.gists_written == 2  # noqa: PLR2004
    assert not any("CONNECTOR" in content for content in summarizer.contents)
    members = {m for g in pyramid.gists("p1") for m in g.member_ids}
    assert len(members) == 5  # noqa: PLR2004 - the five normal turns, no connector turn
    assert len(graph.candidates) == 2  # noqa: PLR2004


def test_a_backend_without_the_source_filter_is_read_once_and_bounded() -> None:
    backend = _SpyBackend()
    normal = _chunk(hours_ago=5)
    backend.seed_raw("p1", normal)
    for n in range(3):
        backend.seed_raw("p1", _connector_chunk(1 + n))

    found = recent_summarisable(backend, persona_id="p1", limit=4)  # type: ignore[arg-type]
    assert [c.id for c in found] == [normal.id]
    assert backend.touches == [("recent", "episodic")]
