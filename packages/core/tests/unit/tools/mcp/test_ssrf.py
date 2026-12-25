"""SSRF guard for bring-your-own MCP URLs (Spec 30 T08, D-30-4).

Covers the block matrix (incl. IPv4-mapped + NAT64 + cloud-metadata), the
https-only + resolution checks, resolve-then-pin (any-blocked → reject whole),
and the pinned transport rewrite (connect to the validated IP, preserve Host +
SNI). Resolution-dependent tests monkeypatch ``socket.getaddrinfo`` — no network.
"""

from __future__ import annotations

import asyncio
import socket
import threading
from typing import Any

import httpx
import pytest
from persona.errors import MCPUrlNotAllowedError
from persona.tools.mcp import ssrf


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",  # loopback
        "10.0.0.5",  # RFC1918
        "172.16.3.4",  # RFC1918
        "192.168.1.1",  # RFC1918
        "169.254.169.254",  # link-local — cloud metadata
        "0.0.0.0",  # unspecified
        "100.64.0.1",  # CGNAT
        "224.0.0.1",  # multicast
        "240.0.0.1",  # reserved
        "::1",  # IPv6 loopback
        "fc00::1",  # IPv6 ULA
        "fe80::1",  # IPv6 link-local
        "fec0::1",  # IPv6 site-local, first and last of fec0::/10
        "feff:ffff::1",
        "::ffff:169.254.169.254",  # IPv4-mapped metadata
        "64:ff9b::a9fe:a9fe",  # NAT64-embedded 169.254.169.254
        "192.88.99.1",  # 6to4 relay
        "3fff::1",  # IPv6 documentation, first and last of 3fff::/20
        "3fff:fff:ffff::1",
        "not-an-ip",  # unparseable → fail-closed
    ],
)
def test_blocked_ips(ip: str) -> None:
    assert ssrf.is_ip_blocked(ip) is True


@pytest.mark.parametrize(
    "ip", ["1.1.1.1", "8.8.8.8", "93.184.216.34", "2606:4700:4700::1111", "192.88.98.1"]
)
def test_public_ips_allowed(ip: str) -> None:
    assert ssrf.is_ip_blocked(ip) is False


def _pinned(below: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
    """The transport under test, with one fake below it for every name."""
    return ssrf._PinnedSSRFTransport(below, below)


def _patch_resolve(monkeypatch: pytest.MonkeyPatch, ips: list[str]) -> None:
    def fake_getaddrinfo(_host: str, port: int | None, *_a: object, **_k: object) -> list[Any]:
        if not ips:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def test_assert_url_allowed_rejects_non_https(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolve(monkeypatch, ["1.1.1.1"])
    with pytest.raises(MCPUrlNotAllowedError) as e:
        ssrf.assert_url_allowed("http://example.com/mcp")
    assert e.value.context["reason"] == "scheme_not_https"


def test_assert_url_allowed_rejects_loopback_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolve(monkeypatch, ["127.0.0.1"])
    with pytest.raises(MCPUrlNotAllowedError) as e:
        ssrf.assert_url_allowed("https://sneaky.example.com/mcp")
    assert e.value.context["reason"] == "blocked_target"


def test_assert_url_allowed_rejects_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolve(monkeypatch, [])
    with pytest.raises(MCPUrlNotAllowedError) as e:
        ssrf.assert_url_allowed("https://nope.invalid/mcp")
    assert e.value.context["reason"] == "unresolvable"


def test_assert_url_allowed_accepts_public(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    ssrf.assert_url_allowed("https://example.com/mcp")  # no raise


def test_resolve_and_pin_rejects_if_any_ip_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    # Round-robin where one record is internal → reject the whole host.
    _patch_resolve(monkeypatch, ["93.184.216.34", "169.254.169.254"])
    with pytest.raises(MCPUrlNotAllowedError):
        ssrf.resolve_and_pin("example.com", 443, "https")


def test_resolve_and_pin_returns_all_validated_ips(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34", "1.1.1.1"])
    assert ssrf.resolve_and_pin("example.com", 443, "https") == ["93.184.216.34", "1.1.1.1"]


def test_resolve_and_pin_admits_plain_http_only_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    with pytest.raises(MCPUrlNotAllowedError) as e:
        ssrf.resolve_and_pin("example.com", 80, "http")
    assert e.value.context["reason"] == "scheme_not_https"
    assert ssrf.resolve_and_pin("example.com", 80, "http", allow_http=True) == ["93.184.216.34"]
    _patch_resolve(monkeypatch, ["10.0.0.5"])
    with pytest.raises(MCPUrlNotAllowedError):
        ssrf.resolve_and_pin("example.com", 80, "http", allow_http=True)


class _FakeInner(httpx.AsyncBaseTransport):
    """Captures the request the pinned transport hands down."""

    def __init__(self) -> None:
        self.seen: httpx.Request | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen = request
        return httpx.Response(200, content=b"ok")

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_pinned_transport_rewrites_to_validated_ip_and_preserves_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    inner = _FakeInner()
    transport = _pinned(inner)
    req = httpx.Request("POST", "https://example.com/mcp", content=b"ping")
    await transport.handle_async_request(req)
    assert inner.seen is not None
    assert inner.seen.method == "POST"
    assert await inner.seen.aread() == b"ping"
    # The caller's own request still carries the name.
    assert str(req.url) == "https://example.com/mcp"
    # Connected to the pinned IP, with the original Host + SNI preserved.
    assert inner.seen.url.host == "93.184.216.34"
    assert inner.seen.headers["Host"] == "example.com"
    assert inner.seen.extensions.get("sni_hostname") == "example.com"


@pytest.mark.parametrize(
    ("url", "host_header"),
    [
        ("https://example.com:8443/mcp", "example.com:8443"),
        ("https://[2606:4700:4700::1111]/", "[2606:4700:4700::1111]"),
        ("https://b\u00fccher.example/", "xn--bcher-kva.example"),
    ],
)
@pytest.mark.asyncio
async def test_pinned_transport_keeps_the_host_header_well_formed(
    monkeypatch: pytest.MonkeyPatch, url: str, host_header: str
) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    inner = _FakeInner()
    await _pinned(inner).handle_async_request(httpx.Request("GET", url))
    assert inner.seen is not None
    assert inner.seen.headers["Host"] == host_header


@pytest.mark.asyncio
async def test_pinned_transport_blocks_rebind_to_internal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The host now resolves to metadata (a rebind between check and connect).
    _patch_resolve(monkeypatch, ["169.254.169.254"])
    transport = _pinned(_FakeInner())
    req = httpx.Request("POST", "https://rebind.example.com/mcp")
    with pytest.raises(MCPUrlNotAllowedError):
        await transport.handle_async_request(req)


class _SomeDown(httpx.AsyncBaseTransport):
    """Cannot connect to the ``down`` addresses; records what was asked of each address."""

    def __init__(self, down: set[str], error: type[httpx.TransportError]) -> None:
        self._down = down
        self._error = error
        self.asked: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        if request.url.host in self._down:
            raise self._error("no answer")
        return httpx.Response(200, content=await request.aread())


_THREE = ["2606:4700:4700::1111", "1.1.1.1", "8.8.8.8"]


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
@pytest.mark.asyncio
async def test_the_next_address_is_tried_when_one_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, error: type[httpx.TransportError]
) -> None:
    _patch_resolve(monkeypatch, _THREE)
    inner = _SomeDown({_THREE[0], _THREE[1]}, error)
    async with httpx.AsyncClient(transport=_pinned(inner), timeout=30) as client:
        response = await client.post("https://example.com/mcp", content=b"ping")
    assert response.content == b"ping"
    assert [r.url.host for r in inner.asked] == _THREE
    assert {r.headers["Host"] for r in inner.asked} == {"example.com"}
    # A dead address does not use up the caller's limit, which holds for all of them.
    limits = [r.extensions["timeout"]["connect"] for r in inner.asked]
    assert limits[:2] == [ssrf._TRY_NEXT_AFTER_S] * 2
    assert ssrf._TRY_NEXT_AFTER_S < limits[2] <= 30


@pytest.mark.asyncio
async def test_many_addresses_share_the_limit_for_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    addresses = [f"1.1.1.{n}" for n in range(1, 31)]
    _patch_resolve(monkeypatch, addresses)
    inner = _SomeDown(set(addresses), httpx.ConnectTimeout)
    async with httpx.AsyncClient(transport=_pinned(inner), timeout=30) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.get("https://example.com/")
    assert len(inner.asked) == 30
    assert inner.asked[0].extensions["timeout"]["connect"] == 1.0


@pytest.mark.asyncio
async def test_a_request_that_reached_an_address_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_resolve(monkeypatch, _THREE)
    inner = _SomeDown(set(_THREE), httpx.ReadTimeout)
    async with httpx.AsyncClient(transport=_pinned(inner), timeout=30) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.post("https://example.com/mcp", content=b"ping")
    assert len(inner.asked) == 1


def test_pinned_factory_builds_client_with_pinning_transport() -> None:
    client = ssrf.pinned_httpx_client_factory(headers={"x": "y"}, timeout=None, auth=None)
    assert isinstance(client._transport, ssrf._PinnedSSRFTransport)


@pytest.mark.asyncio
async def test_a_relative_redirect_stays_with_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    hosts: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        hosts.append(request.headers["Host"])
        if request.url.path == "/mcp":
            return httpx.Response(307, headers={"Location": "/mcp/"})
        return httpx.Response(200)

    transport = _pinned(httpx.MockTransport(reply))
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        response = await client.get("https://example.com/mcp")
    assert hosts == ["example.com", "example.com"]
    assert str(response.url) == "https://example.com/mcp/"


@pytest.mark.parametrize("allow_http", [False, True])
@pytest.mark.asyncio
async def test_the_client_for_tool_servers_refuses_plain_http(
    monkeypatch: pytest.MonkeyPatch, allow_http: bool
) -> None:
    """Only who asks for it (``web_fetch``) gets plain http: a tool server is sent a token."""
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    sent: list[httpx.Request] = []

    async def send(_self: object, request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    client = (
        ssrf.pinned_httpx_client_factory(allow_http=True)
        if allow_http
        else ssrf.pinned_httpx_client_factory()
    )
    async with client:
        if allow_http:
            await client.get("http://example.com/")
        else:
            with pytest.raises(MCPUrlNotAllowedError) as exc:
                await client.get("http://example.com/")
            assert exc.value.context["reason"] == "scheme_not_https"
    assert len(sent) == (1 if allow_http else 0)


@pytest.mark.asyncio
async def test_the_name_is_looked_up_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[int] = []

    def lookup(*_a: object, **_k: object) -> list[Any]:
        threads.append(threading.get_ident())
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    transport = _pinned(_FakeInner())
    await transport.handle_async_request(httpx.Request("GET", "https://example.com/"))
    assert len(threads) == 1
    assert threads[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_a_connection_is_kept_for_the_first_name_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three names on one real server; the names each connection was used for are recorded."""
    connections: list[list[str]] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        names: list[str] = []
        connections.append(names)
        while head := await reader.readline():
            while (line := await reader.readline()) not in (b"\r\n", b""):
                head += line
            names.append(head.decode().lower().split("host: ")[1].split(":")[0])
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
        writer.close()

    monkeypatch.setattr(ssrf, "resolve_and_pin", lambda *_a, **_k: ["127.0.0.1"])
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, ssrf.pinned_httpx_client_factory(allow_http=True) as client:
        for name in ("tool", "tool", "second", "third", "second", "tool"):
            assert (await client.get(f"http://{name}.example:{port}/")).text == "ok"
    assert connections == [["tool.example"] * 3, ["second.example"], ["third.example"]] + [
        ["second.example"]
    ]


class _RedirectingInner(httpx.AsyncBaseTransport):
    """Returns a 302 to an internal IP on the first hop; records hop count.

    Reached only on a hop that passed validation — the redirect target's hop is
    refused inside the pinning transport BEFORE it reaches here.
    """

    def __init__(self, location: str) -> None:
        self._location = location
        self.hops = 0

    async def handle_async_request(self, _request: httpx.Request) -> httpx.Response:
        self.hops += 1
        return httpx.Response(302, headers={"Location": self._location})

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_redirect_to_internal_ip_is_refused_through_real_httpx_redirect() -> None:
    """A 3xx → internal IP is blocked on the redirect hop (redirect-SSRF bypass).

    Distinct from DNS rebinding: here the initial URL is public + valid, but the
    server returns ``302 Location: https://169.254.169.254/``. httpx follows the
    redirect by re-invoking the transport, which resolve-then-pins (and thus
    re-validates) the new target → refused. IP-literal hosts resolve to
    themselves, so this needs no DNS mock — it exercises the real httpx
    follow-redirects machinery end to end.
    """
    inner = _RedirectingInner("https://169.254.169.254/")
    transport = _pinned(inner)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        with pytest.raises(MCPUrlNotAllowedError) as exc:
            await client.get("https://93.184.216.34/")  # public initial target
    assert exc.value.context["reason"] == "blocked_target"
    # The first (public) hop reached the server; the redirect hop was refused in
    # the transport before any connection to the internal target.
    assert inner.hops == 1
