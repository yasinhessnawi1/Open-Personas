"""The chat's pickup and resume queue a leg only when a live worker can run it (R9-353).

``pickup_task`` and ``resume_task`` are shared by the task page's routes and the chat (the
persona's ``task_pickup`` tool, the steering verb's resume). The chat passes a worker gate;
when it refuses, nothing is queued and nothing changes, and the outcome's note is what the
persona tells the user. The task page's routes pass one too, for pickup, reply, resume, retry
and a new task (R9-363). The gate is asked
only when the control is about to queue a leg: a no-op answer never costs a query.

Driven on the community engine with the real controls, a stub gate and a recording queue (the
community engine cannot write a job row); the gate's own reading of ``worker_job_types`` is
pinned in ``test_worker_gate`` and on Postgres in CI.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from persona.tasks import Contract, Task, TaskState, WaitKind
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.config import APIConfig, Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.errors import register_exception_handlers
from persona_api.middleware.rls_context import current_user_id
from persona_api.routes import runs as runs_route
from persona_api.routes import tasks as tasks_route
from persona_api.services import persona_service, task_control_service, work_dispatch_service
from persona_api.services.task_steering_service import ControlSteeringPort
from persona_api.services.worker_gate import TASK_LEG_WORK, no_live_worker_refusal
from persona_api.tasks.handler import TASK_LEG_JOB_TYPE
from persona_api.tasks.store import TaskStore
from persona_runtime.task_origination import SteeringOutcome, SteeringVerb
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.stores.embedder import Embedder
    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
_OWNER = "user_gate"
_PERSONA = "persona_" + "a" * 32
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

    def bring_forward(self, **_: object) -> bool:
        return False

    def mark_asked_for(self, **_: object) -> int:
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


def test_pickup_without_a_gate_queues_the_leg(engine: Engine, queue: _RecordingQueue) -> None:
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


# --- the task page's own routes (R9-363) -----------------------------------------------------


@pytest.fixture
def client(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The real task and run routes, with the state ``app.py`` gives them."""

    class _Credits:
        def require_credits(self, **_: object) -> None:
            return None

    recorder = task_control_service.JobQueue(engine)
    monkeypatch.setattr(runs_route, "JobQueue", lambda _engine: recorder)
    # The engine here is SQLite, which is refused on its own (R9-469). This is about Postgres.
    monkeypatch.setattr(runs_route.worker_gate, "require_worker_database", lambda *_a, **_k: None)
    app = FastAPI()
    app.state.rls_engine = engine
    app.state.credits_policy = _Credits()
    app.state.build_agentic_loop = object()
    app.state.task_leg_gate = _Gate(_REFUSAL)
    register_exception_handlers(app)
    app.include_router(tasks_route.router)
    app.include_router(runs_route.router)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(id=_OWNER)
    limits = [
        dep.dependency
        for route in runs_route.router.routes
        for dep in getattr(route, "dependencies", [])
    ]
    for limit in limits:
        app.dependency_overrides[limit] = lambda: None
    with TestClient(app) as c:
        yield c


_ROUTES = [
    pytest.param(
        "pickup", {"state": TaskState.WAITING, "wait_kind": WaitKind.ON_USER}, id="pickup"
    ),
    pytest.param("reply", {"state": TaskState.WAITING, "wait_kind": WaitKind.ON_USER}, id="reply"),
    pytest.param("resume", {"state": TaskState.ACTIVE, "paused": True}, id="resume"),
    pytest.param("retry", {"state": TaskState.FAILED}, id="retry"),
]


@pytest.mark.parametrize(("verb", "shape"), _ROUTES)
def test_a_task_route_with_no_live_worker_changes_nothing_and_says_so(
    engine: Engine,
    queue: _RecordingQueue,
    client: TestClient,
    verb: str,
    shape: dict[str, object],
) -> None:
    before = _task(engine, **shape)  # type: ignore[arg-type]

    said = client.post(f"/v1/tasks/t1/{verb}", json={"reply": "the north one"}).json()

    assert (said["changed"], said["note"]) == (False, _REFUSAL)
    assert _legs(queue) == 0
    assert [t.id for t in TaskStore(engine).list_for_owner(_OWNER)] == ["t1"], "no successor"
    after = TaskStore(engine).get(_OWNER, "t1")
    assert (after.state, after.paused) == (before.state, before.paused)


@pytest.mark.parametrize(("verb", "shape"), _ROUTES)
def test_a_task_route_with_a_live_worker_queues_its_leg(
    engine: Engine,
    queue: _RecordingQueue,
    client: TestClient,
    verb: str,
    shape: dict[str, object],
) -> None:
    _task(engine, **shape)  # type: ignore[arg-type]
    client.app.state.task_leg_gate = _Gate(None)  # type: ignore[attr-defined]

    said = client.post(f"/v1/tasks/t1/{verb}", json={"reply": "the north one"}).json()

    assert said["changed"] is True
    assert _legs(queue) == 1


def test_a_new_task_with_no_live_worker_is_refused_and_not_created(
    engine: Engine, queue: _RecordingQueue, client: TestClient
) -> None:
    answer = client.post(f"/v1/personas/{_PERSONA}/runs", json={"task": "find a flat"})

    assert answer.status_code == 503
    assert answer.json()["error"] == "background_work_unavailable"
    assert answer.json()["detail"] == _REFUSAL
    assert TaskStore(engine).list_for_owner(_OWNER) == []
    assert _legs(queue) == 0


def test_a_new_task_with_a_live_worker_is_created(engine: Engine, queue: _RecordingQueue) -> None:
    work_dispatch_service.dispatch_ad_hoc(
        rls_engine=engine,
        queue=queue,  # type: ignore[arg-type]
        owner_id=_OWNER,
        persona_id=_PERSONA,
        brief="find a flat",
        worker_gate=_Gate(None),
    )

    assert _legs(queue) == 1


def test_the_started_app_gives_the_task_routes_their_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder
) -> None:
    """Without a gate the routes queue without a word, so a lost wiring would be silent."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    monkeypatch.setattr(persona_service, "default_embedder", lambda *_a, **_k: embedder)
    app = create_app(
        APIConfig(
            edition=Edition.community,
            community_db_path=tmp_path / "community.db",
            community_memory_path=tmp_path / "chroma",
            workspace_root=tmp_path / "work",
            audit_root=str(tmp_path / "audit"),
        )
    )

    with TestClient(app):
        gate = app.state.task_leg_gate
        assert gate is not None
        assert gate.func is no_live_worker_refusal
        assert gate.args == (app.state.rls_engine, TASK_LEG_WORK)
