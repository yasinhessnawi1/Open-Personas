"""The sharing routes: no way in when switched off, the ways out always, and what they accept."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from persona.auth import AuthenticatedUser
from persona_api.app import _build_rate_limiter, create_app
from persona_api.auth import get_current_user
from persona_api.config import APIConfig, Edition
from persona_api.errors import CloudConfigRefusedError, RateLimitExceededError
from persona_api.routes import shared_personas as routes
from persona_api.services import shared_persona_service as service

sys.path.insert(0, str(Path(__file__).parents[1] / "services"))
from _shared_seed import MEMBER, OWNER, PERSONA, make_engine  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

_PID = "persona_" + "a" * 32
#: What lets somebody in. These ask the switch.
_WAYS_IN = [
    ("PUT", f"/v1/personas/{_PID}/share"),
    ("POST", f"/v1/personas/{_PID}/share/invites"),
    ("POST", "/v1/persona-invites/look"),
    ("POST", "/v1/persona-invites/accept"),
]
#: What shows a person their own part and ends it. These work without the switch.
_WAYS_OUT = [
    ("GET", f"/v1/personas/{_PID}/share"),
    ("DELETE", f"/v1/personas/{_PID}/share"),
    ("DELETE", f"/v1/personas/{_PID}/share/invites/invite_{'a' * 32}"),
    ("DELETE", f"/v1/personas/{_PID}/share/members/member_{'a' * 32}"),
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
    assert len(declared) == len(_WAYS_IN + _WAYS_OUT)


def test_it_is_off_by_default() -> None:
    assert APIConfig.model_fields["shared_personas_enabled"].default is False


def _ask(client: TestClient, method: str, path: str) -> Any:  # noqa: ANN401
    body = {"token": "t", "name": "n"} if "accept" in path else {"token": "t"}
    json = {"name": "n"} if method == "PUT" else body if method == "POST" else None
    return client.request(method, path, json=json)


@pytest.mark.parametrize(("method", "path"), _WAYS_IN)
def test_off_there_is_no_way_in(method: str, path: str) -> None:
    client = _client()
    answer = _ask(client, method, path)
    assert answer.status_code == 404  # noqa: PLR2004
    body = answer.json()
    assert (body["error"], body["detail"]) == ("sharing_off", "shared personas are not enabled")
    client.app.state.rate_limiter.check.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.parametrize(("method", "path"), _WAYS_IN + _WAYS_OUT)
@pytest.mark.parametrize("lacks", ["the hosted edition", "the platform role"])
def test_an_edition_without_sharing_has_none_of_it(method: str, path: str, lacks: str) -> None:
    edition = {"edition": Edition.community} if lacks == "the hosted edition" else {}
    client = _client(**edition)
    if not edition:
        client.app.state.platform_engine = None  # type: ignore[attr-defined]
    answer = _ask(client, method, path)
    assert answer.status_code == 404  # noqa: PLR2004
    assert answer.json()["detail"] == "shared personas are not enabled"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    found = make_engine(tmp_path)
    yield found
    found.dispose()


def _as(user: str, engine: Engine, **changes: Any) -> TestClient:  # noqa: ANN401
    """The app over a real database, signed in as ``user``."""
    client = _client(**changes)
    app: Any = client.app
    app.state.platform_engine = engine
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(id=user)
    return client


def _join(engine: Engine) -> str:
    """Somebody joined while sharing was on."""
    service.start_sharing(engine, owner_id=OWNER, persona_id=PERSONA, owner_name="Ada")
    token = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA).token
    return service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")


_SHARE = f"/v1/personas/{PERSONA}/share"


def test_off_and_never_used_shows_nothing(engine: Engine) -> None:
    assert _as(OWNER, engine).get(_SHARE).status_code == 404  # noqa: PLR2004
    assert _as(MEMBER, engine).get("/v1/shared-personas").json() == []


def test_off_a_member_still_finds_their_copy_and_can_leave(engine: Engine) -> None:
    copy_id = _join(engine)
    client = _as(MEMBER, engine)
    [mine] = client.get("/v1/shared-personas").json()
    assert (mine["id"], mine["active"], mine["paused"]) == (copy_id, True, True)
    left = client.delete(f"/v1/shared-personas/{copy_id}/membership")
    assert left.status_code == 204, left.text  # noqa: PLR2004
    [mine] = client.get("/v1/shared-personas").json()
    assert (mine["id"], mine["active"]) == (copy_id, False)


def test_off_the_owner_still_sees_who_joined_and_can_end_it(engine: Engine) -> None:
    _join(engine)
    open_one = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA)
    client = _as(OWNER, engine)
    seen = client.get(_SHARE).json()
    assert seen["paused"] is True
    [member] = seen["share"]["members"]
    for path in (f"invites/{open_one.id}", f"members/{member['id']}"):
        ended = client.delete(f"{_SHARE}/{path}")
        assert ended.status_code == 204, ended.text  # noqa: PLR2004
    seen = client.get(_SHARE).json()["share"]
    assert (seen["members"], seen["invites"]) == ([], [])
    assert client.delete(_SHARE).status_code == 204  # noqa: PLR2004
    assert client.get(_SHARE).status_code == 404, "nothing left to show"  # noqa: PLR2004


@pytest.mark.parametrize("connector", [True, False])
def test_the_owner_is_told_the_address_people_add_in_claude(
    engine: Engine, connector: bool
) -> None:
    url = "https://api.example.test/mcp"
    client = _as(OWNER, engine, shared_personas_enabled=True)
    app: Any = client.app
    app.state.config = _config(mcp_server_enabled=connector, mcp_server_url=url)
    shown = url if connector else None
    assert client.put(_SHARE, json={"name": "Ada"}).json()["connector_url"] == shown
    assert client.get(_SHARE).json()["connector_url"] == shown


def test_on_nothing_is_paused(engine: Engine) -> None:
    _join(engine)
    on = {"shared_personas_enabled": True}
    assert _as(OWNER, engine, **on).get(_SHARE).json()["paused"] is False
    [mine] = _as(MEMBER, engine, **on).get("/v1/shared-personas").json()
    assert mine["paused"] is False


def test_a_canceled_invite_opens_nothing(engine: Engine) -> None:
    service.start_sharing(engine, owner_id=OWNER, persona_id=PERSONA, owner_name="Ada")
    owner = _as(OWNER, engine, shared_personas_enabled=True)
    invited = _as(MEMBER, engine, shared_personas_enabled=True)
    made = owner.post(f"{_SHARE}/invites").json()
    look = {"token": made["token"]}
    assert invited.post("/v1/persona-invites/look", json=look).status_code == 200  # noqa: PLR2004
    canceled = owner.delete(f"{_SHARE}/invites/{made['id']}")
    assert canceled.status_code == 204, canceled.text  # noqa: PLR2004
    assert invited.post("/v1/persona-invites/look", json=look).status_code == 404  # noqa: PLR2004
    joining = invited.post("/v1/persona-invites/accept", json={**look, "name": "Bo"})
    assert joining.status_code == 404  # noqa: PLR2004
    assert owner.get(_SHARE).json()["share"]["invites"] == []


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


def test_the_app_counts_ten_tries_a_minute() -> None:
    limiter = _build_rate_limiter(_config(), None)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    for _ in range(10):
        limiter.check("u1", routes.INVITE_RATE_LIMIT_KEY, now=now)
    with pytest.raises(RateLimitExceededError):
        limiter.check("u1", routes.INVITE_RATE_LIMIT_KEY, now=now)
