"""Work in a thread that a turn neither loses nor does twice (R9-504)."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time

import pytest
from persona.backends.multi_model import MultiModelChatBackend
from persona_runtime.threads import finish_in_thread
from test_loop_per_round_pricing import _Member  # type: ignore[import-not-found]
from test_loop_side_call_pricing import (  # type: ignore[import-not-found]
    _conversation,
    _loop,
)

pytestmark = pytest.mark.asyncio

_OWNER: contextvars.ContextVar[str] = contextvars.ContextVar("owner", default="nobody")


async def test_others_go_on_while_it_works_in_the_callers_context() -> None:
    _OWNER.set("u1")
    beats = 0

    async def heart() -> None:
        nonlocal beats
        while True:
            beats += 1
            await asyncio.sleep(0.01)

    other = asyncio.create_task(heart())
    here = threading.get_ident()

    def slow() -> tuple[str, bool]:
        time.sleep(0.4)
        return _OWNER.get(), threading.get_ident() == here

    assert await finish_in_thread(slow) == ("u1", False)
    other.cancel()
    assert beats >= 10


async def test_a_cancelled_turn_ends_after_the_work_and_does_it_once() -> None:
    begun, may_end = threading.Event(), threading.Event()
    done: list[str] = []

    def work() -> None:
        begun.set()
        may_end.wait(5)
        done.append("stored")

    async def turn() -> None:
        await finish_in_thread(work)
        done.append("after")  # as when the call was made on the loop: no await in between
        await asyncio.sleep(0)
        done.append("never")

    task = asyncio.create_task(turn())
    await asyncio.to_thread(begun.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    may_end.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert done == ["stored", "after"]


async def test_a_time_limit_around_it_still_ends_as_a_time_limit() -> None:
    async def turn() -> None:
        async with asyncio.timeout(0.05):
            await finish_in_thread(lambda: time.sleep(0.2))
            await asyncio.sleep(0)

    with pytest.raises(TimeoutError):
        await turn()


async def test_what_goes_wrong_in_it_reaches_the_turn() -> None:
    def broken() -> None:
        raise ValueError("no")

    with pytest.raises(ValueError, match="no"):
        await finish_in_thread(broken)


async def test_a_turn_with_a_slow_memory_holds_nobody_up_and_has_stored_it_at_its_end() -> None:
    loop = _loop(MultiModelChatBackend([_Member("dear", ["text"])]))
    store = loop._stores["episodic"]  # noqa: SLF001
    real = store.write
    _OWNER.set("u1")
    longest = 0.0
    seen: list[str] = []

    def slow(*args: object, **kwargs: object) -> None:
        time.sleep(0.5)
        seen.append(_OWNER.get())
        real(*args, **kwargs)

    store.write = slow  # type: ignore[method-assign]

    async def heart() -> None:
        nonlocal longest
        last = time.perf_counter()
        while True:
            await asyncio.sleep(0.01)
            longest = max(longest, time.perf_counter() - last)
            last = time.perf_counter()

    other = asyncio.create_task(heart())
    ended = False
    async for chunk in loop.turn(_conversation(), "hello"):
        if chunk.is_final:
            ended = True
            assert seen == ["u1"], "stored before the turn says it is over, for its owner"
    other.cancel()
    assert ended
    assert longest < 0.4, "the event loop stood still while the memory was saved"
