"""Memory waits for the next month once background work used its share, and is not lost (R9-094).

One held job per chat, however many turns follow. It reads the chat in pieces of 20 messages,
each with a charge of its own. Real jobs on the community engine, except the claim (raw Postgres
SQL) and the chat itself, which is a list here.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from _community_ids import ids_by_default
from persona.jobs import JobRegistry, JobState, SynthesisJobPayload, synthesis_idempotency_key
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.engine import aware_utc
from persona_api.db.models import jobs as jobs_t
from persona_api.db.models import personas as personas_t
from persona_api.jobs.executor import JobExecutor
from persona_api.jobs.handlers.episodic_consolidation import (
    EPISODIC_CONSOLIDATION_JOB_TYPE,
    EpisodicConsolidationJobPayload,
    register_episodic_consolidation_handler,
)
from persona_api.jobs.handlers.synthesis import (
    SYNTHESIS_JOB_TYPE,
    InteractionData,
    register_synthesis_handler,
)
from persona_api.jobs.queue import HELD_PRIORITY, JobQueue, JobRecord
from persona_api.services.llm_usage_collector import UsageCollectingBackend
from sqlalchemy import insert, select, update

from .test_synthesis_handler import _BillingBackend, _ModelCallingRunner, _RecordingPolicy

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_OWNER = "user_memory"
_PERSONA = "persona_memory"
_NEXT_MONTH = datetime(2999, 2, 1, 5, tzinfo=UTC)


class _Chat:
    """The conversation and how far it was read."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []
        self.read_up_to = 0

    def read(self, *_: object, **__: object) -> InteractionData:
        return InteractionData(
            synthesised_up_to=self.read_up_to,
            messages=tuple(self.messages),
            compacted_summary="",
        )

    def exists(self, *_: object, **__: object) -> bool:
        return True

    def advance(self, *_: object, high_water_mark: int, **__: object) -> None:
        self.read_up_to = high_water_mark


class _Summaries:
    """The engine that writes a persona's summaries."""

    def __init__(self, model: object) -> None:
        self._model = model
        self.ran = 0

    async def run(self, owner_id: str, persona_id: str) -> Any:  # noqa: ANN401, ARG002
        from types import SimpleNamespace

        self.ran += 1
        await self._model.chat([])  # type: ignore[attr-defined]
        return SimpleNamespace(
            windows_formed=1,
            gists_written=1,
            candidates_emitted=0,
            chunks_considered=1,
            windows_deferred_open=0,
            skipped=[],
        )


class _Memory:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.queue = JobQueue(engine)
        self.chat = _Chat()
        self.ledger = _RecordingPolicy()
        self.over = True
        self.asked = 0
        model = UsageCollectingBackend(_BillingBackend())  # type: ignore[arg-type]
        self.summaries = _Summaries(model)
        registry = JobRegistry()
        wiring: dict[str, Any] = {
            "credits_policy": self.ledger,
            "rls_engine": engine,
            "queue": self.queue,
            "held_until": self._held_until,
        }
        register_synthesis_handler(
            registry,
            runner=_ModelCallingRunner(model),  # type: ignore[arg-type]
            repository=self.chat,  # type: ignore[arg-type]
            **wiring,
        )
        register_episodic_consolidation_handler(registry, engine=self.summaries, **wiring)
        self._executor = JobExecutor(
            queue=self.queue, registry=registry, rls_engine=engine, worker_id="w1"
        )

    def _held_until(self, owner_id: str, work_id: str) -> datetime | None:
        assert (owner_id, work_id) in {(_OWNER, "c1"), (_OWNER, _PERSONA)}
        self.asked += 1
        return _NEXT_MONTH if self.over else None

    def turn(self) -> None:
        """One question and its answer, and the job every turn queues."""
        self.chat.messages += [("user", "I moved"), ("assistant", "Where to?")]
        payload = SynthesisJobPayload(
            interaction_kind="conversation",
            interaction_id="c1",
            persona_id=_PERSONA,
            high_water_mark=len(self.chat.messages),
        )
        self.queue.enqueue(
            type=SYNTHESIS_JOB_TYPE,
            owner_id=_OWNER,
            payload=payload.model_dump(),
            idempotency_key=synthesis_idempotency_key(payload),
        )

    def idle(self, bucket: str) -> None:
        """The job that summarises, one per persona and hour."""
        self.queue.enqueue(
            type=EPISODIC_CONSOLIDATION_JOB_TYPE,
            owner_id=_OWNER,
            payload=EpisodicConsolidationJobPayload(
                persona_id=_PERSONA, watermark_bucket=bucket
            ).model_dump(),
            idempotency_key=f"episodic_consolidation:{_PERSONA}:{bucket}",
        )

    async def work(self, until: datetime | None = None) -> list[JobState]:
        """A worker runs every job that is due by ``until``, once each; how each one ended."""
        ended: dict[str, JobState] = {}
        while True:
            due = until or datetime.now(UTC) + timedelta(seconds=1)
            job = next(
                (j for j in self.waiting() if j.id not in ended and j.scheduled_at <= due), None
            )
            if job is None:
                return list(ended.values())
            claimed = {"state": "claimed", "locked_by": "w1", "attempt": job.attempt + 1}
            with self.engine.begin() as conn:
                conn.execute(update(jobs_t).where(jobs_t.c.id == job.id).values(**claimed))
            ended[job.id] = await self._executor.execute(
                JobRecord.model_validate({**job.model_dump(), **claimed})
            )

    def waiting(self) -> list[JobRecord]:
        query = select(jobs_t).where(jobs_t.c.state == "queued").order_by(jobs_t.c.created_at)
        with self.engine.begin() as conn:
            rows = [dict(row) for row in conn.execute(query).mappings()]
        return [
            JobRecord.model_validate({**row, "scheduled_at": aware_utc(row["scheduled_at"])})
            for row in rows
        ]

    def charged(self) -> list[str]:
        return [charge["billing_key"] for charge in self.ledger.charges]


@pytest.fixture
def memory(tmp_path: Path) -> Iterator[_Memory]:
    engine = make_community_engine(tmp_path / "memory.db")
    create_community_schema(engine)
    ids_by_default(engine, "jobs")
    ensure_owner(engine, owner_id=_OWNER, email="m@example.com")
    with engine.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    yield _Memory(engine)
    engine.dispose()


@pytest.mark.asyncio
async def test_thirty_turns_leave_one_job_that_reads_them_in_three_pieces(memory: _Memory) -> None:
    for _ in range(30):
        memory.turn()
        await memory.work()

    (held,) = memory.waiting()
    assert (held.priority, held.scheduled_at) == (HELD_PRIORITY, _NEXT_MONTH)
    assert held.idempotency_key == "synthesis:held:c1:0"
    SynthesisJobPayload.model_validate(held.payload)  # a release without this can read it too
    assert (memory.charged(), memory.chat.read_up_to) == ([], 0)

    assert await memory.work(_NEXT_MONTH) == [JobState.SUCCEEDED] * 3  # nobody asked again

    assert memory.chat.read_up_to == 60
    assert memory.charged() == [f"synthesis:held:c1:{at}" for at in (0, 20, 40)]
    assert memory.waiting() == []


@pytest.mark.asyncio
async def test_what_was_read_already_is_not_read_again(memory: _Memory) -> None:
    memory.over = False
    memory.turn()
    await memory.work()
    assert memory.charged() == ["synthesis:conversation:c1:2"]

    memory.over = True
    memory.chat.read_up_to = 4  # another job got further than this turn
    memory.chat.messages += [("user", "x"), ("assistant", "y")]
    memory.queue.enqueue(
        type=SYNTHESIS_JOB_TYPE,
        owner_id=_OWNER,
        payload={
            "interaction_kind": "conversation",
            "interaction_id": "c1",
            "persona_id": _PERSONA,
            "high_water_mark": 4,
        },
        idempotency_key="synthesis:conversation:c1:4",
    )
    await memory.work()
    assert memory.waiting() == []


@pytest.mark.asyncio
async def test_a_turn_during_the_catch_up_waits_a_minute_and_is_read(memory: _Memory) -> None:
    """The piece in work may have looked at the chat before the turn was there."""
    memory.turn()
    await memory.work()
    (held,) = memory.waiting()
    with memory.engine.begin() as conn:
        conn.execute(update(jobs_t).where(jobs_t.c.id == held.id).values(state="running"))
    memory.turn()

    assert await memory.work() == [JobState.QUEUED]
    (turn,) = memory.waiting()
    assert (turn.priority, turn.attempt) == (0, 0)
    assert turn.scheduled_at <= datetime.now(UTC) + timedelta(minutes=1)


@pytest.mark.asyncio
async def test_a_chat_that_never_waited_is_read_at_once_and_whole(memory: _Memory) -> None:
    memory.over = False
    memory.chat.messages += [("user", "x")] * 58
    memory.turn()
    await memory.work()

    assert memory.chat.read_up_to == 60
    assert memory.charged() == ["synthesis:conversation:c1:60"]


@pytest.mark.asyncio
async def test_one_pass_per_persona_waits_to_write_the_summaries(memory: _Memory) -> None:
    for bucket in ("1", "2", "3"):
        memory.idle(bucket)
        await memory.work()

    (held,) = memory.waiting()
    assert (held.priority, held.scheduled_at) == (HELD_PRIORITY, _NEXT_MONTH)
    assert (memory.summaries.ran, memory.asked) == (0, 1)

    assert await memory.work(_NEXT_MONTH) == [JobState.SUCCEEDED]
    assert memory.summaries.ran == 1
    assert memory.charged() == [f"episodic_consolidation:held:{_PERSONA}:2999-02-01"]


@pytest.mark.asyncio
async def test_work_that_waits_a_second_time_in_a_month_is_queued_again(memory: _Memory) -> None:
    """After an upgrade it ran, and the new limit is reached too: the used key absorbs nothing."""
    memory.idle("1")
    await memory.work()
    await memory.work(_NEXT_MONTH)
    memory.idle("2")
    await memory.work()

    (held,) = memory.waiting()
    assert held.idempotency_key.endswith(":2999-02-01:retry:1")
