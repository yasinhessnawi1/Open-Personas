"""On SQLite the app refuses background work and queues no upkeep (R9-469, R9-476).

The worker needs Postgres, and SQLite is the database a self-hosted install starts with. The app
took a task or a file request there, said it had started, and nothing ever ran it. These tests
drive the real app over HTTP on SQLite, with a scripted conversation loop in place of a model.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.backends import StreamChunk
from persona.jobs.worker_presence import SQLITE_NO_WORKER_NOTE
from persona.schema.conversation import ConversationMessage
from persona.tasks import Contract, ContractBounds, Task, TaskState, WaitKind
from persona_api import app as app_module
from persona_api.app import create_app
from persona_api.config import APIConfig, Edition
from persona_api.db.models import jobs as jobs_t
from persona_api.db.models import personas as personas_t
from persona_api.db.models import schedules as schedules_t
from persona_api.db.models import tasks as tasks_t
from persona_api.services import persona_service, worker_gate
from persona_api.tasks.store import TaskStore
from sqlalchemy import select

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from persona.schema.conversation import Conversation
    from persona.stores.embedder import Embedder

_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Sigrid\n"
    "  role: research assistant\n"
    "  background: A research assistant built to help with literature reviews.\n"
)


class _Loop:
    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        *_args: object,
        **_kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        now = datetime.now(UTC)
        conversation.messages.extend(
            [
                ConversationMessage(role="user", content=user_message, created_at=now),
                ConversationMessage(role="assistant", content="Soup.", created_at=now),
            ]
        )
        yield StreamChunk(delta="Soup.", is_final=False)
        yield StreamChunk(delta="", is_final=True)


@pytest.fixture
def like_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """The doors see a database a worker can use, as on Postgres. Ask for it before ``client``."""
    for module in (app_module, worker_gate):
        monkeypatch.setattr(module, "worker_can_take_jobs", lambda _engine: True)


@pytest.fixture
def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder
) -> Iterator[TestClient]:
    monkeypatch.setenv("PERSONA_PROVIDER", "anthropic")
    monkeypatch.setenv("PERSONA_MODEL", "claude-sonnet-4-6")
    for name in (
        "DATABASE_URL",
        "APP_DATABASE_URL",
        "PERSONA_COMMUNITY_DB_MODE",
        "PERSONA_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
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

    async def _build_loop(_persona_id: str) -> _Loop:
        return _Loop()

    with TestClient(app) as test_client:
        app.state.build_conversation_loop = _build_loop
        yield test_client


def _state(client: TestClient) -> Any:  # noqa: ANN401 - app.state
    return client.app.state  # type: ignore[attr-defined]


def _stored(client: TestClient, table: Any) -> list[Any]:  # noqa: ANN401 - a SQLAlchemy table
    with _state(client).rls_engine.connect() as conn:
        return list(conn.execute(select(table.c.id)).scalars())


def _persona(client: TestClient) -> str:
    created = client.post("/v1/personas", json={"yaml": _YAML})
    assert created.status_code == 201, created.text
    return str(created.json()["id"])


def _chat(client: TestClient) -> tuple[str, dict[str, str]]:
    """One answered message: the conversation's id, and its message ids by role."""
    conversation = client.post(
        f"/v1/personas/{_persona(client)}/conversations", json={"title": ""}
    ).json()["id"]
    answer = client.post(f"/v1/conversations/{conversation}/messages", json={"content": "Lunch?"})
    assert answer.status_code == 200, answer.text
    assert "event: done" in answer.text
    messages = client.get(f"/v1/conversations/{conversation}").json()["messages"]
    return conversation, {m["role"]: m["id"] for m in messages}


def test_a_task_is_refused_with_what_to_do_and_nothing_is_stored(client: TestClient) -> None:
    refused = client.post(f"/v1/personas/{_persona(client)}/runs", json={"task": "find a flat"})

    assert refused.status_code == 503, refused.text
    assert refused.json() == {
        "error": "background_work_unavailable",
        "detail": SQLITE_NO_WORKER_NOTE,
    }
    assert (_stored(client, tasks_t), _stored(client, jobs_t)) == ([], [])


def test_an_answer_is_not_turned_into_a_file(client: TestClient) -> None:
    conversation, messages = _chat(client)
    _state(client).sandbox_pool = object()  # configured, so only the database stands in the way

    refused = client.post(
        f"/v1/conversations/{conversation}/messages/{messages['assistant']}/turn-into-file",
        json={"format": "auto"},
    )

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"] == "background_work_unavailable"
    assert refused.json()["detail"] == SQLITE_NO_WORKER_NOTE
    assert _stored(client, jobs_t) == []


def test_a_chat_answer_and_an_edit_end_with_done_and_queue_no_job(client: TestClient) -> None:
    conversation, messages = _chat(client)
    assert _stored(client, jobs_t) == []

    edited = client.patch(
        f"/v1/conversations/{conversation}/messages/{messages['user']}/edit",
        json={"content": "Dinner?"},
    )

    assert edited.status_code == 200, edited.text
    assert "event: done" in edited.text
    assert _stored(client, jobs_t) == []


def test_the_queue_is_there_for_the_connectors_but_carries_no_upkeep(client: TestClient) -> None:
    """The embedded chat connectors start only when the app has a queue."""
    state = _state(client)
    assert state.job_queue is not None
    assert state.run_registry._job_queue is None  # noqa: SLF001
    assert state.chat_turn_registry._job_queue is None  # noqa: SLF001


def _schedule(client: TestClient) -> Any:  # noqa: ANN401 - an httpx response
    return client.post(
        "/v1/me/schedule",
        json={
            "one_time_at": "2099-01-05T09:30:00Z",
            "timezone": "Europe/Oslo",
            "persona_id": _persona(client),
            "subject": "send me a morning brief",
            "idempotency_key": "one-dialog",
        },
    )


def test_a_schedule_is_refused_and_nothing_is_stored(client: TestClient) -> None:
    refused = _schedule(client)

    assert refused.status_code == 503, refused.text
    assert refused.json() == {
        "error": "background_work_unavailable",
        "detail": SQLITE_NO_WORKER_NOTE,
    }
    assert (_stored(client, schedules_t), _stored(client, tasks_t)) == ([], [])


def test_a_schedule_is_made_where_a_worker_can_run(
    like_postgres: None,  # noqa: ARG001
    client: TestClient,
) -> None:
    made = _schedule(client)

    assert made.status_code == 200, made.text
    assert len(_stored(client, schedules_t)) == 1


_OLD_TASKS = [
    ("resume", {"state": TaskState.ACTIVE, "paused": True}),
    ("pickup", {"state": TaskState.WAITING, "wait_kind": WaitKind.ON_USER}),
    ("reply", {"state": TaskState.WAITING, "wait_kind": WaitKind.ON_USER}),
    ("retry", {"state": TaskState.FAILED}),
]


def _act_on_an_old_task(client: TestClient, verb: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Press ``verb`` on a task an older version accepted."""
    persona = _persona(client)
    engine = _state(client).rls_engine
    with engine.connect() as conn:
        owner = str(conn.execute(select(personas_t.c.owner_id)).scalar_one())
    now = datetime.now(UTC)
    contract = Contract(goal="find a flat", bounds=ContractBounds(total_budget_micros=50_000))
    TaskStore(engine).create(
        Task(
            id="old",
            owner_id=owner,
            persona_id=persona,
            contract=contract,
            created_at=now,
            updated_at=now,
            **fields,
        )
    )
    answer = client.post(
        f"/v1/tasks/old/{verb}", json={"reply": "the north one"} if verb == "reply" else None
    )
    assert answer.status_code == 200, answer.text
    body: dict[str, Any] = answer.json()
    return body


@pytest.mark.parametrize(("verb", "fields"), _OLD_TASKS)
def test_an_old_task_is_not_carried_on(
    client: TestClient, verb: str, fields: dict[str, Any]
) -> None:
    answer = _act_on_an_old_task(client, verb, fields)

    assert (answer["changed"], answer["note"]) == (False, SQLITE_NO_WORKER_NOTE)
    assert answer["paused"] is fields.get("paused", False)
    assert (_stored(client, tasks_t), _stored(client, jobs_t)) == (["old"], [])


@pytest.mark.parametrize(("verb", "fields"), _OLD_TASKS)
def test_an_old_task_is_carried_on_where_a_worker_can_run(
    like_postgres: None,  # noqa: ARG001
    client: TestClient,
    verb: str,
    fields: dict[str, Any],
) -> None:
    answer = _act_on_an_old_task(client, verb, fields)

    assert (answer["changed"], answer["note"]) == (True, "")
    assert len(_stored(client, jobs_t)) == 1
