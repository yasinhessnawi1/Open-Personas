"""The sharing routes: not there when off, and what they take from a request."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from persona.auth import AuthenticatedUser
from persona_api.app import create_app
from persona_api.auth import get_current_user
from persona_api.config import APIConfig, Edition
from persona_api.errors import CloudConfigRefusedError
from persona_api.routes import shared_personas as routes
from persona_api.services import shared_persona_service as service

_PID = "persona_" + "a" * 32
_ROUTES = [
    ("GET", f"/v1/personas/{_PID}/share"),
    ("PUT", f"/v1/personas/{_PID}/share"),
    ("DELETE", f"/v1/personas/{_PID}/share"),
    ("POST", f"/v1/personas/{_PID}/share/invites"),
    ("DELETE", f"/v1/personas/{_PID}/share/invites/invite_{'a' * 32}"),
    ("DELETE", f"/v1/personas/{_PID}/share/members/member_{'a' * 32}"),
    ("POST", "/v1/persona-invites/look"),
    ("POST", "/v1/persona-invites/accept"),
    ("GET", "/v1/shared-personas"),
    ("DELETE", f"/v1/shared-personas/{_PID}/membership"),
]


def _config(**changes: Any) -> APIConfig:  # noqa: ANN401
    values: dict[str, Any] = {
        "edition": Edition.cloud,
        "database_url": "postgresql+psycopg://super@db.invalid/x",
        "app_database_url": "postgresql+psycopg://app@db.invalid/x",
        "jwt_audience": "https://app.example.test",
        **changes,
    }
    return APIConfig(**values)


def _client(**changes: Any) -> TestClient:  # noqa: ANN401
    app = create_app(_config(**changes))
    app.state.platform_engine = MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(id="u1")
    limiter = MagicMock()
    limiter.check.return_value.headers.return_value = {}
    app.state.rate_limiter = limiter
    return TestClient(app)


def test_the_list_here_is_every_route() -> None:
    declared = {(m, r.path) for r in routes.router.routes for m in r.methods}  # type: ignore[attr-defined]
    assert len(declared) == len(_ROUTES)


def test_it_is_off_by_default() -> None:
    assert APIConfig.model_fields["shared_personas_enabled"].default is False


@pytest.mark.parametrize(("method", "path"), _ROUTES)
def test_off_answers_404(method: str, path: str) -> None:
    client = _client()
    body = {"token": "t", "name": "n"} if "accept" in path else {"token": "t"}
    json = {"name": "n"} if method == "PUT" else body if method == "POST" else None
    answer = client.request(method, path, json=json)
    assert answer.status_code == 404  # noqa: PLR2004
    assert answer.json()["detail"] == "shared personas are not enabled"


def test_the_community_edition_never_has_it() -> None:
    config = APIConfig(edition=Edition.community, shared_personas_enabled=True)
    assert routes.check_shared_personas_config(config) is False


def test_without_the_platform_role_it_refuses_to_start() -> None:
    config = _config(shared_personas_enabled=True, database_url="")
    with pytest.raises(CloudConfigRefusedError, match="DATABASE_URL"):
        routes.check_shared_personas_config(config)


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, dict[str, MagicMock]]:
    calls = {}
    for name in ("accept_invite", "start_sharing", "look_at_invite"):
        calls[name] = MagicMock(return_value=None)
        monkeypatch.setattr(service, name, calls[name])
    calls["accept_invite"].return_value = _PID
    calls["look_at_invite"].return_value = service.PersonaInvitePreview(
        persona_name="A", persona_role="r", shared_by="Ada", already_joined=False
    )
    return _client(shared_personas_enabled=True), calls


def test_accepting_acts_for_the_signed_in_person_only(
    on: tuple[TestClient, dict[str, MagicMock]],
) -> None:
    client, calls = on
    body = {"token": "t", "name": " Bo\n "}
    assert client.post("/v1/persona-invites/accept", json=body).json() == {"persona_id": _PID}
    assert calls["accept_invite"].call_args.kwargs == {
        "token": "t",
        "user_id": "u1",
        "member_name": "Bo",
    }
    forged = client.post("/v1/persona-invites/accept", json={**body, "user_id": "u2"})
    assert forged.status_code == 422  # noqa: PLR2004


@pytest.mark.parametrize("name", ["", "  ", "\n", "x" * 101])
def test_a_name_somebody_else_reads_must_be_one(
    on: tuple[TestClient, dict[str, MagicMock]], name: str
) -> None:
    client, calls = on
    answers = (
        client.post("/v1/persona-invites/accept", json={"token": "t", "name": name}),
        client.put(f"/v1/personas/{_PID}/share", json={"name": name}),
    )
    assert [a.status_code for a in answers] == [422, 422]
    calls["accept_invite"].assert_not_called()


def test_guessing_invites_is_rate_limited(on: tuple[TestClient, dict[str, MagicMock]]) -> None:
    client, _calls = on
    client.post("/v1/persona-invites/look", json={"token": "t"})
    client.post("/v1/persona-invites/accept", json={"token": "t", "name": "n"})
    checked = client.app.state.rate_limiter.check.call_args_list  # type: ignore[attr-defined]
    assert [c.args for c in checked] == [("u1", routes.INVITE_RATE_LIMIT_KEY)] * 2
