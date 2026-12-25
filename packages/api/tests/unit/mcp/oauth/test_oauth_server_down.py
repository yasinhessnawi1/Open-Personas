"""A sign-in server that is down costs the persona that one server, not the chat or the tokens.

The refresh runs before every turn's toolbox is built. The store is faked (its SQL is
covered by the integration tests); discovery and refresh are the real code over a fake wire.
"""

from __future__ import annotations

import asyncio
import inspect
import socket
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from persona_api.config import APIConfig
from persona_api.errors import MCPOAuthProviderError, MCPOAuthUnavailableError
from persona_api.mcp.oauth import service
from persona_api.mcp.oauth.discovery import discover_authorization_server
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import Callable

_CONFIG = APIConfig(
    mcp_oauth_redirect_base_url="https://api.example",
    mcp_oauth_github_client_id="cid",
    mcp_oauth_github_client_secret=SecretStr("not-a-real-secret"),
)


def _server(name: str) -> dict[str, Any]:
    return {
        "id": name,
        "owner_id": "u1",
        "url": f"https://{name}.example/mcp",
        "oauth_provider": "mcp-native",
        "oauth_client_id": "cid",
        "refresh_token": "refresh",
        "refresh_token_encrypted": "stored refresh",
        "access_token_expires_at": datetime.now(UTC) + timedelta(seconds=5),
    }


class _Store:
    """Stands in for ``mcp_store``: records which servers were cleared or rotated."""

    def __init__(self, *servers: dict[str, Any]) -> None:
        self.servers = {s["id"]: s for s in servers}
        self.cleared: list[str] = []
        self.rotated: list[str] = []
        self.cannot_store: set[str] = set()

    def oauth_servers_for_persona(self, **_kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return list(self.servers.values())

    def oauth_server_context(self, *, server_id: str, **_kw: Any) -> dict[str, Any]:  # noqa: ANN401
        return self.servers[server_id]

    def clear_oauth_tokens(self, *, server_id: str, **_kw: Any) -> None:  # noqa: ANN401
        self.cleared.append(server_id)

    def store_oauth_tokens(self, *, server_id: str, **_kw: Any) -> None:  # noqa: ANN401
        if server_id in self.cannot_store:
            raise RuntimeError("the database is gone")
        self.rotated.append(server_id)


def _healthy(request: httpx.Request) -> httpx.Response:
    base = f"https://{request.url.host}"
    if request.url.path == "/mcp":
        challenge = f'Bearer resource_metadata="{base}/prm"'
        return httpx.Response(401, headers={"WWW-Authenticate": challenge})
    if request.url.path == "/prm":
        return httpx.Response(200, json={"authorization_servers": [base]})
    if request.url.path == "/token":
        return httpx.Response(200, json={"access_token": "new", "expires_in": 3600})
    return httpx.Response(
        200, json={"authorization_endpoint": f"{base}/authorize", "token_endpoint": f"{base}/token"}
    )


def _timeout(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("no answer")


def _read_timeout(_request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("connected, then nothing")


def _server_error(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(500)


def _bad_gateway(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(502)


def _metadata_down(request: httpx.Request) -> httpx.Response:
    return _healthy(request) if request.url.path == "/mcp" else _timeout(request)


def _too_many_requests(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(429)


def _maintenance_page(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(302, headers={"Location": "https://status.example/"})


def _refused(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(400, json={"error": "invalid_grant"})


def _unauthorized(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(401, json={"error": "invalid_client"})


def _at_the_token_address(
    answer: Callable[[httpx.Request], httpx.Response],
) -> Callable[[httpx.Request], httpx.Response]:
    """A server whose lookup works and whose token address gives ``answer``."""
    return lambda request: answer(request) if request.method == "POST" else _healthy(request)


def _describing(
    *, metadata: str = "", server: str = "", token: str = ""
) -> Callable[[httpx.Request], httpx.Response]:
    """A server that is up and names one of these addresses in its description."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mcp" and metadata:
            challenge = f'Bearer resource_metadata="{metadata}"'
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        if request.url.path == "/prm" and server:
            return httpx.Response(200, json={"authorization_servers": [server]})
        if request.url.path.startswith("/.well-known/") and token:
            endpoints = {"authorization_endpoint": "https://a.example/", "token_endpoint": token}
            return httpx.Response(200, json=endpoints)
        return _healthy(request)

    return answer


def _no_longer_protected(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Store]:
    """Install a store with these servers, each answered by its own handler."""

    def install(**handlers: Callable[[httpx.Request], Any]) -> _Store:
        store = _Store(*(_server(name) for name in handlers))
        real_client = httpx.AsyncClient

        async def route(request: httpx.Request) -> httpx.Response:
            answer = handlers[request.url.host.split(".")[0]](request)
            return await answer if inspect.isawaitable(answer) else answer

        monkeypatch.setattr(service, "mcp_store", store)
        monkeypatch.setattr(
            service.httpx,
            "AsyncClient",
            lambda **_kw: real_client(transport=httpx.MockTransport(route)),
        )
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))],
        )
        return store

    return install


async def _refresh() -> None:
    await service.refresh_persona_oauth_servers(
        rls_engine=None,  # type: ignore[arg-type]
        config=_CONFIG,
        persona_id="p1",
    )


@pytest.mark.parametrize(
    "down",
    [
        _timeout,
        _read_timeout,
        _server_error,
        _bad_gateway,
        _too_many_requests,
        _maintenance_page,
        _metadata_down,
        _at_the_token_address(_timeout),
        _at_the_token_address(_read_timeout),
        _at_the_token_address(_bad_gateway),
        _at_the_token_address(_too_many_requests),
        _at_the_token_address(_maintenance_page),
    ],
)
@pytest.mark.asyncio
async def test_a_server_that_is_down_keeps_its_tokens_and_the_others_refresh(
    wire: Callable[..., _Store], down: Callable[[httpx.Request], httpx.Response]
) -> None:
    store = wire(down=down, healthy=_healthy)
    await _refresh()
    assert store.cleared == []
    assert store.rotated == ["healthy"]


@pytest.mark.parametrize("down", [_timeout, _bad_gateway, _too_many_requests])
@pytest.mark.asyncio
async def test_a_github_outage_keeps_the_tokens(
    wire: Callable[..., _Store], down: Callable[[httpx.Request], httpx.Response]
) -> None:
    """GitHub has no lookup before the token request, so its outage shows there first."""
    store = wire(github=down)
    store.servers["github"]["oauth_provider"] = "github"
    await _refresh()
    assert store.cleared == []


@pytest.mark.parametrize("answer", [_refused, _unauthorized])
@pytest.mark.asyncio
async def test_a_refused_refresh_token_still_drops_the_connection(
    wire: Callable[..., _Store], answer: Callable[[httpx.Request], httpx.Response]
) -> None:
    """Also the end of a refresh token that was spent while the server went down (R8-D-5)."""
    store = wire(refusing=_at_the_token_address(answer), healthy=_healthy)
    await _refresh()
    assert store.cleared == ["refusing"]
    assert store.rotated == ["healthy"]


@pytest.mark.parametrize(
    "broken",
    [
        _describing(metadata="https://[broken"),
        _describing(server="https://a.example:99999"),
        _describing(server="https://a.example/\x01"),
        _describing(token="https://a.example:port/token"),
    ],
)
@pytest.mark.asyncio
async def test_a_malformed_address_stops_neither_the_turn_nor_the_others(
    wire: Callable[..., _Store], broken: Callable[[httpx.Request], httpx.Response]
) -> None:
    store = wire(broken=broken, healthy=_healthy)
    await _refresh()
    assert store.cleared == ["broken"]
    assert store.rotated == ["healthy"]


@pytest.mark.asyncio
async def test_any_other_error_of_one_server_stops_neither_the_turn_nor_the_others(
    wire: Callable[..., _Store],
) -> None:
    store = wire(odd=_healthy, healthy=_healthy)
    store.cannot_store.add("odd")
    await _refresh()
    assert store.cleared == []
    assert store.rotated == ["healthy"]


@pytest.mark.asyncio
async def test_a_name_that_does_not_resolve_keeps_the_tokens(
    wire: Callable[..., _Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = wire(down=_healthy)

    def no_dns(*_a: Any, **_kw: Any) -> list[Any]:  # noqa: ANN401
        raise socket.gaierror("no answer")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    await _refresh()
    assert store.cleared == []
    assert store.rotated == []


@pytest.mark.asyncio
async def test_names_are_looked_up_off_the_event_loop(
    wire: Callable[..., _Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow DNS server must not hold up everybody else's requests."""
    store = wire(healthy=_healthy)
    threads: list[int] = []

    def lookup(*_a: Any, **_kw: Any) -> list[Any]:  # noqa: ANN401
        threads.append(threading.get_ident())
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    await _refresh()
    assert store.rotated == ["healthy"]
    assert threads
    assert threading.get_ident() not in threads


@pytest.mark.asyncio
async def test_reconnecting_to_a_server_that_is_down_gives_up_and_keeps_the_tokens(
    wire: Callable[..., _Store],
) -> None:
    store = wire(down=_timeout)
    header = await service.reauthenticate_server(
        rls_engine=None,  # type: ignore[arg-type]
        config=_CONFIG,
        server_id="down",
    )
    assert header is None
    assert store.cleared == []


@pytest.mark.asyncio
async def test_a_server_that_answers_without_oauth_is_still_dropped(
    wire: Callable[..., _Store],
) -> None:
    """The fail-closed rule (R8-D-5) stands for a server that is up and refuses."""
    store = wire(changed=_no_longer_protected)
    await _refresh()
    assert store.cleared == ["changed"]


@pytest.mark.asyncio
async def test_starting_a_sign_in_reports_a_down_server_as_a_provider_error(
    wire: Callable[..., _Store],
) -> None:
    wire(down=_timeout)
    async with service.httpx.AsyncClient() as client:
        with pytest.raises(MCPOAuthProviderError) as caught:
            await discover_authorization_server(
                http_client=client, mcp_url="https://down.example/mcp"
            )
    assert isinstance(caught.value, MCPOAuthUnavailableError)


@pytest.mark.parametrize("down", [_read_timeout, _server_error])
@pytest.mark.asyncio
async def test_a_server_that_failed_is_left_alone_for_a_while(
    wire: Callable[..., _Store],
    monkeypatch: pytest.MonkeyPatch,
    down: Callable[[httpx.Request], httpx.Response],
) -> None:
    """Neither the next turn nor a reconnect in the middle of it asks again."""
    asked: list[str] = []

    def counted(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return down(request)

    store = wire(down=counted, healthy=_healthy)
    await _refresh()
    assert len(asked) == 1
    assert service.is_paused("down")
    assert not service.is_paused("healthy")

    await _refresh()
    assert await _reconnect("down") is None
    assert len(asked) == 1
    assert store.rotated == ["healthy", "healthy"]

    # Once the pause is over it is tried again.
    monkeypatch.setitem(service._paused_until, "down", 0.0)
    await _refresh()
    assert len(asked) == 2


@pytest.mark.asyncio
async def test_the_due_servers_are_renewed_at_the_same_time(
    wire: Callable[..., _Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each of the two answers only once both were asked."""
    monkeypatch.setattr(service, "_RENEWAL_WAIT_S", None)  # one after the other would hang
    asked: set[str] = set()
    both_asked = asyncio.Event()

    async def patient(request: httpx.Request) -> httpx.Response:
        asked.add(request.url.host)
        if len(asked) == 2:
            both_asked.set()
        await both_asked.wait()
        return _healthy(request)

    store = wire(one=patient, two=patient)
    async with asyncio.timeout(20):
        await _refresh()
    assert sorted(store.rotated) == ["one", "two"]


@pytest.mark.parametrize("in_a_turn", [False, True])
@pytest.mark.asyncio
async def test_a_turn_does_not_wait_for_a_hanging_server_and_the_answer_is_still_stored(
    wire: Callable[..., _Store], monkeypatch: pytest.MonkeyPatch, in_a_turn: bool
) -> None:
    """The refresh token works once: were the renewal cut off, its answer would be lost."""
    monkeypatch.setattr(service, "_RENEWAL_WAIT_S", 0.01)
    answers = asyncio.Event()

    async def hanging(request: httpx.Request) -> httpx.Response:
        await answers.wait()
        return _healthy(request)

    store = wire(slow=hanging)
    if in_a_turn:
        assert await _reconnect("slow") is None
    else:
        await _refresh()
    assert service.is_paused("slow")
    assert store.rotated == []

    renewal = service._under_way["slow"]
    answers.set()
    assert await renewal == "new"
    assert store.rotated == ["slow"]
    assert store.cleared == []
    assert not service.is_paused("slow")


@pytest.mark.asyncio
async def test_a_renewal_that_never_ends_is_given_up(
    wire: Callable[..., _Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "_RENEWAL_LIMIT_S", 0.01)

    async def hanging(_request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    store = wire(slow=hanging)
    await _refresh()
    assert service._under_way == {}
    assert service.is_paused("slow")
    assert store.cleared == []


@pytest.mark.asyncio
async def test_two_turns_at_the_same_moment_send_the_refresh_token_once(
    wire: Callable[..., _Store],
) -> None:
    sent: list[str] = []

    def once(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            sent.append(request.content.decode())
        return _healthy(request)

    store = wire(tool=once)
    await asyncio.gather(_refresh(), _refresh())
    assert len(sent) == 1
    assert store.rotated == ["tool"]


async def _reconnect(server_id: str) -> dict[str, str] | None:
    return await service.reauthenticate_server(
        rls_engine=None,  # type: ignore[arg-type]
        config=_CONFIG,
        server_id=server_id,
    )
