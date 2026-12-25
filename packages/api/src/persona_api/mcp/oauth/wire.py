"""How every request of a tool's sign-in is sent: checked address, small answer, limited time.

The addresses come from the tool server's own description, so nobody vouches for them. The
client is the one tool servers are reached with: it connects only to an address it has just
checked, and to no private one.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import httpx
from persona.errors import MCPUrlNotAllowedError
from persona.tools.capped_body import ACCEPT_ENCODING, read_capped
from persona.tools.mcp.ssrf import pinned_httpx_client_factory

from persona_api.errors import MCPOAuthProviderError, MCPOAuthUnavailableError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ["Answer", "ask", "sign_in_client"]

# Each wait for a sign-in server (connect, read). Short: somebody waits for the result.
_WAIT_LIMIT: Final = httpx.Timeout(10.0)

#: The most of one answer that is read. A description of a sign-in server is a few kilobytes,
#: and a token must fit into a request header, where servers commonly accept 8 to 64 KB. This
#: leaves room to spare and is nothing for the memory.
MAX_ANSWER_BYTES: Final = 256 * 1024


@dataclass(frozen=True, slots=True)
class Answer:
    """A server's answer; ``body`` is empty unless it was a success and was asked for."""

    status_code: int
    headers: httpx.Headers
    body: bytes


@asynccontextmanager
async def sign_in_client(total_limit_s: float) -> AsyncIterator[httpx.AsyncClient]:
    """The client for the requests of one sign-in step, which have ``total_limit_s`` together.

    Raises:
        MCPOAuthUnavailableError: the limit passed.
    """
    try:
        async with (
            asyncio.timeout(total_limit_s),
            pinned_httpx_client_factory(timeout=_WAIT_LIMIT) as client,
        ):
            yield client
    except TimeoutError as exc:
        raise MCPOAuthUnavailableError("oauth server too slow", context={"reason": "slow"}) from exc


async def ask(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    read_body: bool = True,
    **content: Any,  # noqa: ANN401 - httpx's own ``data`` or ``json``, passed on as they are
) -> Answer:
    """Send one request and read at most :data:`MAX_ANSWER_BYTES` of its answer.

    No redirect is followed: a sign-in server is asked where its description says it is.

    Raises:
        MCPOAuthUnavailableError: nobody was reached, or the answer did not arrive. An address
            that is refused at the moment of connecting is one of these: nothing was sent.
        MCPOAuthProviderError: the address is malformed, or the answer is too large.
    """
    try:
        async with client.stream(
            method,
            url,
            headers={**(headers or {}), **ACCEPT_ENCODING},
            follow_redirects=False,
            **content,
        ) as response:
            body, cut = b"", False
            if read_body and response.is_success:
                body, cut = await read_capped(response, MAX_ANSWER_BYTES)
    except (httpx.HTTPError, MCPUrlNotAllowedError) as exc:
        # Type only: the exception text can carry the URL.
        raise MCPOAuthUnavailableError(
            "oauth server unreachable", context={"reason": "transport_error"}
        ) from exc
    except httpx.InvalidURL as exc:
        raise MCPOAuthProviderError(
            "oauth endpoint is malformed", context={"reason": "malformed_endpoint"}
        ) from exc
    if cut:
        raise MCPOAuthProviderError(
            "oauth server's answer is too large", context={"reason": "answer_too_large"}
        )
    return Answer(response.status_code, response.headers, body)
