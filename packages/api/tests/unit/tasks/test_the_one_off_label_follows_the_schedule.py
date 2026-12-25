"""The kind a task is shown with follows its schedule (R9-094).

A booking for one time that the person changes to every day in the calendar keeps the kind it
was stored with, so the list went on calling it a one-off. Driven through the real
``GET /v1/tasks`` routes on the community engine.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from persona.schedules import RecurrenceFreq, RecurrenceRule
from persona.tasks import Contract, Task, TaskKind
from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.routes import tasks as tasks_route
from persona_api.schedules.store import ScheduleStore
from persona_api.services.schedule_create_service import create_user_schedule
from persona_api.tasks.store import TaskStore
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_NOW = datetime.now(UTC)
_OWNER = "user_label"
_PERSONA = "persona_label"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "label.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="l@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    yield eng
    eng.dispose()


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(tasks_route.router)
    app.state.rls_engine = engine
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(id=_OWNER, email=None)
    with TestClient(app) as c:
        yield c


def _shown(client: TestClient, task_id: str) -> tuple[str, str]:
    """The kind in the list and on the task's own page."""
    listed = {t["task_id"]: t["kind"] for t in client.get("/v1/tasks").json()}
    return listed[task_id], client.get(f"/v1/tasks/{task_id}").json()["kind"]


def test_a_booking_changed_to_every_day_is_no_longer_a_one_off(
    engine: Engine, client: TestClient
) -> None:
    schedules = ScheduleStore(engine)
    booked = create_user_schedule(
        engine,
        schedules,
        TaskStore(engine),
        owner_id=_OWNER,
        pattern=None,
        one_time_at=_NOW + timedelta(days=1),
        timezone="Europe/Oslo",
        persona_id=_PERSONA,
        subject="read the news",
        idempotency_key="k1",
        now=_NOW,
    )
    assert _shown(client, booked.task_id) == ("ad_hoc", "ad_hoc")

    daily = RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(6,), byminute=(0,))
    schedules.edit(
        schedules.get(_OWNER, booked.schedule_id).model_copy(
            update={"recurrence": daily, "one_time_at": None}
        ),
        now=_NOW,
    )
    assert _shown(client, booked.task_id) == ("standing", "standing")


@pytest.mark.parametrize("kind", list(TaskKind))
def test_without_a_schedule_the_task_says_it_itself(
    engine: Engine, client: TestClient, kind: TaskKind
) -> None:
    TaskStore(engine).create(
        Task(
            id="t1",
            owner_id=_OWNER,
            persona_id=_PERSONA,
            contract=Contract(goal="watch the inbox"),
            kind=kind,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    assert _shown(client, "t1") == (kind.value, kind.value)
