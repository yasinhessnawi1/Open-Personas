"""Tests for the web_fetch built-in tool (T08)."""

# ruff: noqa: ANN401, ARG001, ARG002, ERA001
from __future__ import annotations

import asyncio
import gzip
import itertools
import socket
import threading
import zlib
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from persona.tools.builtin import web_fetch as web_fetch_module
from persona.tools.builtin.web_fetch import make_web_fetch_tool
from persona.tools.protocol import AsyncTool

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# Section: helpers


def _as_from_the_wire(response: httpx.Response) -> httpx.Response:
    """The response with its body still to be read, as a real server's is."""
    if not response.is_stream_consumed:
        return response
    return httpx.Response(
        response.status_code,
        headers=response.headers,
        stream=httpx.ByteStream(response.content),
    )


def _make_mock_http(handler: Any) -> httpx.AsyncClient:
    transport = httpx.MockTransport(lambda request: _as_from_the_wire(handler(request)))
    return httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(5.0))


_SAMPLE_HTML = """\
<html>
<head><title>Norwegian Tenancy Law</title></head>
<body>
<nav>boilerplate nav</nav>
<article>
<h1>The Tenancy Act of 1999</h1>
<p>The Norwegian Tenancy Act provides the framework for residential leases.
Tenants have certain rights to security of tenure and protection against
unreasonable rent increases.</p>
<p>Rent disputes go to the Husleietvistutvalget (HTU), a specialised tribunal
operating in Oslo, Bergen, Trondheim, and northern Norway.</p>
</article>
<footer>boilerplate footer</footer>
</body>
</html>
"""


# Section: HTML extraction happy path


class TestHTMLExtraction:
    @pytest.mark.asyncio
    async def test_extracts_readable_content(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text=_SAMPLE_HTML,
                headers={"content-type": "text/html; charset=utf-8"},
            )

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://example.no/tenancy")

        assert result.is_error is False
        # The extracted text should contain article body but not nav/footer.
        assert "Tenancy Act" in result.content
        assert "Husleietvistutvalget" in result.content
        assert "boilerplate" not in result.content
        assert result.truncated is False
        assert result.data is not None
        assert result.data["url"] == "https://example.no/tenancy"
        assert result.data["extracted"] is True

    @pytest.mark.asyncio
    async def test_truncates_long_content(self) -> None:
        long_paragraph = "Tenancy law content. " * 1000  # ~21000 chars
        html = (
            "<html><body><article><h1>x</h1><p>" + long_paragraph + "</p></article></body></html>"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/", max_chars=500)

        assert result.is_error is False
        assert result.truncated is True
        assert len(result.content) == 500
        assert result.data is not None
        assert result.data["original_length"] > 500

    @pytest.mark.asyncio
    async def test_empty_extraction_returns_explanatory_message(self) -> None:
        # Spec 25 T14: empty extraction now returns an explanatory message
        # (not a bare "") so the model knows the fetch succeeded but yielded
        # no readable text.
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text="<html><body></body></html>",
                headers={"content-type": "text/html"},
            )

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/empty")

        assert result.is_error is False
        assert result.content != ""
        assert "no extractable readable text" in result.content
        assert "fetch itself succeeded" in result.content.lower()
        assert result.data is not None
        assert result.data["extracted"] is False


# Section: non-HTML pass-through


class TestNonHTMLPassthrough:
    @pytest.mark.asyncio
    async def test_text_plain_passes_through(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text="Plain text response body.",
                headers={"content-type": "text/plain"},
            )

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/raw.txt")

        assert result.is_error is False
        assert result.content == "Plain text response body."
        assert result.data is not None
        assert result.data["extracted"] is False

    @pytest.mark.asyncio
    async def test_json_passes_through(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text='{"key": "value"}',
                headers={"content-type": "application/json"},
            )

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/api")

        assert result.is_error is False
        assert "value" in result.content

    @pytest.mark.asyncio
    async def test_non_html_truncates_too(self) -> None:
        big_text = "x" * 8000

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=big_text, headers={"content-type": "text/plain"})

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/big", max_chars=100)

        assert result.is_error is False
        assert result.truncated is True
        assert len(result.content) == 100


# Section: scheme guard (D-03-11)


class TestCharset:
    @pytest.mark.parametrize("name", ["punycode", "idna", "zlib", "no-such-name"])
    @pytest.mark.asyncio
    async def test_an_encoding_that_is_not_of_the_web_is_read_as_utf8(self, name: str) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            kind = f"text/plain; charset={name}"
            return httpx.Response(200, content="Grüße".encode(), headers={"content-type": kind})

        async with _make_mock_http(handler) as client:
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/a.txt")
        assert result.is_error is False
        assert result.content == "Grüße"

    @pytest.mark.asyncio
    async def test_the_page_is_decoded_off_the_event_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        threads: list[int] = []

        def decode(_body: bytes, _codec: str) -> str:
            threads.append(threading.get_ident())
            return "decoded"

        monkeypatch.setattr(web_fetch_module, "decode_page", decode)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="page", headers={"content-type": "text/plain"})

        async with _make_mock_http(handler) as client:
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/a.txt")
        assert result.content == "decoded"
        assert len(threads) == 1
        assert threads[0] != threading.get_ident()


class TestSchemeGuard:
    @pytest.mark.asyncio
    async def test_rejects_ftp(self) -> None:
        tool_inst = make_web_fetch_tool()
        result = await tool_inst.execute(url="ftp://files.example/x")
        assert result.is_error is True
        assert "http/https" in result.content

    @pytest.mark.asyncio
    async def test_rejects_file(self) -> None:
        tool_inst = make_web_fetch_tool()
        result = await tool_inst.execute(url="file:///etc/passwd")
        assert result.is_error is True
        assert "http/https" in result.content

    @pytest.mark.asyncio
    async def test_rejects_gopher(self) -> None:
        tool_inst = make_web_fetch_tool()
        result = await tool_inst.execute(url="gopher://example.com/")
        assert result.is_error is True
        assert "http/https" in result.content

    @pytest.mark.asyncio
    async def test_rejects_missing_host(self) -> None:
        tool_inst = make_web_fetch_tool()
        result = await tool_inst.execute(url="https://")
        assert result.is_error is True
        assert "host" in result.content.lower()


# Section: SSRF guard (D-11-6, spec 11) — blocks non-public addresses


class TestSSRFGuard:
    """Resolved-IP block of non-public addresses (RFC-1918, loopback, link-local
    incl. the cloud-metadata 169.254.169.254, reserved, multicast). The HTTP
    layer must NEVER be reached — verified by injecting a transport that raises
    if invoked."""

    @staticmethod
    def _raising_transport() -> httpx.AsyncClient:
        def _explode(_request: httpx.Request) -> httpx.Response:
            msg = "SSRF guard failed — HTTP call should have been blocked"
            raise AssertionError(msg)

        return _make_mock_http(_explode)

    @pytest.mark.parametrize(
        ("url", "label"),
        [
            ("http://127.0.0.1/", "loopback v4"),
            ("http://10.0.0.5/", "rfc1918 10/8"),
            ("http://172.16.0.1/", "rfc1918 172.16/12"),
            ("http://192.168.1.1/", "rfc1918 192.168/16"),
            ("http://169.254.169.254/latest/meta-data/", "cloud metadata"),
            ("http://0.0.0.0/", "unspecified"),
            ("http://[::1]/", "loopback v6"),
            ("http://[fe80::1]/", "link-local v6"),
            ("http://[fec0::1]/", "site-local v6"),
        ],
        ids=lambda v: v if isinstance(v, str) else "",
    )
    @pytest.mark.asyncio
    async def test_blocks_non_public_literal_ip(self, url: str, label: str) -> None:
        tool_inst = make_web_fetch_tool(http=self._raising_transport())
        result = await tool_inst.execute(url=url)
        assert result.is_error is True, f"{label}: not blocked"
        assert "non-public" in result.content or "SSRF" in result.content

    @pytest.mark.asyncio
    async def test_blocks_redirect_to_private_ip(self) -> None:
        # T07b security-review finding: a public server's 302 to a private IP
        # MUST NOT be followed transparently. We feed the tool a public-looking
        # initial URL, the mock transport 302s to http://10.0.0.1/, and the
        # SSRF guard MUST refuse the redirect (asserting on the URL the transport
        # was asked for, since the second fetch would expose the private host).
        calls: list[str] = []

        def _redirect_then_explode(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if str(request.url) == "http://1.1.1.1/start":
                return httpx.Response(302, headers={"location": "http://10.0.0.1/internal"})
            msg = f"SSRF re-check failed — second fetch reached {request.url}"
            raise AssertionError(msg)

        tool_inst = make_web_fetch_tool(http=_make_mock_http(_redirect_then_explode))
        result = await tool_inst.execute(url="http://1.1.1.1/start")
        assert result.is_error is True
        assert "non-public" in result.content or "10.0.0.1" in result.content
        # Only the FIRST hop was made; the redirect destination was never fetched.
        assert calls == ["http://1.1.1.1/start"]

    @pytest.mark.asyncio
    async def test_blocks_dns_rebind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A public-looking hostname that resolves to a private IP must be blocked
        # by the RESOLVED-IP check (not the literal hostname).
        from persona.tools.builtin import web_fetch as wf

        async def _fake_block_reason(_host: str) -> str | None:
            return "URL resolves to a non-public address (10.0.0.42); blocked to prevent SSRF"

        monkeypatch.setattr(wf, "_ssrf_block_reason", _fake_block_reason)
        tool_inst = make_web_fetch_tool(http=self._raising_transport())
        result = await tool_inst.execute(url="http://rebind.example.com/")
        assert result.is_error is True
        assert "non-public" in result.content


# Section: the tool's own client connects to the address that was checked


class TestPinnedClient:
    """No client is injected here: DNS and the wire below the pinned client are faked."""

    @staticmethod
    def _wire(
        monkeypatch: pytest.MonkeyPatch,
        answers: list[str],
        reply: Any = lambda _request: httpx.Response(
            200, text="hello", headers={"content-type": "text/plain"}
        ),
    ) -> list[httpx.Request]:
        """DNS gives ``answers`` in turn (the last one repeats); returns the requests sent."""
        left = list(answers)
        sent: list[httpx.Request] = []

        def fake_getaddrinfo(_host: Any, port: Any, *_a: Any, **_k: Any) -> list[Any]:
            ip = left.pop(0) if len(left) > 1 else left[0]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 80))]

        async def fake_send(_self: Any, request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return _as_from_the_wire(reply(request))

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_send)
        return sent

    @pytest.mark.asyncio
    async def test_a_name_that_changes_its_address_after_the_check_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._wire(monkeypatch, ["93.184.216.34", "10.0.0.5"])
        result = await make_web_fetch_tool().execute(url="http://changes.example/")
        assert result.is_error is True
        assert "non-public" in result.content
        assert sent == []

    @pytest.mark.asyncio
    async def test_a_name_that_does_not_exist_is_reported_as_not_found(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._wire(monkeypatch, ["unused"])

        def no_such_name(*_a: Any, **_k: Any) -> list[Any]:
            raise socket.gaierror("no such host")

        monkeypatch.setattr(socket, "getaddrinfo", no_such_name)
        result = await make_web_fetch_tool().execute(url="https://nowhere.example/")
        assert result.is_error is True
        assert "the host was not found" in result.content
        assert sent == []

    @pytest.mark.parametrize("scheme", ["http", "https"])
    @pytest.mark.asyncio
    async def test_a_page_is_fetched_from_the_checked_address(
        self, monkeypatch: pytest.MonkeyPatch, scheme: str
    ) -> None:
        sent = self._wire(monkeypatch, ["93.184.216.34"])
        result = await make_web_fetch_tool().execute(url=f"{scheme}://example.com/a")
        assert result.is_error is False
        assert result.content == "hello"
        assert str(sent[0].url) == f"{scheme}://93.184.216.34/a"
        assert sent[0].headers["Host"] == "example.com"
        assert sent[0].headers["User-Agent"].startswith("OpenPersona/")

    @pytest.mark.asyncio
    async def test_a_redirect_to_another_name_on_the_same_address_is_a_new_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            if request.headers["Host"] == "example.com":
                return httpx.Response(301, headers={"location": "https://www.example.com/"})
            return httpx.Response(200, text="home", headers={"content-type": "text/plain"})

        sent = self._wire(monkeypatch, ["93.184.216.34"], reply)
        result = await make_web_fetch_tool().execute(url="https://example.com/")
        assert result.content == "home"
        assert [r.headers["Host"] for r in sent] == ["example.com", "www.example.com"]
        assert sent[1].headers["Connection"] == "close"

    @pytest.mark.parametrize("target", ["https://example.com/a", "/a"])
    @pytest.mark.asyncio
    async def test_a_cookie_set_on_the_way_is_sent_to_the_site_that_set_it(
        self, monkeypatch: pytest.MonkeyPatch, target: str
    ) -> None:
        """Some sites set a cookie, send the visitor to the same page and look for it there."""

        def reply(request: httpx.Request) -> httpx.Response:
            if "seen=1" in request.headers.get("Cookie", ""):
                return httpx.Response(200, text="article", headers={"content-type": "text/plain"})
            return httpx.Response(302, headers={"location": target, "set-cookie": "seen=1; Path=/"})

        sent = self._wire(monkeypatch, ["93.184.216.34"], reply)
        result = await make_web_fetch_tool().execute(url="https://example.com/a")
        assert result.content == "article"
        assert [str(r.url) for r in sent] == ["https://93.184.216.34/a"] * 2

    @pytest.mark.asyncio
    async def test_a_redirect_to_a_private_address_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def reply(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "http://internal.example/"})

        # First hop: check and connect. Then the redirect target's own check.
        sent = self._wire(monkeypatch, ["93.184.216.34", "93.184.216.34", "10.0.0.5"], reply)
        result = await make_web_fetch_tool().execute(url="https://example.com/")
        assert result.is_error is True
        assert "via redirect" in result.content
        assert len(sent) == 1


# Section: body size


class TestBodyLimit:
    @pytest.mark.asyncio
    async def test_reading_stops_at_the_limit_and_the_result_says_so(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(web_fetch_module, "_MAX_BODY_BYTES", 1000)
        served = 0

        async def endless() -> AsyncIterator[bytes]:
            nonlocal served
            for _ in range(1000):
                served += 1
                yield b"x" * 100

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=endless(), headers={"content-type": "text/plain"})

        async with _make_mock_http(handler) as client:
            result = await make_web_fetch_tool(http=client).execute(
                url="https://x.com/huge.txt", max_chars=4000
            )
        assert result.is_error is False
        assert result.content == "x" * 1000
        assert result.truncated is True
        assert served <= 12

    @pytest.mark.asyncio
    async def test_a_web_page_is_cut_earlier_than_plain_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both sides of the limit for HTML, with a page of the same size as plain text."""
        start = "<html><body><article><p>The first words of a long page.</p><p>"
        page = start + "More of it. " * 200
        monkeypatch.setattr(web_fetch_module, "_MAX_HTML_BYTES", len(page) - 1)
        kind = "text/html; charset=utf-8"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=page, headers={"content-type": kind})

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            cut = await tool_inst.execute(url="https://x.com/long", max_chars=100_000)
            monkeypatch.setattr(web_fetch_module, "_MAX_HTML_BYTES", len(page))
            whole = await tool_inst.execute(url="https://x.com/long", max_chars=100_000)
            monkeypatch.setattr(web_fetch_module, "_MAX_HTML_BYTES", 10)
            kind = "text/plain"
            plain = await tool_inst.execute(url="https://x.com/long.txt", max_chars=100_000)
        assert "The first words of a long page." in cut.content
        assert (cut.truncated, whole.truncated, plain.truncated) == (True, False, False)
        assert plain.content == page

    @pytest.mark.asyncio
    async def test_a_page_that_is_cut_before_its_first_word_says_so(self) -> None:
        size = web_fetch_module._MAX_HTML_BYTES
        page = "<html><head><style>" + "a{} " * (size // 4) + "</style></head><body>Words"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=page, headers={"content-type": "text/html"})

        async with _make_mock_http(handler) as client:
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/late")
        assert "no extractable readable text" in result.content
        assert "only its first 1 MB was read" in result.content
        assert "JavaScript" not in result.content
        assert result.truncated is True

    @pytest.mark.asyncio
    async def test_a_page_that_is_too_complicated_is_given_up_with_a_clear_sentence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def given_up(*_a: Any, **_k: Any) -> None:
            return None

        monkeypatch.setattr(web_fetch_module.PageReader, "read", given_up)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=_SAMPLE_HTML, headers={"content-type": "text/html"})

        async with _make_mock_http(handler) as client:
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/page")
        assert result.is_error is True
        assert "https://x.com/page was fetched" in result.content
        assert "use another source" in result.content

    @pytest.mark.asyncio
    async def test_a_page_that_got_no_turn_says_that_the_reader_is_busy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def busy(*_a: Any, **_k: Any) -> None:
            raise web_fetch_module.PageReaderBusyError("other pages are being read")

        monkeypatch.setattr(web_fetch_module.PageReader, "read", busy)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=_SAMPLE_HTML, headers={"content-type": "text/html"})

        async with _make_mock_http(handler) as client:
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/page")
        assert result.is_error is True
        assert "the page reader is busy" in result.content
        assert "slow" not in result.content

    @staticmethod
    async def _fetch_packed(encoding: str, *pieces: bytes) -> tuple[Any, httpx.Request]:
        """Fetch a text page whose body arrives in these pieces."""
        asked: list[httpx.Request] = []

        async def body() -> AsyncIterator[bytes]:
            for piece in pieces:
                yield piece

        def handler(request: httpx.Request) -> httpx.Response:
            asked.append(request)
            headers = {"content-type": "text/plain", "content-encoding": encoding}
            return httpx.Response(200, content=body(), headers=headers)

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/packed", max_chars=100_000)
        return result, asked[0]

    @pytest.mark.parametrize(
        "encoding", ["gzip", "x-gzip", "GZIP", "identity, gzip", "aws-chunked, gzip"]
    )
    @pytest.mark.asyncio
    async def test_a_gzip_page_is_unpacked(self, encoding: str) -> None:
        text = "A page of an ordinary length. " * 500
        packed = gzip.compress(text.encode())
        result, request = await self._fetch_packed(encoding, packed[:7], packed[7:50], packed[50:])
        assert result.content == text
        assert result.truncated is False
        assert request.headers["Accept-Encoding"] == "gzip"

    @pytest.mark.asyncio
    async def test_the_limit_counts_the_unpacked_page_and_no_more_is_unpacked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(web_fetch_module, "_MAX_BODY_BYTES", 1000)
        unpacked: list[int] = []
        real_decompressobj = zlib.decompressobj

        class Counting:
            """The real one, counting what it hands out."""

            def __init__(self, wbits: int) -> None:
                self._real = real_decompressobj(wbits)

            def decompress(self, data: bytes, max_length: int = 0) -> bytes:
                out = self._real.decompress(data, max_length)
                unpacked.append(len(out))
                return out

            @property
            def eof(self) -> bool:
                return self._real.eof

        monkeypatch.setattr(zlib, "decompressobj", Counting)
        packed = gzip.compress(b"x" * 10_000_000)
        assert len(packed) > 1000
        result, _ = await self._fetch_packed("gzip", packed[:900], packed[900:])
        assert result.content == "x" * 1000
        assert result.truncated is True
        assert sum(unpacked) == 1001

    @pytest.mark.asyncio
    async def test_a_packed_page_of_exactly_the_limit_is_whole(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(web_fetch_module, "_MAX_BODY_BYTES", 1000)
        result, _ = await self._fetch_packed("gzip", gzip.compress(b"x" * 1000))
        assert result.content == "x" * 1000
        assert result.truncated is False

    @pytest.mark.parametrize("encoding", ["utf-8", "none", "identity", "aws-chunked", ""])
    @pytest.mark.asyncio
    async def test_a_name_that_is_no_compression_is_passed_over(self, encoding: str) -> None:
        result, _ = await self._fetch_packed(encoding, b"plain ", b"text")
        assert result.is_error is False
        assert result.content == "plain text"

    @pytest.mark.parametrize(
        "encoding", ["gzip, gzip", "br", "gzip, br", "zstd", "compress", "deflate"]
    )
    @pytest.mark.asyncio
    async def test_a_page_packed_twice_or_in_another_way_is_refused(self, encoding: str) -> None:
        packed = gzip.compress(gzip.compress(b"x" * 1000))
        result, _ = await self._fetch_packed(encoding, packed)
        assert result.is_error is True
        assert encoding in result.content

    @pytest.mark.asyncio
    async def test_a_broken_gzip_page_is_an_error(self) -> None:
        result, _ = await self._fetch_packed("gzip", b"this is not gzip")
        assert result.is_error is True
        assert "DecodingError" in result.content

    @pytest.mark.asyncio
    async def test_a_packed_page_that_never_ends_is_left(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """More after the end of the page, and a page that goes on without any text."""
        monkeypatch.setattr(web_fetch_module, "_MAX_BODY_BYTES", 1000)
        served = 0

        def endless(first: bytes, then: bytes) -> Any:
            async def body() -> AsyncIterator[bytes]:
                nonlocal served
                served = 1
                yield first
                for _ in itertools.repeat(None, 10_000):
                    served += 1
                    yield then

            headers = {"content-type": "text/plain", "content-encoding": "gzip"}
            return lambda _request: httpx.Response(200, content=body(), headers=headers)

        async with _make_mock_http(endless(gzip.compress(b"short"), b"z" * 100)) as client:
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/more")
        assert result.content == "short"
        assert result.truncated is False
        assert served == 1

        packer = zlib.compressobj(wbits=zlib.MAX_WBITS | 16)
        start = packer.compress(b"short") + packer.flush(zlib.Z_FULL_FLUSH)
        nothing = b"\x00\x00\x00\xff\xff" * 20  # empty blocks
        async with _make_mock_http(endless(start, nothing)) as client:
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/empty")
        assert result.content == "short"
        assert result.truncated is True
        assert served <= 12

    @pytest.mark.asyncio
    async def test_the_charset_of_the_page_still_decides_its_text(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content="bl\u00e5b\u00e6r".encode("latin-1"),
                headers={"content-type": "text/plain; charset=ISO-8859-1"},
            )

        async with _make_mock_http(handler) as client:
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/no.txt")
        assert result.content == "bl\u00e5b\u00e6r"


# Section: HTTP error mapping


class TestHTTPErrorMapping:
    @pytest.mark.asyncio
    async def test_404(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="Not Found")

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/missing")

        assert result.is_error is True
        assert "404" in result.content

    @pytest.mark.asyncio
    async def test_500(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/broken")

        assert result.is_error is True
        assert "500" in result.content

    @pytest.mark.asyncio
    async def test_timeout(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timeout")

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://x.com/slow")

        assert result.is_error is True
        assert "Timeout" in result.content or "timeout" in result.content

    @pytest.mark.asyncio
    async def test_a_site_that_sends_a_few_bytes_at_a_time_is_given_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No single wait is long, so only the limit for the whole call ends it."""
        monkeypatch.setattr(web_fetch_module, "_TOTAL_LIMIT_S", 0.2)

        async def drops() -> AsyncIterator[bytes]:
            while True:
                yield b"x"
                await asyncio.sleep(0.01)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=drops(), headers={"content-type": "text/plain"})

        async with _make_mock_http(handler) as client, asyncio.timeout(20):
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/drops")

        assert result.is_error is True
        assert "Timeout fetching https://x.com/drops" in result.content
        assert "try again later" in result.content

    @pytest.mark.asyncio
    async def test_the_limit_holds_for_all_redirects_together(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each hop alone is far below the limit; the chain is far above it."""
        monkeypatch.setattr(web_fetch_module, "_TOTAL_LIMIT_S", 0.5)
        monkeypatch.setattr(web_fetch_module, "_MAX_REDIRECTS", 1000)
        hops = itertools.count(1)

        async def slow_hop(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.01)
            return httpx.Response(302, headers={"location": f"/{next(hops)}"})

        transport = httpx.MockTransport(slow_hop)
        async with httpx.AsyncClient(transport=transport) as client, asyncio.timeout(60):
            result = await make_web_fetch_tool(http=client).execute(url="https://x.com/start")

        assert result.is_error is True
        assert "Timeout fetching https://x.com/start" in result.content
        assert next(hops) > 2

    @pytest.mark.asyncio
    async def test_connection_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("DNS failed")

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://nonexistent.example/")

        assert result.is_error is True
        assert "Network" in result.content or "ConnectError" in result.content


# Section: redirects


class TestRedirects:
    @pytest.mark.asyncio
    async def test_follows_redirects(self) -> None:
        call_count = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            call_count["n"] += 1
            if call_count["n"] == 1:
                return httpx.Response(
                    301,
                    headers={"location": "https://example.com/dest"},
                )
            html = (
                "<html><body><article>"
                "<p>final destination text content here</p>"
                "</article></body></html>"
            )
            return httpx.Response(
                200,
                text=html,
                headers={"content-type": "text/html"},
            )

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://example.com/start")

        assert result.is_error is False
        assert call_count["n"] == 2


# Section: AsyncTool conformance


class TestAsyncToolConformance:
    def test_satisfies_async_tool(self) -> None:
        tool_inst = make_web_fetch_tool()
        assert isinstance(tool_inst, AsyncTool)
        assert tool_inst.name == "web_fetch"
        assert "url" in tool_inst.parameters_schema["properties"]
        assert "max_chars" in tool_inst.parameters_schema["properties"]


# Section: descriptive User-Agent (Spec 25 T14 / §2.11 / D-25-X-web-fetch-fix-shape)


class TestDescriptiveUserAgent:
    """Phase-1 root cause: the default ``python-httpx`` UA (and even a spoofed
    browser UA) is 403'd by Wikimedia's UA policy; a descriptive bot UA gets
    200. The tool must send a descriptive UA on every request unless the
    caller supplied a client with its own non-default UA."""

    @pytest.mark.asyncio
    async def test_sends_descriptive_ua_on_owned_client_path(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["ua"] = request.headers.get("user-agent", "")
            return httpx.Response(
                200,
                text="<html><body><p>ok</p></body></html>",
                headers={"content-type": "text/html"},
            )

        # Inject a client whose only UA is the httpx default → tool overrides it.
        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            await tool_inst.execute(url="https://en.wikipedia.org/wiki/Test")

        assert seen["ua"].startswith("OpenPersona/")
        assert "github.com" in seen["ua"]
        assert not seen["ua"].startswith("python-httpx")

    @pytest.mark.asyncio
    async def test_simulated_403_on_default_ua_then_200_on_descriptive(self) -> None:
        # A handler that mimics Wikimedia: 403 for default/empty UA, 200 for ours.
        def handler(request: httpx.Request) -> httpx.Response:
            ua = request.headers.get("user-agent", "")
            if ua.startswith("OpenPersona/"):
                return httpx.Response(
                    200,
                    text="<html><body><p>article</p></body></html>",
                    headers={"content-type": "text/html"},
                )
            return httpx.Response(403, text="forbidden")

        async with _make_mock_http(handler) as client:
            tool_inst = make_web_fetch_tool(http=client)
            result = await tool_inst.execute(url="https://en.wikipedia.org/wiki/Test")

        assert result.is_error is False
        assert "article" in result.content

    @pytest.mark.asyncio
    async def test_respects_caller_custom_ua(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["ua"] = request.headers.get("user-agent", "")
            return httpx.Response(
                200,
                text="<html><body><p>ok</p></body></html>",
                headers={"content-type": "text/html"},
            )

        async with _make_mock_http(handler) as client:
            client.headers["User-Agent"] = "MyCrawler/9.9"
            tool_inst = make_web_fetch_tool(http=client)
            await tool_inst.execute(url="https://example.com/x")

        assert seen["ua"] == "MyCrawler/9.9"


# Section: live web_fetch — Phase-1 representative URLs (external; opt-in)


@pytest.mark.external
class TestWebFetchLive:
    """Spec 25 acceptance criterion 7 — real fetches against the Phase-1
    representative URLs. Excluded from the default run (``-m external``)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "https://en.wikipedia.org/wiki/Retrieval-augmented_generation",
            "https://docs.python.org/3/library/asyncio.html",
            "https://www.bbc.com/news/technology",
        ],
    )
    async def test_live_fetch_succeeds(self, url: str) -> None:
        tool_inst = make_web_fetch_tool()
        result = await tool_inst.execute(url=url, max_chars=500)
        assert result.is_error is False, f"{url} -> {result.content[:200]}"
        assert result.content
