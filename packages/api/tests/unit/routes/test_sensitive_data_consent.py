"""The one-time explicit consent for sensitive data (D-OWNER-12-10-b, ruling 8).

GDPR Article 9 data (health, beliefs, sexual life, ethnicity and the like) may be processed
on explicit consent. Before the first message the web app explains what that data is, why
personas process it and how to delete it, and asks: agree, or not now. The api keeps the
answer, its time and the id of the wording the user saw, on the user's own row:

- the choice and the wording id come from the request; the time is the server's;
- the profile read returns all three, so the web knows whether to ask;
- either answer can replace the other in one request (Article 7(3): withdrawing is as
  easy as giving), and every answer is appended to a history in the same write, so what
  the user had agreed to between two answers stays provable (Article 7(1));
- an unknown choice, or a wording id the server does not know, is a 422 and nothing is
  written; the web's own id is one the server knows;
- the latest answer lives on ``users`` and the history cascades from it, so the account
  erasure's row delete takes both.

No database: the user service is monkeypatched, or run on an in-memory SQLite ``users``.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.db.community import build_community_metadata
from persona_api.db.models import sensitive_data_consent_history, users
from persona_api.routes import me as me_routes
from persona_api.schemas import SensitiveDataConsentRequest
from persona_api.sensitive_data import (
    CURRENT_SENSITIVE_DATA_VERSION,
    KNOWN_SENSITIVE_DATA_VERSIONS,
)
from persona_api.services import user_service
from pydantic import ValidationError
from sqlalchemy import DateTime, Text, create_engine, insert, select

_DB = "postgresql+psycopg://super@localhost/persona_shell"
_APP_DB = "postgresql+psycopg://persona_app@localhost/persona_shell"
_AUTH = {"Authorization": "Bearer u1"}
_VERSION = CURRENT_SENSITIVE_DATA_VERSION
_WEB_CONSTANT = (
    Path(__file__).resolve().parents[4] / "web" / "src" / "lib" / "sensitive-data-consent.ts"
)


async def _verify(token: str) -> AuthenticatedUser:
    return AuthenticatedUser(id=token, email=None)


def _client() -> TestClient:
    app = create_app(APIConfig(database_url=_DB, app_database_url=_APP_DB))
    app.state.verify_token = _verify  # type: ignore[attr-defined]
    app.state.rls_engine = None  # no lifespan, no DB
    return TestClient(app)


def _moment(value: object) -> datetime:
    """A stored time as an aware datetime: SQLite (the community edition) returns text."""
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    assert isinstance(parsed, datetime)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _profile(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "u1",
        "email": "u1@x.test",
        "created_at": datetime(2026, 12, 1, tzinfo=UTC),
        "sensitive_data_consent": None,
        "sensitive_data_consent_at": None,
        "sensitive_data_consent_version": None,
    }
    row.update(overrides)
    return row


# --- the request body ---------------------------------------------------------------


@pytest.mark.parametrize("choice", ["agreed", "declined"])
def test_both_answers_are_accepted(choice: str) -> None:
    body = SensitiveDataConsentRequest.model_validate(
        {"choice": choice, "wording_version": _VERSION}
    )
    assert body.choice == choice


@pytest.mark.parametrize(
    "body",
    [
        {"choice": "maybe", "wording_version": _VERSION},
        {"choice": "agreed"},
        {"choice": "agreed", "wording_version": ""},
        {"choice": "agreed", "wording_version": "x" * 41},
        {"choice": "agreed", "wording_version": "Has Spaces"},
        {"choice": "agreed", "wording_version": "sensitive-data-2020-01-01"},
        {"choice": "agreed", "wording_version": _VERSION, "consent_at": "2020-01-01"},
    ],
)
def test_a_malformed_answer_is_refused(body: dict[str, object]) -> None:
    """The time is never the client's to set, and the wording id must be a known one."""
    with pytest.raises(ValidationError):
        SensitiveDataConsentRequest.model_validate(body)


# --- the route ------------------------------------------------------------------------


def test_the_route_records_the_answer_and_returns_the_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def _record(_engine: object, **kwargs: Any) -> dict[str, object]:  # noqa: ANN401
        calls.append(kwargs)
        return _profile(
            sensitive_data_consent=kwargs["choice"],
            sensitive_data_consent_at=kwargs["at"],
            sensitive_data_consent_version=kwargs["wording_version"],
        )

    monkeypatch.setattr(me_routes.user_service, "record_sensitive_data_consent", _record)
    before = datetime.now(UTC)

    resp = _client().put(
        "/v1/me/sensitive-data-consent",
        headers=_AUTH,
        json={"choice": "agreed", "wording_version": _VERSION},
    )

    assert resp.status_code == 200
    (kwargs,) = calls
    assert kwargs["user_id"] == "u1"
    assert kwargs["choice"] == "agreed"
    assert kwargs["wording_version"] == _VERSION
    assert before <= kwargs["at"] <= datetime.now(UTC)  # the server's clock
    body = resp.json()
    assert body["sensitive_data_consent"] == "agreed"
    assert body["sensitive_data_consent_version"] == _VERSION
    assert body["sensitive_data_consent_at"] is not None


def test_the_route_refuses_a_malformed_answer_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(
        me_routes.user_service,
        "record_sensitive_data_consent",
        lambda *_a, **kw: calls.append(kw),
    )

    resp = _client().put("/v1/me/sensitive-data-consent", headers=_AUTH, json={"choice": "yes"})

    assert resp.status_code == 422
    assert calls == []


def test_the_route_needs_a_signed_in_user() -> None:
    resp = _client().put(
        "/v1/me/sensitive-data-consent", json={"choice": "agreed", "wording_version": _VERSION}
    )
    assert resp.status_code == 401


def test_the_profile_read_carries_the_recorded_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    at = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    monkeypatch.setattr(
        me_routes.user_service,
        "get_user_profile",
        lambda *_a, **_kw: _profile(
            sensitive_data_consent="declined",
            sensitive_data_consent_at=at,
            sensitive_data_consent_version=_VERSION,
        ),
    )

    body = _client().get("/v1/me/profile", headers=_AUTH).json()

    assert body["sensitive_data_consent"] == "declined"
    assert body["sensitive_data_consent_version"] == _VERSION
    assert datetime.fromisoformat(body["sensitive_data_consent_at"]) == at


def test_the_profile_read_says_when_no_answer_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(me_routes.user_service, "get_user_profile", lambda *_a, **_kw: _profile())

    body = _client().get("/v1/me/profile", headers=_AUTH).json()

    assert body["sensitive_data_consent"] is None
    assert body["sensitive_data_consent_at"] is None


# --- the service, on a real users table ------------------------------------------------


@pytest.fixture
def sqlite_users() -> Any:  # noqa: ANN401
    engine = create_engine("sqlite://")
    # The community view: SQLite cannot run the Postgres ``gen_random_uuid()`` default.
    community = build_community_metadata()
    community.create_all(
        engine,
        tables=[community.tables["users"], community.tables["sensitive_data_consent_history"]],
    )
    with engine.begin() as conn:
        conn.execute(insert(users).values(id="u1", email="u1@x.test"))
        conn.execute(insert(users).values(id="u2", email="u2@x.test"))
    return engine


def test_the_service_stores_the_answer_and_its_time(sqlite_users: Any) -> None:  # noqa: ANN401
    at = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    row = user_service.record_sensitive_data_consent(
        sqlite_users, user_id="u1", choice="agreed", wording_version=_VERSION, at=at
    )

    assert row is not None
    assert row["sensitive_data_consent"] == "agreed"
    assert row["sensitive_data_consent_version"] == _VERSION
    assert _moment(row["sensitive_data_consent_at"]) == at
    other = user_service.get_user_profile(sqlite_users, user_id="u2")
    assert other is not None
    assert other["sensitive_data_consent"] is None  # only the caller's row


def test_withdrawing_is_one_call_like_giving(sqlite_users: Any) -> None:  # noqa: ANN401
    """Article 7(3): the later answer replaces the earlier one, with its own time."""
    first = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    later = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
    user_service.record_sensitive_data_consent(
        sqlite_users, user_id="u1", choice="agreed", wording_version=_VERSION, at=first
    )

    row = user_service.record_sensitive_data_consent(
        sqlite_users, user_id="u1", choice="declined", wording_version=_VERSION, at=later
    )

    assert row is not None
    assert row["sensitive_data_consent"] == "declined"
    assert _moment(row["sensitive_data_consent_at"]) == later


# --- where it lives: erased with the account ------------------------------------------------


def test_the_latest_answer_lives_on_the_users_row() -> None:
    """The account erasure deletes the ``users`` row (its ``row`` step), so the latest
    answer goes with the account; the history cascades from that row (migration contract)."""
    names = (
        "sensitive_data_consent",
        "sensitive_data_consent_at",
        "sensitive_data_consent_version",
    )
    for name in names:
        assert name in users.columns
        assert users.c[name].nullable is True  # no answer yet is a valid state
    assert isinstance(users.c["sensitive_data_consent"].type, Text)
    at_type = users.c["sensitive_data_consent_at"].type
    assert isinstance(at_type, DateTime)
    assert at_type.timezone is True


# --- the history: every answer, in order (Article 7(1)) ---------------------------------


def _history(engine: Any, owner: str) -> list[tuple[str, str, datetime]]:  # noqa: ANN401
    t = sensitive_data_consent_history.c
    with engine.connect() as conn:
        rows = conn.execute(
            select(t.choice, t.wording_version, t.answered_at)
            .where(t.owner_id == owner)
            .order_by(t.answered_at)
        ).all()
    return [(r[0], r[1], _moment(r[2])) for r in rows]


def test_every_answer_is_kept_in_order_beside_the_latest(sqlite_users: Any) -> None:  # noqa: ANN401
    """The users row shows only the latest; the history shows the user had agreed between."""
    times = [datetime(2026, 12, d, 9, 0, tzinfo=UTC) for d in (10, 11, 12)]
    for choice, at in zip(("agreed", "declined", "agreed"), times, strict=True):
        user_service.record_sensitive_data_consent(
            sqlite_users, user_id="u1", choice=choice, wording_version=_VERSION, at=at
        )

    assert _history(sqlite_users, "u1") == [
        ("agreed", _VERSION, times[0]),
        ("declined", _VERSION, times[1]),
        ("agreed", _VERSION, times[2]),
    ]
    assert _history(sqlite_users, "u2") == []


def test_no_history_is_written_for_a_user_row_that_is_not_there(
    sqlite_users: Any,  # noqa: ANN401
) -> None:
    row = user_service.record_sensitive_data_consent(
        sqlite_users,
        user_id="ghost",
        choice="agreed",
        wording_version=_VERSION,
        at=datetime(2026, 12, 10, tzinfo=UTC),
    )
    assert row is None
    assert _history(sqlite_users, "ghost") == []


# --- the wording ids: the server knows the one the web shows ---------------------------------


def test_the_webs_wording_id_is_one_the_server_accepts() -> None:
    """The web sends its constant with every answer; were it missing here, every answer from
    the dialog and the Settings card would be a 422."""
    source = _WEB_CONSTANT.read_text(encoding="utf-8")
    match = re.search(r'SENSITIVE_DATA_CONSENT_VERSION = "([^"]+)"', source)
    assert match is not None, "the web constant moved: update this test's path"
    assert match.group(1) in KNOWN_SENSITIVE_DATA_VERSIONS
    assert match.group(1) == CURRENT_SENSITIVE_DATA_VERSION


def test_the_route_refuses_an_unknown_wording_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr(
        me_routes.user_service,
        "record_sensitive_data_consent",
        lambda *_a, **kw: calls.append(kw),
    )

    r = _client().put(
        "/v1/me/sensitive-data-consent",
        json={"choice": "agreed", "wording_version": "sensitive-data-1999-01-01"},
        headers=_AUTH,
    )

    assert r.status_code == 422
    assert r.json()["error"] == "validation_error"
    assert calls == []
