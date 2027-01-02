"""The Claude connector against real Postgres: saved once, private, recalled, and free.

The three tools over HTTP with the real MCP library, factory, stores and row level security.
Only the token check is replaced (a token is the user's id here), and the model tiers are ones
that fail the test when anything asks them for an answer.
"""

from __future__ import annotations

import asyncio
import math
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from persona.audit import MemoryAuditLogger
from persona.auth import AuthenticatedUser
from persona.backends import StreamChunk
from persona.backends.types import ChatResponse, TokenUsage
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.schema.conversation import Conversation
from persona.stores import EpisodicStore
from persona.stores.postgres import PostgresBackend
from persona_api.background.worker_root import build_worker_registry
from persona_api.config import APIConfig, Edition
from persona_api.errors import register_exception_handlers
from persona_api.jobs import JobQueue, Worker
from persona_api.jobs.handlers.episodic_consolidation import enqueue_episodic_consolidation
from persona_api.mcp import server as mcp_server
from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from persona_api.services import memory_service
from persona_api.services.runtime_factory import RuntimeFactory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Sequence
    from pathlib import Path

    from persona.schema.conversation import ConversationMessage
    from persona_api.schemas.responses import EpisodicGistView, EpisodicMemberView
    from sqlalchemy import Engine
    from tests.conftest import HashEmbedder384

pytestmark = pytest.mark.integration

_T = TypeVar("_T")

_YAML = """\
schema_version: "1.0"
identity:
  name: Astrid
  role: guide
  background: A helper.
  language_default: en
  constraints: []
"""

#: Everything that would show a model call, a charge, or work left for a job to pay for.
_UNTOUCHED = (
    "credits",
    "credit_transactions",
    "day_spend",
    "inflight_ops",
    "free_model_daily_usage",
    "turn_logs",
    "jobs",
    "conversations",
    "messages",
)


class _NoModel:
    """A tier registry whose models must not be asked."""

    configured_tier_names = ("frontier", "mid", "small")

    def get(self, tier: str) -> object:
        msg = f"the connector asked for a model: {tier}"
        raise AssertionError(msg)

    def supports_vision_for(self, _tier: str) -> bool:
        return False

    def metadata_for(self, _tier: str) -> None:
        return None

    def model_name_for(self, _tier: str) -> str:
        return "none"


class _CapturingBackend:
    """Our own chat's model: keeps the prompt it was sent."""

    provider_name = "anthropic"
    model_name = "scripted"
    max_tokens = 4096
    supports_native_tools = True
    supports_vision = False

    def __init__(self) -> None:
        self.system = ""

    async def chat(self, *_: object, **__: object) -> ChatResponse:
        return ChatResponse(
            content="{}",
            model=self.model_name,
            provider=self.provider_name,
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            latency_ms=1.0,
        )

    async def chat_stream(
        self, messages: list[ConversationMessage], **_: object
    ) -> AsyncIterator[StreamChunk]:
        self.system = str(messages[0].content)
        yield StreamChunk(
            delta="ok",
            is_final=True,
            usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        )


class _OneModel(_NoModel):
    def __init__(self) -> None:
        self.backend = _CapturingBackend()

    def get(self, tier: str) -> _CapturingBackend:  # noqa: ARG002
        return self.backend


class _NullTurnLog:
    def write(self, _log: object) -> None:
        pass


class _KnowsTwoTopics:
    """The test embedder, which knows no meaning, except that these words mean the same.

    So a search finds a memory about a topic among many others, as the real model would. That
    the real model knows that two sentences mean the same is not tested here.

    All vectors also share one direction. Two texts of the plain embedder are as often a little
    below zero as above it, and below zero the gate of the unified recall holds them back even
    when it is open. The real model puts any two sentences above zero.
    """

    _SHARED = 0.5

    _TOPICS = (("lokaler", "kontor"), ("premises", "office"))

    def __init__(self, plain: HashEmbedder384) -> None:
        self._plain = plain
        self.model_name = plain.model_name
        self.dimension = plain.dimension

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        plain = self._plain.encode([self._topic_of(words) for words in texts])
        return [self._with_shared(vector) for vector in plain]

    def _with_shared(self, vector: list[float]) -> list[float]:
        moved = [vector[0] + self._SHARED, *vector[1:]]
        length = math.sqrt(sum(x * x for x in moved))
        return [x / length for x in moved]

    def _topic_of(self, words: str) -> str:
        found = (t[0] for t in self._TOPICS if any(word in words.lower() for word in t))
        return next(found, words)


@pytest.fixture
def embedder(embedder: HashEmbedder384) -> _KnowsTwoTopics:
    return _KnowsTwoTopics(embedder)


@pytest.fixture
def app_engine(migrated_engine: Engine) -> Iterator[Engine]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    with migrated_engine.begin() as conn:
        for user in ("alice", "bob"):
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:u, :e)"),
                {"u": user, "e": f"{user}@example.com"},
            )
            conn.execute(
                text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :u, :y)"),
                {"p": f"p_{user}", "u": user, "y": _YAML},
            )
    engine = make_rls_engine(app_url.replace("+asyncpg", "+psycopg"))
    yield engine
    engine.dispose()


def _factory(
    engine: Engine, embedder: HashEmbedder384, tmp_path: Path, tiers: object
) -> RuntimeFactory:
    return RuntimeFactory(
        rls_engine=engine,
        embedder=embedder,
        tier_registry=tiers,  # type: ignore[arg-type]
        turn_log_writer=_NullTurnLog(),  # type: ignore[arg-type]
        audit_root=tmp_path,
    )


@pytest.fixture
def client(
    app_engine: Engine,
    embedder: HashEmbedder384,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    async def verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token)

    monkeypatch.setattr(mcp_server, "make_jwks_verifier", lambda **_: verify)
    config = APIConfig(
        edition=Edition.cloud,
        mcp_server_enabled=True,
        mcp_server_url="https://api.example.test/mcp",
        mcp_server_issuer="https://clerk.example.test",
        mcp_server_jwks_url="https://clerk.example.test/.well-known/jwks.json",
    )
    factory = _factory(app_engine, embedder, tmp_path, _NoModel())
    app = FastAPI(lifespan=lambda a: mcp_server.serve_mcp(a, factory))
    app.state.config = config
    app.state.rls_engine = app_engine
    app.state.admin_engine = None
    app.state.rate_limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=1000)
    register_exception_handlers(app)
    mcp_server.mount_mcp_server(app, config)
    with TestClient(app, base_url="https://api.example.test") as client:
        yield client


def _call(client: TestClient, user: str, tool: str, **arguments: Any) -> dict[str, Any]:  # noqa: ANN401
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {user}",
        },
    )
    assert response.status_code == 200, response.text  # noqa: PLR2004
    result: dict[str, Any] = response.json()["result"]
    return result


def _save(client: TestClient, user: str = "alice", **changes: Any) -> str:  # noqa: ANN401
    turn = {
        "persona_id": f"p_{user}",
        "conversation_id": "c1",
        "turn_id": "t1",
        "message": "I moved to Oslo.",
        "reply": "Good to know.",
        "facts": ["Lives in Oslo.", "Moved this year."],
        **changes,
    }
    result = _call(client, user, "save_turn", **turn)
    assert result["isError"] is False, result
    return str(result["structuredContent"]["status"])


def _prepared(client: TestClient, user: str, message: str = "Where do I live?") -> dict[str, Any]:
    result = _call(client, user, "prepare_turn", persona_id=f"p_{user}", message=message)
    assert result["isError"] is False, result
    answer: dict[str, Any] = result["structuredContent"]
    return answer


def _instructions(client: TestClient, user: str, message: str = "Where do I live?") -> str:
    return str(_prepared(client, user, message)["instructions"])


def _chunks(engine: Engine, persona_id: str) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT text FROM memory_chunks WHERE persona_id = :p ORDER BY id"),
            {"p": persona_id},
        )
        return [str(row.text) for row in rows]


def test_each_person_lists_only_their_own_personas(client: TestClient) -> None:
    for user in ("alice", "bob"):
        listed = _call(client, user, "list_personas")["structuredContent"]["personas"]
        assert listed == [{"id": f"p_{user}", "name": "Astrid", "role": "guide"}]


def test_a_saved_turn_comes_back_in_the_next_one(client: TestClient) -> None:
    assert "Oslo" not in _instructions(client, "alice")
    assert _save(client) == "saved"
    assert "Lives in Oslo." in _instructions(client, "alice")


def test_the_same_turn_twice_is_stored_once(client: TestClient, migrated_engine: Engine) -> None:
    assert _save(client) == "saved"
    before = _chunks(migrated_engine, "p_alice")
    assert len(before) == 3  # noqa: PLR2004 - the turn and its two facts
    assert _save(client) == "already_saved"
    assert _save(client, message="Something else.", facts=["a", "b", "c"]) == "already_saved"
    assert _chunks(migrated_engine, "p_alice") == before


def test_the_same_turn_at_the_same_moment_is_stored_once(
    client: TestClient, migrated_engine: Engine
) -> None:
    with ThreadPoolExecutor(max_workers=6) as pool:
        answers = list(pool.map(lambda _: _save(client), range(6)))
    assert sorted(answers) == ["already_saved"] * 5 + ["saved"]
    assert len(_chunks(migrated_engine, "p_alice")) == 3  # noqa: PLR2004


def test_two_people_cannot_read_or_block_each_other(
    client: TestClient, migrated_engine: Engine
) -> None:
    assert _save(client, "alice") == "saved"

    # Bob asks for Alice's persona, and for one that does not exist: the same answer.
    for tool, extra in (
        ("prepare_turn", {}),
        ("save_turn", {"conversation_id": "c1", "turn_id": "t9", "reply": "r"}),
    ):
        hers = _call(client, "bob", tool, persona_id="p_alice", message="Where?", **extra)
        nobodys = _call(client, "bob", tool, persona_id="p_nobody", message="Where?", **extra)
        assert hers["isError"] is True
        assert hers["content"] == nobodys["content"]
        assert "Oslo" not in str(hers)

    # The same ids from Bob are his own turn, not "already saved", and Alice's words stay hers.
    assert "Oslo" not in _instructions(client, "bob")
    assert _save(client, "bob", message="Hi.", facts=[]) == "saved"
    assert len(_chunks(migrated_engine, "p_alice")) == 3  # noqa: PLR2004
    assert _chunks(migrated_engine, "p_bob") == ["USER: Hi.\nASSISTANT: Good to know."]


def _insert_raw(engine: Engine, embedder: HashEmbedder384, chunks: list[tuple[str, str]]) -> bool:
    token = current_user_id.set("alice")
    try:
        return PostgresBackend(engine=engine, embedder=embedder).insert_once(
            persona_id="p_alice",
            store_kind="episodic",
            chunks=[
                PersonaChunk(id=f"p_alice::episodic::{i}", text=words, created_at=datetime.now(UTC))
                for i, words in chunks
            ],
        )
    finally:
        current_user_id.reset(token)


def test_a_failed_save_stores_nothing(
    migrated_engine: Engine, app_engine: Engine, embedder: HashEmbedder384
) -> None:
    """The claim is written first, so each failure after it has something to take back."""
    # Text Postgres cannot hold, in the last chunk.
    with pytest.raises((DBAPIError, ValueError)):
        _insert_raw(app_engine, embedder, [("a", "one"), ("b", "two"), ("c", "broken \x00")])
    assert _chunks(migrated_engine, "p_alice") == []

    # The id of a later chunk is taken: an error, never "saved" with that chunk skipped.
    assert _insert_raw(app_engine, embedder, [("b", "already here")]) is True
    with pytest.raises(IntegrityError):
        _insert_raw(app_engine, embedder, [("a", "one"), ("b", "two")])
    assert _chunks(migrated_engine, "p_alice") == ["already here"]

    # The same claim goes through once nothing is in the way, so the failures were the reason.
    assert _insert_raw(app_engine, embedder, [("a", "one"), ("d", "two")]) is True
    assert _chunks(migrated_engine, "p_alice") == ["one", "already here", "two"]


def test_every_unique_rule_reads_as_already_stored(
    migrated_engine: Engine, app_engine: Engine, embedder: HashEmbedder384
) -> None:
    """One memory has one current version: a claim that meets that rule is no error either.

    Two calls in the same moment can meet it before they meet the id.
    """
    now = datetime.now(UTC)

    def claim(chunk_id: str) -> bool:
        source = ChunkProvenance(
            source=WriteSource.SYSTEM, logical_id="turn", version=1, written_at=now, written_by="t"
        )
        chunk = PersonaChunk(id=chunk_id, text=chunk_id, created_at=now, provenance=source)
        token = current_user_id.set("alice")
        try:
            return PostgresBackend(engine=app_engine, embedder=embedder).insert_once(
                persona_id="p_alice", store_kind="episodic", chunks=[chunk]
            )
        finally:
            current_user_id.reset(token)

    assert claim("first") is True
    assert claim("second") is False
    assert _chunks(migrated_engine, "p_alice") == ["first"]


def test_twenty_turns_cost_nothing_and_leave_no_work(
    client: TestClient, migrated_engine: Engine
) -> None:
    def rows() -> dict[str, list[str]]:
        with migrated_engine.connect() as conn:
            return {
                table: sorted(
                    str(tuple(row)) for row in conn.execute(text(f"SELECT * FROM {table}"))
                )  # noqa: S608 - fixed names
                for table in _UNTOUCHED
            }

    with migrated_engine.begin() as conn:
        conn.execute(text("INSERT INTO credits (user_id, balance) VALUES ('alice', 500)"))
    before = rows()
    for n in range(20):
        _instructions(client, "alice", f"Question {n}?")
        assert _save(client, turn_id=f"t{n}") == "saved"
    assert rows() == before
    assert len(_chunks(migrated_engine, "p_alice")) == 60  # noqa: PLR2004


@pytest.mark.asyncio
async def test_our_own_chat_and_the_connector_share_one_memory(
    client: TestClient, app_engine: Engine, embedder: HashEmbedder384, tmp_path: Path
) -> None:
    assert _save(client) == "saved"
    tiers = _OneModel()
    token = current_user_id.set("alice")
    try:
        loop = await _factory(app_engine, embedder, tmp_path, tiers).build_conversation_loop(
            "p_alice"
        )
        conversation = Conversation(conversation_id="own", persona_id="p_alice", messages=[])
        async for _ in loop.turn(conversation, "My cat is called Balto."):
            pass
    finally:
        current_user_id.reset(token)
    assert "Lives in Oslo." in tiers.backend.system
    assert "Balto" in _instructions(client, "alice", "What is my cat called?")


# --- the owner's own view of these turns ---------------------------------------------------


def _as_alice(work: Callable[[], _T]) -> _T:
    token = current_user_id.set("alice")
    try:
        return work()
    finally:
        current_user_id.reset(token)


def test_a_saved_turn_can_be_seen_found_and_deleted_for_good(
    client: TestClient, migrated_engine: Engine, app_engine: Engine, embedder: HashEmbedder384
) -> None:
    backend = PostgresBackend(engine=app_engine, embedder=embedder)
    audit = MemoryAuditLogger()

    def window(q: str | None = None) -> list[EpisodicGistView]:
        return _as_alice(
            lambda: memory_service.episodic_window(backend, audit, "p_alice", q=q)
        ).gists

    def members(turn: str) -> list[EpisodicMemberView]:
        return _as_alice(
            lambda: memory_service.episodic_members(backend, audit, "p_alice", turn)
        ).members

    def delete(chunk_id: str, *, is_gist: bool) -> bool:
        return _as_alice(
            lambda: memory_service.episodic_delete(
                backend,
                audit,
                "p_alice",
                chunk_id,
                rls_engine=app_engine,
                owner_id="alice",
                is_gist=is_gist,
            )
        )

    _save(client)
    _save(client, turn_id="t2", message="Hi.", facts=[])
    second, first = window()
    assert first.source == second.source == "claude_connector"
    assert "I moved to Oslo." in first.text
    assert [m.text for m in members(first.id)] == ["Lives in Oslo.", "Moved this year."]
    assert members(second.id) == []
    # A hit on a fact leads to its turn, once.
    assert sorted(e.id for e in window("Lives in Oslo.")) == sorted([first.id, second.id])

    # One fact alone, and it stays away.
    assert delete(members(first.id)[0].id, is_gist=False) is True
    assert [m.text for m in members(first.id)] == ["Moved this year."]
    assert _save(client) == "already_saved"
    assert len(members(first.id)) == 1

    # The turn with what hangs on it, and a late retry does not bring it back.
    assert delete(first.id, is_gist=True) is True
    assert [e.id for e in window()] == [second.id]
    assert len(_chunks(migrated_engine, "p_alice")) == 1
    assert _save(client) == "already_saved"
    assert len(_chunks(migrated_engine, "p_alice")) == 1
    assert delete(first.id, is_gist=True) is False


def test_facts_do_not_push_turns_out_of_the_newest_memories(
    client: TestClient, app_engine: Engine, embedder: HashEmbedder384
) -> None:
    for n in range(3):
        _save(client, turn_id=f"t{n}", message=f"m{n}", facts=[f"fact {n}.{i}" for i in range(10)])
    store = EpisodicStore(
        backend=PostgresBackend(engine=app_engine, embedder=embedder),
        audit_logger=MemoryAuditLogger(),
    )
    newest = _as_alice(lambda: store.recent("p_alice", 3))
    assert [c.text.splitlines()[0] for c in newest] == ["USER: m2", "USER: m1", "USER: m0"]


class _CountingModel(_CapturingBackend):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def chat(self, *args: object, **kwargs: object) -> ChatResponse:
        self.calls += 1
        answer = await super().chat(*args, **kwargs)
        return answer.model_copy(update={"content": "They talked about Oslo."})


def test_a_consolidation_job_after_connector_turns_asks_no_model_and_charges_nothing(
    client: TestClient,
    migrated_engine: Engine,
    app_engine: Engine,
    embedder: HashEmbedder384,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERSONA_EPISODIC_ENGINE_ENABLED", "true")
    monkeypatch.setenv("PERSONA_EPISODIC_MIN_CHUNKS_PER_RUN", "2")
    tiers = _OneModel()
    tiers.backend = model = _CountingModel()
    memory = PostgresBackend(engine=app_engine, embedder=embedder)
    worker = Worker(
        dispatch_engine=migrated_engine,
        rls_engine=app_engine,
        registry=build_worker_registry(
            rls_engine=app_engine,
            embedder=embedder,
            tier_registry=tiers,  # type: ignore[arg-type]
            free_tier_registry=None,
            config=APIConfig(audit_root=str(tmp_path / "audit")),
            synthesis_tier="small",
            memory_backend=memory,
        ),
        worker_id="w-connector",
    )

    def consolidate(bucket: int) -> None:
        enqueue_episodic_consolidation(
            JobQueue(migrated_engine),
            owner_id="alice",
            persona_id="p_alice",
            delay_seconds=0,
            bucket_seconds=1,
            now=datetime.now(UTC) - timedelta(minutes=bucket),
        )
        assert asyncio.run(worker.run_once()) == 1

    def charged() -> dict[str, list[str]]:
        tables = ("credits", "credit_transactions", "day_spend", "turn_logs")
        with migrated_engine.connect() as conn:
            return {
                t: sorted(str(tuple(r)) for r in conn.execute(text(f"SELECT * FROM {t}")))  # noqa: S608 - fixed names
                for t in tables
            }

    with migrated_engine.begin() as conn:
        conn.execute(text("INSERT INTO credits (user_id, balance) VALUES ('alice', 500)"))
    for n in range(4):
        _save(client, turn_id=f"t{n}")
    with migrated_engine.begin() as conn:  # a finished session, so nothing waits for its end
        conn.execute(text("UPDATE memory_chunks SET created_at = now() - interval '3 hours'"))
    before = charged()
    consolidate(5)
    assert model.calls == 0
    assert charged() == before

    # The same job does ask for a persona's own turns, so the zero above means something.
    old = datetime.now(UTC) - timedelta(hours=3)
    _as_alice(
        lambda: memory.upsert(
            persona_id="p_alice",
            store_kind="episodic",
            chunks=[
                PersonaChunk(
                    id=f"p_alice::episodic::own{n}",
                    text=f"USER: own {n}\nASSISTANT: ok",
                    created_at=old + timedelta(minutes=n),
                )
                for n in range(2)
            ],
        )
    )
    consolidate(1)
    assert model.calls > 0


# --- what the persona remembers in the next chat -------------------------------------------

_REMEMBERS = "You do remember across conversations"


@pytest.fixture(params=["false", "true"], ids=["two paths", "unified recall"])
def _each_recall(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both ways to recall. The unified one with an open gate, as production runs it."""
    monkeypatch.setenv("PERSONA_RECALL_UNIFIED_ENABLED", request.param)
    monkeypatch.setenv("PERSONA_RECALL_RERANK_ENABLED", "false")
    for limit in ("FLOOR", "MARGIN_FLOOR", "MASS_FLOOR"):
        monkeypatch.setenv(f"PERSONA_RECALL_ABSTAIN_{limit}", "0")


def _save_others(client: TestClient, count: int = 25) -> None:
    for n in range(count):
        _save(client, turn_id=f"other{n}", message=f"Small talk {n}.", reply="Yes.", facts=[])


@pytest.mark.usefixtures("_each_recall")
@pytest.mark.parametrize(
    ("message", "fact", "asked", "answer"),
    [
        (
            "Demo Fjord AS har flyttet til nye lokaler.",
            "Demo Fjord AS har lokaler i Bod\u00f8.",
            "Hvilket kontor bruker de n\u00e5?",
            "Bod\u00f8",
        ),
        (
            "Demo Fjord AS moved to new premises.",
            "The office of Demo Fjord AS is in Bergen.",
            "Which premises do they use now?",
            "Bergen",
        ),
    ],
    ids=["Norwegian", "English"],
)
def test_1_a_saved_fact_is_there_in_a_new_chat_asked_in_other_words(
    client: TestClient, message: str, fact: str, asked: str, answer: str
) -> None:
    """1: with 25 newer turns after it, so only the search can bring it."""
    _save(client, message=message, facts=[fact])
    _save_others(client)
    prepared = _prepared(client, "alice", asked)
    assert answer in prepared["instructions"]
    assert prepared["memory"] == "found"
    assert _REMEMBERS in prepared["instructions"]


@pytest.mark.usefixtures("_each_recall")
def test_2_last_time_is_the_newest_turns(client: TestClient) -> None:
    """2: in a new chat, with more turns than one search reads."""
    _save_others(client, 30)
    prepared = _prepared(client, "alice", "What did we talk about last time?")
    assert "Small talk 29." in prepared["instructions"]
    assert "Small talk 28." in prepared["instructions"]
    assert prepared["memory"] == "found"


@pytest.mark.usefixtures("_each_recall")
def test_3_when_recall_raises_the_answer_comes_and_claims_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3: a memory is there, and reading it fails."""
    _save(client)

    def broken(*_: object, **__: object) -> list[PersonaChunk]:
        msg = "the memory cannot be read"
        raise RuntimeError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(EpisodicStore, "query", broken)
        patched.setattr(EpisodicStore, "recent", broken)
        prepared = _prepared(client, "alice")
    assert prepared["crisis"] is False
    assert prepared["memory"] == "unavailable"
    assert "Oslo" not in prepared["instructions"]
    assert _REMEMBERS not in prepared["instructions"]
    assert "Do not claim to remember" in prepared["instructions"]
    assert _prepared(client, "alice")["memory"] == "found"


@pytest.mark.usefixtures("_each_recall")
def test_4_a_new_persona_has_none_and_is_not_pushed_to_remember(client: TestClient) -> None:
    """4: and another person's memories do not count."""
    _save(client, "bob")
    prepared = _prepared(client, "alice", "What did we talk about last time?")
    assert prepared["memory"] == "none"
    assert _REMEMBERS not in prepared["instructions"]
    assert "never invent one" in prepared["instructions"]


@pytest.mark.usefixtures("_each_recall")
def test_5_a_deleted_turn_stays_gone_with_every_fact(
    client: TestClient, app_engine: Engine, embedder: HashEmbedder384
) -> None:
    """5: from the next chat too, and a late retry does not bring it back."""
    backend = PostgresBackend(engine=app_engine, embedder=embedder)
    audit = MemoryAuditLogger()
    _save(client)
    _save(client, turn_id="t2", message="I like rye bread.", facts=[])
    assert "Lives in Oslo." in _prepared(client, "alice")["instructions"]

    views = _as_alice(lambda: memory_service.episodic_window(backend, audit, "p_alice")).gists
    for words, left in (("Oslo", "found"), ("rye bread", "none")):
        (turn,) = [view for view in views if words in view.text]
        assert _as_alice(
            lambda turn=turn: memory_service.episodic_delete(
                backend,
                audit,
                "p_alice",
                turn.id,
                rls_engine=app_engine,
                owner_id="alice",
                is_gist=True,
            )
        )
        assert _save(client) == "already_saved"
        for asked in ("Where do I live?", "What did we talk about last time?"):
            prepared = _prepared(client, "alice", asked)
            assert prepared["memory"] == left
            for gone in ("I moved to Oslo.", "Lives in Oslo.", "Moved this year.", words):
                assert gone not in prepared["instructions"]


@pytest.mark.usefixtures("_each_recall")
def test_the_open_chat_is_not_an_earlier_conversation(client: TestClient) -> None:
    """The second message of a new persona's first chat, with text that a save cleans."""
    message, reply = "I moved to Oslo.\n\nIt is cold.", "{{#happy}} Welcome!\n\nTell me more."
    _save(client, message=message, reply=reply)
    earlier = [{"role": "user", "content": message}, {"role": "assistant", "content": reply}]

    def prepared() -> dict[str, Any]:
        result = _call(
            client,
            "alice",
            "prepare_turn",
            persona_id="p_alice",
            message="And now?",
            earlier_turns=earlier,
        )
        answer: dict[str, Any] = result["structuredContent"]
        return answer

    first = prepared()
    assert first["memory"] == "none"
    assert "Oslo" not in first["instructions"]
    _save(client, conversation_id="c0", turn_id="t0", message="I like rye bread.", facts=[])
    second = prepared()
    assert second["memory"] == "found"
    assert "rye bread" in second["instructions"]
    assert "Oslo" not in second["instructions"]


@pytest.mark.usefixtures("_each_recall")
def test_6_long_turns_do_not_push_every_memory_out(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """6: one by one in a small prompt, and all of them in one as large as our own chat's."""
    for n in range(6):
        _save(client, turn_id=f"t{n}", message=f"Trip {n}. " + "It rained. " * 250, facts=[])

    def standing() -> int:
        prepared = _prepared(client, "alice")
        assert prepared["memory"] == "found"
        return sum(f"Trip {n}." in prepared["instructions"] for n in range(6))

    monkeypatch.delenv("PERSONA_CHAT_PROMPT_TOKENS", raising=False)
    assert 0 < standing() < 6  # noqa: PLR2004
    monkeypatch.setenv("PERSONA_CHAT_PROMPT_TOKENS", "16384")
    assert standing() == 6  # noqa: PLR2004
