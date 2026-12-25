"""SSRF guard for bring-your-own MCP URLs (Spec 30 T08, D-30-4).

Covers the block matrix (incl. IPv4-mapped + NAT64 + cloud-metadata), the
https-only + resolution checks, resolve-then-pin (any-blocked → reject whole),
and the pinned transport rewrite (connect to the validated IP, preserve Host +
SNI). Resolution-dependent tests monkeypatch ``socket.getaddrinfo`` — no network.
"""

# ruff: noqa: ANN401 - the fakes serve two http libraries whose types differ
from __future__ import annotations

import asyncio
import socket
import threading
from typing import Any

import httpx
import httpx2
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


@pytest.fixture(params=[httpx, httpx2], ids=["httpx", "httpx2"])
def http(request: pytest.FixtureRequest) -> Any:
    """The http library: ``httpx`` for web pages and sign-ins, ``httpx2`` for MCP servers."""
    return request.param


def _pinned(http: Any, below: Any) -> Any:
    """The transport under test, with one fake below it for every name."""
    kinds = {httpx: ssrf._PinnedSSRFTransport, httpx2: ssrf._PinnedMCPTransport}
    return kinds[http](below, below)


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


class _FakeInner:
    """Captures the request the pinned transport hands down."""

    def __init__(self, http: Any) -> None:
        self._http = http
        self.seen: Any = None

    async def handle_async_request(self, request: Any) -> Any:
        self.seen = request
        return self._http.Response(200, content=b"ok")

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_pinned_transport_rewrites_to_validated_ip_and_preserves_host(
    http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    inner = _FakeInner(http)
    transport = _pinned(http, inner)
    req = http.Request("POST", "https://example.com/mcp", content=b"ping")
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
    http: Any, monkeypatch: pytest.MonkeyPatch, url: str, host_header: str
) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    inner = _FakeInner(http)
    await _pinned(http, inner).handle_async_request(http.Request("GET", url))
    assert inner.seen is not None
    assert inner.seen.headers["Host"] == host_header


@pytest.mark.asyncio
async def test_pinned_transport_blocks_rebind_to_internal(
    http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The host now resolves to metadata (a rebind between check and connect).
    _patch_resolve(monkeypatch, ["169.254.169.254"])
    transport = _pinned(http, _FakeInner(http))
    req = http.Request("POST", "https://rebind.example.com/mcp")
    with pytest.raises(MCPUrlNotAllowedError):
        await transport.handle_async_request(req)


class _SomeDown:
    """Cannot connect to the ``down`` addresses; records what was asked of each address."""

    def __init__(self, http: Any, down: set[str], error: str) -> None:
        self._http = http
        self._down = down
        self._error = getattr(http, error)
        self.asked: list[Any] = []

    async def aclose(self) -> None:
        return None

    async def handle_async_request(self, request: Any) -> Any:
        self.asked.append(request)
        if request.url.host in self._down:
            raise self._error("no answer")
        return self._http.Response(200, content=await request.aread())


_THREE = ["2606:4700:4700::1111", "1.1.1.1", "8.8.8.8"]


@pytest.mark.parametrize("error", ["ConnectError", "ConnectTimeout"])
@pytest.mark.asyncio
async def test_the_next_address_is_tried_when_one_does_not_answer(
    http: Any, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    _patch_resolve(monkeypatch, _THREE)
    inner = _SomeDown(http, {_THREE[0], _THREE[1]}, error)
    async with http.AsyncClient(transport=_pinned(http, inner), timeout=30) as client:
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
    http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    addresses = [f"1.1.1.{n}" for n in range(1, 31)]
    _patch_resolve(monkeypatch, addresses)
    inner = _SomeDown(http, set(addresses), "ConnectTimeout")
    async with http.AsyncClient(transport=_pinned(http, inner), timeout=30) as client:
        with pytest.raises(http.ConnectTimeout):
            await client.get("https://example.com/")
    assert len(inner.asked) == 30
    assert inner.asked[0].extensions["timeout"]["connect"] == 1.0


@pytest.mark.asyncio
async def test_a_request_that_reached_an_address_is_not_sent_again(
    http: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_resolve(monkeypatch, _THREE)
    inner = _SomeDown(http, set(_THREE), "ReadTimeout")
    async with http.AsyncClient(transport=_pinned(http, inner), timeout=30) as client:
        with pytest.raises(http.ReadTimeout):
            await client.post("https://example.com/mcp", content=b"ping")
    assert len(inner.asked) == 1


def test_pinned_factory_builds_client_with_pinning_transport() -> None:
    client = ssrf.pinned_httpx_client_factory(headers={"x": "y"}, timeout=None, auth=None)
    assert isinstance(client._transport, ssrf._PinnedSSRFTransport)
    for_mcp = ssrf.pinned_mcp_client_factory(headers={"x": "y"}, timeout=None, auth=None)
    assert isinstance(for_mcp._transport, ssrf._PinnedMCPTransport)
    assert for_mcp._mounts == {}, "no proxy from the environment goes around the checks"


@pytest.mark.asyncio
async def test_a_relative_redirect_stays_with_the_name(
    http: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    hosts: list[str] = []

    def reply(request: Any) -> Any:
        hosts.append(request.headers["Host"])
        if request.url.path == "/mcp":
            return http.Response(307, headers={"Location": "/mcp/"})
        return http.Response(200)

    transport = _pinned(http, http.MockTransport(reply))
    async with http.AsyncClient(transport=transport, follow_redirects=True) as client:
        response = await client.get("https://example.com/mcp")
    assert hosts == ["example.com", "example.com"]
    assert str(response.url) == "https://example.com/mcp/"


@pytest.mark.parametrize("client_for", ["web pages", "sign-ins", "tool servers"])
@pytest.mark.asyncio
async def test_only_the_client_for_web_pages_sends_plain_http(
    monkeypatch: pytest.MonkeyPatch, client_for: str
) -> None:
    """Only who asks for it (``web_fetch``) gets plain http: a tool server is sent a token."""
    _patch_resolve(monkeypatch, ["93.184.216.34"])
    sent: list[Any] = []

    def record(http: Any) -> None:
        async def send(_self: object, request: Any) -> Any:
            sent.append(request)
            return http.Response(200)

        monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", send)

    record(httpx)
    record(httpx2)
    client: Any = {
        "web pages": lambda: ssrf.pinned_httpx_client_factory(allow_http=True),
        "sign-ins": ssrf.pinned_httpx_client_factory,
        "tool servers": ssrf.pinned_mcp_client_factory,
    }[client_for]()
    async with client:
        if client_for == "web pages":
            await client.get("http://example.com/")
        else:
            with pytest.raises(MCPUrlNotAllowedError) as exc:
                await client.get("http://example.com/")
            assert exc.value.context["reason"] == "scheme_not_https"
    assert len(sent) == (1 if client_for == "web pages" else 0)


@pytest.mark.asyncio
async def test_the_name_is_looked_up_off_the_event_loop(
    http: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[int] = []

    def lookup(*_a: object, **_k: object) -> list[Any]:
        threads.append(threading.get_ident())
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    transport = _pinned(http, _FakeInner(http))
    await transport.handle_async_request(http.Request("GET", "https://example.com/"))
    assert len(threads) == 1
    assert threads[0] != threading.get_ident()


@pytest.mark.parametrize(
    "make_client", [ssrf.pinned_httpx_client_factory, ssrf.pinned_mcp_client_factory]
)
@pytest.mark.asyncio
async def test_a_connection_is_kept_for_the_first_name_only(
    monkeypatch: pytest.MonkeyPatch, make_client: Any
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
    async with server, make_client() as client:
        for name in ("tool", "tool", "second", "third", "second", "tool"):
            assert (await client.get(f"http://{name}.example:{port}/")).text == "ok"
    assert connections == [["tool.example"] * 3, ["second.example"], ["third.example"]] + [
        ["second.example"]
    ]


class _RedirectingInner:
    """Returns a 302 to an internal IP on the first hop; records hop count.

    Reached only on a hop that passed validation — the redirect target's hop is
    refused inside the pinning transport BEFORE it reaches here.
    """

    def __init__(self, http: Any, location: str) -> None:
        self._http = http
        self._location = location
        self.hops = 0

    async def handle_async_request(self, _request: Any) -> Any:
        self.hops += 1
        return self._http.Response(302, headers={"Location": self._location})

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_redirect_to_internal_ip_is_refused_through_real_httpx_redirect(
    http: Any,
) -> None:
    """A 3xx → internal IP is blocked on the redirect hop (redirect-SSRF bypass).

    Distinct from DNS rebinding: here the initial URL is public + valid, but the
    server returns ``302 Location: https://169.254.169.254/``. httpx follows the
    redirect by re-invoking the transport, which resolve-then-pins (and thus
    re-validates) the new target → refused. IP-literal hosts resolve to
    themselves, so this needs no DNS mock — it exercises the real httpx
    follow-redirects machinery end to end.
    """
    inner = _RedirectingInner(http, "https://169.254.169.254/")
    transport = _pinned(http, inner)
    async with http.AsyncClient(transport=transport, follow_redirects=True) as client:
        with pytest.raises(MCPUrlNotAllowedError) as exc:
            await client.get("https://93.184.216.34/")  # public initial target
    assert exc.value.context["reason"] == "blocked_target"
    # The first (public) hop reached the server; the redirect hop was refused in
    # the transport before any connection to the internal target.
    assert inner.hops == 1
