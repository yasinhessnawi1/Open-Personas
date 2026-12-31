"""Blocking work beside the event loop that a turn must not leave half done."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["finish_in_thread"]

T = TypeVar("T")


async def finish_in_thread(work: Callable[[], T]) -> T:
    """Run ``work`` in a thread, and go on only when it has ended, also when cancelled.

    Everybody else's turns go on meanwhile. For this turn it is as if the call were made here:
    it runs once, in the caller's context (the row level security scope is a contextvar), what
    follows it runs after it, and a cancellation that arrives during it takes effect at the
    turn's next ``await``.
    """
    task = asyncio.ensure_future(asyncio.to_thread(work))
    cancelled = False
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
    finally:
        me = asyncio.current_task()
        if cancelled and me is not None:
            # Taken back and asked for again, so the count that ``asyncio.timeout`` reads stays.
            me.uncancel()
            me.cancel()
    return task.result()
