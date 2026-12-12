"""The chat's pickup and resume queue a leg only when a live worker can run it (R9-353).

``pickup_task`` and ``resume_task`` are shared by the task page's routes and the chat (the
persona's ``task_pickup`` tool, the steering verb's resume). The chat passes a worker gate;
when it refuses, nothing is queued and nothing changes, and the outcome's note is what the
persona tells the user. The routes pass none and behave exactly as before. The gate is asked
only when the control is about to queue a leg: a no-op answer never costs a query.

Driven on the community engine with the real controls, a stub gate and a recording queue (the
community engine cannot write a job row); the gate's own reading of ``worker_job_types`` is
pinned in ``test_worker_gate`` and on Postgres in CI.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.tasks import Contract, Task, TaskState, WaitKind
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import task_control_service
from persona_api.services.task_steering_service import ControlSteeringPort
from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
from persona_api.tasks.store import TaskStore
from persona_runtime.task_origination import SteeringOutcome, SteeringVerb
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
_OWNER = "user_gate"
_PERSONA = "persona_gate"
_REFUSAL = "Background work can't run right now, so I couldn't start that."


class _Gate:
    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.calls = 0

    def __call__(self) -> str | None:
        self.calls += 1
        return self.answer


class _RecordingQueue:
    """Records what a control enqueues; holds no spent or live attempts."""

    def __init__(self) -> None:
        self.enqueued: list[dict[str, object]] = []

    def count_spent_attempts(self, **_: object) -> int:
        return 0

    def count_live_attempts(self, **_: object) -> int:
        return 0

    def retire_queued(self, **_: object) -> int:
        return 0

    def enqueue(self, **kwargs: object) -> None:
        self.enqueued.append(kwargs)


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> _RecordingQueue:
    recorder = _RecordingQueue()
    monkeypatch.setattr(task_control_service, "JobQueue", lambda _engine: recorder)
    return recorder


@pytest.fixture
def engine(tmp_path: Path, queue: _RecordingQueue) -> Iterator[Engine]:  # noqa: ARG001
    eng = make_community_engine(tmp_path / "gate.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="g@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    yield eng
    eng.dispose()


@pytest.fixture
def as_owner() -> Iterator[None]:
    token = current_user_id.set(_OWNER)
    yield
    current_user_id.reset(token)


def _task(
    engine: Engine,
    *,
    state: TaskState,
    paused: bool = False,
    wait_kind: WaitKind | None = None,
) -> Task:
    task = Task(
        id="t1",
        owner_id=_OWNER,
        persona_id=_PERSONA,
        contract=Contract(goal="find a flat"),
        state=state,
        wait_kind=wait_kind,
        paused=paused,
        created_at=_NOW,
        updated_at=_NOW,
    )
    TaskStore(engine).create(task)
    return TaskStore(engine).get(_OWNER, "t1")


def _legs(queue: _RecordingQueue) -> int:
    return len([job for job in queue.enqueued if job.get("type") == TASK_LEG_JOB_TYPE])


# --- pickup (the persona's task_pickup tool) -------------------------------------------------


def test_pickup_with_no_live_worker_queues_nothing_and_says_so(
    engine: Engine, queue: _RecordingQueue
) -> None:
    task = _task(engine, state=TaskState.WAITING, wait_kind=WaitKind.ON_USER)
    gate = _Gate(_REFUSAL)

    outcome = task_control_service.pickup_task(
        engine, _OWNER, task, now=_NOW, via="persona", worker_gate=gate
    )

    assert (outcome.changed, outcome.note) == (False, _REFUSAL)
    assert _legs(queue) == 0
    assert TaskStore(engine).get(_OWNER, "t1").state is TaskState.WAITING
    assert gate.calls == 1


def test_pickup_with_a_live_worker_queues_the_leg_as_before(
    engine: Engine, queue: _RecordingQueue
) -> None:
    task = _task(engine, state=TaskState.WAITING, wait_kind=WaitKind.ON_USER)
    gate = _Gate(None)

    outcome = task_control_service.pickup_task(
        engine, _OWNER, task, now=_NOW, via="persona", worker_gate=gate
    )

    assert outcome.changed is True
    assert _legs(queue) == 1
    assert gate.calls == 1


def test_pickup_without_a_gate_is_the_route_and_unchanged(
    engine: Engine, queue: _RecordingQueue
) -> None:
    task = _task(engine, state=TaskState.WAITING, wait_kind=WaitKind.ON_USER)
    outcome = task_control_service.pickup_task(engine, _OWNER, task, now=_NOW)
    assert outcome.changed is True
    assert _legs(queue) == 1


def test_a_pickup_that_would_queue_nothing_never_asks_the_gate(
    engine: Engine, queue: _RecordingQueue
) -> None:
    task = _task(engine, state=TaskState.ACTIVE)
    gate = _Gate(_REFUSAL)

    outcome = task_control_service.pickup_task(engine, _OWNER, task, now=_NOW, worker_gate=gate)

    assert outcome.note == "This task is already being worked."
    assert _legs(queue) == 0
    assert gate.calls == 0


# --- resume (the chat steering verb) ---------------------------------------------------------


def test_resume_with_no_live_worker_stays_paused_and_says_so(
    engine: Engine, queue: _RecordingQueue
) -> None:
    task = _task(engine, state=TaskState.ACTIVE, paused=True)
    gate = _Gate(_REFUSAL)

    outcome = task_control_service.resume_task(engine, _OWNER, task, now=_NOW, worker_gate=gate)

    assert (outcome.changed, outcome.note) == (False, _REFUSAL)
    assert TaskStore(engine).get(_OWNER, "t1").paused is True, "nothing changed"
    assert _legs(queue) == 0


def test_resume_with_a_live_worker_puts_the_leg_back_as_before(
    engine: Engine, queue: _RecordingQueue
) -> None:
    task = _task(engine, state=TaskState.ACTIVE, paused=True)
    gate = _Gate(None)

    outcome = task_control_service.resume_task(engine, _OWNER, task, now=_NOW, worker_gate=gate)

    assert outcome.changed is True
    assert TaskStore(engine).get(_OWNER, "t1").paused is False
    assert _legs(queue) == 1


def test_resuming_a_task_that_waits_on_its_clock_queues_nothing_so_asks_nothing(
    engine: Engine,
    queue: _RecordingQueue,
) -> None:
    """Clearing the pause on a waiting task queues no leg: its own trigger resumes it."""
    task = _task(engine, state=TaskState.WAITING, wait_kind=WaitKind.UNTIL_TIME, paused=True)
    gate = _Gate(_REFUSAL)

    outcome = task_control_service.resume_task(engine, _OWNER, task, now=_NOW, worker_gate=gate)

    assert outcome.changed is True
    assert gate.calls == 0
    assert _legs(queue) == 0


def test_resume_of_a_task_parked_on_the_user_is_a_gated_pickup(
    engine: Engine, queue: _RecordingQueue
) -> None:
    """ "Pick it back up" in chat reads as resume; its pickup is gated the same way."""
    task = _task(engine, state=TaskState.WAITING, wait_kind=WaitKind.ON_USER)
    gate = _Gate(_REFUSAL)

    outcome = task_control_service.resume_task(engine, _OWNER, task, now=_NOW, worker_gate=gate)

    assert (outcome.changed, outcome.note) == (False, _REFUSAL)
    assert _legs(queue) == 0


@pytest.mark.usefixtures("as_owner")
def test_the_chat_steering_port_carries_the_gate_into_resume(
    engine: Engine, queue: _RecordingQueue
) -> None:
    _task(engine, state=TaskState.ACTIVE, paused=True)

    outcome = ControlSteeringPort(engine, worker_gate=_Gate(_REFUSAL)).steer(
        SteeringVerb.RESUME, "t1"
    )

    assert outcome == SteeringOutcome(changed=False, note=_REFUSAL)
    assert _legs(queue) == 0


@pytest.mark.usefixtures("as_owner")
def test_the_chat_steering_port_without_a_gate_resumes_as_before(
    engine: Engine, queue: _RecordingQueue
) -> None:
    _task(engine, state=TaskState.ACTIVE, paused=True)

    outcome = ControlSteeringPort(engine).steer(SteeringVerb.RESUME, "t1")

    assert outcome.changed is True
    assert _legs(queue) == 1
