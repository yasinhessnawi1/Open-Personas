"""How the requests of a sign-in are sent: checked address, small answer, limited time.

The store is faked, and so are DNS and the wire below the real client.
"""

from __future__ import annotations

import asyncio
import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from persona_api.config import APIConfig
from persona_api.errors import MCPOAuthError, MCPOAuthProviderError, MCPOAuthUnavailableError
from persona_api.mcp.oauth import service, state_store
from persona_api.mcp.oauth.wire import MAX_ANSWER_BYTES

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_CONFIG = APIConfig(mcp_oauth_redirect_base_url="https://api.example")
_PUBLIC = "93.184.216.34"
_BASE = "https://tool.example"


class _Endless(httpx.AsyncByteStream):
    """A body that never ends, and counts what was taken of it."""

    def __init__(self, piece: bytes = b"x" * 1024, pause: bool = False) -> None:
        self._piece = piece
        self._pause = pause
        self.served = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            self.served += len(self._piece)
            yield self._piece
            if self._pause:
                await asyncio.sleep(0.001)


def _healthy(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/mcp":
        challenge = f'Bearer resource_metadata="{_BASE}/prm"'
        return httpx.Response(401, headers={"WWW-Authenticate": challenge})
    answers: dict[str, dict[str, Any]] = {
        "/prm": {"authorization_servers": [_BASE]},
        "/register": {"client_id": "cid"},
        "/token": {"access_token": "new", "expires_in": 3600},
    }
    metadata = {
        "authorization_endpoint": f"{_BASE}/authorize",
        "token_endpoint": f"{_BASE}/token",
        "registration_endpoint": f"{_BASE}/register",
    }
    return httpx.Response(200, json=answers.get(request.url.path, metadata))


class _World:
    """One tool server that was never registered with, so a renewal asks every address."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.answer: Callable[[httpx.Request], httpx.Response] = _healthy
        self.sent: list[httpx.Request] = []
        self.addresses = [_PUBLIC]
        self.stored: list[str] = []
        self.cleared: list[str] = []
        server = {
            "id": "tool",
            "owner_id": "u1",
            "url": f"{_BASE}/mcp",
            "oauth_provider": "mcp-native",
            "oauth_client_id": None,
            "refresh_token": "refresh",
            "refresh_token_encrypted": "stored refresh",
            "access_token_expires_at": datetime.now(UTC) + timedelta(seconds=5),
        }
        store = SimpleNamespace(
            oauth_servers_for_persona=lambda **_kw: [server],
            oauth_server_context=lambda **_kw: server,
            store_oauth_client_id=lambda **_kw: None,
            store_oauth_tokens=lambda **kw: self.stored.append(kw["access_token"]),
            clear_oauth_tokens=lambda **kw: self.cleared.append(kw["server_id"]),
        )
        begun = state_store.StateRecord(
            server_id="tool", provider="mcp-native", code_verifier="v", redirect_after=None
        )
        minted = state_store.MintedState(state="s", pkce=state_store.generate_pkce_pair())
        monkeypatch.setattr(service, "mcp_store", store)
        monkeypatch.setattr(state_store, "consume_state", lambda **_kw: begun)
        monkeypatch.setattr(state_store, "create_state", lambda **_kw: minted)

        def lookup(*_a: object, **_kw: object) -> list[Any]:
            address = self.addresses.pop(0) if len(self.addresses) > 1 else self.addresses[0]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

        async def send(_self: object, request: httpx.Request) -> httpx.Response:
            self.sent.append(request)
            return self.answer(request)

        monkeypatch.setattr(socket, "getaddrinfo", lookup)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


_ENGINE: Any = None  # the store is faked


async def _begin() -> None:
    await service.initiate_authorize(
        rls_engine=_ENGINE, config=_CONFIG, server_id="tool", redirect_after=None
    )


async def _finish() -> None:
    await service.handle_callback(rls_engine=_ENGINE, config=_CONFIG, state="s", code="c")


async def _renew() -> None:
    await service.refresh_persona_oauth_servers(rls_engine=_ENGINE, config=_CONFIG, persona_id="p1")


_LOOKED_UP = ["/mcp", "/prm", "/.well-known/oauth-authorization-server", "/register"]


@pytest.mark.parametrize(
    ("step", "asked"),
    [(_begin, _LOOKED_UP), (_finish, [*_LOOKED_UP, "/token"]), (_renew, [*_LOOKED_UP, "/token"])],
)
@pytest.mark.asyncio
async def test_every_request_goes_to_the_checked_address(
    world: _World, step: Callable[[], Any], asked: list[str]
) -> None:
    await step()
    assert [r.url.path for r in world.sent] == asked
    assert {r.url.host for r in world.sent} == {_PUBLIC}
    assert {r.headers["Host"] for r in world.sent} == {"tool.example"}


@pytest.mark.asyncio
async def test_a_name_that_changes_its_address_after_the_check_is_not_asked(world: _World) -> None:
    world.addresses = [_PUBLIC, "10.0.0.5"]
    with pytest.raises(MCPOAuthError):
        await _begin()
    assert world.sent == []


@pytest.mark.parametrize("path", ["/prm", "/.well-known/oauth-authorization-server", "/token"])
@pytest.mark.asyncio
async def test_an_answer_that_is_far_too_large_is_not_read_to_its_end(
    world: _World, path: str
) -> None:
    body = _Endless()
    world.answer = lambda r: httpx.Response(200, stream=body) if r.url.path == path else _healthy(r)
    with pytest.raises(MCPOAuthProviderError) as caught:
        await _finish()
    assert caught.value.context["reason"] == "answer_too_large"
    assert MAX_ANSWER_BYTES < body.served <= MAX_ANSWER_BYTES + 1024
    assert world.stored == []


@pytest.mark.asyncio
async def test_the_stream_of_a_server_without_sign_in_is_not_read(world: _World) -> None:
    body = _Endless()
    world.answer = lambda _r: httpx.Response(200, stream=body)
    with pytest.raises(MCPOAuthProviderError) as caught:
        await _begin()
    assert caught.value.context["reason"] == "not_protected"
    assert body.served == 0


@pytest.mark.asyncio
async def test_the_token_request_is_not_sent_on_to_another_address(world: _World) -> None:
    moved = httpx.Response(307, headers={"Location": "https://other.example/token"})
    world.answer = lambda r: moved if r.url.path == "/token" else _healthy(r)
    await _renew()
    assert [r.url.path for r in world.sent].count("/token") == 1
    assert {r.headers["Host"] for r in world.sent} == {"tool.example"}
    assert world.cleared == []


@pytest.mark.parametrize("step", [_begin, _finish])
@pytest.mark.asyncio
async def test_a_server_that_answers_drop_by_drop_is_given_up(
    world: _World, monkeypatch: pytest.MonkeyPatch, step: Callable[[], Any]
) -> None:
    monkeypatch.setattr(service, "_STEP_LIMIT_S", 0.2)
    world.answer = lambda r: (
        httpx.Response(200, stream=_Endless(b"x", pause=True))
        if r.method == "GET" and r.url.path == "/prm"
        else _healthy(r)
    )
    with pytest.raises(MCPOAuthUnavailableError):
        await step()
    assert world.stored == []
