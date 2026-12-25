"""A fault while one message is handled stays with that message (R9-409).

A platform hands its messages over one after the other: Telegram's polling loop, the Discord
and Slack sockets, the webhooks. What goes wrong with one of them says nothing about the next
one, so it ends here: it is logged, the message counts as received, and the next one is
handled. The person is told where there is somebody to tell.

Two rules hold for everything in this module:

- ``asyncio.CancelledError`` is not an ``Exception``: a shutdown always passes.
- A log line names the platform, the message's id there and the error's class, never the
  error's text. A database error quotes its parameters, and those are the person's words.

Owned surface, api-free.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, TypeVar

from persona.logging import get_logger

from persona_connectors.domain.patience import Patience
from persona_connectors.domain.system_replies import TURN_FAILED_MESSAGE
from persona_connectors.errors import ConnectorError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from persona_connectors.domain.flow import FlowTransport
    from persona_connectors.domain.normalise import NormalisedInbound

__all__ = ["apologise_on_fault", "error_label", "handle_one", "log_fault", "send_notice"]

_log = get_logger("connectors.isolation")

_MessageT = TypeVar("_MessageT")

#: What our own errors record about a refused platform call: identifiers, never free text.
_SAFE_CONTEXT_KEYS = ("method", "error_code", "code", "status", "error")


def error_label(exc: Exception) -> str:
    """The error's class, with the platform's own code where it has one. Never its text."""
    name = type(exc).__name__
    if not isinstance(exc, ConnectorError):
        return name
    details = [f"{key}={exc.context[key]}" for key in _SAFE_CONTEXT_KEYS if key in exc.context]
    return " ".join([name, *details])


def log_fault(exc: Exception, *, platform: str, ref: object) -> None:
    """Say once that a message could not be handled, and that it counts as received."""
    _log.error(
        "a message could not be handled and counts as received "
        "(platform={platform} message={ref} error={error})",
        platform=platform,
        ref=ref,
        error=error_label(exc),
    )


async def handle_one(
    handler: Callable[[_MessageT], Awaitable[None]],
    message: _MessageT,
    *,
    platform: str,
    ref: object,
) -> None:
    """Give one message to its handler; a fault is logged and goes no further.

    Args:
        handler: The platform's inbound handler (the flow).
        message: The message as the platform sent it.
        platform: The channel key, for the log.
        ref: The message's id on the platform, for the log.
    """
    try:
        await handler(message)
    except Exception as exc:  # noqa: BLE001 - one message's fault never costs the next message
        log_fault(exc, platform=platform, ref=ref)


async def send_notice(
    transport: FlowTransport, *, platform: str, conversation_key: str, text: str
) -> bool:
    """Send a short reply in the bot's own voice; a refusal is logged and goes no further.

    When the platform asks to slow down, the reply waits like an answer does (R9-413). A
    person who blocked the bot makes the platform refuse every reply. That is ordinary, so
    it is a warning.

    Returns:
        Whether the platform took the reply.
    """
    try:
        await Patience().call(transport.send_system, conversation_key=conversation_key, text=text)
    except Exception as exc:  # noqa: BLE001 - a refused short reply is not a fault of ours
        _log.warning(
            "a short reply was not sent (platform={platform} error={error})",
            platform=platform,
            error=error_label(exc),
        )
        return False
    return True


@contextlib.asynccontextmanager
async def apologise_on_fault(
    transport: FlowTransport, inbound: NormalisedInbound
) -> AsyncIterator[None]:
    """Tell the person when the body fails: their message will not be handled a second time."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - logged and answered; the message counts as received
        log_fault(exc, platform=inbound.platform, ref=inbound.message_id)
        await send_notice(
            transport,
            platform=inbound.platform,
            conversation_key=inbound.conversation_key,
            text=TURN_FAILED_MESSAGE,
        )
