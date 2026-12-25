"""Which zone a schedule change said in chat is read in (R9-422).

A time said in chat means the user's own time, so a saved zone comes first. For a user with none
saved, the server's default used to be put over the zone the schedule was made in, which moved a
New York morning to Oslo. Replayed here through the production pieces: the provider the factory
hands the loop, two real turns, the real ``TaskRescheduleService`` and both stores on SQLite.
Only the interpreter's reading of the sentence is scripted.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest
from persona.backends import BackendConfig
from persona.backends.errors import TierNotConfiguredError
from persona.config import PersonaCoreConfig
from persona.history import ConversationHistoryManager
from persona.schedules import RecurrenceFreq, RecurrenceRule, Schedule
from persona.schema.conversation import Conversation
from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector, SkillScanner
from persona.tasks import Contract, Task, TaskState
from persona.tools import Toolbox
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.middleware.rls_context import current_user_id
from persona_api.schedules.store import ScheduleStore
from persona_api.services import user_service
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.services.task_reschedule_service import TaskRescheduleService
from persona_api.tasks.store import TaskStore
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.task_origination import (
    RescheduleIntent,
    RescheduleResolution,
    RescheduleResolutionKind,
)
from persona_runtime.tier import TierConfig, TierRegistry
from sqlalchemy import insert

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "runtime" / "tests"))
from _fakes import (  # type: ignore[import-not-found]  # noqa: E402
    FakeStore,
    ScriptedBackend,
    ScriptedRound,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sqlalchemy import Engine

_OWNER = "user_zone"
_PERSONA = "astrid"
_TASK = "task_brief"
_SCHEDULE = "schedule_brief"
_MADE = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
_NEW_YORK = "America/New_York"
_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]


class _FakeEmbedder:
    model_name = "fake"
    dimension = 384


class _NoTierRegistry:
    def get(self, tier_name: str) -> object:
        raise TierNotConfiguredError("no tiers configured", context={"tier": tier_name})

    @property
    def configured_tier_names(self) -> tuple[str, ...]:
        return ()


class _RecordingConversationLoop:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.deferred_input_files: list[object] = []


class _Reads:
    """Reads every message as this one change to the brief."""

    def __init__(self, rrule: str) -> None:
        self._intent = RescheduleIntent(task_id=_TASK, recurrence_rrule=rrule)

    async def interpret(self, message: str, active_tasks: object) -> RescheduleResolution:  # noqa: ARG002
        return RescheduleResolution(kind=RescheduleResolutionKind.RESOLVED, intent=self._intent)


def _persona() -> Persona:
    return Persona(
        persona_id=_PERSONA,
        identity=PersonaIdentity(name="Astrid", role="assistant", background="bg"),
    )


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    """An owner with no saved zone and a daily 08:00 task made in New York."""
    eng = make_community_engine(tmp_path / "zone.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="zone@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: Astrid"))
    ScheduleStore(eng).create(
        Schedule(
            id=_SCHEDULE,
            owner_id=_OWNER,
            timezone=_NEW_YORK,
            recurrence=RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(8,), byminute=(0,)),
            target_job_type="task_leg",
            created_at=_MADE,
            updated_at=_MADE,
        ),
        now=_MADE,
    )
    TaskStore(eng).create(
        Task(
            id=_TASK,
            owner_id=_OWNER,
            persona_id=_PERSONA,
            contract=Contract(goal="the morning brief"),
            state=TaskState.ACTIVE,
            schedule_id=_SCHEDULE,
            created_at=_MADE,
            updated_at=_MADE,
        )
    )
    token = current_user_id.set(_OWNER)
    try:
        yield eng
    finally:
        current_user_id.reset(token)
        eng.dispose()


async def _zone_provider(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], str]:
    """The provider as the composition root hands it to the loop."""
    factory = RuntimeFactory(
        rls_engine=engine,
        embedder=_FakeEmbedder(),  # type: ignore[arg-type]
        tier_registry=_NoTierRegistry(),  # type: ignore[arg-type]
        turn_log_writer=object(),  # type: ignore[arg-type]
        audit_root=Path("/tmp/persona-audit-test"),
        core_config=PersonaCoreConfig(default_timezone="Europe/Oslo"),
    )
    monkeypatch.setattr(factory, "_load_persona", lambda _persona_id: _persona())
    monkeypatch.setattr(
        "persona_api.services.runtime_factory.ConversationLoop", _RecordingConversationLoop
    )
    loop = await factory.build_conversation_loop(_PERSONA)
    return loop.kwargs["schedule_timezone_provider"]  # type: ignore[attr-defined, no-any-return]


def _loop(engine: Engine, zone_provider: Callable[[str], str], rrule: str) -> ConversationLoop:
    from persona_api.tasks.reader import APITaskStateReader
    from persona_api.tasks.store import CheckpointStore

    backend = ScriptedBackend([ScriptedRound(text="an ordinary answer, never wanted here")])
    registry = TierRegistry(
        {t: TierConfig(name=t, backend_config=_CFG) for t in ("frontier", "mid", "small")}
    )
    registry._cache = {"frontier": backend, "mid": backend, "small": backend}  # type: ignore[assignment]  # noqa: SLF001
    return ConversationLoop(
        persona=_persona(),
        stores={k: FakeStore() for k in ("identity", "self_facts", "worldview", "episodic")},  # type: ignore[arg-type, misc]
        toolbox=Toolbox([], allow_list=None),
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
        reschedule_interpreter=_Reads(rrule),  # type: ignore[arg-type]
        task_reader_provider=lambda: APITaskStateReader(
            TaskStore(engine), CheckpointStore(engine), _OWNER
        ),
        schedule_timezone_provider=zone_provider,
    )


async def _move_to_nine(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> tuple[str, Schedule]:
    return await _change(engine, monkeypatch, "move it to 9", "FREQ=DAILY;BYHOUR=9;BYMINUTE=0")


async def _change(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, said: str, rrule: str
) -> tuple[str, Schedule]:
    """Say it, then yes; the question asked and the schedule as stored after."""
    loop = _loop(engine, await _zone_provider(engine, monkeypatch), rrule)
    conversation = Conversation(conversation_id="c1", persona_id=_PERSONA, messages=[])
    events: list[Any] = []

    async def on_event(event: Any) -> None:  # noqa: ANN401
        events.append(event)

    asked = [c.delta or "" async for c in loop.turn(conversation, said, on_event)]
    _ = [c async for c in loop.turn(conversation, "yes", on_event)]
    [change] = [e for e in events if e.type == "task_rescheduled"]
    schedules = ScheduleStore(engine)
    TaskRescheduleService(
        task_reader=TaskStore(engine), schedule_store=schedules, engine=engine
    ).reschedule({**change.data, "owner_id": _OWNER})
    return "".join(asked), schedules.get(_OWNER, _SCHEDULE)


def _next_run(schedule: Schedule, zone: str) -> tuple[int, int]:
    assert schedule.next_fire_at is not None
    local = schedule.next_fire_at.astimezone(ZoneInfo(zone))
    return local.hour, local.minute


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [None, "Mars/Phobos"], ids=["none saved", "not a known zone"])
async def test_without_a_saved_zone_a_change_keeps_the_zone_the_schedule_was_made_in(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, saved: str | None
) -> None:
    user_service.update_user_profile(engine, user_id=_OWNER, timezone=saved)

    question, changed = await _move_to_nine(engine, monkeypatch)

    assert "every day at 09:00 your time · America/New_York" in question
    assert changed.timezone == _NEW_YORK
    assert _next_run(changed, _NEW_YORK) == (9, 0)


@pytest.mark.asyncio
async def test_with_a_saved_zone_a_change_is_read_in_the_users_own_time(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_service.update_user_profile(engine, user_id=_OWNER, timezone="Asia/Tokyo")

    question, changed = await _move_to_nine(engine, monkeypatch)

    assert "every day at 09:00 your time · Asia/Tokyo" in question
    assert changed.timezone == "Asia/Tokyo"
    assert _next_run(changed, "Asia/Tokyo") == (9, 0)


@pytest.mark.asyncio
async def test_make_it_every_2_hours_is_asked_back_and_stored(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9-424: the first of these two turns ended in an error, so nobody could say it."""
    question, changed = await _change(
        engine, monkeypatch, "make it every 2 hours", "FREQ=HOURLY;INTERVAL=2"
    )

    assert "every 2 hours, around the clock" in question
    assert changed.recurrence is not None
    assert changed.recurrence.byhour == tuple(range(0, 24, 2))
    hour, minute = _next_run(changed, _NEW_YORK)
    assert (hour % 2, minute) == (0, 0)


def _apply(engine: Engine, *, rrule: str | None = None, at: datetime | None = None) -> Schedule:
    """The event of a confirmed change, as the turn hands it over; what is stored."""
    schedules = ScheduleStore(engine)
    TaskRescheduleService(
        task_reader=TaskStore(engine), schedule_store=schedules, engine=engine
    ).reschedule(
        {
            "owner_id": _OWNER,
            "task_id": _TASK,
            "timezone": _NEW_YORK,
            "recurrence_rrule": rrule,
            "one_time_at": at.isoformat() if at is not None else None,
            "skip_next": False,
        }
    )
    return schedules.get(_OWNER, _SCHEDULE)


def test_a_routine_is_not_replaced_by_a_moment_long_past(engine: Engine) -> None:
    before = ScheduleStore(engine).get(_OWNER, _SCHEDULE)

    after = _apply(engine, at=datetime.now(UTC) - timedelta(hours=1))

    assert after.recurrence == before.recurrence
    assert after.one_time_at is None
    assert after.next_fire_at == before.next_fire_at


def test_a_number_of_runs_already_used_up_leaves_the_routine_as_it_was(engine: Engine) -> None:
    # The task is from 1 July 2026, and an edit keeps that start: five runs are long gone.
    before = ScheduleStore(engine).get(_OWNER, _SCHEDULE)

    after = _apply(engine, rrule="FREQ=DAILY;BYHOUR=0,12;BYMINUTE=0;COUNT=5")

    assert after.recurrence == before.recurrence
    assert after.next_fire_at == before.next_fire_at


def test_a_moment_that_passed_while_the_yes_was_saved_still_runs(engine: Engine) -> None:
    after = _apply(engine, at=datetime.now(UTC) - timedelta(seconds=2))

    assert after.recurrence is None
    assert after.next_fire_at is not None
    assert after.next_fire_at == after.one_time_at


@pytest.mark.asyncio
async def test_a_schedule_that_cannot_be_read_falls_back_to_the_configured_default(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    zone_of = await _zone_provider(engine, monkeypatch)

    assert zone_of("no_such_task") == "Europe/Oslo"
