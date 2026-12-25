"""R9-254: synthesis does not mark a window read when the extractor's reply was unreadable.

Before: ``parse_candidates`` turned unparseable or cut-off output into "no candidates",
and the handler advanced ``synthesis_markers`` as if the window had been read. The stretch
was lost from memory for good and counted as synthesised by initiative's freshness gate.

These run the real ``LlmExtractor`` and ``Synthesizer`` over a scripted backend (no model
call, no DB, no sleep), so the failure travels from the parser to the handler as it does in
production: a typed ``ExtractionOutputError``, which the A0 executor retries under the
synthesis job's own ``RetryPolicy``. On the last attempt the handler gives up on the window.
"""

# ruff: noqa: ARG002 (fakes ignore some args by design).

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from loguru import logger as _loguru_logger
from persona.backends.types import ChatResponse, TokenUsage
from persona.graph.protocol import KnowledgeCandidate, MergeAction, MergeOutcome
from persona.jobs import JobRegistry, JobState
from persona_api.jobs.executor import JobExecutor
from persona_api.jobs.handlers.synthesis import (
    SYNTHESIS_JOB_TYPE,
    InteractionData,
    SynthesisHandler,
    SynthesisJobPayload,
    register_synthesis_handler,
    synthesis_idempotency_key,
)
from persona_api.jobs.queue import JobRecord
from persona_api.services.llm_usage_collector import UsageCollectingBackend
from persona_runtime.extraction.errors import ExtractionOutputError
from persona_runtime.extraction.pipeline import LlmExtractor
from persona_runtime.extraction.synthesizer import Synthesizer

_MAX_TOKENS = 1536
_CUT_OFF = '{"candidates": [{"concept_name": "nurse", "content": "The user is a nu'
_ONE_FACT = (
    '{"candidates": [{"concept_name": "nurse", "content": "The user is a nurse.",'
    ' "node_kind": "fact", "evidence_span": "I\'m a nurse"}]}'
)
_EMPTY = '{"candidates": []}'
#: A word from the transcript; it must never reach a log line.
_TRANSCRIPT_WORD = "vegetarian"


# --- fakes ----------------------------------------------------------------------------


class _ScriptedBackend:
    """A chat backend that replies from a script, one reply per call, with usage."""

    provider_name = "openrouter"
    model_name = "m"
    supports_native_tools = False
    supports_vision = False

    def __init__(self, replies: list[tuple[str, int, float]]) -> None:
        #: (content, completion_tokens, cost_usd) per call, in order.
        self._replies = list(replies)
        self.calls = 0

    async def chat(self, messages: object, **_kw: object) -> ChatResponse:
        content, completion, cost = self._replies[self.calls]
        self.calls += 1
        return ChatResponse(
            content=content,
            usage=TokenUsage(
                prompt_tokens=2000,
                completion_tokens=completion,
                total_tokens=2000 + completion,
                cost_usd=cost,
            ),
            model="m",
            provider="openrouter",
            latency_ms=1.0,
        )


class _NoEntities:
    async def resolve_mentions(
        self, owner_id: str, mentions: object, *, provenance: object = None
    ) -> dict[str, str]:
        return {}


class _NoUpdates:
    def resolve_target(self, owner_id: str, candidate: object) -> str | None:
        return None


class _MemoryStore:
    """The graph store: every merge is a fact written to memory."""

    def __init__(self) -> None:
        self.merges: list[KnowledgeCandidate] = []

    def merge(self, owner_id: str, candidate: KnowledgeCandidate) -> MergeOutcome:
        self.merges.append(candidate)
        return MergeOutcome(action=MergeAction.CREATED, node_id=f"node-{len(self.merges)}")

    def search_dense(self, owner_id: str, query: str, top_k: int, **_kw: object) -> list[object]:
        return []


def _runner(backend: _ScriptedBackend, store: _MemoryStore) -> Synthesizer:
    return Synthesizer(
        extractor=LlmExtractor(backend=UsageCollectingBackend(backend), max_tokens=_MAX_TOKENS),  # type: ignore[arg-type]
        entity_resolver=_NoEntities(),  # type: ignore[arg-type]
        update_resolver=_NoUpdates(),  # type: ignore[arg-type]
        graph_store=store,  # type: ignore[arg-type]
    )


class _Context:
    def __init__(self, *, attempt: int, turn: int = 3) -> None:
        self._attempt = attempt
        self._turn = turn
        self.meters: list[Mapping[str, str] | None] = []

    @property
    def owner_id(self) -> str:
        return "u1"

    @property
    def job_id(self) -> str:
        return "job-1"

    @property
    def idempotency_key(self) -> str:
        return synthesis_idempotency_key(_payload_at(self._turn))

    @property
    def priority(self) -> int:
        return 0

    @property
    def attempt(self) -> int:
        return self._attempt

    @contextlib.contextmanager
    def connection(self) -> Iterator[object]:
        yield object()

    def meter(
        self, *, amount_micros: int, kind: str, detail: Mapping[str, str] | None = None
    ) -> None:
        self.meters.append(detail)


class _Repo:
    """The marker store: ``advanced`` is every marker write."""

    def __init__(self, up_to: int = 0) -> None:
        self.up_to = up_to
        self.advanced: list[int] = []

    def read(
        self, conn: object, *, owner_id: str, payload: SynthesisJobPayload
    ) -> InteractionData | None:
        return InteractionData(
            synthesised_up_to=self.up_to,
            messages=(
                ("user", "I'm a nurse"),
                ("assistant", "ok"),
                ("user", f"I went {_TRANSCRIPT_WORD}"),
            ),
            compacted_summary="",
        )

    def exists(self, conn: object, *, owner_id: str, payload: SynthesisJobPayload) -> bool:
        return True

    def advance(
        self, conn: object, *, owner_id: str, payload: SynthesisJobPayload, high_water_mark: int
    ) -> None:
        self.advanced.append(high_water_mark)
        self.up_to = max(self.up_to, high_water_mark)


class _OnConflictPolicy:
    """The credits seam with the ledger's real gate: the first row per billing key wins."""

    def __init__(self) -> None:
        self.attempts: list[dict[str, Any]] = []
        self.ledger: dict[str, dict[str, Any]] = {}

    def capture_up_to_idempotent(self, **kw: Any) -> tuple[int, int]:  # noqa: ANN401
        self.attempts.append(kw)
        self.ledger.setdefault(kw["billing_key"], kw)
        return int(kw["amount"]), 100


def _payload() -> SynthesisJobPayload:
    return SynthesisJobPayload(
        interaction_kind="conversation",
        interaction_id="conv-1",
        persona_id="p1",
        high_water_mark=3,
    )


def _handler(
    backend: _ScriptedBackend,
    store: _MemoryStore,
    repo: _Repo,
    *,
    policy: _OnConflictPolicy | None = None,
    consolidations: list[str] | None = None,
) -> SynthesisHandler:
    sink = consolidations if consolidations is not None else []
    return SynthesisHandler(
        runner=_runner(backend, store),
        repository=repo,
        enqueue_consolidation=sink.append,
        credits_policy=policy,  # type: ignore[arg-type]
        rls_engine=object() if policy is not None else None,  # type: ignore[arg-type]
    )


@pytest.fixture
def warnings() -> Iterator[list[tuple[str, str, dict[str, Any]]]]:
    """Every record the synthesis handler logs, as (level, message, extra)."""
    captured: list[tuple[str, str, dict[str, Any]]] = []
    sink_id = _loguru_logger.add(
        lambda m: captured.append(
            (m.record["level"].name, m.record["message"], dict(m.record["extra"]))
        ),
        level="DEBUG",
        filter=lambda record: record["extra"].get("component") == "jobs.synthesis",
    )
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


# --- the window is not lost -----------------------------------------------------------


@pytest.mark.asyncio
async def test_unparseable_output_leaves_the_marker_and_writes_nothing() -> None:
    backend = _ScriptedBackend([(_CUT_OFF, _MAX_TOKENS, 0.02)])
    store, repo, consolidations = _MemoryStore(), _Repo(), []

    with pytest.raises(ExtractionOutputError):
        await _handler(backend, store, repo, consolidations=consolidations).handle(
            _payload(), _Context(attempt=1)
        )

    assert repo.advanced == [], "an unread window was marked synthesised"
    assert store.merges == []
    assert consolidations == []


@pytest.mark.asyncio
async def test_a_later_successful_try_writes_its_facts_once_and_advances() -> None:
    backend = _ScriptedBackend([(_CUT_OFF, _MAX_TOKENS, 0.02), (_ONE_FACT, 80, 0.01)])
    store, repo, consolidations = _MemoryStore(), _Repo(), []
    handler = _handler(backend, store, repo, consolidations=consolidations)

    with pytest.raises(ExtractionOutputError):
        await handler.handle(_payload(), _Context(attempt=1))
    await handler.handle(_payload(), _Context(attempt=2))

    assert [m.concept_name for m in store.merges] == ["nurse"]
    assert repo.advanced == [3]
    assert consolidations == ["u1"]


@pytest.mark.asyncio
async def test_an_empty_valid_answer_advances_the_marker_as_before() -> None:
    backend = _ScriptedBackend([(_EMPTY, 12, 0.001)])
    store, repo = _MemoryStore(), _Repo()

    await _handler(backend, store, repo).handle(_payload(), _Context(attempt=1))

    assert repo.advanced == [3]
    assert store.merges == []


# --- the retry is bounded -------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_the_last_attempt_the_marker_advances_with_one_warning(
    warnings: list[tuple[str, str, dict[str, Any]]],
) -> None:
    backend = _ScriptedBackend([("not json at all", 40, 0.01)])
    store, repo = _MemoryStore(), _Repo()

    await _handler(backend, store, repo).handle(_payload(), _Context(attempt=3))

    assert repo.advanced == [3], "a poisoned window must not block synthesis for ever"
    assert store.merges == []
    loud = [w for w in warnings if w[0] == "WARNING"]
    assert len(loud) == 1, loud
    _level, message, extra = loud[0]
    assert extra["interaction_id"] == "conv-1"
    assert (extra["window_from"], extra["window_to"]) == (0, 3)
    assert extra["attempt"] == 3
    assert extra["failure"] == "unparseable"
    assert _TRANSCRIPT_WORD not in message
    assert all(_TRANSCRIPT_WORD not in str(v) for v in extra.values())


@pytest.mark.asyncio
async def test_before_the_last_attempt_nothing_is_logged_at_warning(
    warnings: list[tuple[str, str, dict[str, Any]]],
) -> None:
    backend = _ScriptedBackend([("not json at all", 40, 0.01)])

    with pytest.raises(ExtractionOutputError):
        await _handler(backend, _MemoryStore(), _Repo()).handle(_payload(), _Context(attempt=2))

    assert [w for w in warnings if w[0] == "WARNING"] == []


class _Queue:
    """The A0 queue's lifecycle writes, recorded (the executor's only collaborator)."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def mark_running(self, *, job_id: str, worker_id: str) -> bool:
        return True

    def complete(self, *, job_id: str, worker_id: str) -> bool:
        self.events.append("complete")
        return True

    def retry(self, *, job_id: str, worker_id: str, error: str, scheduled_at: object) -> bool:
        assert _TRANSCRIPT_WORD not in error
        self.events.append("retry")
        return True

    def mark_dead(self, *, job_id: str, worker_id: str, error: str) -> bool:
        self.events.append("dead")
        return True

    def mark_failed(self, *, job_id: str, worker_id: str, error: str) -> bool:
        self.events.append("failed")
        return True

    def heartbeat(self, *, job_id: str, worker_id: str, lease_seconds: int) -> bool:
        return True


def _record(attempt: int, max_attempts: int) -> JobRecord:
    now = datetime.now(UTC)
    return JobRecord(
        id="job-1",
        type=SYNTHESIS_JOB_TYPE,
        owner_id="u1",
        payload=_payload().model_dump(),
        idempotency_key=synthesis_idempotency_key(_payload()),
        state=JobState.CLAIMED,
        priority=0,
        attempt=attempt,
        max_attempts=max_attempts,
        scheduled_at=now,
        created_at=now,
        lease_expires_at=None,
        locked_by="w1",
        last_error=None,
    )


@pytest.mark.asyncio
async def test_the_registered_retry_policy_bounds_the_retries_of_a_poisoned_window() -> None:
    """The bound is A0's own retry: the executor re-queues the job with backoff while the
    handler raises, and the handler stops raising on the attempt the registered
    ``RetryPolicy`` would dead-letter. So the job completes, never dead-letters, and the
    marker moves on exactly once, after ``max_attempts`` model calls."""
    registry = JobRegistry()
    store, repo = _MemoryStore(), _Repo()
    max_attempts = 3
    backend = _ScriptedBackend([("not json at all", 40, 0.01)] * max_attempts)
    register_synthesis_handler(registry, runner=_runner(backend, store), repository=repo)
    assert registry.get(SYNTHESIS_JOB_TYPE).retry.max_attempts == max_attempts
    queue = _Queue()
    executor = JobExecutor(
        queue=queue,  # type: ignore[arg-type]
        registry=registry,
        rls_engine=MagicMock(),  # the fake repo ignores the connection
        worker_id="w1",
    )

    outcomes = []
    advanced_after = []
    for attempt in range(1, max_attempts + 1):
        outcomes.append(await executor.execute(_record(attempt, max_attempts)))
        advanced_after.append(list(repo.advanced))

    assert outcomes == [JobState.QUEUED, JobState.QUEUED, JobState.SUCCEEDED]
    assert queue.events == ["retry", "retry", "complete"]
    assert advanced_after == [[], [], [3]]
    assert backend.calls == max_attempts
    assert store.merges == []


# --- money: one window, one charge ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_user_is_charged_at_most_once_for_the_window() -> None:
    """One run per window is charged: the one that closes it. The runs that left the
    window for retry are not billed, so the ledger holds the closing run's cost."""
    backend = _ScriptedBackend(
        [(_CUT_OFF, _MAX_TOKENS, 0.02), ("still not json", 40, 0.03), (_ONE_FACT, 80, 0.01)]
    )
    store, repo, policy = _MemoryStore(), _Repo(), _OnConflictPolicy()
    handler = _handler(backend, store, repo, policy=policy)

    for attempt in (1, 2):
        with pytest.raises(ExtractionOutputError):
            await handler.handle(_payload(), _Context(attempt=attempt))
    await handler.handle(_payload(), _Context(attempt=3))

    assert [a["billing_key"] for a in policy.attempts] == [synthesis_idempotency_key(_payload())]
    assert len(policy.ledger) == 1, "the window was charged more than once"
    (charged,) = policy.ledger.values()
    assert charged["cost_cents"] == pytest.approx(1.0), "not the closing run's cost"
    assert charged["reason"].startswith("synthesis:")
    assert repo.advanced == [3]


@pytest.mark.asyncio
async def test_a_window_given_up_on_is_charged_for_the_give_up_run_only() -> None:
    """Three unreadable runs: the first two leave the window for retry and are not billed,
    the third closes it (gives up) and is the one charge."""
    backend = _ScriptedBackend(
        [(_CUT_OFF, _MAX_TOKENS, 0.02), ("still not json", 40, 0.03), ("nor this", 40, 0.04)]
    )
    store, repo, policy = _MemoryStore(), _Repo(), _OnConflictPolicy()
    handler = _handler(backend, store, repo, policy=policy)

    for attempt in (1, 2):
        with pytest.raises(ExtractionOutputError):
            await handler.handle(_payload(), _Context(attempt=attempt))
    assert policy.attempts == []
    await handler.handle(_payload(), _Context(attempt=3))

    assert list(policy.ledger) == [synthesis_idempotency_key(_payload())]
    (charged,) = policy.ledger.values()
    assert charged["cost_cents"] == pytest.approx(4.0)
    assert repo.advanced == [3]
    assert store.merges == []


@pytest.mark.asyncio
async def test_every_run_counts_on_the_free_model_meter_billed_or_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run left for retry is not billed, but it was a real request and spends the same
    account-wide free-model cap: two retried runs and the closing run count three times."""
    served: list[tuple[str, str]] = []

    class _Counter:
        @classmethod
        def from_env(cls, _engine: object) -> _Counter:
            return cls()

        def record_served(self, *, provider: str, model: str) -> None:
            served.append((provider, model))

    monkeypatch.setattr("persona_api.services.background_billing.FreeModelDailyCounter", _Counter)
    backend = _ScriptedBackend(
        [(_CUT_OFF, _MAX_TOKENS, 0.02), ("still not json", 40, 0.03), (_ONE_FACT, 80, 0.01)]
    )
    store, repo, policy = _MemoryStore(), _Repo(), _OnConflictPolicy()
    handler = _handler(backend, store, repo, policy=policy)

    for attempt in (1, 2):
        with pytest.raises(ExtractionOutputError):
            await handler.handle(_payload(), _Context(attempt=attempt))
    assert len(served) == 2
    await handler.handle(_payload(), _Context(attempt=3))

    assert len(served) == 3
    assert len(policy.ledger) == 1


@pytest.mark.asyncio
async def test_the_spend_row_says_what_went_wrong_and_whether_the_run_was_billed() -> None:
    """The visibility row of a run: a retried run names its failure and says it was not
    billed; the give-up run names its failure; a readable run carries neither."""
    backend = _ScriptedBackend(
        [(_CUT_OFF, _MAX_TOKENS, 0.02), ("still not json", 40, 0.03), ("nor this", 40, 0.04)]
    )
    handler = _handler(backend, _MemoryStore(), _Repo(), policy=_OnConflictPolicy())
    first, last = _Context(attempt=1), _Context(attempt=3)

    with pytest.raises(ExtractionOutputError):
        await handler.handle(_payload(), first)
    with pytest.raises(ExtractionOutputError):
        await handler.handle(_payload(), _Context(attempt=2))
    await handler.handle(_payload(), last)

    (retried,), (gave_up,) = first.meters, last.meters
    assert retried is not None
    assert gave_up is not None
    assert retried["extraction"] == "cut_off"
    assert retried["billed"] == "no, left for retry"
    assert gave_up["extraction"] == "unparseable"
    assert "billed" not in gave_up

    readable = _Context(attempt=1)
    await _handler(_ScriptedBackend([(_ONE_FACT, 80, 0.01)]), _MemoryStore(), _Repo()).handle(
        _payload(), readable
    )
    (detail,) = readable.meters
    assert detail is not None
    assert "extraction" not in detail
    assert "billed" not in detail


class _GrowingRepo(_Repo):
    """The marker store over a conversation that gets another turn between two jobs."""

    def __init__(self) -> None:
        super().__init__()
        self.transcript: tuple[tuple[str, str], ...] = (
            ("user", "I'm a nurse"),
            ("assistant", "ok"),
            ("user", "I work nights"),
        )

    def read(
        self, conn: object, *, owner_id: str, payload: SynthesisJobPayload
    ) -> InteractionData | None:
        return InteractionData(
            synthesised_up_to=self.up_to, messages=self.transcript, compacted_summary=""
        )


def _payload_at(high_water_mark: int) -> SynthesisJobPayload:
    return SynthesisJobPayload(
        interaction_kind="conversation",
        interaction_id="conv-1",
        persona_id="p1",
        high_water_mark=high_water_mark,
    )


@pytest.mark.asyncio
async def test_a_later_turns_job_does_not_charge_the_unread_window_again() -> None:
    """Job A (3 messages) is cut off on attempt 1 and left for retry. The user finishes
    another turn and job B (5 messages) runs before A's retry. B reads messages 0..5,
    including A's window, so the window must not also stay charged from A's failed run."""
    backend = _ScriptedBackend([(_CUT_OFF, _MAX_TOKENS, 0.02), (_ONE_FACT, 80, 0.01)])
    store, repo, policy = _MemoryStore(), _GrowingRepo(), _OnConflictPolicy()
    handler = _handler(backend, store, repo, policy=policy)

    with pytest.raises(ExtractionOutputError):
        await handler.handle(_payload_at(3), _Context(attempt=1))
    repo.transcript = (*repo.transcript, ("user", "next turn"), ("assistant", "sure"))
    await handler.handle(_payload_at(5), _Context(attempt=1, turn=5))
    await handler.handle(_payload_at(3), _Context(attempt=2))  # A's retry: nothing left

    assert repo.advanced == [5]
    assert len(store.merges) == 1
    assert list(policy.ledger) == [synthesis_idempotency_key(_payload_at(5))], (
        "messages 0..3 were charged in job A's failed run and again inside job B's run"
    )
