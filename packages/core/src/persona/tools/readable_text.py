"""Takes the readable text out of a web page, in a process of its own.

A page of 200 KB can be made so that this takes ten seconds, and a thread is no help: the
library holds the interpreter meanwhile, and everybody else waits. So a child process does it
(:mod:`persona.tools.readable_text_child`): it is stopped after :data:`READ_SECONDS` or when
its caller gives up, has a limit on memory, and none of this process's secrets in its
environment.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Final
from weakref import WeakKeyDictionary

from persona.child_env import build_child_env
from persona.errors import PersonaError
from persona.logging import get_logger

if TYPE_CHECKING:
    from asyncio import AbstractEventLoop

__all__ = ["PageReader", "PageReaderBusyError"]

_logger = get_logger("tools.readable_text")

#: How long the child may take, its start included (measured: 1 second, or 2.7 when Python
#: must compile the libraries first). Twice what the longest page that is read (1 MB of an
#: ordinary article) took on a busy PC, which was 12.5 seconds.
READ_SECONDS: float = 25.0

#: How long a page waits for its turn. A little longer than one page can take, so who is next
#: in line gets a place.
WAIT_SECONDS: float = 30.0

#: The most text that is taken from the child: a page of 1 MB has less.
MAX_TEXT_BYTES: Final = 8 * 1024 * 1024

# How many pages are read at once, for everybody together: each child takes a processor, and
# up to 1 GB of memory.
_AT_ONCE: Final = 2

# How often the thread that waits for a child looks whether the caller has given up.
_LOOK_AGAIN_S: Final = 0.05

# Started by its path and not as a module, because that would import this whole package first.
# ``-P`` keeps the folder it is in out of the import path.
_CHILD: tuple[str, ...] = ("-P", str(Path(__file__).with_name("readable_text_child.py")))

# Threads wait for the children, because not every event loop on Windows can. They are not the
# shared ones, which others need, as looking up names does.
_THREADS: Final = ThreadPoolExecutor(max_workers=_AT_ONCE, thread_name_prefix="readable-text")

# A lock of asyncio belongs to one event loop.
_places: WeakKeyDictionary[AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


class PageReaderBusyError(PersonaError):
    """Other pages were being read all the time, and this one did not get its turn."""


class PageReader:
    """Reads the pages of one user of it, one at a time, so that nobody takes every place."""

    def __init__(self) -> None:
        self._turns: WeakKeyDictionary[AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()

    async def read(self, page: bytes, codec: str, *, wait_seconds: float) -> str | None:
        """The readable text of an HTML page, which can be empty.

        A caller that is cancelled takes its child with it.

        Args:
            page: The page as it came.
            codec: Python's name for its encoding.
            wait_seconds: How long to wait for a place, at most :data:`WAIT_SECONDS`.

        Returns:
            ``None`` when the text was not ready in time, or the child broke off.

        Raises:
            PageReaderBusyError: No place was free in time.
        """
        loop = asyncio.get_running_loop()
        turn = self._turns.setdefault(loop, asyncio.Lock())
        places = _places.setdefault(loop, asyncio.Semaphore(_AT_ONCE))
        until = loop.time() + min(wait_seconds, WAIT_SECONDS)
        # The own turn first, so that who has several pages waits with one of them only.
        await _acquire(turn, until)
        try:
            await _acquire(places, until)
            try:
                return await _read_in_thread(page, codec)
            finally:
                places.release()
        finally:
            turn.release()


async def _acquire(lock: asyncio.Lock | asyncio.Semaphore, until: float) -> None:
    if not lock.locked():
        await lock.acquire()  # at once: a free place is taken even when no time is left to wait
        return
    try:
        async with asyncio.timeout_at(until):
            await lock.acquire()
    except TimeoutError as exc:
        raise PageReaderBusyError("other pages are being read") from exc


async def _read_in_thread(page: bytes, codec: str) -> str | None:
    given_up = threading.Event()
    reading = asyncio.get_running_loop().run_in_executor(
        _THREADS, _run_child, page, codec, given_up
    )
    try:
        return await asyncio.shield(reading)
    except asyncio.CancelledError:
        given_up.set()
        # The place is free only when the child is gone, which takes a moment.
        await asyncio.wait([reading])
        raise


def _run_child(page: bytes, codec: str, given_up: threading.Event) -> str | None:
    """Let a child read ``page``. When this returns, the child has ended and is waited for."""
    with tempfile.TemporaryFile() as question, tempfile.TemporaryFile() as answer:
        question.write(page)
        question.seek(0)
        if given_up.is_set():
            return None
        ends = time.monotonic() + READ_SECONDS
        child = subprocess.Popen(
            [sys.executable, *_CHILD, codec],
            stdin=question,
            stdout=answer,
            stderr=subprocess.DEVNULL,
            env=build_child_env(frozenset(), os.environ),
        )
        try:
            code = _wait_for(child, ends, given_up)
        finally:
            if child.returncode is None:
                child.kill()
                child.wait()
        if code is None:
            _logger.warning("taking the text out of a page was stopped")
            return None
        if code != 0:
            _logger.warning("taking the text out of a page ended early", exit_code=code)
            return None
        answer.seek(0)
        return answer.read(MAX_TEXT_BYTES).decode("utf-8", "replace")


def _wait_for(child: subprocess.Popen[bytes], ends: float, given_up: threading.Event) -> int | None:
    """The exit code of ``child``, or ``None`` when its time is up or nobody wants it now."""
    while time.monotonic() < ends and not given_up.is_set():
        try:
            return child.wait(_LOOK_AGAIN_S)
        except subprocess.TimeoutExpired:
            continue
    return None
