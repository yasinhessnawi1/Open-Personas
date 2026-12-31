"""Work that a turn finishes even when it is stopped meanwhile."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

__all__ = ["finish_despite_cancel", "finish_in_thread"]

T = TypeVar("T")


async def finish_despite_cancel(work: Coroutine[Any, Any, T]) -> T:
    """Wait for ``work`` to its end; a cancel that arrives meanwhile is dropped (TC0).

    The turn then ends as a complete one. Whoever asked for the cancel looks after the turn
    whether it still has to count, as the chat worker does for a deleted conversation.
    """
    task = asyncio.ensure_future(work)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
        except Exception:  # noqa: BLE001 - raised to the caller by ``result`` below
            break
    return task.result()


async def finish_in_thread(work: Callable[[], T]) -> T:
    """Run ``work`` in a thread to its end, while everybody else's turns go on.

    For this turn it is as if the call were made here: it runs once, in the caller's context
    (the row level security scope is a contextvar), and what follows it runs after it.
    """
    return await finish_despite_cancel(asyncio.to_thread(work))
