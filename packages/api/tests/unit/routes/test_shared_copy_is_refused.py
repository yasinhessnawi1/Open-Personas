"""A member's copy of a shared persona is not there for any route but its own.

Every route of the app that names a persona is called on a copy by the member who owns it. The
answer must be the 404 of a persona that does not exist, so nothing is offered that a copy cannot
do: no chat, call, run, tool, file, app, schedule, edit, picture, hologram or export. A new route
fails here until somebody decides what it does with a copy.
"""

from __future__ import annotations

from collections.abc import Iterator  # noqa: TC003 - a fixture annotation
from pathlib import Path  # noqa: TC003 - a fixture annotation
from typing import Any

import pytest
from _erase_seed import OWNER, PERSONA, SIBLING, Seeded, SeedTemplates, legacy_edition
from fastapi.testclient import TestClient
from persona.auth import AuthenticatedUser
from persona_api.app import create_app
from persona_api.config import APIConfig
from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter
from sqlalchemy import text

_P = "/v1/personas/{persona_id}"
_A = "/v1/autonomy/personas/{persona_id}"
_YAML = "schema_version: '1.0'\nidentity: {name: Mine, role: r, background: b}\n"
_FILE = {"file": ("a.png", b"\x89PNG\r\n\x1a\n", "image/png")}

#: What each route is sent, so that nothing but the persona can be the reason for a refusal.
_REFUSED: dict[tuple[str, str], dict[str, Any]] = {
    ("GET", _P): {},
    ("PATCH", _P): {"json": {"yaml": _YAML}},
    ("PATCH", f"{_P}/consent"): {"json": {"consent": True}},
    ("POST", f"{_P}/tools"): {"json": {"tool": "web_search"}},
    ("GET", f"{_P}/memories"): {},
    ("GET", f"{_P}/specialities"): {},
    ("POST", f"{_P}/skills/some_skill/consent"): {"json": {"granted": True}},
    ("POST", f"{_P}/avatar/regenerate"): {},
    ("POST", f"{_P}/hologram"): {},
    ("GET", f"{_P}/artifacts"): {},
    ("GET", f"{_P}/artifacts/uploads/a.png"): {},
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
    ("POST", f"{_P}/adopted-apps"): {"json": {"name": "app"}},
    ("GET", f"{_A}/state"): {},
    ("POST", f"{_A}/suspend"): {},
    ("POST", f"{_A}/resume"): {},
    ("GET", f"{_A}/initiative"): {},
    ("PUT", f"{_A}/initiative"): {"json": {"dial": "proactive"}},
}


@pytest.fixture
def seeded(tmp_path: Path, embedder: object, erase_templates: SeedTemplates) -> Iterator[Seeded]:
    with legacy_edition(tmp_path, embedder, erase_templates) as legacy:  # type: ignore[arg-type]
        with legacy.engine.begin() as conn:
            conn.execute(
                text("UPDATE personas SET shared_from = 'share_x', yaml = :y WHERE id = :p"),
                {"p": PERSONA, "y": _YAML},
            )
            conn.execute(
                text("UPDATE personas SET yaml = :y WHERE id = :p"), {"p": SIBLING, "y": _YAML}
            )
        yield legacy


@pytest.fixture
def client(seeded: Seeded) -> TestClient:
    app = create_app(
        APIConfig(
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    state = app.state
    state.verify_token = _verify
    state.rate_limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=1000)
    state.rls_engine = state.platform_engine = seeded.engine
    state.memory_backend = seeded.memory
    state.audit_logger = seeded.audit
    state.file_storage = seeded.storage
    state.workspace_root = seeded.workspace_root
    state.audit_root = seeded.audit_root
    state.job_queue = state.in_process_worker = None
    return TestClient(app, raise_server_exceptions=False)


def _template(path: str) -> str:
    return (
        path.replace("some_skill", "{skill_name}")
        .replace("some_server", "{server_id}")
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


@pytest.mark.parametrize(("method", "path"), _REFUSED, ids=lambda v: str(v))
def test_a_copy_is_a_404(client: TestClient, method: str, path: str) -> None:
    sent = _REFUSED[method, path]
    headers = {"Authorization": f"Bearer {OWNER}"}

    def ask(persona_id: str) -> Any:  # noqa: ANN401
        return client.request(method, path.format(persona_id=persona_id), headers=headers, **sent)

    refused = ask(PERSONA)
    nobodys = ask("persona_" + "9" * 32)
    assert refused.status_code == 404, refused.text  # noqa: PLR2004
    assert refused.text.replace(PERSONA, "") == nobodys.text.replace("persona_" + "9" * 32, "")
