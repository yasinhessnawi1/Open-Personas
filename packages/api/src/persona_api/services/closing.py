"""Closing what a finished piece of work kept open (R9-408).

A loop (or, for an approved action, a bare toolbox) opens its persona's connections to MCP servers
when it is built. Whoever had it built closes it here when the turn, run, task leg or action is
over, whatever way it ended.
"""

from __future__ import annotations

import asyncio

from persona.logging import get_logger

__all__ = ["close_in_background", "close_quietly"]

_log = get_logger("api.closing")

#: Held here because the event loop itself keeps only a weak reference to a task.
_closing: set[asyncio.Task[None]] = set()


async def close_quietly(work: object) -> None:
    """Close the connections of ``work``, a loop or a toolbox that is no longer needed.

    A failure is logged and goes no further: the work is done, and what came of it stands.
    ``None`` (nothing was built) and a loop without an ``aclose`` have nothing to close.
    """
    aclose = getattr(work, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception as exc:  # noqa: BLE001 - closing must never undo finished work
        _log.warning(
            "connections of a finished turn could not be closed: {err}", err=type(exc).__name__
        )


def close_in_background(work: object) -> None:
    """:func:`close_quietly`, for a caller whose result must not wait for it.

    Closing can take seconds. A stop in that time would lose a result that was already there.
    """
    task = asyncio.create_task(close_quietly(work))
    _closing.add(task)
    task.add_done_callback(_closing.discard)
