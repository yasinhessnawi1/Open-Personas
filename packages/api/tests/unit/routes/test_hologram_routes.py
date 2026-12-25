"""When a hologram is made, by which door, and what the persona reads say (Spec HG0).

The app is the real router with fakes behind it: no Postgres, no worker and no model.
"""

# ruff: noqa: ANN401, ARG002, ARG005 - the fakes mirror real signatures
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient
from persona.backends.types import ChatResponse, TokenUsage
from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.config import Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.errors import register_exception_handlers
from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter
from persona_api.middleware.rls_context import current_user_id
from persona_api.routes import personas as routes
from persona_api.services.hologram_design_service import (
    EXAMPLES,
    HologramDailyCap,
    InlineDesigns,
)
from persona_runtime.errors import TierNotConfiguredError
from sqlalchemy import select

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_OWNER = "u_holo_routes"
_PERSONA = "persona_0123456789abcdef0123456789abcdef"
_IDENTITY: dict[str, Any] = {"name": "Astrid", "role": "keeper", "background": "Keeps a light."}


class _Backend:
    provider_name = "fake"
    model_name = "fake-1"

    def __init__(self) -> None:
        self.owners: list[str | None] = []
        self.fails = False

    async def chat(self, messages: Any, **_: Any) -> ChatResponse:
        self.owners.append(current_user_id.get())
        if self.fails:
            raise RuntimeError("provider down")
        return ChatResponse(
            content=json.dumps(EXAMPLES[0]),
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            model="fake-1",
            provider="fake",
            latency_ms=1.0,
        )


class _Registry:
    """A tier registry with one tier, ``mid``."""

    def __init__(self, backend: _Backend) -> None:
        self._backend = backend

    def get(self, tier: str) -> _Backend:
        if tier != "mid":
            raise TierNotConfiguredError(tier)
        return self._backend


class _Queue:
    def __init__(self) -> None:
        self.enqueued: list[dict[str, Any]] = []
        self.current: Any = None

    def enqueue(self, **kwargs: Any) -> None:
        self.enqueued.append(kwargs)

    def latest(self, **_: Any) -> Any:
        return self.current


def _yaml(**identity: Any) -> str:
    return yaml.safe_dump({"schema_version": "1.0", "identity": {**_IDENTITY, **identity}})


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "routes.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="o@example.test")
    yield eng
    eng.dispose()


def _insert(engine: Engine, document: str) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            personas_t.insert().values(
                id=_PERSONA,
                owner_id=_OWNER,
                yaml=document,
                schema_version="1.0",
                created_at=now,
                updated_at=now,
            )
        )


def _hologram(engine: Engine) -> Any:
    with engine.begin() as conn:
        raw = conn.execute(select(personas_t.c.yaml).where(personas_t.c.id == _PERSONA)).scalar()
    return yaml.safe_load(str(raw))["identity"].get("hologram")


@pytest.fixture
def state(engine: Engine) -> SimpleNamespace:
    backend = _Backend()
    return SimpleNamespace(
        backend=backend,
        rls_engine=engine,
        embedder=object(),
        audit_root="audit",
        config=SimpleNamespace(
            edition=Edition.community,
            hologram_generation_enabled=True,
            hologram_tier="mid",
            hologram_model=None,
            hologram_daily_limit=20,
            avatar_generation_enabled=False,
        ),
        tier_registry=_Registry(backend),
        free_tier_registry=None,
        job_queue=None,
        in_process_worker=None,
        inline_holograms=InlineDesigns(),
        inline_avatars=InlineDesigns(),
        rate_limiter=RateLimiter(InMemoryRateLimitStore(), per_endpoint={"author": 3}),
    )


@pytest.fixture(autouse=True)
def _around_the_routes(monkeypatch: pytest.MonkeyPatch, engine: Engine) -> None:
    """Replace what is not under test: memory indexing, the voice pick, counts, pings."""

    def _create(*, yaml_str: str, **_: Any) -> str:
        _insert(engine, yaml_str)
        return _PERSONA

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(routes.persona_service, "create_persona", _create)
    monkeypatch.setattr(routes.voice_assignment_service, "maybe_assign_voice", _nothing)
    monkeypatch.setattr(
        routes.notifications_service, "publish_sidebar_changed", lambda *a, **k: None
    )
    monkeypatch.setattr(routes, "_tier_registry", lambda _r: None)
    monkeypatch.setattr(routes, "_tasks_run_count", lambda *_a: 0)
    monkeypatch.setattr(routes, "_memory_count", lambda *_a: 0)
    monkeypatch.setattr(routes, "_remap_voice_after_response", _nothing)


@pytest.fixture
def client(state: SimpleNamespace) -> TestClient:
    app = FastAPI()
    app.include_router(routes.router)
    register_exception_handlers(app)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(id=_OWNER, email=None)
    for name, value in vars(state).items():
        setattr(app.state, name, value)
    return TestClient(app)


def _create(client: TestClient, **identity: Any) -> dict[str, Any]:
    response = client.post("/v1/personas", json={"yaml": _yaml(**identity)})
    assert response.status_code == 201, response.text
    return response.json()


def _with_worker(client: TestClient) -> _Queue:
    queue = _Queue()
    client.app.state.job_queue = queue  # type: ignore[attr-defined]
    client.app.state.in_process_worker = SimpleNamespace(  # type: ignore[attr-defined]
        job_types=frozenset({"hologram_design"})
    )
    return queue


def _press(client: TestClient) -> Any:
    return client.post(f"/v1/personas/{_PERSONA}/hologram")


# -- create -----------------------------------------------------------------


def test_a_new_persona_gets_a_design_after_the_response(client: TestClient, engine: Engine) -> None:
    created = _create(client)
    assert (created["hologram"], created["hologram_status"]) == (None, "pending")
    read = client.get(f"/v1/personas/{_PERSONA}").json()
    assert read["hologram"] == {"figure": "made", "design": EXAMPLES[0]}
    assert read["hologram_status"] is None
    assert _hologram(engine) == read["hologram"]


def test_a_new_persona_is_queued_where_a_worker_can_run_it(
    client: TestClient, state: SimpleNamespace
) -> None:
    queue = _with_worker(client)
    assert _create(client)["hologram_status"] == "pending"
    (job,) = queue.enqueued
    assert (job["type"], job["owner_id"]) == ("hologram_design", _OWNER)
    assert job["idempotency_key"] == f"hologram:{_PERSONA}:create"
    assert state.backend.owners == []


def test_a_worker_without_the_handler_never_gets_the_job(
    client: TestClient, state: SimpleNamespace
) -> None:
    queue = _with_worker(client)
    client.app.state.in_process_worker = SimpleNamespace(  # type: ignore[attr-defined]
        job_types=frozenset({"synthesis"})
    )
    _create(client)
    assert queue.enqueued == []
    assert len(state.backend.owners) == 1


def test_a_human_feminine_persona_gets_the_person_without_a_model(
    client: TestClient, state: SimpleNamespace
) -> None:
    queue = _with_worker(client)
    created = _create(client, presentation={"form": "human", "presents": "feminine"})
    assert (created["hologram"], created["hologram_status"]) == ({"figure": "person"}, None)
    assert (queue.enqueued, state.backend.owners) == ([], [])


def test_a_chosen_hologram_is_left_alone(client: TestClient, state: SimpleNamespace) -> None:
    created = _create(client, hologram={"figure": "oak"})
    assert (created["hologram"], created["hologram_status"]) == ({"figure": "oak"}, None)
    assert state.backend.owners == []


def test_switched_off_or_without_a_model_a_create_makes_nothing(
    client: TestClient, state: SimpleNamespace, engine: Engine
) -> None:
    state.config.hologram_generation_enabled = False
    assert _create(client)["hologram_status"] is None
    with engine.begin() as conn:
        conn.execute(personas_t.delete())
    state.config.hologram_generation_enabled = True
    client.app.state.tier_registry = None  # type: ignore[attr-defined]
    assert _create(client)["hologram_status"] is None
    assert _hologram(engine) is None
    assert state.backend.owners == []


@pytest.mark.parametrize("where", ["queue", "model", "write"])
def test_a_persona_is_created_whatever_breaks(
    client: TestClient, state: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    def _down(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("down")

    identity: dict[str, Any] = {}
    if where == "queue":
        _with_worker(client)
        monkeypatch.setattr(routes, "enqueue_hologram_create", _down)
    elif where == "model":
        state.backend.fails = True
    else:
        monkeypatch.setattr(routes.persona_service, "set_hologram", _down)
        identity = {"presentation": {"form": "human", "presents": "feminine"}}
    assert _create(client, **identity)["id"] == _PERSONA
    read = client.get(f"/v1/personas/{_PERSONA}").json()
    # Only a design that was started can fail; the web then offers to try again.
    assert (read["hologram"], read["hologram_status"]) == (
        None,
        "failed" if where == "model" else None,
    )


# -- the owner asks for a new one -------------------------------------------


def test_asking_replaces_even_a_made_design(client: TestClient, engine: Engine) -> None:
    _insert(engine, _yaml(hologram={"figure": "made", "design": EXAMPLES[1]}))
    response = _press(client)
    assert (response.status_code, response.json()) == (202, {"started": True})
    assert _hologram(engine)["design"]["name"] == EXAMPLES[0]["name"]


def test_asking_queues_the_job_with_what_it_may_replace(client: TestClient, engine: Engine) -> None:
    _insert(engine, _yaml(hologram={"figure": "star"}))
    queue = _with_worker(client)
    assert _press(client).status_code == 202
    (job,) = queue.enqueued
    assert job["payload"]["replaces"] == routes.persona_service.hologram_fingerprint(
        _yaml(hologram={"figure": "star"})
    )


def test_a_second_request_while_one_is_made_starts_nothing(
    client: TestClient, state: SimpleNamespace, engine: Engine
) -> None:
    _insert(engine, _yaml())
    state.inline_holograms.claim(_PERSONA)
    assert client.get(f"/v1/personas/{_PERSONA}").json()["hologram_status"] == "pending"
    response = _press(client)
    assert (response.status_code, response.json()) == (202, {"started": False})
    assert state.backend.owners == []


def test_a_failed_design_leaves_room_for_the_next(
    client: TestClient, state: SimpleNamespace, engine: Engine
) -> None:
    _insert(engine, _yaml())
    state.backend.fails = True
    assert _press(client).json() == {"started": True}
    assert client.get(f"/v1/personas/{_PERSONA}").json()["hologram_status"] == "failed"
    state.backend.fails = False
    assert _press(client).json() == {"started": True}
    assert _hologram(engine)["figure"] == "made"
    assert client.get(f"/v1/personas/{_PERSONA}").json()["hologram_status"] is None


def test_a_missing_or_foreign_persona_is_a_404(client: TestClient) -> None:
    assert _press(client).status_code == 404


def test_switched_off_or_without_a_model_asking_is_a_503(
    client: TestClient, state: SimpleNamespace, engine: Engine
) -> None:
    _insert(engine, _yaml())
    state.config.hologram_generation_enabled = False
    assert _press(client).status_code == 503
    state.config.hologram_generation_enabled = True
    state.config.hologram_tier = "frontier"
    assert _press(client).status_code == 503
    assert state.backend.owners == []


def test_a_model_override_needs_no_tier(
    client: TestClient,
    state: SimpleNamespace,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert(engine, _yaml())
    queue = _with_worker(client)
    monkeypatch.setenv("PERSONA_OPENROUTER_API_KEY", "sk-or-test")
    state.config.hologram_tier = "frontier"
    state.config.hologram_model = "openrouter/z-ai/glm-4.6"
    assert _press(client).status_code == 202
    assert len(queue.enqueued) == 1


def test_asking_shares_the_authoring_rate_limit(client: TestClient, engine: Engine) -> None:
    _insert(engine, _yaml())
    assert [_press(client).status_code for _ in range(4)] == [202, 202, 202, 429]


@pytest.mark.parametrize(
    ("edition", "expected"), [(Edition.cloud, _OWNER), (Edition.community, None)]
)
def test_the_inline_design_runs_as_the_owner_in_cloud(
    state: SimpleNamespace, engine: Engine, edition: Edition, expected: str | None
) -> None:
    """Background tasks run after the request's owner scope is gone, so it is bound again."""
    _insert(engine, _yaml())
    state.config.edition = edition
    request: Any = SimpleNamespace(app=SimpleNamespace(state=state))
    tasks = BackgroundTasks()
    outer = current_user_id.get()
    assert routes._start_hologram_inline(  # noqa: SLF001
        request, tasks, owner_id=_OWNER, persona_id=_PERSONA, replaces="none"
    )
    asyncio.run(tasks())
    assert state.backend.owners == [expected or outer]
    assert current_user_id.get() == outer


# -- reads ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hologram", "expected"),
    [
        (None, None),
        ({"figure": "robot"}, {"figure": "robot"}),
        ({"figure": "made", "design": EXAMPLES[1]}, {"figure": "made", "design": EXAMPLES[1]}),
        ({"figure": "made"}, None),
        ({"figure": "someone famous"}, None),
        ("star", None),
        ([1, 2], None),
    ],
)
def test_the_list_and_the_detail_agree_and_never_break(
    client: TestClient, engine: Engine, hologram: Any, expected: Any
) -> None:
    _insert(engine, _yaml(**({} if hologram is None else {"hologram": hologram})))
    detail = client.get(f"/v1/personas/{_PERSONA}")
    listed = client.get("/v1/personas")
    assert (detail.status_code, listed.status_code) == (200, 200)
    assert detail.json()["hologram"] == expected
    assert [row["hologram"] for row in listed.json()] == [expected]


def test_the_api_schema_describes_a_part(client: TestClient) -> None:
    """The web's types come from this schema; the records' own serializer must not hide it."""
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    assert set(schemas["HologramPart"]["properties"]) >= {"shape", "at", "size", "move"}
    assert schemas["HologramPart"]["required"] == ["shape"]


# -- the daily cap and the switch -------------------------------------------


def _used_up(state: SimpleNamespace) -> None:
    state.config.hologram_daily_limit = 1
    HologramDailyCap(state.rls_engine, per_day=1).take(_OWNER)


@pytest.mark.parametrize("worker", [True, False])
def test_over_the_daily_cap_a_create_skips_the_design_and_asking_is_a_429(
    client: TestClient, state: SimpleNamespace, engine: Engine, worker: bool
) -> None:
    queue = _with_worker(client) if worker else _Queue()
    _used_up(state)
    created = _create(client)
    assert (created["hologram"], created["hologram_status"]) == (None, None)
    refused = _press(client)
    assert refused.status_code == 429
    assert refused.json()["error"] == "rate_limit_exceeded"
    assert int(refused.headers["Retry-After"]) > 0
    assert (queue.enqueued, state.backend.owners, _hologram(engine)) == ([], [], None)


def test_creates_and_requests_share_one_count(client: TestClient, state: SimpleNamespace) -> None:
    state.config.hologram_daily_limit = 2
    _create(client)
    assert [_press(client).status_code for _ in range(2)] == [202, 429]
    assert len(state.backend.owners) == 2


def test_a_press_while_one_is_made_is_not_counted(
    client: TestClient, state: SimpleNamespace, engine: Engine
) -> None:
    _insert(engine, _yaml())
    state.config.hologram_daily_limit = 1
    state.inline_holograms.claim(_PERSONA)
    assert _press(client).json() == {"started": False}
    state.inline_holograms.release(_PERSONA)
    assert _press(client).json() == {"started": True}


def test_an_inline_design_switched_off_before_it_runs_asks_no_model(
    state: SimpleNamespace, engine: Engine
) -> None:
    _insert(engine, _yaml())
    request: Any = SimpleNamespace(app=SimpleNamespace(state=state))
    tasks = BackgroundTasks()
    routes._start_hologram_inline(  # noqa: SLF001
        request, tasks, owner_id=_OWNER, persona_id=_PERSONA, replaces="none"
    )
    state.config.hologram_generation_enabled = False
    asyncio.run(tasks())
    assert state.backend.owners == []
    assert state.inline_holograms.active(_PERSONA) is False
    assert state.inline_holograms.failed(_PERSONA, stored="none") is False
