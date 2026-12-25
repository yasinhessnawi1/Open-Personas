"""Memory waits for the next month once background work used its share, and is not lost (R9-094).

One held job per chat, however many turns follow. It reads the chat in pieces of 20 messages,
each with a charge of its own. Real jobs on the community engine, except the claim (raw Postgres
SQL) and the chat itself, which is a list here.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from _community_ids import ids_by_default
from persona.backends.errors import (
    AllModelsFailedError,
    BackendTimeoutError,
    DegenerateCompletionError,
    EmptyCompletionError,
    ProviderError,
)
from persona.backends.multi_model import provider_failure
from persona.jobs import JobRegistry, JobState, SynthesisJobPayload, synthesis_idempotency_key
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.engine import aware_utc
from persona_api.db.models import jobs as jobs_t
from persona_api.db.models import jobs_archive as jobs_archive_t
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
from persona_api.jobs.held import UNCLEAR_ROUNDS
from persona_api.jobs.queue import HELD_PRIORITY, JobQueue, JobRecord
from persona_api.services.llm_usage_collector import UsageCollectingBackend
from sqlalchemy import delete, insert, select, update

from .test_synthesis_handler import _BillingBackend, _ModelCallingRunner, _RecordingPolicy

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.backends.types import ChatResponse
    from sqlalchemy import Engine

_OWNER = "user_memory"
_PERSONA = "persona_memory"
_NEXT_MONTH = datetime(2999, 2, 1, 5, tzinfo=UTC)


class _Model(_BillingBackend):
    """The provider, which can fail."""

    def __init__(self) -> None:
        self.fails: Exception | None = None
        self.answers = 0  # how many more it gives before it fails

    async def chat(self, messages: object, **kw: object) -> ChatResponse:
        self.answers -= 1
        if self.fails is not None and self.answers < 0:
            raise self.fails
        return await super().chat(messages, **kw)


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
        self.unwritten = 1
        self.asked = 0

    async def run(self, owner_id: str, persona_id: str) -> Any:  # noqa: ANN401, ARG002
        self.ran += 1
        windows, failures = self.unwritten, []
        for _ in range(windows):
            self.asked += 1
            try:
                await self._model.chat([])  # type: ignore[attr-defined]
                self.unwritten -= 1
            except ProviderError as exc:  # as the engine does: skipped and reported
                failures.append(SimpleNamespace(provider_failure=provider_failure(exc)))
        return SimpleNamespace(
            windows_formed=windows,
            gists_written=windows - len(failures),
            candidates_emitted=0,
            chunks_considered=1,
            windows_deferred_open=0,
            skipped=failures,
        )


class _Memory:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.queue = JobQueue(engine)
        self.chat = _Chat()
        self.ledger = _RecordingPolicy()
        self.over = True
        self.lifted_after: int | None = None  # how often it is asked before that
        self.model = _Model()
        self.asked = 0
        model = UsageCollectingBackend(self.model)  # type: ignore[arg-type]
        self.summaries = _Summaries(model)
        self.refreshed = 0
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
        register_episodic_consolidation_handler(
            registry, engine=self.summaries, core_refresher=self._refresh, **wiring
        )
        self._executor = JobExecutor(
            queue=self.queue, registry=registry, rls_engine=engine, worker_id="w1"
        )

    async def _refresh(self, owner_id: str, persona_id: str) -> None:  # noqa: ARG002
        self.refreshed += 1

    def _held_until(self, owner_id: str, work_id: str) -> datetime | None:
        assert (owner_id, work_id) in {(_OWNER, "c1"), (_OWNER, _PERSONA)}
        self.asked += 1
        if self.lifted_after is not None and self.asked > self.lifted_after:
            self.over = False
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


def _come_due(memory: _Memory) -> None:
    with memory.engine.begin() as conn:
        conn.execute(update(jobs_t).values(scheduled_at=datetime.now(UTC)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "read_before"),
    [(BackendTimeoutError("down"), 0), (AllModelsFailedError("all down"), 1)],
)
async def test_an_outage_of_hours_loses_nothing_and_charges_each_piece_once(
    memory: _Memory, error: Exception, read_before: int
) -> None:
    for _ in range(30):
        memory.turn()
        await memory.work()
    _come_due(memory)

    memory.model.fails, memory.model.answers = error, read_before
    for _ in range(UNCLEAR_ROUNDS + 2):  # an outage is waited for without end
        assert (await memory.work())[-1] is JobState.QUEUED
        (held,) = memory.waiting()
        assert (held.priority, held.attempt) == (HELD_PRIORITY, 0)
        assert held.scheduled_at > datetime.now(UTC) + timedelta(minutes=55)
        _come_due(memory)
    memory.model.fails = None
    await memory.work()

    assert memory.chat.read_up_to == 60
    assert memory.charged() == [f"synthesis:held:c1:{at}" for at in (0, 20, 40)]


async def _month_of_chat(memory: _Memory) -> None:
    memory.chat.messages += [("user", "x"), ("assistant", "y")] * 29
    memory.turn()
    await memory.work()
    _come_due(memory)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ProviderError("flagged by the content filter", context={"status_code": "400"}),
        ProviderError("maximum context length", context={"status_code": "400"}),
        EmptyCompletionError("nothing"),
        DegenerateCompletionError("the the the"),
    ],
    ids=["filter", "too long", "empty", "repetition"],
)
async def test_a_piece_the_model_refuses_is_closed_and_the_next_ones_are_read(
    memory: _Memory, error: Exception
) -> None:
    await _month_of_chat(memory)
    memory.model.fails, memory.model.answers = error, 1  # the second piece
    for _ in range(2):
        assert (await memory.work())[-1] is JobState.QUEUED
        assert memory.chat.read_up_to == 20
        assert memory.waiting()[0].scheduled_at < datetime.now(UTC) + timedelta(minutes=55)
        _come_due(memory)
    # The last of the three tries. The piece after it is read by the same worker.
    asked = memory.model.answers
    real_advance = memory.chat.advance

    def _advance(*args: object, **kw: Any) -> None:  # noqa: ANN401
        memory.model.fails = None
        real_advance(*args, **kw)

    memory.chat.advance = _advance  # type: ignore[method-assign]
    assert await memory.work() == [JobState.SUCCEEDED] * 2

    assert asked - memory.model.answers == 2
    assert memory.chat.read_up_to == 60
    assert memory.charged() == ["synthesis:held:c1:0", "synthesis:held:c1:40"]


@pytest.mark.asyncio
async def test_an_unclear_failure_is_waited_for_a_day_and_then_closed(memory: _Memory) -> None:
    memory.turn()
    await memory.work()
    memory.model.fails = ProviderError("something broke")
    for _ in range(UNCLEAR_ROUNDS):
        _come_due(memory)
        assert await memory.work() == [JobState.QUEUED]
        assert memory.waiting()[0].attempt == 0
        assert memory.chat.read_up_to == 0
    _come_due(memory)

    assert await memory.work() == [JobState.SUCCEEDED]
    assert (memory.chat.read_up_to, memory.charged()) == (2, [])


@pytest.mark.asyncio
async def test_an_outage_ends_a_job_that_never_waited_as_before(memory: _Memory) -> None:
    memory.over = False
    memory.model.fails = ProviderError("down")
    memory.turn()
    for _ in range(3):
        ended = await memory.work()
        _come_due(memory)
    assert ended == [JobState.DEAD]


@pytest.mark.asyncio
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("over", [False, True])
async def test_what_a_dead_job_left_unread_is_read_in_pieces(
    memory: _Memory, archived: bool, over: bool
) -> None:
    """The cleaner moves a dead job to the archive after a day. The chat is still unread."""
    for _ in range(30):
        memory.turn()
        await memory.work()
    with memory.engine.begin() as conn:
        conn.execute(update(jobs_t).where(jobs_t.c.priority == HELD_PRIORITY).values(state="dead"))
        if archived:
            row = conn.execute(select(jobs_t).where(jobs_t.c.state == "dead")).mappings().one()
            kept = {name: row[name] for name in jobs_archive_t.c.keys() if name in row}  # noqa: SIM118
            conn.execute(insert(jobs_archive_t).values(**kept, archived_at=datetime.now(UTC)))
            conn.execute(delete(jobs_t).where(jobs_t.c.id == row["id"]))
    memory.over = over

    memory.turn()
    await memory.work()
    await memory.work(_NEXT_MONTH)

    assert memory.chat.read_up_to == 62
    assert memory.charged() == ["synthesis:held:c1:0:retry:1"] + [
        f"synthesis:held:c1:{at}" for at in (20, 40, 60)
    ]


@pytest.mark.asyncio
async def test_the_summaries_wait_out_an_outage(memory: _Memory) -> None:
    memory.idle("1")
    await memory.work()
    _come_due(memory)
    memory.model.fails = BackendTimeoutError("down")
    for _ in range(4):
        assert await memory.work() == [JobState.QUEUED]
        _come_due(memory)
    assert memory.charged() == []
    memory.model.fails = None

    assert await memory.work() == [JobState.SUCCEEDED]
    assert len(memory.charged()) == 1


@pytest.mark.asyncio
async def test_summaries_an_outage_cut_short_are_finished_and_charged_once(
    memory: _Memory,
) -> None:
    memory.summaries.unwritten = 3
    memory.idle("1")
    await memory.work()
    _come_due(memory)
    with memory.engine.begin() as conn:  # SQLite keeps whole seconds, and this one is weeks old
        conn.execute(update(jobs_t).values(created_at=datetime.now(UTC) - timedelta(days=9)))
    memory.model.fails, memory.model.answers = BackendTimeoutError("down"), 1
    assert await memory.work() == [JobState.SUCCEEDED]  # one of three
    (rest,) = memory.waiting()
    assert rest.priority == HELD_PRIORITY
    assert rest.scheduled_at > datetime.now(UTC) + timedelta(minutes=55)
    memory.idle("2")  # new activity meanwhile adds no pass beside it
    await memory.work()
    assert len(memory.waiting()) == 1

    _come_due(memory)
    assert await memory.work() == [JobState.QUEUED]
    memory.model.answers = 1  # and cut short once more
    _come_due(memory)
    assert await memory.work() == [JobState.SUCCEEDED]
    memory.model.fails = None
    _come_due(memory)
    assert await memory.work() == [JobState.SUCCEEDED]

    assert (memory.summaries.unwritten, memory.waiting()) == (0, [])
    assert memory.summaries.asked == 3 + 2 + 2 + 1  # the written one is not asked for again
    assert len(set(memory.charged())) == len(memory.charged()) == 3
    assert memory.refreshed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "rounds"),
    [
        (ProviderError("flagged", context={"status_code": "400"}), 0),
        (ProviderError("something broke"), UNCLEAR_ROUNDS),
    ],
    ids=["refused", "unclear"],
)
async def test_a_summary_that_cannot_be_written_ends_the_wait(
    memory: _Memory, error: Exception, rounds: int
) -> None:
    memory.idle("1")
    await memory.work()
    memory.model.fails = error
    for _ in range(rounds):
        _come_due(memory)
        assert await memory.work() == [JobState.QUEUED]
    _come_due(memory)
    assert await memory.work() == [JobState.SUCCEEDED]
    assert (memory.waiting(), memory.charged()) == ([], [])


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
@pytest.mark.parametrize("kind", ["a chat", "the summaries"])
async def test_a_limit_lifted_while_a_job_was_being_held_does_not_leave_it_waiting(
    memory: _Memory, kind: str
) -> None:
    """The release has passed by then. The job would wait for the month, and every later one of
    the same chat or persona behind it."""
    memory.lifted_after = 1
    if kind == "a chat":
        memory.turn()
    else:
        memory.idle("1")

    assert await memory.work() == [JobState.SUCCEEDED] * 2  # the job, then the one it held

    assert memory.asked == 2
    assert len(memory.charged()) == 1
    assert memory.waiting() == []


@pytest.mark.asyncio
async def test_one_pass_per_persona_waits_to_write_the_summaries(memory: _Memory) -> None:
    for bucket in ("1", "2", "3"):
        memory.idle(bucket)
        await memory.work()

    (held,) = memory.waiting()
    assert (held.priority, held.scheduled_at) == (HELD_PRIORITY, _NEXT_MONTH)
    # Once before it was held and once after; the later passes found one waiting.
    assert (memory.summaries.ran, memory.asked) == (0, 2)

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
