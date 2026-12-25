"""``web_fetch`` built-in tool — fetch a URL and extract readable content.

Uses :mod:`httpx` (already a core dep) for the HTTP request and
:mod:`trafilatura` for HTML content extraction (D-03-12). Non-HTML
responses pass through as they are. Either is decoded only as one of the encodings browsers
know (:mod:`persona.tools.page_charset`).

Truncation: if extracted text exceeds ``max_chars``, truncate to
``max_chars`` and set ``ToolResult.truncated=True`` (D-03-3).

Scheme allow-list (``http``/``https`` only) is enforced, plus an **SSRF guard**
(D-03-11 / D-11-6, spec 11): the target hostname is resolved and the request is
rejected if any resolved IP is non-public (RFC-1918 private, loopback,
link-local — including the cloud-metadata ``169.254.169.254`` — reserved,
multicast, or unspecified). The tool's own client then connects to an address it
checked itself (:func:`~persona.tools.mcp.ssrf.pinned_httpx_client_factory`), so the
name is not resolved again between the check and the connection.

At most ``_MAX_BODY_BYTES`` of a body are read (``_MAX_HTML_BYTES`` of HTML), counted after
unpacking; a longer page is cut there and the result says ``truncated``. Pages are asked
for as gzip or as they are, and one that comes packed in another way is refused.

The text is taken out of HTML in a process of its own with a time limit
(:mod:`persona.tools.readable_text`), because a page can be made so that it takes very long.
"""

from __future__ import annotations

import asyncio
import socket
from urllib.parse import urlparse

import httpx

from persona.errors import MCPUrlNotAllowedError
from persona.logging import get_logger
from persona.schema.tools import ToolResult
from persona.tools.capped_body import ACCEPT_ENCODING, read_capped
from persona.tools.mcp.ssrf import is_ip_blocked, pinned_httpx_client_factory
from persona.tools.page_charset import codec_of, decode_page
from persona.tools.protocol import AsyncTool, tool
from persona.tools.readable_text import PageReader, PageReaderBusyError

__all__ = ["make_web_fetch_tool"]

_logger = get_logger("tools.web_fetch")

_DEFAULT_TIMEOUT_S = 30.0
# How long one call may take altogether, redirects and taking the text out included. The limit
# above holds for each single wait, so a site that sends a few bytes at a time never reaches it.
# Twice that limit, so one slow answer still leaves time for the rest: the largest page that is
# read (5 MB) arrives in a minute at 0.7 Mbit/s.
_TOTAL_LIMIT_S = 60.0
# What must be left of it when the reading of a page begins: with less, a page that waited for
# its turn would not be ready in time.
_TIME_TO_READ_S = 5.0
_ALLOWED_SCHEMES = ("http", "https")
# Spec 25 T14 (§2.11 / D-25-X-web-fetch-fix-shape). Phase-1 reproduction:
# httpx's default ``python-httpx/<ver>`` UA — and even a spoofed browser UA —
# is 403'd by Wikimedia's UA policy, while a DESCRIPTIVE bot UA (project +
# contact URL) returns 200. Set this on every request unless the caller
# supplied a client with its own non-default UA.
_DESCRIPTIVE_UA = (
    f"OpenPersona/0.1 (+https://github.com/yasinhessnawi1/open-persona) httpx/{httpx.__version__}"
)
_DEFAULT_HTTPX_UA_PREFIX = "python-httpx"
# Bound the redirect chain — the SSRF guard re-checks every hop's resolved IP.
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# The most of one page that is read, after decompression. Far above an ordinary article
# (the model is shown ``max_chars`` of it), and small enough that no page fills the memory.
_MAX_BODY_BYTES = 5 * 1024 * 1024
# HTML is cut much earlier, because taking the text out of it costs far more than reading it,
# and the cost grows faster than the page: measured on a busy PC, 1 MB of article took 3.5 s,
# 2 MB took 13 s and 4.5 MB took 137 s.
_MAX_HTML_BYTES = 1024 * 1024


async def _ssrf_block_reason(hostname: str) -> str | None:
    """Return a reason string if ``hostname`` resolves to a non-public address.

    SSRF guard (D-11-6): resolve the host and reject if ANY resolved IP is
    private / loopback / link-local (incl. the cloud-metadata 169.254.169.254) /
    reserved / multicast / unspecified. Checking the *resolved* IP (not the
    literal hostname) refuses a public name for an internal address.
    Returns ``None`` when every resolved address is public, or when resolution fails
    (the HTTP layer then surfaces a normal network error rather than this guard masking it).
    """
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, None)
    except (socket.gaierror, UnicodeError, OSError):
        return None
    for info in infos:
        ip_str = info[4][0]
        if is_ip_blocked(ip_str.split("%", 1)[0]):  # strip any zone id
            return f"URL resolves to a non-public address ({ip_str}); blocked to prevent SSRF"
    return None


def _content_type(response: httpx.Response) -> str:
    content_type: str = response.headers.get("content-type", "")
    return content_type.lower()


async def _get_capped(
    client: httpx.AsyncClient, url: str, headers: dict[str, str]
) -> tuple[httpx.Response, bytes, bool]:
    """GET ``url`` without following redirects: the response, its body, and whether it was cut.

    The body is streamed and reading stops at the limit for its kind, before more than that is
    unpacked. The body of a redirect or an error is not read at all, because nothing uses it.
    """
    async with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
        if response.status_code in _REDIRECT_STATUSES or response.is_error:
            return response, b"", False
        limit = _MAX_HTML_BYTES if "html" in _content_type(response) else _MAX_BODY_BYTES
        body, cut = await read_capped(response, limit)
    return response, body, cut


def make_web_fetch_tool(
    *,
    http: httpx.AsyncClient | None = None,
) -> AsyncTool:
    """Build the ``web_fetch`` :class:`AsyncTool`.

    Args:
        http: Optional pre-built :class:`httpx.AsyncClient`. If ``None``, a
            client is constructed per call with a 30s timeout and pinned addresses. The limit
            for the whole call holds with either. Tests inject
            a mock client; callers (e.g., the runtime) may inject a shared
            client to amortise connection setup.

    Returns:
        An :class:`AsyncTool` named ``web_fetch``. Failures are returned as
        ``ToolResult(is_error=True, content=...)`` — never raised.
    """

    reader = PageReader()

    async def fetch(url: str, max_chars: int, ends: float) -> ToolResult:
        # Scheme guard (D-03-11). Full SSRF defense lives in spec 11.
        try:
            parsed = urlparse(url)
        except ValueError as e:
            return ToolResult(
                tool_name="web_fetch",
                content=f"Invalid URL: {e}",
                is_error=True,
            )
        if parsed.scheme not in _ALLOWED_SCHEMES:
            return ToolResult(
                tool_name="web_fetch",
                content=f"Only http/https URLs allowed; got scheme {parsed.scheme!r}",
                is_error=True,
            )
        if not parsed.netloc:
            return ToolResult(
                tool_name="web_fetch",
                content="URL missing host component",
                is_error=True,
            )

        # SSRF guard (D-11-6, spec 11) — resolved-IP check defends against DNS-rebind.
        hostname = parsed.hostname or ""
        if hostname:
            block_reason = await _ssrf_block_reason(hostname)
            if block_reason is not None:
                _logger.warning("web_fetch ssrf blocked", url=url, host=hostname)
                return ToolResult(
                    tool_name="web_fetch",
                    content=block_reason,
                    is_error=True,
                )

        owns_client = http is None
        client = (
            http
            if http is not None
            else pinned_httpx_client_factory(
                timeout=httpx.Timeout(_DEFAULT_TIMEOUT_S),
                allow_http=True,
            )
        )
        # Descriptive UA (D-25-X-web-fetch-fix-shape): always for our own
        # client; for an injected client only when it carries no UA or just
        # the httpx default (so a caller's deliberate custom UA is respected).
        existing_ua = "" if owns_client else client.headers.get("user-agent", "")
        request_headers: dict[str, str] = (
            {}
            if existing_ua and not existing_ua.startswith(_DEFAULT_HTTPX_UA_PREFIX)
            else {"User-Agent": _DESCRIPTIVE_UA}
        )
        request_headers.update(ACCEPT_ENCODING)

        try:
            # Manual redirect following with a per-hop SSRF re-check (spec 11 T07b
            # security review). httpx's transparent ``follow_redirects=True`` would
            # silently chase a public→private redirect (e.g. an attacker server
            # 302-ing to 169.254.169.254) and bypass the initial guard entirely.
            current_url = url
            visited: set[str] = set()
            response: httpx.Response | None = None
            for _hop in range(_MAX_REDIRECTS + 1):
                try:
                    response, body, cut = await _get_capped(client, current_url, request_headers)
                except MCPUrlNotAllowedError as e:
                    # The address the client was about to connect to, not only the one the
                    # guard saw. Nothing was sent.
                    if e.context.get("reason") == "unresolvable":
                        reason = f"Network error fetching {current_url}: the host was not found"
                    else:
                        reason = "URL resolves to a non-public address; blocked to prevent SSRF"
                    _logger.warning("web_fetch address refused", url=current_url)
                    return ToolResult(tool_name="web_fetch", content=reason, is_error=True)
                except httpx.TimeoutException as e:
                    _logger.warning("web_fetch timeout", url=current_url, error=type(e).__name__)
                    return ToolResult(
                        tool_name="web_fetch",
                        content=f"Timeout fetching {current_url}: {type(e).__name__}",
                        is_error=True,
                    )
                except httpx.HTTPError as e:
                    _logger.warning(
                        "web_fetch network error", url=current_url, error=type(e).__name__
                    )
                    return ToolResult(
                        tool_name="web_fetch",
                        content=f"Network error fetching {current_url}: {type(e).__name__}: {e}",
                        is_error=True,
                    )
                if response.status_code not in _REDIRECT_STATUSES:
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as e:
                        status = e.response.status_code
                        _logger.warning("web_fetch http error", url=current_url, status=status)
                        return ToolResult(
                            tool_name="web_fetch",
                            content=f"HTTP {status}: {e.response.reason_phrase or 'error'}",
                            is_error=True,
                        )
                    break
                # 3xx — re-check SSRF on the redirect target before following.
                if current_url in visited:
                    return ToolResult(
                        tool_name="web_fetch", content="Redirect loop detected", is_error=True
                    )
                visited.add(current_url)
                location = response.headers.get("location") or ""
                if not location:
                    return ToolResult(
                        tool_name="web_fetch",
                        content="3xx response missing Location header",
                        is_error=True,
                    )
                cur_parsed = urlparse(current_url)
                if location.startswith(("http://", "https://")):
                    next_url = location
                elif location.startswith("/"):
                    next_url = f"{cur_parsed.scheme}://{cur_parsed.netloc}{location}"
                else:
                    return ToolResult(
                        tool_name="web_fetch",
                        content=f"Unsupported redirect target: {location!r}",
                        is_error=True,
                    )
                next_parsed = urlparse(next_url)
                if next_parsed.scheme not in _ALLOWED_SCHEMES:
                    return ToolResult(
                        tool_name="web_fetch",
                        content=f"Redirect to disallowed scheme: {next_parsed.scheme!r}",
                        is_error=True,
                    )
                next_host = next_parsed.hostname or ""
                if next_host:
                    block_reason = await _ssrf_block_reason(next_host)
                    if block_reason is not None:
                        _logger.warning(
                            "web_fetch ssrf blocked on redirect",
                            origin=url,
                            redirect_to=next_url,
                            host=next_host,
                        )
                        return ToolResult(
                            tool_name="web_fetch",
                            content=f"{block_reason} (via redirect from {url})",
                            is_error=True,
                        )
                current_url = next_url
            else:
                return ToolResult(
                    tool_name="web_fetch",
                    content=f"Too many redirects (> {_MAX_REDIRECTS})",
                    is_error=True,
                )
            assert response is not None  # for type checker — loop always assigns

            # Decide whether to run trafilatura or pass through.
            content_type = _content_type(response)
            codec = codec_of(body, content_type)
            if "html" in content_type:
                left = ends - asyncio.get_running_loop().time()
                try:
                    readable = await reader.read(
                        body, codec, wait_seconds=max(left - _TIME_TO_READ_S, 0.0)
                    )
                except PageReaderBusyError:
                    _logger.warning("web_fetch page reader busy", url=url)
                    return ToolResult(
                        tool_name="web_fetch",
                        content=(
                            f"{url} was fetched, but not read: the page reader is busy with "
                            "other pages. Nothing is wrong with the site; try it again in a "
                            "minute."
                        ),
                        is_error=True,
                    )
                if readable is None:
                    return ToolResult(
                        tool_name="web_fetch",
                        content=(
                            f"{url} was fetched, but taking the text out of the page was given "
                            "up, because it is too complicated to read. Trying it again will "
                            "not help; use another source."
                        ),
                        is_error=True,
                    )
                text = readable
                if not text:
                    # Empty extraction — usually a JavaScript-rendered page or
                    # one with no article body. Spec 25 T14: return an
                    # explanatory message (not a bare ``""``) so the model knows
                    # the fetch succeeded but yielded no readable text, rather
                    # than mistaking emptiness for a tool failure.
                    _logger.debug("web_fetch empty extraction", url=url)
                    why = (
                        f"only its first {_MAX_HTML_BYTES / 1024**2:.0f} MB was read, and there "
                        "was no text in that part"
                        if cut
                        else "the page is likely JavaScript-rendered or has no article content"
                    )
                    return ToolResult(
                        tool_name="web_fetch",
                        content=(
                            f"[web_fetch: {url} returned no extractable readable text "
                            f"({why}). The fetch itself succeeded.]"
                        ),
                        truncated=cut,
                        data={"url": url, "content_type": content_type, "extracted": False},
                    )
            else:
                text = await asyncio.to_thread(decode_page, body, codec)

        finally:
            if owns_client:
                await client.aclose()

        # Truncation per D-03-3 / D-03-16 pattern.
        if len(text) > max_chars:
            return ToolResult(
                tool_name="web_fetch",
                content=text[:max_chars],
                truncated=True,
                data={
                    "url": url,
                    "content_type": content_type,
                    "extracted": "html" in content_type,
                    "original_length": len(text),
                },
            )

        return ToolResult(
            tool_name="web_fetch",
            content=text,
            truncated=cut,
            data={
                "url": url,
                "content_type": content_type,
                "extracted": "html" in content_type,
            },
        )

    @tool(
        name="web_fetch",
        description=(
            "YOU CAN fetch web pages. Use this tool whenever the user gives you "
            "a URL or you need the full text behind a search result. Do not say "
            "you cannot open links: call this tool. Fetches a URL and returns its "
            "readable text content."
        ),
    )
    async def web_fetch(url: str, max_chars: int = 4000) -> ToolResult:
        try:
            async with asyncio.timeout(_TOTAL_LIMIT_S):
                ends = asyncio.get_running_loop().time() + _TOTAL_LIMIT_S
                return await fetch(url, max_chars, ends)
        except TimeoutError:
            _logger.warning("web_fetch took too long", url=url)
            return ToolResult(
                tool_name="web_fetch",
                content=(
                    f"Timeout fetching {url}: it could not be fetched and read within "
                    f"{_TOTAL_LIMIT_S:.0f} seconds. The site may be slow right now; use another "
                    "source or try again later."
                ),
                is_error=True,
            )

    return web_fetch
