"""An upload whose body takes longer to arrive than its login token lives.

The caller is authenticated once, before the body, and the request goes on as that person.
Only an upload does: every other request checks its token when it is handled. What may
change while a body arrives, the account itself, is still looked at again.

The token here runs out when the test says so, never by the clock.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from _rate_limit import frozen_rate_limiter
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.errors import AccountErasedError, AuthenticationError
from persona_api.middleware.rls_context import current_user_id
from persona_api.routes import uploads
from persona_api.services import persona_service, user_service

if TYPE_CHECKING:
    from fastapi import FastAPI

_PID = "persona_a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5"
_BODY = [
    b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\n'
    b"Content-Type: image/png\r\n\r\n",
    b"x" * 1024,
    b"\r\n--b--\r\n",
]


class _World:
    """The app, one login token, and what happens to them while a body arrives."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.token_valid = True
        self.erased = False
        self.handled: list[tuple[str, str | None]] = []

    async def verify(self, token: str) -> AuthenticatedUser:
        if not self.token_valid:
            raise AuthenticationError("Signature has expired")
        return AuthenticatedUser(id=token)

    def ensure_user(self, _engine: object, **_user: object) -> None:
        if self.erased:
            raise AccountErasedError("this account was deleted")

    def handle(self, *, user: AuthenticatedUser, **_kw: object) -> dict[str, Any]:
        self.handled.append((user.id, current_user_id.get()))
        return {"workspace_path": "uploads/a.png"}

    def send(self, path: str, *, method: str = "POST", then: str | None = None) -> tuple[int, int]:
        """The status, and how many parts of the body were read. ``then`` names the flag
        that turns over once the first part has arrived."""
        pending = list(_BODY)
        status: list[int] = []

        async def receive() -> dict[str, Any]:
            if not pending:
                return {"type": "http.disconnect"}
            chunk = pending.pop(0)
            if then is not None:
                setattr(self, then, then == "erased")
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

        async def reply(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status.append(message["status"])

        headers = [
            (b"authorization", b"Bearer u1"),
            (b"content-type", b"multipart/form-data; boundary=b"),
        ]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
        }
        asyncio.run(self.app(scope, receive, reply))  # type: ignore[arg-type]
        return status[0], len(_BODY) - len(pending)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    app = create_app(
        APIConfig(
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
        )
    )
    world = _World(app)
    app.state.verify_token = world.verify
    app.state.rls_engine = None
    app.state.admin_engine = object()
    app.state.rate_limiter = frozen_rate_limiter(default_limit=1000)
    monkeypatch.setattr(user_service, "ensure_user", world.ensure_user)
    monkeypatch.setattr(persona_service, "get_persona", lambda **_kw: {"id": _PID})
    monkeypatch.setattr(uploads, "_handle_image_upload", world.handle)
    return world


_UPLOAD = f"/v1/personas/{_PID}/uploads"


def test_an_upload_that_outlasts_its_token_is_handled_as_the_person_who_sent_it(
    world: _World,
) -> None:
    assert world.send(_UPLOAD, then="token_valid") == (201, len(_BODY))
    assert world.token_valid is False, "precondition: it ran out while the body arrived"
    assert world.handled == [("u1", "u1")]


def test_the_next_upload_with_that_token_is_refused_before_its_body(world: _World) -> None:
    world.send(_UPLOAD, then="token_valid")
    assert world.send(_UPLOAD) == (401, 0)
    assert len(world.handled) == 1


def test_an_account_deleted_while_the_body_arrives_is_refused(world: _World) -> None:
    assert world.send(_UPLOAD, then="erased") == (410, len(_BODY))
    assert world.handled == []


def test_reading_an_upload_still_needs_a_token_that_is_valid(world: _World) -> None:
    """The same router's GET, and any other route: checked when the request is handled."""
    world.token_valid = False
    assert world.send(f"{_UPLOAD}/uploads/a.png", method="GET")[0] == 401
    assert world.send("/v1/personas", method="GET")[0] == 401


def test_a_file_edit_whose_token_runs_out_while_its_body_arrives_is_refused(
    world: _World,
) -> None:
    """Its body has no time limit, so its token has to be good when the edit is made."""
    path = f"/v1/personas/{_PID}/files/f_1/edits"
    world.erased = True
    assert world.send(path) == (410, 0), "precondition: this route exists and authenticates first"
    world.erased = False
    assert world.send(path, then="token_valid") == (401, len(_BODY))
