"""A made hologram through the real queue, worker and row security, and its race (Spec HG0).

The model is a fake; everything between the route and the stored YAML is real. The first test
runs one thing at a time and says nothing about the row lock; the second one is about it.
"""

# ruff: noqa: ANN401, ARG001, ARG002 - fixtures and protocol args
from __future__ import annotations

import asyncio
import json
import os
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi.testclient import TestClient
from persona.backends.types import ChatResponse, TokenUsage
from persona.jobs import JobRegistry
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.jobs.handlers.hologram import HOLOGRAM_JOB_TYPE, register_hologram_handler
from persona_api.jobs.queue import JobQueue
from persona_api.jobs.worker import Worker
from persona_api.middleware.rls_context import make_rls_engine
from persona_api.services import hologram_design_service, persona_service
from sqlalchemy import create_engine, text

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine
    from tests.conftest import HashEmbedder384

pytestmark = pytest.mark.integration

_USER = "u_hologram_queue"
_OTHER = "u_hologram_other"
_YAML = """\
schema_version: "1.0"
identity:
  name: Astrid
  role: lighthouse keeper
  background: Keeps the light on a small island.
"""


class _Backend:
    provider_name = "fake"
    model_name = "fake-1"

    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, messages: Any, **_: Any) -> ChatResponse:
        example = hologram_design_service.EXAMPLES[self.calls % 2]
        self.calls += 1
        return ChatResponse(
            content=json.dumps(example),
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=1.0,
        )


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> _Backend:
    fake = _Backend()
    monkeypatch.setattr(hologram_design_service, "hologram_override", lambda _config: fake)
    monkeypatch.setenv("PERSONA_API_HOLOGRAM_GENERATION_ENABLED", "true")
    return fake


@pytest.fixture
def client(
    migrated_engine: Engine, embedder: HashEmbedder384, tmp_path: Path, backend: _Backend
) -> Iterator[TestClient]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    app = create_app(
        APIConfig(
            app_database_url=app_url,
            audit_root=str(tmp_path / "audit"),
            workspace_root=tmp_path / "workspace",
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    with TestClient(app) as c:
        app.state.verify_token = _verify
        app.state.embedder = embedder
        app.state.image_backend = None
        app.state.tier_registry = None
        # The app boots without a worker here; stand in the handle the lifespan would have set.
        app.state.in_process_worker = SimpleNamespace(job_types=frozenset({HOLOGRAM_JOB_TYPE}))
        su = make_rls_engine(os.environ["DATABASE_URL"])
        with su.begin() as conn:
            for user in (_USER, _OTHER):
                conn.execute(
                    text("INSERT INTO users (id, email) VALUES (:i, :e) ON CONFLICT DO NOTHING"),
                    {"i": user, "e": f"{user}@x.test"},
                )
        yield c
        with su.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id IN (:a, :b)"), {"a": _USER, "b": _OTHER})
        su.dispose()


def _auth(user: str = _USER) -> dict[str, str]:
    return {"Authorization": f"Bearer {user}"}


def _run_worker(dispatch: Engine, backend: _Backend) -> int:
    registry = JobRegistry()
    rls_engine = create_engine(
        os.environ["APP_DATABASE_URL"].replace("+asyncpg", "+psycopg"), pool_pre_ping=True
    )
    register_hologram_handler(registry, backend=backend, queue=JobQueue(rls_engine))  # type: ignore[arg-type]
    try:
        worker = Worker(
            dispatch_engine=dispatch, rls_engine=rls_engine, registry=registry, worker_id="w-holo"
        )
        return asyncio.run(worker.run_once(batch=5))
    finally:
        rls_engine.dispose()


def _jobs(engine: Engine, persona_id: str) -> list[tuple[str, str]]:
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT idempotency_key, state FROM jobs WHERE type = :t "
                "AND payload->>'persona_id' = :p ORDER BY created_at"
            ),
            {"t": HOLOGRAM_JOB_TYPE, "p": persona_id},
        ).all()
    return [(row.idempotency_key, row.state) for row in rows]


def test_a_hologram_is_made_after_create_and_again_when_asked(
    client: TestClient, migrated_engine: Engine, backend: _Backend
) -> None:
    created = client.post("/v1/personas", json={"yaml": _YAML}, headers=_auth())
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    url = f"/v1/personas/{pid}"
    assert created.json()["hologram_status"] == "pending"
    assert _jobs(migrated_engine, pid) == [(f"hologram:{pid}:create", "queued")]
    # One at a time: asking while it is being made starts nothing.
    asked = client.post(f"{url}/hologram", headers=_auth())
    assert (asked.status_code, asked.json()) == (202, {"started": False})

    assert _run_worker(migrated_engine, backend) == 1
    first = client.get(url, headers=_auth()).json()
    assert first["hologram_status"] is None
    assert first["hologram"]["design"] == hologram_design_service.EXAMPLES[0]
    assert yaml.safe_load(first["yaml"])["identity"]["hologram"] == first["hologram"]

    # Nobody else can ask for it, and the owner's new one replaces the made one.
    assert client.post(f"{url}/hologram", headers=_auth(_OTHER)).status_code == 404
    assert client.post(f"{url}/hologram", headers=_auth()).json() == {"started": True}
    assert client.get(url, headers=_auth()).json()["hologram_status"] == "pending"
    assert _run_worker(migrated_engine, backend) == 1
    second = client.get(url, headers=_auth()).json()
    assert second["hologram"]["design"] == hologram_design_service.EXAMPLES[1]
    assert [state for _key, state in _jobs(migrated_engine, pid)] == ["succeeded", "succeeded"]

    # Never charged.
    with migrated_engine.begin() as conn:
        spent = conn.execute(
            text("SELECT count(*) FROM credit_transactions WHERE user_id = :o AND delta < 0"),
            {"o": _USER},
        ).scalar_one()
    assert spent == 0


def test_a_save_that_races_the_design_keeps_both(
    client: TestClient,
    migrated_engine: Engine,
    backend: _Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row lock: a PATCH sent while the design is being written waits for that write.

    The write is held between its read and its update. Without the lock the PATCH commits in
    that gap and the design then writes the old document over it, so the new role is lost.
    """
    created = client.post("/v1/personas", json={"yaml": _YAML}, headers=_auth())
    url = f"/v1/personas/{created.json()['id']}"
    edited = _YAML.replace("lighthouse keeper", "harbour master")
    answers: list[int] = []
    waited: list[bool] = []
    writing = threading.Event()

    def _patch() -> None:
        writing.wait(timeout=30)
        answers.append(client.patch(url, json={"yaml": edited}, headers=_auth()).status_code)

    editor = threading.Thread(target=_patch)
    real = persona_service._fingerprint  # noqa: SLF001
    calls: list[int] = []

    def _hold(identity: dict[str, object]) -> str:
        calls.append(1)
        if len(calls) == 2:  # the check before the model is the first, the locked one this
            writing.set()
            editor.join(timeout=3)
            waited.append(not answers)
        return real(identity)

    monkeypatch.setattr(persona_service, "_fingerprint", _hold)
    editor.start()
    assert _run_worker(migrated_engine, backend) == 1
    editor.join(timeout=30)
    assert waited == [True]
    assert answers == [200]
    stored = yaml.safe_load(client.get(url, headers=_auth()).json()["yaml"])
    assert stored["identity"]["role"] == "harbour master"
