"""A member's copy of a shared persona is not there for any route but its own.

Every route of the app that names a persona is called on a copy by the member who owns it. The
answer must be the 404 of a persona that does not exist, so nothing is offered that a copy cannot
do: no chat, call, run, tool, file, app, schedule, edit, picture, hologram or export. A new route
fails here until somebody decides what it does with a copy.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from persona.auth import AuthenticatedUser
from persona_api.app import create_app
from persona_api.config import APIConfig
from persona_api.editions.credits_policy import UnlimitedCreditsPolicy
from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter
from persona_api.services import shared_persona_service as service
from persona_api.services import worker_gate

sys.path.insert(0, str(Path(__file__).parents[1] / "services"))
from _shared_seed import MEMBER, MEMBERS_OWN, OWNER, PERSONA, make_engine, run  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

_P = "/v1/personas/{persona_id}"
_A = "/v1/autonomy/personas/{persona_id}"
_YAML = "schema_version: '1.0'\nidentity: {name: Mine, role: r, background: b}\n"
_FILE = {"file": ("a.png", b"\x89PNG\r\n\x1a\n", "image/png")}
_FILE_ID = "0b8f0c3e-5a60-4c1e-9d0e-7a1f2b3c4d5e"
_NOBODY = "persona_" + "9" * 32
_SIGNED_IN = {"Authorization": f"Bearer {MEMBER}"}

#: What each route is sent, so that nothing but the persona can be the reason for a refusal.
_REFUSED: dict[tuple[str, str], dict[str, Any]] = {
    ("GET", _P): {},
    ("PATCH", _P): {"json": {"yaml": _YAML}},
    ("PATCH", f"{_P}/consent"): {"json": {"granted": True}},
    ("POST", f"{_P}/tools"): {"json": {"tool_name": "web_search"}},
    ("GET", f"{_P}/memories"): {},
    ("GET", f"{_P}/specialities"): {},
    ("POST", f"{_P}/skills/some_skill/consent"): {"json": {"granted": True}},
    ("POST", f"{_P}/avatar/regenerate"): {},
    ("POST", f"{_P}/hologram"): {},
    ("GET", f"{_P}/artifacts"): {},
    ("DELETE", f"{_P}/artifacts/uploads/a.png"): {},
    ("GET", f"{_P}/files/resolve"): {"params": {"ref": "uploads/a.png"}},
    ("GET", f"{_P}/files/{_FILE_ID}"): {},
    ("GET", f"{_P}/files/{_FILE_ID}/versions"): {},
    ("GET", f"{_P}/files/{_FILE_ID}/versions/1/content"): {},
    ("POST", f"{_P}/files/{_FILE_ID}/edits"): {
        "json": {
            "kind": "txt",
            "base_version": 1,
            "operations": [{"op": "append_text", "text": "x"}],
        }
    },
    ("POST", f"{_P}/files/{_FILE_ID}/rollback"): {"json": {"base_version": 2, "to_version": 1}},
    ("POST", f"{_P}/uploads"): {"files": _FILE},
    ("GET", f"{_P}/uploads/a.png"): {},
    ("POST", f"{_P}/imagegen"): {"json": {"prompt": "a map"}},
    ("POST", f"{_P}/conversations"): {"json": {"title": "t"}},
    ("POST", f"{_P}/runs"): {"json": {"task": "t"}},
    ("POST", f"{_P}/tts"): {"json": {"text": "hello"}},
    ("GET", f"{_P}/mcp-servers"): {},
    ("GET", f"{_P}/mcp-connections"): {},
    ("PUT", f"{_P}/mcp-servers/some_server"): {},
    ("DELETE", f"{_P}/mcp-servers/some_server"): {},
    ("POST", f"{_P}/adopted-apps"): {"json": {"catalog_name": "app"}},
    ("GET", f"{_A}/state"): {},
    ("POST", f"{_A}/suspend"): {},
    ("POST", f"{_A}/resume"): {},
    ("GET", f"{_A}/initiative"): {},
    ("PUT", f"{_A}/initiative"): {"json": {"dial": "propose_only"}},
}

#: Routes that take a persona's id in a query or a body instead.
_ELSEWHERE = {
    ("POST", "/v1/me/schedule"),  # refused, below
    # Filters the caller's own schedules, and a copy can have none.
    ("GET", "/v1/me/schedule/occurrences"),
    # What a member told a copy is theirs to read and to delete. That a forget offers and deletes
    # it is in unit/services/test_forget_reaches_shared_copies.py.
    ("GET", "/v1/memory/episodic"),
    ("GET", "/v1/memory/episodic/{gist_id}/members"),
    ("DELETE", "/v1/memory/episodic/{chunk_id}"),
    ("POST", "/v1/memory/nodes/{node_id}/forget"),
}


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    found = make_engine(tmp_path_factory.mktemp("copy"))
    run(
        found,
        "INSERT INTO user_mcp_servers (id, owner_id, name, url) "
        "VALUES ('some_server', :o, 's', 'https://mcp.example.test')",
        o=MEMBER,
    )
    yield found
    found.dispose()


@pytest.fixture(scope="module")
def copy_id(engine: Engine) -> str:
    """A copy somebody really joined and can talk to."""
    service.start_sharing(engine, owner_id=OWNER, persona_id=PERSONA, owner_name="Ada")
    token = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA).token
    return service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")


@pytest.fixture(scope="module")
def client(engine: Engine, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    """The app with all a route asks for before it looks at the persona."""
    # The engine here is SQLite, which is refused on its own before (R9-469).
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(worker_gate, "require_worker_database", lambda *_a, **_k: None)
    app = create_app(
        APIConfig(
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
            voice_service_url="http://voice.invalid",
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    state = app.state
    state.verify_token = _verify
    state.rate_limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=1000)
    state.credits_policy = UnlimitedCreditsPolicy()
    state.rls_engine = state.platform_engine = engine
    state.workspace_root = state.audit_root = tmp_path_factory.mktemp("files")
    state.job_queue = state.in_process_worker = None
    state.embedder = state.memory_backend = state.audit_logger = MagicMock()
    state.file_storage = state.build_agentic_loop = MagicMock()
    yield TestClient(app, raise_server_exceptions=False)
    monkeypatch.undo()


def _template(path: str) -> str:
    return (
        path.replace("some_skill", "{skill_name}")
        .replace("some_server", "{server_id}")
        .replace(_FILE_ID, "{file_id}")
        .replace("versions/1/", "versions/{version}/")
        .replace("uploads/a.png", "{ref:path}" if "artifacts" in path else "uploads/{ref:path}")
    )


def test_every_route_that_names_a_persona_is_decided(client: TestClient) -> None:
    app: Any = client.app
    found = {
        (method, route.path)
        for route in app.routes
        if "{persona_id}" in getattr(route, "path", "")
        for method in route.methods - {"HEAD"}
    }
    sharing = {(m, p) for m, p in found if "/share" in p}
    # Erasing a copy is how a member deletes it with everything they told it.
    assert found - sharing - {("DELETE", _P)} == {(m, _template(p)) for m, p in _REFUSED}


def _takes_a_persona_id(schemas: dict[str, Any], node: object, seen: frozenset[str]) -> bool:
    if isinstance(node, list):
        return any(_takes_a_persona_id(schemas, n, seen) for n in node)
    if not isinstance(node, dict):
        return False
    name = str(node.get("$ref", "")).rpartition("/")[2]
    if name and name not in seen:
        return _takes_a_persona_id(schemas, schemas[name], seen | {name})
    return "persona_id" in node.get("properties", {}) or _takes_a_persona_id(
        schemas, list(node.values()), seen
    )


def test_every_route_that_takes_an_id_elsewhere_is_decided(client: TestClient) -> None:
    app: Any = client.app
    spec = app.openapi()
    schemas = spec["components"]["schemas"]
    found = {
        (method.upper(), path)
        for path, operations in spec["paths"].items()
        for method, operation in operations.items()
        if ("query", "persona_id")
        in [(p["in"], p["name"]) for p in operation.get("parameters", [])]
        or _takes_a_persona_id(schemas, operation.get("requestBody"), frozenset())
    }
    assert found == _ELSEWHERE


@pytest.mark.parametrize(("method", "path"), _REFUSED, ids=lambda v: str(v))
def test_a_copy_is_a_404(client: TestClient, copy_id: str, method: str, path: str) -> None:
    def ask(persona_id: str) -> Any:  # noqa: ANN401
        url = path.format(persona_id=persona_id)
        return client.request(method, url, headers=_SIGNED_IN, **_REFUSED[method, path])

    refused, nobodys = ask(copy_id), ask(_NOBODY)
    assert refused.status_code == 404, refused.text  # noqa: PLR2004
    assert "persona not found" in refused.text, "refused for being a copy, not for anything else"
    assert refused.text.replace(copy_id, "") == nobodys.text.replace(_NOBODY, "")


def test_nothing_can_be_scheduled_for_a_copy(client: TestClient, copy_id: str) -> None:
    body = {
        "one_time_at": "2999-01-01T09:00:00Z",
        "timezone": "UTC",
        "persona_id": copy_id,
        "subject": "s",
        "idempotency_key": "k" * 8,
    }
    refused = client.post("/v1/me/schedule", json=body, headers=_SIGNED_IN)
    assert (refused.status_code, refused.json()["detail"]) == (404, "executor persona not found")


def test_an_ordinary_persona_keeps_its_app_routes(client: TestClient) -> None:
    """The three app routes that look at the persona first still answer its owner as before."""
    path = f"/v1/personas/{MEMBERS_OWN}"
    server = f"{path}/mcp-servers/some_server"
    assert client.put(server, headers=_SIGNED_IN).status_code == 204  # noqa: PLR2004

    listed = client.get(f"{path}/mcp-servers", headers=_SIGNED_IN)
    assert listed.status_code == 200, listed.text  # noqa: PLR2004
    assert [found["id"] for found in listed.json()] == ["some_server"]
    connected = client.get(f"{path}/mcp-connections", headers=_SIGNED_IN)
    assert connected.status_code == 200, connected.text  # noqa: PLR2004
    assert [found["server_name"] for found in connected.json()] == ["s"]

    removed = client.delete(server, headers=_SIGNED_IN)
    assert removed.status_code == 204, removed.text  # noqa: PLR2004
    assert client.get(f"{path}/mcp-servers", headers=_SIGNED_IN).json() == []
