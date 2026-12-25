"""A task agreed without a time runs, once, right after the yes (R9-425).

"Run it once" is the moment the question was asked, and a schedule looks for its next fire
strictly after it was made. So the confirmed task got a schedule with no fire at all: the person
read "Done. I've set that up", and nothing ever ran. Replayed here from the judge's reading of the
message to the job the scheduler queues, with the real event, service, stores (on SQLite) and
tick. The model's reading is a stand-in, and so are the two Postgres-only parts, the leader lock
and the job queue. ``test_task_recurrence_live.py`` runs the same case on Postgres to its end.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.types import ChatResponse, TokenUsage
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.jobs.queue import JobQueue
from persona_api.schedules.store import ScheduleStore
from persona_api.schedules.tick import SchedulerTick
from persona_api.services.origination_adapters import ScheduleCreatorAdapter, TaskCreatorAdapter
from persona_api.services.origination_service import OriginationService, OriginationStatus
from persona_api.tasks.store import TaskStore
from persona_runtime.task_origination import ModelStandingIntentJudge, build_task_originated_event
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.schedules import Schedule
    from sqlalchemy import Engine

_OWNER = "user_once"
_PERSONA = "astrid"


class _Reading:
    """The model's reading of the message, as the JSON it answers with."""

    provider_name = "openrouter"
    model_name = "vendor/small"
    supports_native_tools = False
    supports_vision = False

    def __init__(self, when: str) -> None:
        self._content = f'{{"verdict": "standing", "goal": "check the portal"{when}}}'

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:  # noqa: ANN401, ARG002
        return ChatResponse(
            content=self._content,
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=1.0,
        )


class _Notifier:
    async def notify(self, account: object, **_kwargs: object) -> None:
        msg = f"the task was not created: {account}"
        raise AssertionError(msg)


class _Leader:
    """This worker leads; the lock that decides it exists on Postgres only."""

    def try_become_leader(self) -> bool:
        return True


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "once.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="once@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: Astrid"))
    yield eng
    eng.dispose()


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The jobs the tick queues, as (type, task id): the real insert is Postgres only."""
    jobs: list[tuple[str, str]] = []

    def _enqueue(self: JobQueue, **job: Any) -> None:  # noqa: ANN401, ARG001
        jobs.append((job["type"], job["payload"]["task_id"]))

    monkeypatch.setattr(JobQueue, "enqueue", _enqueue)
    return jobs


async def _agree(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, when: str, *, asked: datetime
) -> tuple[str, Schedule]:
    """Judge the message at ``asked`` and say yes now; the task's id and its stored schedule."""
    monkeypatch.setattr(ModelStandingIntentJudge, "_now", staticmethod(lambda: asked))
    judgment = await ModelStandingIntentJudge(backend=_Reading(when)).judge(
        "keep an eye on the portal", language="en"
    )
    assert judgment.draft is not None
    event = build_task_originated_event(
        draft=judgment.draft,
        owner_id=_OWNER,
        persona_id=_PERSONA,
        persona_name="Astrid",
        conversation_id="conv-1",
        assistant_message_id="msg-1",
    )
    service = OriginationService(
        tasks=TaskCreatorAdapter(TaskStore(engine)),
        schedules=ScheduleCreatorAdapter(ScheduleStore(engine)),
        notifier=_Notifier(),
    )
    outcome = await service.originate(event.data)
    assert outcome.status is OriginationStatus.CREATED
    assert outcome.task is not None
    assert outcome.task.schedule_id is not None
    return outcome.task_id, ScheduleStore(engine).get(_OWNER, outcome.task.schedule_id)


def _minutes_ago(minutes: int) -> datetime:
    return datetime.now(UTC) - timedelta(minutes=minutes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["no time was named", "a cadence that cannot be held", "a time that passed meanwhile"]
)
async def test_the_next_tick_queues_exactly_one_run(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    queued: list[tuple[str, str]],
    case: str,
) -> None:
    when = {
        "no time was named": "",
        "a cadence that cannot be held": ', "recurrence_rrule": "FREQ=MINUTELY;INTERVAL=45"',
        "a time that passed meanwhile": f', "one_time_at": "{_minutes_ago(1).isoformat()}"',
    }[case]

    task_id, schedule = await _agree(engine, monkeypatch, when, asked=_minutes_ago(3))

    assert schedule.next_fire_at is not None, "nothing would ever pick this schedule up"
    tick = SchedulerTick(dispatch_engine=engine, rls_engine=engine, leader=_Leader())  # type: ignore[arg-type]
    yes = datetime.now(UTC)
    ticks = [tick.run_once(now=yes + timedelta(seconds=s)) for s in (30, 60, 90)]
    assert ticks == [1, 0, 0]
    assert queued == [("task_scheduled_fire", task_id)]


@pytest.mark.asyncio
async def test_a_moment_that_is_still_ahead_is_kept(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)

    _, schedule = await _agree(
        engine, monkeypatch, f', "one_time_at": "{at.isoformat()}"', asked=_minutes_ago(3)
    )

    assert schedule.next_fire_at == at
