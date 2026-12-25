"""The factory wires the worker gate into every chat door that queues work (R9-353).

``RuntimeFactory`` builds the loop and the tools for the web chat (``app.py``) and the chat
connectors (``persona_connectors.service``); both pass ``check_worker_presence=True``. With it
on, each door that hands work to the worker asks the shared presence check first, for the job
types that work needs; with it off (the default, every test harness that builds its own
factory), nothing changes and nothing is queried.

The presence reading itself is faked here (``worker_readiness``); its query is pinned in core
and on Postgres in CI.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from persona.backends.errors import TierNotConfiguredError
from persona.errors import BackgroundWorkUnavailableError
from persona.jobs.worker_presence import (
    NO_LIVE_WORKER_NOTE,
    SQLITE_NO_WORKER_NOTE,
    WorkerReadiness,
)
from persona.schema.persona import Persona, PersonaIdentity
from persona.tasks import Contract, Task, TaskState, WaitKind
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import schedule_create_service, task_control_service, worker_gate
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.services.worker_gate import SCHEDULED_TASK_WORK, TASK_LEG_WORK
from persona_api.tasks.store import TaskStore
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from sqlalchemy import Engine

_OWNER = "user_wg"
_PERSONA = "persona_wg"
_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


class _FakeEmbedder:
    model_name = "fake"
    dimension = 384


class _NoTierRegistry:
    def get(self, tier_name: str) -> object:
        raise TierNotConfiguredError("no tiers configured", context={"tier": tier_name})

    @property
    def configured_tier_names(self) -> tuple[str, ...]:
        return ()

    async def aclose(self) -> None:
        return None


class _RecordingConversationLoop:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.deferred_input_files: list[object] = []


class _Readiness:
    """Stands in for the shared presence check; records what each door asked about."""

    def __init__(self, answer: WorkerReadiness) -> None:
        self.answer = answer
        self.asked: list[tuple[str, ...]] = []

    def __call__(self, _engine: object, job_types: Sequence[str]) -> WorkerReadiness:
        self.asked.append(tuple(job_types))
        return self.answer


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "wg.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="wg@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    yield eng
    eng.dispose()


@pytest.fixture
def as_owner() -> Iterator[None]:
    token = current_user_id.set(_OWNER)
    yield
    current_user_id.reset(token)


def _factory(engine: object, *, check: bool) -> RuntimeFactory:
    return RuntimeFactory(
        rls_engine=engine,  # type: ignore[arg-type]
        embedder=_FakeEmbedder(),  # type: ignore[arg-type]
        tier_registry=_NoTierRegistry(),  # type: ignore[arg-type]
        turn_log_writer=object(),  # type: ignore[arg-type]
        audit_root=Path("/tmp/persona-audit-test"),
        check_worker_presence=check,
    )


#: The gate asks the presence table on Postgres only.
_POSTGRES = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))


def _readiness(monkeypatch: pytest.MonkeyPatch, answer: WorkerReadiness) -> _Readiness:
    fake = _Readiness(answer)
    monkeypatch.setattr(worker_gate, "worker_readiness", fake)
    return fake


# --- the confirm turns in the loop -----------------------------------------------------------


async def _loop_kwargs(
    monkeypatch: pytest.MonkeyPatch, factory: RuntimeFactory
) -> dict[str, object]:
    persona = Persona(
        persona_id=_PERSONA,
        identity=PersonaIdentity(name="Gate", role="Fixture", background="A plain persona."),
        tools=[],
        skills=[],
    )
    monkeypatch.setattr(factory, "_load_persona", lambda persona_id: persona)  # noqa: ARG005
    monkeypatch.setattr(
        "persona_api.services.runtime_factory.ConversationLoop", _RecordingConversationLoop
    )
    loop = await factory.build_conversation_loop(_PERSONA)
    return loop.kwargs  # type: ignore[attr-defined, no-any-return]


@pytest.mark.asyncio
async def test_the_loop_gets_a_gate_for_scheduled_task_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readiness = _readiness(monkeypatch, WorkerReadiness.NOT_SEEN)
    kwargs = await _loop_kwargs(monkeypatch, _factory(_POSTGRES, check=True))

    gate = kwargs["background_work_gate"]
    assert readiness.asked == [], "built, not asked: no query on an ordinary turn"
    assert gate() == NO_LIVE_WORKER_NOTE  # type: ignore[operator]
    assert readiness.asked == [SCHEDULED_TASK_WORK]


@pytest.mark.asyncio
async def test_with_the_check_off_the_loop_has_no_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    kwargs = await _loop_kwargs(monkeypatch, _factory(_POSTGRES, check=False))
    assert kwargs["background_work_gate"] is None


# --- the steering verb's resume --------------------------------------------------------------


@pytest.mark.usefixtures("as_owner")
def test_the_steering_port_carries_a_gate_for_a_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    readiness = _readiness(monkeypatch, WorkerReadiness.NOT_SEEN)
    port = _factory(_POSTGRES, check=True)._build_task_steering_port_provider()()  # noqa: SLF001

    assert port is not None
    gate = port._worker_gate  # type: ignore[attr-defined]  # noqa: SLF001
    assert gate() == NO_LIVE_WORKER_NOTE
    assert readiness.asked == [TASK_LEG_WORK]


@pytest.mark.usefixtures("as_owner")
def test_with_the_check_off_the_steering_port_has_no_gate() -> None:
    port = _factory(_POSTGRES, check=False)._build_task_steering_port_provider()()  # noqa: SLF001
    assert port is not None
    assert port._worker_gate is None  # type: ignore[attr-defined]  # noqa: SLF001


# --- the task_pickup tool --------------------------------------------------------------------


def _waiting_task(engine: Engine) -> None:
    TaskStore(engine).create(
        Task(
            id="t1",
            owner_id=_OWNER,
            persona_id=_PERSONA,
            contract=Contract(goal="find a flat"),
            state=TaskState.WAITING,
            wait_kind=WaitKind.ON_USER,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )


@pytest.mark.usefixtures("as_owner")
def test_the_pickup_port_hands_its_gate_to_the_pickup(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task lives on SQLite here, so the gate has that database's sentence (R9-469)."""
    readiness = _readiness(monkeypatch, WorkerReadiness.SEEN)
    _waiting_task(engine)
    seen: list[object] = []

    def _pickup(*_args: object, worker_gate: object = None, **_kwargs: object) -> object:
        seen.append(worker_gate)
        return task_control_service.ControlOutcome(
            task=TaskStore(engine).get(_OWNER, "t1"), changed=False, note="x"
        )

    monkeypatch.setattr(task_control_service, "pickup_task", _pickup)
    port = _factory(engine, check=True)._build_task_pickup_provider(_PERSONA)()  # noqa: SLF001
    assert port is not None

    port.pick_up("t1")

    assert seen[0]() == SQLITE_NO_WORKER_NOTE  # type: ignore[operator]
    assert readiness.asked == []


@pytest.mark.usefixtures("as_owner")
def test_with_the_check_off_the_pickup_port_passes_no_gate(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _waiting_task(engine)
    seen: list[object] = []

    def _pickup(*_args: object, worker_gate: object = None, **_kwargs: object) -> object:
        seen.append(worker_gate)
        return task_control_service.ControlOutcome(
            task=TaskStore(engine).get(_OWNER, "t1"), changed=False, note="x"
        )

    monkeypatch.setattr(task_control_service, "pickup_task", _pickup)
    port = _factory(engine, check=False)._build_task_pickup_provider(_PERSONA)()  # noqa: SLF001
    assert port is not None

    port.pick_up("t1")

    assert seen == [None]


# --- the schedule_book_once tool -------------------------------------------------------------


def _record_creates(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    created: list[dict[str, object]] = []

    def _create(*_args: object, **kwargs: object) -> object:
        created.append(kwargs)
        raise AssertionError("stop here: the test only needs to know the create was reached")

    monkeypatch.setattr(schedule_create_service, "create_user_schedule", _create)
    return created


@pytest.mark.usefixtures("as_owner")
def test_with_no_live_worker_the_booking_port_books_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readiness = _readiness(monkeypatch, WorkerReadiness.NOT_SEEN)
    created = _record_creates(monkeypatch)
    port = _factory(_POSTGRES, check=True)._build_schedule_booking_provider(_PERSONA)()  # noqa: SLF001
    assert port is not None

    with pytest.raises(BackgroundWorkUnavailableError) as raised:
        port.book_once(subject="Redraw the chart", fire_at=_NOW, idempotency_key="k1")

    assert raised.value.message == NO_LIVE_WORKER_NOTE
    assert created == [], "no schedule and no backing task written"
    assert readiness.asked == [SCHEDULED_TASK_WORK]


@pytest.mark.usefixtures("as_owner")
@pytest.mark.parametrize("answer", [WorkerReadiness.SEEN, WorkerReadiness.UNKNOWN])
def test_a_live_worker_or_a_failed_check_books_as_before(
    monkeypatch: pytest.MonkeyPatch, answer: WorkerReadiness
) -> None:
    _readiness(monkeypatch, answer)
    created = _record_creates(monkeypatch)
    port = _factory(_POSTGRES, check=True)._build_schedule_booking_provider(_PERSONA)()  # noqa: SLF001
    assert port is not None

    with pytest.raises(AssertionError, match="stop here"):
        port.book_once(subject="Redraw the chart", fire_at=_NOW, idempotency_key="k1")

    assert len(created) == 1


@pytest.mark.usefixtures("as_owner")
def test_with_the_check_off_the_booking_port_never_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    readiness = _readiness(monkeypatch, WorkerReadiness.NOT_SEEN)
    created = _record_creates(monkeypatch)
    port = _factory(_POSTGRES, check=False)._build_schedule_booking_provider(_PERSONA)()  # noqa: SLF001
    assert port is not None

    with pytest.raises(AssertionError, match="stop here"):
        port.book_once(subject="Redraw the chart", fire_at=_NOW, idempotency_key="k1")

    assert len(created) == 1
    assert readiness.asked == []


def test_the_web_chat_root_turns_the_check_on() -> None:
    """The lifespan is too heavy to boot here, so this reads its one factory call site (the
    A10-D-9 grep-guard style). The connector root's own test records its arguments."""
    import persona_api

    source = (Path(persona_api.__file__).parent / "app.py").read_text(encoding="utf-8")
    call = source.split("runtime_factory = RuntimeFactory(", 1)[1].split("\n            )", 1)[0]
    assert "check_worker_presence=True" in call
