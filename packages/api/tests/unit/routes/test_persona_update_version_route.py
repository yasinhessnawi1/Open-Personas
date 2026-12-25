"""The editor's save carries the ``updated_at`` it loaded, through JSON, intact (R9-359).

``GET /v1/personas/{id}`` hands out ``updated_at`` as an ISO 8601 string with every
microsecond; the editor keeps that string as it is and sends it back as
``expected_updated_at``; the request model parses it into the same instant. A save whose
stamp is no longer the stored one answers 409 with the usual error body and the code
``persona_changed_elsewhere``, and writes nothing.

Runs the real routes on the community SQLite; the memory re-index is stubbed (the YAML is
what is under test).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import yaml
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig, Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter
from persona_api.services import persona_service
from persona_api.services.hologram_design_service import InlineDesigns
from sqlalchemy import select, update

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.schema.persona import Persona
    from sqlalchemy.engine import Engine

_OWNER = "owner-version-route"
_PERSONA = "persona_" + "5" * 32
_YAML = """\
schema_version: "1.0"
identity:
  name: Astrid
  role: assistant
  background: A helper for the version route test.
tools:
  - web_search
"""
#: A stored stamp whose microseconds a millisecond clock (a JS ``Date``) would lose.
_STORED_STAMP = datetime(2026, 12, 12, 21, 0, 5, 123456, tzinfo=UTC)
_AUTH = {"Authorization": f"Bearer {_OWNER}"}


class _Registry:
    def load_persona(self, persona: Persona) -> None:
        _ = persona


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    monkeypatch.setattr(persona_service, "_build_registry", lambda *_a, **_k: _Registry())
    engine = make_community_engine(tmp_path / "version-route.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_OWNER, email="owner@example.test")
    with engine.begin() as conn:
        conn.execute(
            personas_t.insert().values(
                id=_PERSONA,
                owner_id=_OWNER,
                yaml=_YAML,
                schema_version="1.0",
                updated_at=_STORED_STAMP,
            )
        )
    yield engine
    engine.dispose()


@pytest.fixture
def client(engine: Engine, tmp_path: Path) -> TestClient:
    app = create_app(
        APIConfig(
            database_url="postgresql+psycopg://u:p@localhost:1/none",  # never connected
            app_database_url="postgresql+psycopg://persona_app@localhost:1/none",
            edition=Edition.cloud,
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    app.state.verify_token = _verify
    app.state.rls_engine = engine
    app.state.platform_engine = engine
    app.state.embedder = None
    app.state.audit_root = tmp_path
    app.state.inline_avatars = InlineDesigns()
    app.state.rate_limiter = RateLimiter(
        InMemoryRateLimitStore(), default_limit=1000, per_endpoint={}
    )
    return TestClient(app)


def _detail(client: TestClient) -> dict[str, object]:
    resp = client.get(f"/v1/personas/{_PERSONA}", headers=_AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body, dict)
    return body


def _patch(client: TestClient, doc_yaml: str, expected: object) -> object:
    body: dict[str, object] = {"yaml": doc_yaml}
    if expected is not None:
        body["expected_updated_at"] = expected
    return client.patch(f"/v1/personas/{_PERSONA}", json=body, headers=_AUTH)


def _renamed(name: str) -> str:
    doc = yaml.safe_load(_YAML)
    doc["identity"]["name"] = name
    return yaml.safe_dump(doc, sort_keys=False)


def test_the_loaded_stamp_keeps_its_microseconds_and_a_save_with_it_goes_through(
    client: TestClient,
) -> None:
    loaded = _detail(client)["updated_at"]
    assert isinstance(loaded, str)
    assert ".123456" in loaded, "every microsecond is in the JSON"

    resp = _patch(client, _renamed("Astrid Renamed"), loaded)

    assert resp.status_code == 200, resp.text  # type: ignore[attr-defined]
    saved = resp.json()  # type: ignore[attr-defined]
    assert saved["updated_at"] != loaded
    assert saved["updated_at"] == _detail(client)["updated_at"]
    # The next save sends the stamp the response handed back.
    again = _patch(client, _renamed("Astrid Again"), saved["updated_at"])
    assert again.status_code == 200, again.text  # type: ignore[attr-defined]


def test_a_stale_stamp_is_a_409_with_the_usual_error_body(
    client: TestClient, engine: Engine
) -> None:
    loaded = _detail(client)["updated_at"]
    with engine.begin() as conn:  # a write elsewhere, one microsecond later
        conn.execute(
            update(personas_t)
            .where(personas_t.c.id == _PERSONA)
            .values(
                yaml=_YAML + "  - datetime\n",
                updated_at=datetime(2026, 12, 12, 21, 0, 5, 123457, tzinfo=UTC),
            )
        )

    resp = _patch(client, _renamed("Astrid Renamed"), loaded)

    assert resp.status_code == 409, resp.text  # type: ignore[attr-defined]
    body = resp.json()  # type: ignore[attr-defined]
    assert body["error"] == "persona_changed_elsewhere"
    assert isinstance(body["detail"], str)
    assert body["detail"]
    with engine.connect() as conn:
        stored = conn.execute(
            select(personas_t.c.yaml).where(personas_t.c.id == _PERSONA)
        ).scalar_one()
    assert "datetime" in stored
    assert "Astrid Renamed" not in stored


def test_a_save_without_the_stamp_goes_through_as_before(
    client: TestClient, engine: Engine
) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(personas_t)
            .where(personas_t.c.id == _PERSONA)
            .values(updated_at=datetime(2026, 12, 12, 21, 30, tzinfo=UTC))
        )

    resp = _patch(client, _renamed("Astrid Renamed"), None)

    assert resp.status_code == 200, resp.text  # type: ignore[attr-defined]


def test_a_stamp_that_is_not_a_time_is_a_422(client: TestClient) -> None:
    resp = _patch(client, _renamed("Astrid Renamed"), "yesterday")

    assert resp.status_code == 422  # type: ignore[attr-defined]


class _Chunks:
    """An in-memory chunk transport for the grant's consent audit."""

    def __init__(self) -> None:
        self.rows: dict[str, object] = {}

    def upsert(self, *, persona_id: str, store_kind: str, chunks: list[object]) -> None:
        _ = (persona_id, store_kind)
        self.rows.update({getattr(chunk, "id", str(i)): chunk for i, chunk in enumerate(chunks)})

    def get_by_logical_ids(
        self, *, persona_id: str, store_kind: str, logical_ids: list[str]
    ) -> list[object]:
        _ = (persona_id, store_kind, logical_ids)
        return []


def test_the_response_is_the_version_this_save_wrote_even_when_a_grant_lands_after_it(
    client: TestClient, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grant that commits after the save's lock is released is not in the save's answer.

    The re-index runs after the save's transaction. A tool granted in chat in that gap must
    not show up in the response: the editor would keep the grant's stamp with a document
    that has no grant, and its next save would be accepted and drop the grant.
    """
    from persona.audit import MemoryAuditLogger
    from persona_api.services import tool_consent_service

    granted: list[bool] = []

    class _GrantingRegistry:
        def load_persona(self, persona: Persona) -> None:
            _ = persona
            granted.append(
                tool_consent_service.grant_tool_consent(
                    rls_engine=engine,
                    embedder=None,  # type: ignore[arg-type]
                    audit_root=tmp_path,
                    persona_id=_PERSONA,
                    owner_id=_OWNER,
                    tool_name="datetime",
                    written_by=_OWNER,
                    now=datetime(2026, 12, 12, 21, 0, 6, tzinfo=UTC),
                    memory_backend=_Chunks(),  # type: ignore[arg-type]
                    audit_logger=MemoryAuditLogger(),
                )
            )

    loaded = _detail(client)["updated_at"]
    renamed = _renamed("Astrid Renamed")
    monkeypatch.setattr(persona_service, "_build_registry", lambda *_a, **_k: _GrantingRegistry())
    resp = _patch(client, renamed, loaded)
    monkeypatch.setattr(persona_service, "_build_registry", lambda *_a, **_k: _Registry())

    assert resp.status_code == 200, resp.text  # type: ignore[attr-defined]
    assert granted == [True], "the grant ran inside the re-index"
    saved = resp.json()  # type: ignore[attr-defined]
    assert "datetime" not in yaml.safe_load(saved["yaml"])["tools"], "the save's own YAML"
    current = _detail(client)
    assert saved["updated_at"] != current["updated_at"], "the save's stamp, not the grant's"

    # The editor's next save: its document (no grant) with the stamp the save answered.
    again = _patch(client, _renamed("Astrid Again"), saved["updated_at"])

    assert again.status_code == 409, again.text  # type: ignore[attr-defined]
    assert again.json()["error"] == "persona_changed_elsewhere"  # type: ignore[attr-defined]
    with engine.connect() as conn:
        stored = conn.execute(
            select(personas_t.c.yaml).where(personas_t.c.id == _PERSONA)
        ).scalar_one()
    doc = yaml.safe_load(stored)
    assert "datetime" in doc["tools"], "the grant is still stored"
    assert doc["identity"]["name"] == "Astrid Renamed"
