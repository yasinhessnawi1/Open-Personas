"""Reading the body of an answer from a server nobody vouches for, up to a limit.

Shared by ``web_fetch`` and by the sign-in of connected tools.
"""

from __future__ import annotations

import zlib
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Final

__all__ = ["ACCEPT_ENCODING", "read_capped"]

#: What a request must ask for when its answer is read with :func:`read_capped`.
ACCEPT_ENCODING: Final[Mapping[str, str]] = {"Accept-Encoding": "gzip"}

# How a body may be packed. One layer, unpacked here: httpx unpacks every layer it is given,
# each piece in full, before anybody can count.
_GZIP_NAMES = ("gzip", "x-gzip")
# Not asked for, so a server that sends one of these is refused. Any other name (``utf-8``,
# ``none``, ``aws-chunked``) is no compression but a server's mistake, and is passed over.
_OTHER_PACKINGS = ("deflate", "br", "zstd", "compress", "x-compress")


async def read_capped(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """The unpacked body of a streamed ``response``, and whether it was cut at ``limit`` bytes.

    Reading stops at the limit, before more than that is unpacked.

    Raises:
        httpx.HTTPError: the body did not arrive or cannot be unpacked.
    """
    if response.is_stream_consumed:  # an answer made in memory, whose body is there already
        return response.content[:limit], len(response.content) > limit
    body = bytearray()
    received = 0
    unpacker = _unpacker(response)
    async for chunk in response.aiter_raw():
        received += len(chunk)
        if unpacker is None:
            body += chunk
        else:
            try:
                # Never 0, which would mean no limit.
                body += unpacker.decompress(chunk, limit + 1 - len(body))
            except zlib.error as exc:
                raise httpx.DecodingError(str(exc), request=response.request) from exc
            if unpacker.eof:
                break  # whatever follows the packed body is not part of it
        # Also by what was received: a packed body may go on for ever and yield nothing.
        if max(len(body), received) > limit:
            return bytes(body[:limit]), True
    return bytes(body), False


def _unpacker(response: httpx.Response) -> zlib._Decompress | None:
    """What unpacks the body, or ``None`` when it comes as it is.

    Raises:
        httpx.DecodingError: it is packed more than once, or in a way that was not asked for.
    """
    named = response.headers.get("content-encoding", "").lower().split(",")
    layers = [name for name in map(str.strip, named) if name in (*_GZIP_NAMES, *_OTHER_PACKINGS)]
    if not layers:
        return None
    if len(layers) > 1 or layers[0] not in _GZIP_NAMES:
        raise httpx.DecodingError(
            f"the page is packed as {', '.join(layers)!r}, which cannot be read",
            request=response.request,
        )
    return zlib.decompressobj(zlib.MAX_WBITS | 16)  # 16: with the gzip header
