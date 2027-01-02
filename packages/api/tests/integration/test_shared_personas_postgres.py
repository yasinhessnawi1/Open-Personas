"""Shared personas on Postgres: nobody reaches anybody else's words, and ending it is at once.

An owner shares a persona with two members. All three talk to it through the connector's tools,
over HTTP with the real MCP library, factory, stores and row level security, and use the real
sharing and memory routes. The platform engine is ``persona_platform`` (BYPASSRLS, not a
superuser), as on the hosted service. Runs in CI.
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from persona.audit import MemoryAuditLogger
from persona.auth import AuthenticatedUser
from persona.graph.models import NodeProvenance, _compute_node_hash
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores.postgres import PostgresBackend
from persona_api.app import create_app
from persona_api.config import APIConfig, Edition
from persona_api.errors import InviteInvalidError, register_exception_handlers
from persona_api.mcp import server as mcp_server
from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from persona_api.sensitive_data import CURRENT_SENSITIVE_DATA_VERSION
from persona_api.services import account_erasure, erasure_start, memory_service, shared_turns
from persona_api.services import shared_persona_service as service
from persona_api.services.erasure_service import PersonaEraseDeps, erase_persona
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.services.shared_copy_sweep import SharedCopySweep
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError, IntegrityError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from sqlalchemy import Engine
    from tests.conftest import HashEmbedder384

pytestmark = pytest.mark.integration

OWNER, ANN, BEN = "owner", "ann", "ben"
SOURCE = "persona_" + "a" * 32
ANNS_OWN = "persona_" + "b" * 32
#: Every kind of memory a persona's row can hold; ``episodic`` is stored by a saved turn.
_OTHER_KINDS = ("episodic_gist", "core_memory")
_AUTHORED = ("identity", "self_facts", "worldview")


def _document(background: str = "Knows the harbour.", facts: tuple[str, ...] = ()) -> str:
    return yaml.safe_dump(
        {
            "schema_version": "1.0",
            "identity": {"name": "Astrid", "role": "guide", "background": background},
            "self_facts": [{"fact": f} for f in facts],
        }
    )


class _NoModel:
    configured_tier_names = ("frontier", "mid", "small")

    def get(self, tier: str) -> object:
        msg = f"a shared persona asked for a model: {tier}"
        raise AssertionError(msg)

    def supports_vision_for(self, _tier: str) -> bool:
        return False

    def metadata_for(self, _tier: str) -> None:
        return None

    def model_name_for(self, _tier: str) -> str:
        return "none"


class _NullTurnLog:
    def write(self, _log: object) -> None:
        pass


@dataclass
class World:
    """Everything a test touches. ``copies`` is each member's own persona id."""

    admin: Engine
    platform: Engine
    rls: Engine
    embedder: HashEmbedder384
    factory: RuntimeFactory
    mcp: TestClient
    api: TestClient
    copies: dict[str, str]

    def tool(self, user: str, name: str, **arguments: Any) -> dict[str, Any]:  # noqa: ANN401
        response = self.mcp.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {user}",
            },
        )
        assert response.status_code == 200, response.text  # noqa: PLR2004
        result: dict[str, Any] = response.json()["result"]
        return result

    def save(self, user: str, persona: str, marker: str, turn: str = "t1") -> dict[str, Any]:
        return self.tool(
            user,
            "save_turn",
            persona_id=persona,
            conversation_id="c1",
            turn_id=turn,
            message=f"{marker} said",
            reply="I see.",
            facts=[f"{marker} fact"],
        )

    def prepare(self, user: str, persona: str, message: str = "What do you know?") -> str:
        result = self.tool(user, "prepare_turn", persona_id=persona, message=message)
        assert result["isError"] is False, result
        return str(result["structuredContent"]["instructions"])

    def http(self, user: str, method: str, path: str, **sent: Any) -> Any:  # noqa: ANN401
        return self.api.request(method, path, headers={"Authorization": f"Bearer {user}"}, **sent)

    def sql(self, statement: str, **values: Any) -> list[Any]:  # noqa: ANN401
        with self.admin.begin() as conn:
            result = conn.execute(text(statement), values)
            return list(result.all()) if result.returns_rows else []

    def as_app(self, user: str, statement: str, **values: Any) -> list[Any]:  # noqa: ANN401
        """By SQL as ``persona_app`` with this user's sign-in: rows, or ``[rowcount]``."""
        token = current_user_id.set(user)
        try:
            with self.rls.begin() as conn:
                result = conn.execute(text(statement), values)
                return list(result.all()) if result.returns_rows else [result.rowcount]
        finally:
            current_user_id.reset(token)

    def chunks(self, persona: str) -> set[tuple[str, str]]:
        found = self.sql("SELECT kind, text FROM memory_chunks WHERE persona_id = :p", p=persona)
        return {(str(r[0]), str(r[1])) for r in found}

    def membership(self, name: str) -> str:
        share = service.share_of(self.platform, owner_id=OWNER, persona_id=SOURCE)
        assert share is not None
        return next(m.id for m in share.members if m.name == name)

    def remove(self, name: str) -> None:
        service.remove_member(
            self.platform,
            owner_id=OWNER,
            persona_id=SOURCE,
            membership_id=self.membership(name),
        )

    def edit(self, document: str) -> None:
        self.sql("UPDATE personas SET yaml = :y WHERE id = :p", y=document, p=SOURCE)


def _join(platform: Engine, user: str) -> str:
    token = service.create_invite(platform, owner_id=OWNER, persona_id=SOURCE).token
    return service.accept_invite(platform, token=token, user_id=user, member_name=user.title())


@pytest.fixture
def platform(migrated_engine: Engine, database_url: str) -> Iterator[Engine]:
    with migrated_engine.begin() as conn:
        if not conn.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname = 'persona_platform'")
        ).first():
            conn.execute(text("CREATE ROLE persona_platform NOLOGIN BYPASSRLS"))
        for grant in (
            "GRANT persona_platform TO CURRENT_USER",
            "GRANT USAGE ON SCHEMA public TO persona_platform",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
            "TO persona_platform",
            "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO persona_platform",
        ):
            conn.execute(text(grant))
    engine = create_engine(database_url, connect_args={"options": "-c statement_timeout=30000"})

    @event.listens_for(engine, "connect")
    def _become_platform(dbapi_connection: Any, _record: Any) -> None:  # noqa: ANN401
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SET ROLE persona_platform")
        # Committed, or the pool's rollback on return would take the role back.
        dbapi_connection.commit()

    yield engine
    engine.dispose()


@pytest.fixture
def world(
    migrated_engine: Engine,
    platform: Engine,
    database_url: str,
    embedder: HashEmbedder384,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[World]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    app_url = app_url.replace("+asyncpg", "+psycopg")
    with migrated_engine.begin() as conn:
        for user in (OWNER, ANN, BEN):
            conn.execute(
                text(
                    "INSERT INTO users (id, email, sensitive_data_consent, "
                    "sensitive_data_consent_at, sensitive_data_consent_version) "
                    "VALUES (:u, :e, 'agreed', now(), :v)"
                ),
                {"u": user, "e": f"{user}@example.test", "v": CURRENT_SENSITIVE_DATA_VERSION},
            )
        for persona, user in ((SOURCE, OWNER), (ANNS_OWN, ANN)):
            conn.execute(
                text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :u, :y)"),
                {"p": persona, "u": user, "y": _document()},
            )
    service.start_sharing(platform, owner_id=OWNER, persona_id=SOURCE, owner_name="Olga")
    copies = {ANN: _join(platform, ANN), BEN: _join(platform, BEN)}

    async def verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token)

    monkeypatch.setattr(mcp_server, "make_jwks_verifier", lambda **_: verify)
    rls = make_rls_engine(app_url)
    factory = RuntimeFactory(
        rls_engine=rls,
        embedder=embedder,
        tier_registry=_NoModel(),  # type: ignore[arg-type]
        turn_log_writer=_NullTurnLog(),  # type: ignore[arg-type]
        audit_root=tmp_path,
    )
    factory.enable_graph_writes(audit_root=tmp_path)
    config = APIConfig(
        edition=Edition.cloud,
        database_url=database_url,
        app_database_url=app_url,
        jwt_audience="https://app.example.test",
        mcp_server_enabled=True,
        mcp_server_url="https://api.example.test/mcp",
        mcp_server_issuer="https://clerk.example.test",
        mcp_server_jwks_url="https://clerk.example.test/.well-known/jwks.json",
        shared_personas_enabled=True,
    )
    mcp_app = FastAPI(lifespan=lambda a: mcp_server.serve_mcp(a, factory))
    api = create_app(config)
    for app in (mcp_app, api):
        app.state.config = config
        app.state.rls_engine = rls
        app.state.platform_engine = platform
        app.state.admin_engine = None
        app.state.shared_personas = True
        app.state.memory_backend = PostgresBackend(engine=rls, embedder=embedder)
        app.state.audit_logger = MemoryAuditLogger()
        app.state.embedder = embedder
        app.state.audit_root = tmp_path
        app.state.verify_token = verify
        app.state.rate_limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=1000)
    register_exception_handlers(mcp_app)
    mcp_server.mount_mcp_server(mcp_app, config)
    with TestClient(mcp_app, base_url="https://api.example.test") as mcp:
        yield World(
            admin=migrated_engine,
            platform=platform,
            rls=rls,
            embedder=embedder,
            factory=factory,
            mcp=mcp,
            api=TestClient(api, raise_server_exceptions=False),
            copies=copies,
        )
    rls.dispose()


@pytest.fixture
def marked(world: World) -> dict[str, tuple[str, str]]:
    """Each person's persona id and marker, the marker being in every kind it can hold."""
    people = {
        OWNER: (SOURCE, "MARKOWNER"),
        ANN: (world.copies[ANN], "MARKANN"),
        BEN: (world.copies[BEN], "MARKBEN"),
    }
    now = datetime.now(UTC)
    for user, (persona, marker) in people.items():
        assert world.save(user, persona, marker)["isError"] is False
        token = current_user_id.set(user)
        try:
            for kind in _OTHER_KINDS:
                chunk_id = f"{persona}::{kind}::{marker}"
                PostgresBackend(engine=world.rls, embedder=world.embedder).upsert(
                    persona_id=persona,
                    store_kind=kind,
                    chunks=[
                        PersonaChunk(
                            id=chunk_id,
                            text=f"{marker} {kind}",
                            created_at=now,
                            provenance=ChunkProvenance(
                                source=WriteSource.SYSTEM,
                                logical_id=chunk_id,
                                version=1,
                                written_at=now,
                            ),
                        )
                    ],
                )
        finally:
            current_user_id.reset(token)
        assert {k for k, t in world.chunks(persona) if marker in t} == {"episodic", *_OTHER_KINDS}
    return people


#: insufficient_privilege: a policy, or this feature's trigger. And 062's guard, which looks for
#: the owner of a memory row with the caller's own eyes and finds none.
_NOT_ALLOWED, _NO_OWNER = "42501", "23503"


def _code(error: DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None)


_PAIRS = [(a, b) for a in (OWNER, ANN, BEN) for b in (OWNER, ANN, BEN) if a != b]


# --- isolation (rules 3 and 4) --------------------------------------------------------------


@pytest.mark.parametrize(("reader", "other"), _PAIRS)
def test_no_tool_reaches_anothers_words(
    world: World, marked: dict[str, tuple[str, str]], reader: str, other: str
) -> None:
    persona, marker = marked[other]
    before = world.chunks(persona)
    nobodys = world.tool(reader, "prepare_turn", persona_id="persona_none", message=marker)
    theirs = world.tool(reader, "prepare_turn", persona_id=persona, message=marker)
    assert theirs["isError"] is True
    assert theirs["content"] == nobodys["content"], "it must not even say that it exists"
    assert world.save(reader, persona, "INTRUDER", turn="t9")["isError"] is True
    listed = world.tool(reader, "list_personas")["structuredContent"]["personas"]
    assert persona not in {p["id"] for p in listed}
    # The reader's own persona, asked for exactly the other's words.
    assert marker not in world.prepare(reader, marked[reader][0], f"{marker} said")
    assert world.chunks(persona) == before


@pytest.mark.parametrize(("reader", "other"), _PAIRS)
def test_no_route_reaches_anothers_words(
    world: World, marked: dict[str, tuple[str, str]], reader: str, other: str
) -> None:
    persona, marker = marked[other]
    before = world.chunks(persona)
    [[chunk_id]] = world.sql(
        "SELECT id FROM memory_chunks WHERE persona_id = :p AND kind = 'episodic' "
        "AND text LIKE '%said%'",
        p=persona,
    )
    refused = [
        ("GET", f"/v1/personas/{persona}", {}),
        ("GET", f"/v1/personas/{persona}/share", {}),
        ("PUT", f"/v1/personas/{persona}/share", {"json": {"name": "x"}}),
        ("DELETE", f"/v1/personas/{persona}/share", {}),
        ("POST", f"/v1/personas/{persona}/share/invites", {}),
        ("PATCH", f"/v1/personas/{persona}", {"json": {"yaml": _document("Changed.")}}),
        ("DELETE", f"/v1/personas/{persona}", {}),
        ("DELETE", f"/v1/shared-personas/{persona}/membership", {}),
    ]
    for method, path, sent in refused:
        answer = world.http(reader, method, path, **sent)
        assert answer.status_code == 404, f"{method} {path}: {answer.text}"  # noqa: PLR2004
        assert marker not in answer.text
    for method, path in (
        ("GET", f"/v1/memory/episodic?persona_id={persona}"),
        ("GET", f"/v1/memory/episodic?persona_id={persona}&q={marker}"),
        ("GET", "/v1/shared-personas"),
        ("DELETE", f"/v1/memory/episodic/{chunk_id}?persona_id={persona}"),
    ):
        assert marker not in world.http(reader, method, path).text
    assert world.chunks(persona) == before


@pytest.mark.parametrize(("reader", "other"), _PAIRS)
def test_no_sql_of_the_app_role_reaches_anothers_words(
    world: World, marked: dict[str, tuple[str, str]], reader: str, other: str
) -> None:
    persona, marker = marked[other]
    before = world.chunks(persona)
    where = {"p": persona}
    assert world.as_app(reader, "SELECT id FROM memory_chunks WHERE persona_id = :p", **where) == []
    everything = world.as_app(reader, "SELECT text FROM memory_chunks")
    assert not [r for r in everything if marker in r[0]]
    changed = "UPDATE memory_chunks SET text = 'x' WHERE persona_id = :p"
    assert world.as_app(reader, changed, **where) == [0]
    assert world.as_app(reader, "DELETE FROM memory_chunks WHERE persona_id = :p", **where) == [0]
    assert world.as_app(reader, "SELECT id FROM personas WHERE id = :p", **where) == []
    assert world.as_app(reader, "DELETE FROM personas WHERE id = :p", **where) == [0]
    with pytest.raises(DBAPIError) as refused:
        world.as_app(
            reader,
            "INSERT INTO memory_chunks (id, persona_id, kind, text, embedding, content_hash) "
            "SELECT 'forged', :p, kind, text, embedding, content_hash FROM memory_chunks LIMIT 1",
            **where,
        )
    assert _code(refused.value) in (_NOT_ALLOWED, _NO_OWNER)
    assert world.chunks(persona) == before


def test_the_owner_learns_a_name_and_a_day(
    world: World, marked: dict[str, tuple[str, str]]
) -> None:
    answer = world.http(OWNER, "GET", f"/v1/personas/{SOURCE}/share")
    members = answer.json()["share"]["members"]
    assert [set(m) for m in members] == [{"id", "name", "joined_at"}] * 2
    assert [m["name"] for m in members] == ["Ann", "Ben"]
    for hidden in (*world.copies.values(), f'"{ANN}"', f'"{BEN}"', "MARK"):
        assert hidden not in answer.text
    assert world.as_app(OWNER, "SELECT id FROM persona_share_members") == []
    assert marked[OWNER][0] == SOURCE


def _know(world: World, user: str, fact: str) -> None:
    """Put a fact in this person's knowledge graph, which all their own personas recall from."""
    provenance = NodeProvenance(source=WriteSource.PERSONA_SELF, written_at=datetime.now(UTC))
    world.sql(
        "INSERT INTO graph_nodes (id, owner_id, node_kind, concept_name, content, metadata, "
        "embedding, embedding_model, content_hash, provenance, created_at, updated_at) VALUES "
        "('node_1', :u, 'concept', :f, :f, '{}', CAST(:e AS vector), 'm', :h, "
        "CAST(:p AS jsonb), now(), now())",
        u=user,
        f=fact,
        e=str(world.embedder.encode([fact])[0]),
        h=_compute_node_hash(fact, fact, {}),
        p=json.dumps([provenance.model_dump(mode="json")]),
    )


def test_a_copy_recalls_nothing_the_person_told_another_persona(world: World) -> None:
    """``unit/services/test_shared_recall_scope.py`` shows that their own personas do use it."""
    _know(world, ANN, "ACCOUNTWIDE knowledge")
    assert world.factory.graph_store is not None
    assert "ACCOUNTWIDE" not in world.prepare(ANN, world.copies[ANN], "ACCOUNTWIDE knowledge")
    assert world.save(ANN, ANNS_OWN, "ELSEWHERE")["isError"] is False
    world.sql("UPDATE users SET first_name = 'Realname' WHERE id = :u", u=ANN)
    copy = world.copies[ANN]
    said = world.prepare(ANN, copy)
    assert "ELSEWHERE" not in said
    assert "Realname" not in said
    assert world.save(ANN, copy, "HERE")["isError"] is False
    assert "HERE fact" in world.prepare(ANN, copy)
    own = world.prepare(ANN, ANNS_OWN)
    assert "ELSEWHERE fact" in own
    assert "HERE fact" not in own.replace("ELSEWHERE fact", "")


def test_the_same_share_id_for_everyone_and_an_id_of_their_own(world: World) -> None:
    found = {}
    for user in (OWNER, ANN, BEN):
        listed = world.tool(user, "list_personas")["structuredContent"]["personas"]
        [found[user]] = [p for p in listed if "share_id" in p]
        assert set(found[user]) == {"id", "name", "role", "share_id"}
    assert len({p["share_id"] for p in found.values()}) == 1
    assert {u: p["id"] for u, p in found.items()} == {OWNER: SOURCE, **world.copies}


def test_a_new_name_is_listed_before_the_next_turn(world: World) -> None:
    """Row security hides the owner's row from a member; the list says its name and role of now."""
    copy, document = world.copies[ANN], "SELECT yaml FROM personas WHERE id = :p"
    world.prepare(ANN, copy)
    world.edit(_document().replace("Astrid", "Alva").replace("guide", "pilot"))
    assert world.as_app(ANN, document, p=SOURCE) == []
    [[older]] = world.as_app(ANN, document, p=copy)
    assert "Astrid" in older

    [listed] = world.http(ANN, "GET", "/v1/shared-personas").json()
    personas = world.tool(ANN, "list_personas")["structuredContent"]["personas"]
    [told] = [p for p in personas if "share_id" in p]
    for shown in (listed, told):
        assert (shown["id"], shown["name"], shown["role"]) == (copy, "Alva", "pilot")
        assert "harbour" not in str(shown)

    world.remove("Ann")
    [listed] = world.http(ANN, "GET", "/v1/shared-personas").json()
    assert (listed["id"], listed["active"], listed["name"]) == (copy, False, "Alva")
    [[closed]] = world.sql(document, p=copy)
    assert "Astrid" not in closed


# --- what the app role may not do -----------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE personas SET shared_from = NULL, shared_revision = NULL WHERE id = :copy",
        "UPDATE personas SET yaml = 'x' WHERE id = :copy",
        "UPDATE personas SET initiative_dial = 'proactive' WHERE id = :copy",
        "UPDATE personas SET shared_from = 'share_forged' WHERE id = :own",
        "INSERT INTO personas (id, owner_id, yaml, shared_from) VALUES ('p9', 'ann', 'x', 's')",
        "INSERT INTO persona_shares (id, persona_id, owner_id, owner_name) "
        "VALUES ('s9', :own, 'ann', 'x')",
        "INSERT INTO persona_share_members (id, share_id, member_id, copy_id, member_name, "
        "invite_hash) VALUES ('m9', :share, 'ann', :own, 'x', 'x')",
    ],
)
def test_a_member_cannot_change_or_forge_a_copy_by_sql(world: World, statement: str) -> None:
    [[share]] = world.sql("SELECT id FROM persona_shares")
    values = {"copy": world.copies[ANN], "own": ANNS_OWN, "share": share}
    used = {k: v for k, v in values.items() if f":{k}" in statement}
    before = world.sql("SELECT id, yaml, shared_from, initiative_dial FROM personas ORDER BY id")
    with pytest.raises(DBAPIError) as refused:
        world.as_app(ANN, statement, **used)
    # Permission, and not a mistake in the statement above.
    assert _code(refused.value) == _NOT_ALLOWED
    after = world.sql("SELECT id, yaml, shared_from, initiative_dial FROM personas ORDER BY id")
    assert after == before
    assert len(world.sql("SELECT 1 FROM persona_share_members")) == 2  # noqa: PLR2004


@pytest.mark.parametrize(
    "table", ["persona_shares", "persona_share_members", "persona_share_invites"]
)
def test_the_sharing_tables_are_read_only_to_the_app_role(world: World, table: str) -> None:
    service.create_invite(world.platform, owner_id=OWNER, persona_id=SOURCE)
    count = f"SELECT count(*) FROM {table}"
    before = world.sql(count)
    for user in (OWNER, ANN):
        assert world.as_app(user, f"UPDATE {table} SET id = id") == [0]
        assert world.as_app(user, f"DELETE FROM {table}") == [0]
    assert world.sql(count) == before
    visible = {
        "persona_shares": {OWNER: 1, ANN: 0},
        "persona_share_members": {OWNER: 0, ANN: 1},
        "persona_share_invites": {OWNER: 1, ANN: 0},
    }[table]
    assert {u: world.as_app(u, count)[0][0] for u in (OWNER, ANN)} == visible


# --- ending it (rule 5) ---------------------------------------------------------------------


@pytest.mark.parametrize("how", ["removed", "left", "stopped"])
def test_the_end_is_at_once_and_the_words_stay_the_members(
    world: World, marked: dict[str, tuple[str, str]], how: str
) -> None:
    """The same sign-in as a moment before; nothing about it has expired."""
    copy, marker = marked[ANN]
    if how == "removed":
        path = f"/v1/personas/{SOURCE}/share/members/{world.membership('Ann')}"
        assert world.http(OWNER, "DELETE", path).status_code == 204  # noqa: PLR2004
    elif how == "left":
        path = f"/v1/shared-personas/{copy}/membership"
        assert world.http(ANN, "DELETE", path).status_code == 204  # noqa: PLR2004
    else:
        path = f"/v1/personas/{SOURCE}/share"
        assert world.http(OWNER, "DELETE", path).status_code == 204  # noqa: PLR2004

    prepared = world.tool(ANN, "prepare_turn", persona_id=copy, message="hi")
    assert "no longer shared" in prepared["content"][0]["text"]
    assert world.save(ANN, copy, "AFTER", turn="t2")["isError"] is True
    kinds = {k for k, _ in world.chunks(copy)}
    assert kinds == {"episodic", *_OTHER_KINDS}
    assert not [t for _, t in world.chunks(copy) if "AFTER" in t]
    [[document]] = world.sql("SELECT yaml FROM personas WHERE id = :p", p=copy)
    assert "harbour" not in document

    # Listed, readable and deletable by the member.
    [mine] = [p for p in world.http(ANN, "GET", "/v1/shared-personas").json() if p["id"] == copy]
    assert mine["active"] is False
    window = world.http(ANN, "GET", f"/v1/memory/episodic?persona_id={copy}")
    assert f"{marker} said" in window.text
    [[turn]] = world.sql(
        "SELECT id FROM memory_chunks WHERE persona_id = :p AND text LIKE '%said%'", p=copy
    )
    gone = world.http(ANN, "DELETE", f"/v1/memory/episodic/{turn}?persona_id={copy}")
    assert gone.status_code == 204, gone.text  # noqa: PLR2004
    assert not [t for k, t in world.chunks(copy) if k == "episodic"]

    bens = world.tool(BEN, "prepare_turn", persona_id=world.copies[BEN], message="hi")
    assert bens["isError"] is (how == "stopped")


class _Concept:
    """A knowledge graph with one concept: the words of the turn."""

    def __init__(self, content: str) -> None:
        self._content = content

    def get_node(self, _owner_id: str, _node_id: str) -> Any:  # noqa: ANN401
        return SimpleNamespace(content=self._content)

    def delete_node(self, _owner_id: str, _node_id: str) -> bool:
        return True


@pytest.mark.parametrize("ended", [False, True], ids=["active", "ended"])
def test_a_concept_forgotten_everywhere_leaves_the_copy_too(
    world: World, marked: dict[str, tuple[str, str]], ended: bool
) -> None:
    copy, marker = marked[ANN]
    if ended:
        world.remove("Ann")
    [said] = [t for k, t in world.chunks(copy) if k == "episodic" and f"{marker} said" in t]
    where: dict[str, Any] = {
        "graph_store": _Concept(said),
        "memory_backend": PostgresBackend(engine=world.rls, embedder=world.embedder),
        "audit_logger": MemoryAuditLogger(),
        "rls_engine": world.rls,
        "owner_id": ANN,
        "node_id": "n1",
    }
    token = current_user_id.set(ANN)
    try:
        offered = memory_service.forget_preview(**where, floor=0.99)
        assert [(c.persona_id, c.text) for c in offered] == [(copy, said)]
        memory_service.forget(**where, episodic=[(c.persona_id, c.chunk_id) for c in offered])
    finally:
        current_user_id.reset(token)
    assert not [t for k, t in world.chunks(copy) if k == "episodic"], "the turn with its facts"
    bens, bens_marker = marked[BEN]
    assert [t for _, t in world.chunks(bens) if f"{bens_marker} said" in t]


def test_coming_back_brings_the_old_words_back(world: World) -> None:
    copy = world.copies[ANN]
    world.save(ANN, copy, "BEFORE")
    world.remove("Ann")
    assert _join(world.platform, ANN) == copy
    said = world.prepare(ANN, copy)
    assert "BEFORE fact" in said
    assert "harbour" in said


@pytest.mark.parametrize("unified", ["false", "true"])
def test_a_copy_says_what_it_remembers_too(
    world: World, unified: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The field ``memory`` of ``prepare_turn``, and Ben's memories are not Ann's."""
    monkeypatch.setenv("PERSONA_RECALL_UNIFIED_ENABLED", unified)
    for limit in ("FLOOR", "MARGIN_FLOOR", "MASS_FLOOR"):
        monkeypatch.setenv(f"PERSONA_RECALL_ABSTAIN_{limit}", "0")

    def memory() -> str:
        # The words of a memory itself: the test embedder puts other words as often below zero,
        # where the unified recall holds them back.
        turn = world.tool(ANN, "prepare_turn", persona_id=world.copies[ANN], message="ANNS fact")
        return str(turn["structuredContent"]["memory"])

    world.save(BEN, world.copies[BEN], "BENS")
    assert memory() == "none"
    world.save(ANN, world.copies[ANN], "ANNS")
    assert memory() == "found"


# --- races ----------------------------------------------------------------------------------


def _waits(world: World, work: Callable[[], object]) -> threading.Thread:
    """Start ``work`` and return once Postgres shows somebody waiting for a lock."""
    thread = threading.Thread(target=work)
    thread.start()
    for _ in range(200):
        blocked = world.sql(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
            "AND datname = current_database()"
        )
        if blocked[0][0]:
            return thread
        time.sleep(0.05)
    thread.join(1)
    pytest.fail("nothing waited: the turn does not hold the membership")


def test_a_removal_waits_for_the_turn_and_the_next_one_is_refused(world: World) -> None:
    copy = world.copies[ANN]
    world.prepare(ANN, copy)
    turns = shared_turns.SharedTurns(
        platform=world.platform, engine=world.rls, factory=world.factory
    )
    token = current_user_id.set(ANN)
    try:
        with turns.source_for(ANN, copy):
            removal = _waits(world, lambda: world.remove("Ann"))
            assert world.sql("SELECT 1 FROM persona_share_members WHERE copy_id = :p", p=copy)
        removal.join(10)
    finally:
        current_user_id.reset(token)
    assert world.save(ANN, copy, "LATE")["isError"] is True
    assert not [t for _, t in world.chunks(copy) if "LATE" in t]


def test_saves_racing_a_removal_are_whole_or_refused(world: World) -> None:
    copy = world.copies[ANN]
    world.prepare(ANN, copy)
    with ThreadPoolExecutor(max_workers=7) as pool:
        saves = [pool.submit(world.save, ANN, copy, f"RACE{n}", f"race{n}") for n in range(6)]
        removal = pool.submit(world.remove, "Ann")
        answers = [s.result() for s in saves]
        removal.result()
    stored = " ".join(t for _, t in world.chunks(copy))
    for n, answer in enumerate(answers):
        kept = [f"RACE{n} said" in stored, f"RACE{n} fact" in stored]
        assert kept == [not answer["isError"]] * 2
    assert {k for k, _ in world.chunks(copy)} <= {"episodic"}


def test_two_people_with_one_invite(world: World) -> None:
    world.sql("DELETE FROM persona_share_members")
    token = service.create_invite(world.platform, owner_id=OWNER, persona_id=SOURCE).token
    start = threading.Barrier(2)

    def accept(user: str) -> str | None:
        start.wait()
        try:
            return service.accept_invite(
                world.platform, token=token, user_id=user, member_name=user
            )
        except InviteInvalidError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        joined = list(pool.map(accept, (ANN, BEN)))
    assert len([j for j in joined if j]) == 1
    assert len(world.sql("SELECT 1 FROM persona_share_members")) == 1


def test_one_person_twice_at_once_gets_one_copy(world: World) -> None:
    world.remove("Ann")
    token = service.create_invite(world.platform, owner_id=OWNER, persona_id=SOURCE).token

    def accept(_: int) -> str:
        return service.accept_invite(world.platform, token=token, user_id=ANN, member_name="Ann")

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert set(pool.map(accept, range(4))) == {world.copies[ANN]}


# --- following the owner --------------------------------------------------------------------


def test_a_removed_fact_is_gone_with_the_next_turn(world: World) -> None:
    copy = world.copies[ANN]
    world.edit(_document(facts=("I keep bees.", "I sail.")))
    assert "bees" in world.prepare(ANN, copy, "Tell me about your bees")
    world.edit(_document("Knows the forest.", facts=("I sail.",)))
    said = world.prepare(ANN, copy, "What do you keep?")
    assert "bees" not in said
    assert "forest" in said
    assert "harbour" not in said
    authored = " ".join(t for k, t in world.chunks(copy) if k in _AUTHORED)
    assert "bees" not in authored
    assert "harbour" not in authored


def _holding(world: World, words: str) -> set[str]:
    """Every table of the database with a row that has these words in any column."""
    tables = world.sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    asked = 'SELECT 1 FROM "{}" t WHERE CAST(t AS text) LIKE :w LIMIT 1'
    return {name for (name,) in tables if world.sql(asked.format(name), w=f"%{words}%")}


def test_what_the_owner_took_out_leaves_a_silent_copy(
    world: World, marked: dict[str, tuple[str, str]]
) -> None:
    """Nobody writes again. The words are gone from the whole database, and Ben's turn is not."""
    copy, marker = marked[ANN]
    world.edit(_document("Knows TAKENOUT.", facts=("TAKENOUT fact.",)))
    for user in (ANN, BEN):
        assert "TAKENOUT" in world.prepare(user, world.copies[user])
    assert _holding(world, "TAKENOUT") >= {"personas", "memory_chunks"}
    unchanged = world.chunks(copy)
    assert SharedCopySweep(world.platform)() == 0
    assert world.chunks(copy) == unchanged

    world.edit(_document("Knows the forest."))
    held = "SELECT 1 FROM persona_share_members WHERE copy_id = :p FOR SHARE"
    with world.platform.begin() as turn:  # Ben's copy is in use, as a turn holds it
        turn.execute(text(held), {"p": world.copies[BEN]})
        assert SharedCopySweep(world.platform)() == 1
        assert [t for _, t in world.chunks(world.copies[BEN]) if "TAKENOUT" in t]
    assert not [t for _, t in world.chunks(copy) if "TAKENOUT" in t]
    assert SharedCopySweep(world.platform)() == 1
    assert _holding(world, "TAKENOUT") == set()

    assert {k for k, _ in world.chunks(copy)} == {"episodic", *_OTHER_KINDS}
    said = world.prepare(ANN, copy)
    assert "forest" in said
    assert f"{marker} fact" in said


def test_a_revision_waits_for_a_turn_and_then_arrives(world: World) -> None:
    """The turn that is running keeps one definition; the next has the new one, whole."""
    copy = world.copies[ANN]
    world.prepare(ANN, copy)
    turns = shared_turns.SharedTurns(
        platform=world.platform, engine=world.rls, factory=world.factory
    )
    said: list[str] = []
    token = current_user_id.set(ANN)
    try:
        with turns.source_for(ANN, copy) as source:
            world.edit(_document("Knows the forest."))
            other = _waits(world, lambda: said.append(world.prepare(ANN, copy)))
            prepared = source.build_turn_preparer(copy).prepare("hi", [])
            assert "harbour" in str(prepared.instructions)
        other.join(20)
    finally:
        current_user_id.reset(token)
    [after] = said
    assert "forest" in after
    assert "harbour" not in after


def test_many_first_turns_at_once_take_it_over_whole(world: World) -> None:
    copy = world.copies[ANN]
    world.edit(_document(facts=("I sail.", "I keep bees.")))
    with ThreadPoolExecutor(max_workers=6) as pool:
        for said in pool.map(lambda _: world.prepare(ANN, copy, "sail bees"), range(6)):
            assert "harbour" in said
    facts = [t for k, t in world.chunks(copy) if k == "self_facts"]
    assert len(facts) == 2  # noqa: PLR2004


# --- erasure --------------------------------------------------------------------------------


def _deps(world: World, tmp_path: Path) -> PersonaEraseDeps:
    return PersonaEraseDeps(
        engine=world.platform,
        memory_backend=PostgresBackend(engine=world.platform, embedder=world.embedder),
        audit_logger=MemoryAuditLogger(),
        file_storage=None,
        workspace_root=None,
        audit_root=tmp_path,
    )


def _begin(world: World, user: str, persona: str) -> Any:  # noqa: ANN401
    token = current_user_id.set(user)
    try:
        return erasure_start.begin_persona_erasure(
            rls_engine=world.rls,
            platform_engine=world.platform,
            owner_id=user,
            persona_id=persona,
        )
    finally:
        current_user_id.reset(token)


def test_erasing_the_shared_persona_closes_every_copy(
    world: World, marked: dict[str, tuple[str, str]], tmp_path: Path
) -> None:
    erase_persona(_deps(world, tmp_path), _begin(world, OWNER, SOURCE))
    assert world.sql("SELECT 1 FROM persona_shares") == []
    assert world.sql("SELECT 1 FROM persona_share_members") == []
    assert world.chunks(SOURCE) == set()
    for user in (ANN, BEN):
        copy, marker = marked[user]
        assert {k for k, _ in world.chunks(copy)} == {"episodic", *_OTHER_KINDS}
        assert [t for _, t in world.chunks(copy) if marker in t]
        assert world.save(user, copy, "AFTER", turn="t2")["isError"] is True
        # Leaving, or running the step again, with the owner's row gone: nothing left to do.
        left = world.http(user, "DELETE", f"/v1/shared-personas/{copy}/membership")
        assert left.status_code == 204, left.text  # noqa: PLR2004
    again = service.end_sharing_of(world.platform, owner_id=OWNER, persona_id=SOURCE)
    assert again == {"shares": 0, "copies": 0, "memberships": 0}


def test_an_erasure_that_stopped_after_the_claim_finishes(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The crash is between the claim and the shares: the job runs every step again."""

    def crash(*_: object) -> dict[str, int]:
        msg = "the process died"
        raise RuntimeError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(erasure_start, "end_persona_sharing", crash)
        with pytest.raises(RuntimeError):
            _begin(world, OWNER, SOURCE)
    assert world.sql("SELECT 1 FROM personas WHERE id = :p", p=SOURCE)
    from persona_api.services.erasure_ledger import ErasureLedger, SubjectKind  # noqa: PLC0415

    erasure = ErasureLedger(world.platform).get(SubjectKind.PERSONA, SOURCE)
    assert erasure is not None
    erase_persona(_deps(world, tmp_path), erasure)
    assert world.sql("SELECT 1 FROM personas WHERE id = :p", p=SOURCE) == []
    assert world.sql("SELECT 1 FROM persona_share_members") == []


def test_a_shared_persona_cannot_be_deleted_past_its_copies(world: World) -> None:
    with pytest.raises(IntegrityError):
        world.sql("DELETE FROM personas WHERE id = :p", p=SOURCE)
    with pytest.raises(IntegrityError):
        world.sql("DELETE FROM persona_shares")
    with pytest.raises(IntegrityError, match="persona_share_members"):
        world.sql("DELETE FROM users WHERE id = :u", u=OWNER)


def test_a_member_erasing_their_copy_leaves_nothing(
    world: World, marked: dict[str, tuple[str, str]], tmp_path: Path
) -> None:
    copy, _marker = marked[ANN]
    erase_persona(_deps(world, tmp_path), _begin(world, ANN, copy))
    assert world.chunks(copy) == set()
    assert world.sql("SELECT 1 FROM personas WHERE id = :p", p=copy) == []
    share = service.share_of(world.platform, owner_id=OWNER, persona_id=SOURCE)
    assert share is not None
    assert [m.name for m in share.members] == ["Ben"]
    assert world.chunks(marked[BEN][0])


@pytest.mark.parametrize("who", [OWNER, ANN])
def test_an_account_erasure_leaves_no_trace_of_sharing(
    world: World, marked: dict[str, tuple[str, str]], tmp_path: Path, who: str
) -> None:
    """The step of the account erasure that takes the personas, then the row it all hangs on."""
    captured = [r[0] for r in world.sql("SELECT id FROM personas WHERE owner_id = :u", u=who)]
    deps = account_erasure.AccountEraseDeps(
        persona=_deps(world, tmp_path), stripe=None, clerk=None, retention=timedelta(days=1)
    )
    for persona in captured:
        account_erasure._erase_one_persona(deps, who, persona)  # noqa: SLF001
    world.sql("DELETE FROM users WHERE id = :u", u=who)
    for table, column in (
        ("persona_shares", "owner_id"),
        ("persona_share_members", "member_id"),
        ("persona_share_invites", "owner_id"),
        ("personas", "owner_id"),
    ):
        assert world.sql(f"SELECT 1 FROM {table} WHERE {column} = :u", u=who) == []
    assert world.chunks(marked[who][0]) == set()
    assert world.chunks(marked[BEN][0]), "somebody else's words stay"


# --- the switch and the question ------------------------------------------------------------


def test_with_sharing_off_the_ways_out_are_still_there(world: World) -> None:
    """Nobody can join or talk; a member reads, deletes and leaves; the owner ends it."""
    assert world.save(ANN, world.copies[ANN], "KEPT")["isError"] is False
    app: Any = world.api.app
    app.state.shared_personas = False
    share = f"/v1/personas/{SOURCE}/share"
    assert world.http(OWNER, "POST", f"{share}/invites").status_code == 404  # noqa: PLR2004

    copy = world.copies[ANN]
    [mine] = world.http(ANN, "GET", "/v1/shared-personas").json()
    assert (mine["id"], mine["active"], mine["paused"]) == (copy, True, True)
    assert "KEPT said" in world.http(ANN, "GET", f"/v1/memory/episodic?persona_id={copy}").text
    left = world.http(ANN, "DELETE", f"/v1/shared-personas/{copy}/membership")
    assert left.status_code == 204, left.text  # noqa: PLR2004

    seen = world.http(OWNER, "GET", share).json()
    assert seen["paused"] is True
    assert [m["name"] for m in seen["share"]["members"]] == ["Ben"]
    assert world.http(OWNER, "DELETE", share).status_code == 204  # noqa: PLR2004
    assert world.http(OWNER, "GET", share).status_code == 404  # noqa: PLR2004


def test_with_sharing_off_a_copy_is_not_there(world: World) -> None:
    app = FastAPI(lifespan=lambda a: mcp_server.serve_mcp(a, world.factory))
    source: Any = world.mcp.app
    for name in ("config", "rls_engine", "platform_engine", "admin_engine", "rate_limiter"):
        setattr(app.state, name, getattr(source.state, name))
    register_exception_handlers(app)
    mcp_server.mount_mcp_server(app, source.state.config)
    with TestClient(app, base_url="https://api.example.test") as client:
        off = replace(world, mcp=client)
        listed = off.tool(ANN, "list_personas")["structuredContent"]["personas"]
        assert [p["id"] for p in listed] == [ANNS_OWN]
        answer = off.tool(ANN, "prepare_turn", persona_id=world.copies[ANN], message="hi")
        assert "No persona with this id" in answer["content"][0]["text"]


def test_a_person_who_was_never_asked_is_sent_to_the_web_app(world: World) -> None:
    world.sql("UPDATE users SET sensitive_data_consent = NULL WHERE id = :u", u=ANN)
    for persona in (ANNS_OWN, world.copies[ANN]):
        answer = world.save(ANN, persona, "EARLY")
        assert "sensitive information" in answer["content"][0]["text"]
        assert not [t for _, t in world.chunks(persona) if "EARLY" in t]
