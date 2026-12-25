"""Waiting as long as a platform asks (R9-413).

A platform that is called too often refuses the call and names the seconds to wait. The call
was not carried out, so the same part of a message can be sent again after that: nothing
arrives twice, and the parts keep their order. This holds for that one refusal only. After a
timeout or a server error the part may have arrived, so nothing else is ever repeated here.

Owned surface, api-free.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, ParamSpec, TypeVar

from persona.logging import get_logger

from persona_connectors.errors import PlatformRateLimitError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = ["MAX_TRIES", "MAX_WAIT_SECONDS", "Patience"]

_log = get_logger("connectors.patience")

_P = ParamSpec("_P")
_T = TypeVar("_T")

#: How often one part is sent before it is given up.
MAX_TRIES = 5
#: How long one message waits in all. Its chat waits with it, and so does a worker's job.
MAX_WAIT_SECONDS = 120.0


class Patience:
    """The waiting that one message may cost, shared by all of its parts.

    Make one for each message and send every part through :meth:`call`.
    """

    def __init__(self, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._sleep = sleep
        self._left = MAX_WAIT_SECONDS

    async def call(
        self, send: Callable[_P, Awaitable[_T]], *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        """Make one platform call; when the platform asks for a pause, wait and make it again.

        A platform that does not say how long gets 1, 2, 4 and 8 seconds.

        Raises:
            PlatformRateLimitError: The last try was refused too, or the platform asks for more
                time than this message has left.
        """
        tries = 0
        while True:
            try:
                return await send(*args, **kwargs)
            except PlatformRateLimitError as exc:
                wait = float(2**tries) if exc.retry_after is None else exc.retry_after
                tries += 1
                if tries == MAX_TRIES or wait > self._left:
                    raise
                error = type(exc).__name__
            _log.info(
                "a platform asked for a pause: the same part goes out again in {wait}s ({error})",
                wait=wait,
                error=error,
            )
            self._left -= wait
            await self._sleep(wait)
