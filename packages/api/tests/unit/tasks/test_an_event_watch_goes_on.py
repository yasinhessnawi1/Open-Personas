"""An event watch goes on after every turn, however many steps it took (R9-439).

"Whenever this happens, do that" is a task that waits for the next event after each turn. The
second step of a turn was queued as if a schedule had fired it, so its end finished the task.
Driven through the real step handler, continuation and task store on the community engine.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.tasks import (
    Contract,
    EventFire,
    ScheduledFire,
    Task,
    TaskState,
    UserReply,
    WaitKind,
)
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import event_triggers as event_triggers_t
from persona_api.db.models import personas as personas_t
from persona_api.tasks.continuation import TaskContinuation
from persona_api.tasks.handler import TaskLegHandler, TaskLegPayload
from persona_api.tasks.store import CheckpointStore, TaskStore
from persona_runtime.agentic.run import Run, RunStatus
from persona_runtime.agentic.step import Step, StepType
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
_OWNER = "user_watch"
_EVENT = EventFire(
    trigger_id="e1",
    event_kind="connector.message_received",
    event_id="m1",
    fired_at=_NOW,
    human="a message arrived",
    causal_chain=("e0", "e1"),
)
_MORE, _DONE = RunStatus.MAX_STEPS_REACHED, RunStatus.COMPLETED


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "watch.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="w@example.com")
    with eng.begin() as conn:
        conn.execute(
            insert(personas_t).values(id="p1", owner_id=_OWNER, yaml="identity:\n  name: Astrid\n")
        )
    yield eng
    eng.dispose()


class _Turn:
    """Runs steps that end as told, and keeps the steps that were queued."""

    owner_id = _OWNER
    job_id = "job-1"

    def __init__(self, engine: Engine, *ends: RunStatus) -> None:
        self.tasks = TaskStore(engine)
        self.queued: list[TaskLegPayload] = []
        self._ends = list(ends)
        self._handler = TaskLegHandler(
            task_store=self.tasks,
            checkpoint_store=CheckpointStore(engine),
            runner_builder=self,  # type: ignore[arg-type]
            continuation=TaskContinuation(task_store=self.tasks, queue=self),  # type: ignore[arg-type]
        )
        self.tasks.create(
            Task(
                id="t1",
                owner_id=_OWNER,
                persona_id="p1",
                contract=Contract(goal="sort my messages"),
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        self.tasks.start(_OWNER, "t1", now=_NOW)

    def build(self, *_: object, **__: object) -> _Turn:
        return self

    async def run(self, task: str, **_: object) -> Run:
        status = self._ends.pop(0)
        return Run(
            persona_id="p1",
            task=task,
            status=status,
            steps=[Step(type=StepType.REASONING, content="sorting", tokens=1)],
            output="Sorted." if status is _DONE else None,
            started_at=_NOW,
            finished_at=_NOW,
        )

    def meter(self, **_: object) -> None:
        return None

    def enqueue(self, *, payload: dict[str, object], **_: object) -> None:
        self.queued.append(TaskLegPayload.model_validate(payload))

    async def step(self, payload: TaskLegPayload) -> tuple[TaskState, WaitKind | None]:
        await self._handler.handle(payload, self)  # type: ignore[arg-type]
        task = self.tasks.get(_OWNER, "t1")
        return task.state, task.wait_kind


@pytest.mark.asyncio
async def test_a_turn_with_two_steps_waits_for_the_next_event(engine: Engine) -> None:
    turn = _Turn(engine, _MORE, _DONE)

    await turn.step(TaskLegPayload(task_id="t1", predecessor_seq=None, trigger=_EVENT))
    (second,) = turn.queued

    assert second.trigger == _EVENT  # and with it the chain that stops two watches from looping
    assert await turn.step(second) == (TaskState.WAITING, WaitKind.ON_EVENT)


@pytest.mark.asyncio
async def test_a_turn_the_person_finished_waits_for_the_next_event(engine: Engine) -> None:
    """The last step was started by an answer, so only the watch itself knows it goes on."""
    turn = _Turn(engine, _DONE)
    with engine.begin() as conn:
        conn.execute(
            insert(event_triggers_t).values(
                id="e1",
                owner_id=_OWNER,
                persona_id="p1",
                task_id="t1",
                event_kind=_EVENT.event_kind,
                filter={},
                action={},
                enabled=True,
            )
        )

    settled = await turn.step(
        TaskLegPayload(task_id="t1", predecessor_seq=None, trigger=UserReply(reply="Yes"))
    )

    assert settled == (TaskState.WAITING, WaitKind.ON_EVENT)


@pytest.mark.asyncio
async def test_a_task_without_a_watch_still_ends(engine: Engine) -> None:
    turn = _Turn(engine, _MORE, _DONE)

    await turn.step(
        TaskLegPayload(
            task_id="t1",
            predecessor_seq=None,
            trigger=ScheduledFire(schedule_id="s1", fire_time=_NOW),
        )
    )
    (second,) = turn.queued

    assert isinstance(second.trigger, ScheduledFire)
    assert (await turn.step(second))[0] is TaskState.COMPLETED
