"""The MCP server over HTTP: when it is there, who gets in, and as whom the tools run.

The app here is the real endpoint, the real MCP library and the real verifier. Only the key
server, the persona factory and the database are stand-ins.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator  # noqa: TC003 - fixture signatures
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version
from typing import Any
from unittest.mock import MagicMock

import httpx
import httpx2
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwt
from jose.backends.cryptography_backend import CryptographyRSAKey
from loguru import logger as _loguru_logger
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from persona.errors import PersonaError, PersonaNotFoundError
from persona_api.app import _build_rate_limiter, create_app
from persona_api.config import APIConfig, Edition
from persona_api.errors import (
    AccountErasedError,
    CloudConfigRefusedError,
    RateLimitExceededError,
    SensitiveDataAnswerRequiredError,
    SharingEndedError,
    register_exception_handlers,
)
from persona_api.mcp import server as mcp_server
from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import claude_connector_service, user_service
from persona_api.services.shared_turns import ConnectorPersona
from persona_runtime.turn_preparer import PreparedTurn
from pydantic import SecretStr

_URL = "https://api.example.test/mcp"
_ISSUER = "https://clerk.example.test"
_METADATA = "/.well-known/oauth-protected-resource/mcp"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()
_REAL_ASYNC_CLIENT = httpx.AsyncClient
_HEADERS = {"Accept": "application/json, text/event-stream"}
#: The limits count per minute, so their tests hold the clock: no minute may turn in between.
_HELD = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
#: The two ways to speak to us: with a handshake first, and since 2026-07-28 without one.
_OLD, _NEW = "2025-06-18", "2026-07-28"


def _config(**changes: Any) -> APIConfig:  # noqa: ANN401
    values: dict[str, Any] = {
        "edition": Edition.cloud,
        "database_url": "postgresql+psycopg://super@db.invalid/x",
        "app_database_url": "postgresql+psycopg://app@db.invalid/x",
        "jwt_audience": "https://app.example.test",
        "jwt_algorithms": "RS256",
        "jwt_public_key": SecretStr(
            _KEY.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        ),
        "mcp_server_enabled": True,
        "mcp_server_url": _URL,
        "mcp_server_issuer": _ISSUER,
        "mcp_server_jwks_url": f"{_ISSUER}/.well-known/jwks.json",
        **changes,
    }
    return APIConfig(**values)


def _token(sub: str = "u1", *, typ: str = "at+jwt", **changes: Any) -> str:  # noqa: ANN401
    claims = {"sub": sub, "iss": _ISSUER, "aud": _URL, "exp": int(time.time()) + 60, **changes}
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, _PEM, algorithm="RS256", headers={"kid": "k", "typ": typ})


class _Factory:
    """Answers with the user the call is bound to, after ``hook`` has run."""

    def __init__(self) -> None:
        self.hook: Callable[[], None] = lambda: None
        self.seen: list[str | None] = []
        self.saved: set[str] = set()

    def build_turn_preparer(self, persona_id: str, **_: object) -> _Factory:
        self.hook()
        self.seen.append(current_user_id.get())
        if persona_id != "p1":
            raise PersonaNotFoundError("persona not found", context={"id": persona_id})
        return self

    def prepare(self, message: str, earlier: list[tuple[str, str]]) -> PreparedTurn:
        if message == "crisis":
            return PreparedTurn(fixed_reply="Please call 113.")
        said = f"{current_user_id.get()}:{message}:{len(earlier)}"
        return PreparedTurn(instructions=said, memory="none", recall_failed=True)

    def recent(self, persona_id: str, limit: int) -> list[Any]:  # noqa: ARG002
        return []

    def episodic_store_for(self, persona_id: str) -> _Factory:
        return self.build_turn_preparer(persona_id)

    def write_once(self, persona_id: str, chunks: list[Any]) -> bool:  # noqa: ARG002
        new = chunks[0].id not in self.saved
        self.saved.add(chunks[0].id)
        return new


@pytest.fixture
def factory() -> _Factory:
    return _Factory()


@pytest.fixture
def app(factory: _Factory, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    key = CryptographyRSAKey(_KEY.public_key(), algorithm="RS256").to_dict()
    keys = httpx.MockTransport(lambda _: httpx.Response(200, json={"keys": [{**key, "kid": "k"}]}))
    monkeypatch.setattr(
        mcp_server.httpx, "AsyncClient", lambda **kw: _REAL_ASYNC_CLIENT(transport=keys, **kw)
    )
    monkeypatch.setattr(
        claude_connector_service,
        "list_personas",
        lambda _engine: [{"id": "p1", "name": str(current_user_id.get()), "role": "r"}],
    )
    monkeypatch.setattr(claude_connector_service, "is_forgotten", lambda *_, **__: False)
    config = _config()
    app = FastAPI(lifespan=lambda a: mcp_server.serve_mcp(a, factory))  # type: ignore[arg-type]
    app.state.config = config
    app.state.rls_engine = MagicMock()
    app.state.admin_engine = None
    app.state.rate_limiter = RateLimiter(InMemoryRateLimitStore(), default_limit=1000)
    register_exception_handlers(app)
    mcp_server.mount_mcp_server(app, config)
    return app


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url="https://api.example.test", follow_redirects=False) as client:
        yield client


def _rpc(
    client: TestClient,
    method: str,
    params: dict[str, Any],
    *,
    token: str | None = None,
    protocol: str = _OLD,
    **headers: str,
) -> httpx.Response:
    headers = {
        **_HEADERS,
        "Authorization": f"Bearer {token or _token()}",
        "MCP-Protocol-Version": protocol,
        **headers,
    }
    if protocol == _NEW:
        # Each request says for itself what the handshake used to say.
        about = "io.modelcontextprotocol"
        meta = {f"{about}/protocolVersion": _NEW, f"{about}/clientCapabilities": {}}
        params = {**params, "_meta": meta}
        headers |= {"Mcp-Method": method} | (
            {"Mcp-Name": params["name"]} if "name" in params else {}
        )
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=headers,
    )


def _call(client: TestClient, tool: str, *, user: str = "u1", **arguments: Any) -> dict[str, Any]:  # noqa: ANN401
    response = _rpc(
        client, "tools/call", {"name": tool, "arguments": arguments}, token=_token(user)
    )
    assert response.status_code == 200, response.text  # noqa: PLR2004
    result: dict[str, Any] = response.json()["result"]
    return result


# --- when it is there -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(_config(mcp_server_enabled=False), id="off"),
        pytest.param(APIConfig(edition=Edition.community, mcp_server_enabled=True), id="community"),
    ],
)
def test_off_or_community_answers_404(config: APIConfig) -> None:
    client = TestClient(create_app(config))
    assert client.post("/mcp", json={}).status_code == 404  # noqa: PLR2004
    assert client.get("/mcp").status_code == 404  # noqa: PLR2004
    assert client.get(_METADATA).status_code == 404  # noqa: PLR2004


def test_it_is_off_by_default() -> None:
    assert APIConfig.model_fields["mcp_server_enabled"].default is False


@pytest.mark.parametrize(
    "broken",
    [
        {"mcp_server_url": ""},
        {"mcp_server_issuer": ""},
        {"mcp_server_jwks_url": ""},
        {"mcp_server_url": "http://api.example.test/mcp"},
        {"mcp_server_url": "https://api.example.test/mcp/"},
        {"mcp_server_url": "https://api.example.test"},
    ],
)
def test_a_missing_or_wrong_setting_refuses_to_start(broken: dict[str, str]) -> None:
    with pytest.raises(CloudConfigRefusedError, match="PERSONA_API_MCP_SERVER_"):
        create_app(_config(**broken))


def test_without_model_tiers_it_refuses_to_start(app: FastAPI) -> None:
    async def start() -> None:
        async with mcp_server.serve_mcp(app, None):
            pass

    with pytest.raises(CloudConfigRefusedError):
        asyncio.run(start())


def test_the_app_can_start_twice(app: FastAPI) -> None:
    """The library's session manager runs once, so each start needs its own."""
    for _ in range(2):
        with TestClient(app, base_url="https://api.example.test") as client:
            assert _rpc(client, "tools/list", {}).status_code == 200  # noqa: PLR2004


# --- both protocols at the one address --------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "spoken"),
    [
        pytest.param("legacy", "2025-11-25", id="an old client"),
        pytest.param(_NEW, _NEW, id="a new client"),
        pytest.param("auto", _NEW, id="a client that asks first"),
    ],
)
def test_old_and_new_clients_list_and_call_the_tools(app: FastAPI, mode: str, spoken: str) -> None:
    """The library's own client, as Claude and others use one, against the running app."""

    async def talk() -> None:
        async with (
            mcp_server.serve_mcp(app, _Factory()),  # type: ignore[arg-type]
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"Authorization": f"Bearer {_token()}"},
            ) as http,
            Client(streamable_http_client(_URL, http_client=http), mode=mode) as client,
        ):
            listed = await client.list_tools()
            assert {tool.name for tool in listed.tools} == {
                "list_personas",
                "prepare_turn",
                "save_turn",
            }
            personas = await client.call_tool("list_personas")
            assert personas.structured_content == {
                "personas": [{"id": "p1", "name": "u1", "role": "r"}]
            }
            turn = await client.call_tool("prepare_turn", {"persona_id": "p1", "message": "Hey"})
            assert turn.structured_content == {
                "crisis": False,
                "instructions": "u1:Hey:0",
                "fixed_reply": None,
                "memory": "none",
            }
            saved = await client.call_tool("save_turn", {"persona_id": "p1", **_SAVE})
            assert saved.structured_content == {"status": "saved"}
            refused = await client.call_tool("prepare_turn", {"persona_id": "no", "message": "Hey"})
            assert refused.is_error
            assert client.protocol_version == spoken

    asyncio.run(talk())


def test_both_protocols_are_told_the_same(client: TestClient) -> None:
    def tools(protocol: str) -> object:
        return _rpc(client, "tools/list", {}, protocol=protocol).json()["result"]["tools"]

    assert tools(_OLD) == tools(_NEW)


@pytest.mark.parametrize("protocol", [_OLD, _NEW])
@pytest.mark.parametrize("method", ["initialize", "server/discover", "tools/list", "tools/call"])
def test_without_a_token_both_protocols_get_the_same_401(
    client: TestClient, factory: _Factory, method: str, protocol: str
) -> None:
    params = {"name": "list_personas", "arguments": {}} if method == "tools/call" else {}
    response = _rpc(client, method, params, protocol=protocol, Authorization="")
    assert response.status_code == 401  # noqa: PLR2004
    assert response.headers["www-authenticate"] == (
        f'Bearer resource_metadata="https://api.example.test{_METADATA}"'
    )
    assert factory.seen == []


def test_nobody_can_hold_a_connection_open(client: TestClient) -> None:
    """The new protocol lets a client listen for changes; one request would last for ever."""
    listen = {"notifications": {"toolsListChanged": True}}
    response = _rpc(client, "subscriptions/listen", listen, protocol=_NEW)
    assert response.status_code == 404  # noqa: PLR2004


# --- sign-in --------------------------------------------------------------------------------


def test_the_metadata_names_this_server_and_the_issuer_exactly(client: TestClient) -> None:
    response = client.get(_METADATA)
    assert response.status_code == 200  # noqa: PLR2004
    body = response.json()
    assert body["resource"] == _URL
    assert body["resource_name"] == "Open Personas"
    assert body["authorization_servers"][0] == _ISSUER


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_no_token_is_a_401_that_names_the_metadata(client: TestClient, method: str) -> None:
    response = client.request(method, "/mcp")
    assert response.status_code == 401  # noqa: PLR2004
    assert response.headers["www-authenticate"] == (
        f'Bearer resource_metadata="https://api.example.test{_METADATA}"'
    )


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("rubbish", id="rubbish"),
        pytest.param(_token(typ="JWT"), id="a session token"),
        pytest.param(_token(aud=None), id="no audience"),
        pytest.param(_token(aud="https://app.example.test"), id="the app's audience"),
        pytest.param(_token(iss="https://evil.test"), id="another issuer"),
        pytest.param(_token(exp=int(time.time()) - 60), id="expired"),
    ],
)
def test_a_wrong_token_is_a_401(client: TestClient, factory: _Factory, token: str) -> None:
    response = _rpc(client, "tools/list", {}, token=token)
    assert response.status_code == 401  # noqa: PLR2004
    assert 'error="invalid_token"' in response.headers["www-authenticate"]
    assert "resource_metadata=" in response.headers["www-authenticate"]
    assert factory.seen == []


@pytest.mark.parametrize("aud", [_URL, "https://app.example.test", None])
def test_the_normal_api_refuses_a_connector_token(aud: str | None) -> None:
    """The real app and its real verifier, with the same signing key."""
    api = TestClient(create_app(_config()), raise_server_exceptions=False)
    refused = api.get("/v1/personas", headers={"Authorization": f"Bearer {_token(aud=aud)}"})
    assert refused.status_code == 401  # noqa: PLR2004


def test_keys_that_cannot_be_fetched_are_a_503_and_no_new_sign_in(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = httpx.MockTransport(lambda _: httpx.Response(500))
    monkeypatch.setattr(
        mcp_server.httpx, "AsyncClient", lambda **kw: _REAL_ASYNC_CLIENT(transport=down, **kw)
    )
    with TestClient(app, base_url="https://api.example.test") as client:
        response = _rpc(client, "tools/list", {})
    assert response.status_code == 503  # noqa: PLR2004
    assert "www-authenticate" not in response.headers
    assert "retry-after" in response.headers


def test_a_first_sign_in_gets_a_users_row_and_an_erased_account_is_refused(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    provisioned: list[str] = []

    def ensure_user(_engine: object, *, user_id: str, **_: object) -> None:
        if user_id == "gone":
            raise AccountErasedError("this account was deleted")
        provisioned.append(user_id)

    monkeypatch.setattr(user_service, "ensure_user", ensure_user)
    app.state.admin_engine = object()
    assert _rpc(client, "tools/list", {}, token=_token("new")).status_code == 200  # noqa: PLR2004
    assert provisioned == ["new"]
    assert _rpc(client, "tools/list", {}, token=_token("gone")).status_code == 410  # noqa: PLR2004


# --- the HTTP edge --------------------------------------------------------------------------


@pytest.mark.parametrize("protocol", [_OLD, _NEW])
def test_another_host_or_origin_is_refused(client: TestClient, protocol: str) -> None:
    def status(**extra: str) -> int:
        return _rpc(client, "tools/list", {}, protocol=protocol, **extra).status_code

    assert status(Host="evil.test") == 421  # noqa: PLR2004
    assert status(Origin="https://evil.test") == 403  # noqa: PLR2004
    assert status(Origin="https://claude.ai") == 200  # noqa: PLR2004


def test_only_post_is_served(client: TestClient) -> None:
    for method in ("GET", "DELETE"):
        response = client.request(method, "/mcp", headers={"Authorization": f"Bearer {_token()}"})
        assert response.status_code == 405  # noqa: PLR2004


def test_a_huge_body_is_refused(client: TestClient) -> None:
    response = client.post(
        "/mcp",
        content=b" " * (1024 * 1024 + 1),
        headers={**_HEADERS, "Authorization": f"Bearer {_token()}"},
    )
    assert response.status_code == 413  # noqa: PLR2004


@pytest.mark.parametrize("protocol", [_OLD, _NEW])
def test_requests_are_limited_per_user(app: FastAPI, client: TestClient, protocol: str) -> None:
    app.state.rate_limiter = RateLimiter(
        InMemoryRateLimitStore(), default_limit=1, clock=lambda: _HELD
    )
    assert _rpc(client, "tools/list", {}, protocol=protocol).status_code == 200  # noqa: PLR2004
    limited = _rpc(client, "tools/list", {}, protocol=protocol)
    assert limited.status_code == 429  # noqa: PLR2004
    assert "retry-after" in limited.headers
    assert _rpc(client, "tools/list", {}, token=_token("u2")).status_code == 200  # noqa: PLR2004


# --- the tools ------------------------------------------------------------------------------


def test_the_first_handshake_works(client: TestClient) -> None:
    response = _rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    )
    about_us = response.json()["result"]["serverInfo"]
    assert about_us["name"] == "Open Personas"
    assert about_us["version"] == version("persona-api")


def test_only_save_turn_is_marked_as_writing(client: TestClient) -> None:
    tools = _rpc(client, "tools/list", {}).json()["result"]["tools"]
    assert {t["name"]: t["annotations"]["readOnlyHint"] for t in tools} == {
        "list_personas": True,
        "prepare_turn": True,
        "save_turn": False,
    }
    for tool in tools:
        assert "ctx" not in tool["inputSchema"].get("properties", {})


def test_the_three_tools_answer_in_their_documented_shape(client: TestClient) -> None:
    assert _call(client, "list_personas")["structuredContent"] == {
        "personas": [{"id": "p1", "name": "u1", "role": "r"}]
    }
    earlier = [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello"}]
    prepared = _call(client, "prepare_turn", persona_id="p1", message="Hey", earlier_turns=earlier)
    assert prepared["structuredContent"] == {
        "crisis": False,
        "instructions": "u1:Hey:2",
        "fixed_reply": None,
        "memory": "none",
    }
    assert _call(client, "prepare_turn", persona_id="p1", message="crisis")[
        "structuredContent"
    ] == {
        "crisis": True,
        "instructions": None,
        "fixed_reply": "Please call 113.",
        "memory": None,
    }

    turn = {
        "persona_id": "p1",
        "conversation_id": "c1",
        "turn_id": "t1",
        "message": "Hey",
        "reply": "Hello",
        "facts": ["Says hey."],
    }
    assert _call(client, "save_turn", **turn)["structuredContent"] == {"status": "saved"}
    assert _call(client, "save_turn", **turn)["structuredContent"] == {"status": "already_saved"}
    assert _call(client, "save_turn", user="u2", **turn)["structuredContent"] == {"status": "saved"}


@pytest.mark.parametrize(
    "arguments",
    [
        {"persona_id": "p1", "message": "x" * 16_001},
        {"persona_id": "p1", "message": ""},
        {
            "persona_id": "p1",
            "message": "x",
            "earlier_turns": [{"role": "user", "content": "x"}] * 41,
        },
        {"persona_id": "p1", "message": "x", "earlier_turns": [{"role": "system", "content": "x"}]},
        {"persona_id": "p 1", "message": "x"},
    ],
)
def test_input_over_the_caps_is_refused(
    client: TestClient, factory: _Factory, arguments: dict[str, Any]
) -> None:
    assert _call(client, "prepare_turn", **arguments)["isError"] is True
    assert factory.seen == []


def test_two_users_at_once_never_see_each_other(client: TestClient, factory: _Factory) -> None:
    """Both calls are held inside the tool at the same moment, then let go together."""
    both_inside = threading.Barrier(2, timeout=20)
    factory.hook = lambda: both_inside.wait() and None
    answers: dict[str, dict[str, Any]] = {}

    def ask(user: str) -> None:
        answers[user] = _call(client, "prepare_turn", user=user, persona_id="p1", message="m")

    for _ in range(5):
        threads = [threading.Thread(target=ask, args=(user,)) for user in ("alice", "bob")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for user in ("alice", "bob"):
            assert answers[user]["structuredContent"]["instructions"] == f"{user}:m:0"


def test_the_user_is_unbound_again_also_when_the_tool_raises(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    after: list[str | None] = []
    real = asyncio.to_thread

    async def watched(work: Callable[[], Any]) -> Any:  # noqa: ANN401
        def run() -> Any:  # noqa: ANN401
            try:
                return work()
            finally:
                after.append(current_user_id.get())

        return await real(run)

    monkeypatch.setattr(mcp_server.asyncio, "to_thread", watched)
    assert _call(client, "prepare_turn", persona_id="p1", message="m")["isError"] is False
    assert _call(client, "prepare_turn", persona_id="nope", message="m")["isError"] is True
    assert after == [None, None]


def test_errors_and_logs_give_nothing_away(
    client: TestClient, factory: _Factory, caplog: pytest.LogCaptureFixture
) -> None:
    unknown = _call(client, "prepare_turn", persona_id="nope", message="m")["content"][0]["text"]
    assert "No persona with this id" in unknown
    assert "nope" not in unknown

    def explode() -> None:
        msg = "INSERT INTO memory_chunks VALUES ('my secret')"
        raise RuntimeError(msg)

    factory.hook = explode
    lines: list[str] = []
    sink = _loguru_logger.add(lambda line: lines.append(str(line)), level="DEBUG")
    try:
        failed = _call(client, "prepare_turn", persona_id="p1", message="my message")
    finally:
        _loguru_logger.remove(sink)
    assert failed["isError"] is True
    logged = "".join(lines) + caplog.text
    assert "RuntimeError" in logged
    for private in ("my secret", "my message"):
        assert private not in failed["content"][0]["text"]
        assert private not in logged


@pytest.mark.parametrize("protocol", [_OLD, _NEW])
def test_a_malformed_call_is_not_quoted_in_the_log(
    client: TestClient, caplog: pytest.LogCaptureFixture, protocol: str
) -> None:
    """The MCP library has its own log, and version 1 quoted the values of such a request there."""
    for params in (
        {"name": "save_turn", "arguments": "my secret"},
        {"name": "save_turn", "arguments": {"message": {"my secret": 1}}},
    ):
        assert "my secret" not in _rpc(client, "tools/call", params, protocol=protocol).text
    assert "my secret" not in caplog.text


def test_the_app_limits_saves_like_chat_messages() -> None:
    limiter = _build_rate_limiter(
        _config(rate_limit_backend="memory", rate_limit_messages=2, rate_limit_default=1000), None
    ).with_clock(lambda: _HELD)
    for _ in range(2):
        limiter.check("u1", mcp_server.SAVE_RATE_LIMIT_KEY)
    with pytest.raises(RateLimitExceededError):
        limiter.check("u1", mcp_server.SAVE_RATE_LIMIT_KEY)


def test_saving_has_its_own_limit(app: FastAPI, factory: _Factory) -> None:
    app.state.rate_limiter = RateLimiter(
        InMemoryRateLimitStore(),
        default_limit=1000,
        per_endpoint={mcp_server.SAVE_RATE_LIMIT_KEY: 1},
        clock=lambda: _HELD,
    )
    turn = {"persona_id": "p1", "conversation_id": "c", "message": "m", "reply": "r"}
    with TestClient(app, base_url="https://api.example.test") as client:
        assert _call(client, "save_turn", turn_id="t1", **turn)["isError"] is False
        limited = _call(client, "save_turn", turn_id="t2", **turn)
    assert limited["isError"] is True
    assert "Too many requests" in limited["content"][0]["text"]
    assert len(factory.saved) == 1


# --- shared personas ------------------------------------------------------------------------


class _Shared:
    """Stands in for ``SharedTurns``: records what it was asked and can refuse."""

    refuse: type[PersonaError] | None = None
    asked: list[tuple[str, str]] = []  # noqa: RUF012 - reset by the fixture

    def __init__(self, *, factory: _Factory, **_: object) -> None:
        self._factory = factory

    def with_shared(self, user_id: str, own: list[dict[str, str]]) -> list[ConnectorPersona]:
        copy = ConnectorPersona(id=f"copy_{user_id}", name="A", role="r", share_id="share_1")
        return [*(ConnectorPersona(**p) for p in own), copy]

    @contextmanager
    def source_for(self, user_id: str, persona_id: str) -> Iterator[_Factory]:
        self.asked.append((user_id, persona_id))
        if self.refuse is not None:
            raise self.refuse("no")
        yield self._factory


@pytest.fixture
def shared(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> type[_Shared]:
    monkeypatch.setattr(mcp_server, "SharedTurns", _Shared)
    _Shared.refuse, _Shared.asked = None, []
    app.state.shared_personas = True
    app.state.platform_engine = MagicMock()
    return _Shared


_SAVE = {"conversation_id": "c", "turn_id": "t", "message": "m", "reply": "r"}


def test_a_shared_persona_is_listed_with_the_members_id_and_the_share_id(
    shared: type[_Shared],  # noqa: ARG001
    client: TestClient,
) -> None:
    answer = _call(client, "list_personas", user="u2")
    own, copy = answer["structuredContent"]["personas"]
    assert own == {"id": "p1", "name": "u2", "role": "r"}, "left out, not null"
    assert (copy["id"], copy["share_id"]) == ("copy_u2", "share_1")
    assert "null" not in answer["content"][0]["text"]


def test_every_turn_asks_whether_the_sharing_still_stands(
    shared: type[_Shared], client: TestClient
) -> None:
    assert not _call(client, "prepare_turn", persona_id="p1", message="hi").get("isError")
    assert not _call(client, "save_turn", persona_id="p1", **_SAVE).get("isError")
    assert shared.asked == [("u1", "p1"), ("u1", "p1")]


@pytest.mark.parametrize(
    ("refusal", "says"),
    [
        (SharingEndedError, "no longer shared with you"),
        (SensitiveDataAnswerRequiredError, "open the Open Personas web app"),
    ],
)
def test_a_refused_turn_says_why_and_where_to_go(
    shared: type[_Shared],
    client: TestClient,
    factory: _Factory,
    refusal: type[PersonaError],
    says: str,
) -> None:
    shared.refuse = refusal
    for answer in (
        _call(client, "prepare_turn", persona_id="p1", message="hi"),
        _call(client, "save_turn", persona_id="p1", **_SAVE),
    ):
        assert answer["isError"] is True
        assert says in answer["content"][0]["text"]
    assert factory.seen == []
