"""The run event stream's DB tail (Spec W1, T2; D-W1-1).

A run the worker executes has no in-process registry handle, but its leg snapshots every
event into ``runs.steps`` through the one runs writer. ``stream_run_events`` therefore tails
the row when the registry has nothing. These drive the REAL generator against a real
database (the community SQLite engine) and the REAL ``run_record`` writers, and pin the
four conditions D-W1-1 attached to the fallback:

- the SSE frame shape is byte-identical to the live path's for the same event, so the
  web client needs no edit;
- events that land while the tail is open are emitted, each exactly once, in order;
- the tail ends with the ``end`` frame the moment the status leaves the live set;
- the poll stops when the client goes away: closing the generator stops every further
  read, and no task is left behind.

The registry path is untouched: with a handle present the queue is drained as before.
"""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona_api.db.community import (
    create_community_schema,
    ensure_owner,
    make_community_engine,
)
from persona_api.db.models import personas as personas_t
from persona_api.errors import RunNotFoundError
from persona_api.services import run_record, run_service
from persona_runtime.agentic.events import RunEvent
from persona_runtime.agentic.run import Run, RunStatus
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from sqlalchemy import Connection, Engine

_NOW = datetime(2026, 9, 6, 9, 0, tzinfo=UTC)
_OWNER = "user_tail"
_PERSONA = "persona_tail"
_RUN = "run_tail_1"
_POLL = 0.02
#: Only a failing test ever waits this long: every wait below is on an event, and this is
#: the bound that turns a hang into a failure.
_SETTLE = 10.0


class _CountingEngine:
    """Delegates to a real engine and counts every transaction the tail opens.

    The tail reads on a worker thread (``asyncio.to_thread``), so a sleep on the event loop
    says nothing about how far it got (R9-342: a slow first read on a loaded CI runner left
    a fixed sleep with nothing received). Instead each read announces to the loop when it
    begins and when its transaction closes, and the read numbered ``hold_read`` waits on its
    worker thread until :meth:`release`, so a test can act at an exact point in the poll.
    """

    def __init__(self, inner: Engine, *, hold_read: int | None = None) -> None:
        self._inner = inner
        self._hold_read = hold_read
        self._loop = asyncio.get_running_loop()
        self._opened: dict[int, asyncio.Event] = {}
        self._closed: dict[int, asyncio.Event] = {}
        self._release = threading.Event()
        self.begins = 0

    @contextmanager
    def begin(self) -> Iterator[Connection]:
        self.begins += 1
        n = self.begins
        self._loop.call_soon_threadsafe(self._set, self._opened, n)
        try:
            if n == self._hold_read and not self._release.wait(timeout=_SETTLE):
                raise TimeoutError(f"read {n} was never released")
            with self._inner.begin() as conn:
                yield conn
        finally:
            self._loop.call_soon_threadsafe(self._set, self._closed, n)

    @staticmethod
    def _set(events: dict[int, asyncio.Event], n: int) -> None:
        events.setdefault(n, asyncio.Event()).set()

    async def read_opened(self, n: int) -> None:
        """Return once the tail has begun its ``n``-th read."""
        await asyncio.wait_for(self._opened.setdefault(n, asyncio.Event()).wait(), _SETTLE)

    async def read_closed(self, n: int) -> None:
        """Return once the tail's ``n``-th read has closed its transaction."""
        await asyncio.wait_for(self._closed.setdefault(n, asyncio.Event()).wait(), _SETTLE)

    def release(self) -> None:
        self._release.set()

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


class _EmptyRegistry:
    def get(self, _run_id: str) -> None:
        return None


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "tail.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="t@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: x"))
    run_record.insert_run(
        eng,
        run_id=_RUN,
        owner_id=_OWNER,
        persona_id=_PERSONA,
        task="tail me",
        started_at=_NOW,
    )
    yield eng
    eng.dispose()


def _frames(raw: list[bytes]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for chunk in raw:
        head, _, rest = chunk.decode().partition("\n")
        data = rest.removeprefix("data: ").rstrip("\n")
        out.append((head.removeprefix("event: "), data))
    return out


def _tail(engine: object, *, poll: float = _POLL) -> AsyncIterator[bytes]:
    return run_service.stream_run_events(
        registry=_EmptyRegistry(),  # type: ignore[arg-type]
        run_id=_RUN,
        rls_engine=engine,  # type: ignore[arg-type]  # a counting proxy in the disconnect tests
        poll_interval_seconds=poll,
    )


async def _collect(gen: AsyncIterator[bytes], *, n: int) -> list[bytes]:
    got: list[bytes] = []
    async for chunk in gen:
        got.append(chunk)
        if len(got) == n:
            break
    return got


# --- shape parity with the live path ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_tailed_frame_is_byte_identical_to_the_live_frame(engine: Engine) -> None:
    started = RunEvent.started("tail me")
    thinking = RunEvent.thinking(0)
    log = [started.model_dump(mode="json"), thinking.model_dump(mode="json")]
    run_record.persist_progress(engine, run_id=_RUN, event_log=log)

    got = await _collect(_tail(engine), n=2)
    live = [
        f"event: {e.type}\ndata: {e.model_dump_json()}\n\n".encode() for e in (started, thinking)
    ]
    assert got == live


# --- events that land while the tail is open ----------------------------------------------


@pytest.mark.asyncio
async def test_events_that_land_later_are_emitted_once_in_order_then_end(
    engine: Engine,
) -> None:
    """Each write lands only after the tail has emitted the frame before it, so every event
    arrives while the tail is open and needs a fresh poll to be seen. The writes wait on the
    frames, not on time: ``persist_final`` replaces the event log with Steps, so a write
    that ran ahead of a slow read (R9-342) would erase events the tail never saw."""
    log = [RunEvent.started("tail me").model_dump(mode="json")]
    run_record.persist_progress(engine, run_id=_RUN, event_log=log)
    raw: list[bytes] = []
    emitted = [asyncio.Event() for _ in range(3)]  # started, thinking 0, thinking 1

    async def _frame_emitted(n: int) -> None:
        await asyncio.wait_for(emitted[n].wait(), timeout=_SETTLE)

    async def _leg_progresses() -> None:
        await _frame_emitted(0)
        log.append(RunEvent.thinking(0).model_dump(mode="json"))
        run_record.persist_progress(engine, run_id=_RUN, event_log=list(log))
        await _frame_emitted(1)
        log.append(RunEvent.thinking(1).model_dump(mode="json"))
        run_record.persist_progress(engine, run_id=_RUN, event_log=list(log))
        await _frame_emitted(2)
        run_record.persist_final(
            engine,
            run_id=_RUN,
            run=Run(
                persona_id=_PERSONA,
                task="tail me",
                status=RunStatus.COMPLETED,
                steps=[],
                output="done",
                started_at=_NOW,
                finished_at=_NOW,
            ),
        )

    async def _read_to_the_end() -> None:
        async for chunk in _tail(engine):
            raw.append(chunk)
            if len(raw) <= len(emitted):
                emitted[len(raw) - 1].set()

    producer = asyncio.create_task(_leg_progresses())
    try:
        await asyncio.wait_for(_read_to_the_end(), timeout=_SETTLE)
        await asyncio.wait_for(producer, timeout=_SETTLE)
    finally:
        producer.cancel()  # a no-op once it has finished; reaps it if the tail failed
        await asyncio.wait({producer}, timeout=_SETTLE)
    got = _frames(raw)
    assert [name for name, _ in got] == ["started", "thinking", "thinking", "end"]
    assert [json.loads(d)["step"] for _, d in got[1:3]] == [0, 1]
    assert got[-1] == ("end", "{}")


@pytest.mark.asyncio
async def test_a_finished_run_yields_only_the_end_frame(engine: Engine) -> None:
    """After ``persist_final`` the row holds Steps, not events: the client reconciles
    from ``GET /runs/{id}`` (D-08-5), exactly as it does when a live stream ends."""
    run_record.persist_final(
        engine,
        run_id=_RUN,
        run=Run(
            persona_id=_PERSONA,
            task="tail me",
            status=RunStatus.COMPLETED,
            steps=[],
            output="done",
            started_at=_NOW,
            finished_at=_NOW,
        ),
    )
    assert _frames([c async for c in _tail(engine)]) == [("end", "{}")]


# --- the client goes away ----------------------------------------------------------------


async def _disconnect_after(
    engine: Engine,
    counting: _CountingEngine,
    *,
    poll: float,
    cancel_once_read_opened: int | None,
) -> list[bytes]:
    """Starlette drives the generator from the response task and cancels that task when the
    client goes away. Reproduce exactly that: a consumer task iterates the live tail and is
    cancelled at a point the test controls, then the frames it received are returned."""
    run_record.persist_progress(
        engine, run_id=_RUN, event_log=[RunEvent.started("tail me").model_dump(mode="json")]
    )
    received: list[bytes] = []
    first_frame = asyncio.Event()

    async def _consume() -> None:
        async for chunk in _tail(counting, poll=poll):
            received.append(chunk)
            first_frame.set()

    consumer = asyncio.create_task(_consume())
    try:
        await asyncio.wait_for(first_frame.wait(), timeout=_SETTLE)
        if cancel_once_read_opened is not None:
            await counting.read_opened(cancel_once_read_opened)
        consumer.cancel()  # the disconnect
        done, _ = await asyncio.wait({consumer}, timeout=_SETTLE)
        assert consumer in done, "the tail did not end when the client left"
        assert consumer.cancelled(), "the tail swallowed the disconnect"
    finally:
        counting.release()  # a held read finishes on its thread whatever happened
        if not consumer.done():
            consumer.cancel()
            await asyncio.wait({consumer}, timeout=_SETTLE)
    return received


@pytest.mark.asyncio
async def test_a_disconnect_mid_read_stops_the_poll_and_leaves_no_task(engine: Engine) -> None:
    """The hardest moment to leave: the tail's second read is still running on its worker
    thread when the client goes. That read may finish, but the row is never read again."""
    before = {t for t in asyncio.all_tasks() if not t.done()}
    counting = _CountingEngine(engine, hold_read=2)
    received = await _disconnect_after(engine, counting, poll=_POLL, cancel_once_read_opened=2)
    assert len(received) == 1
    assert received[0].startswith(b"event: started")
    assert counting.begins == 2  # the run stayed live, so the tail polled again
    await counting.read_closed(2)  # the released read ends before the engine is disposed
    await asyncio.sleep(_POLL * 6)  # three polls' worth of chances to read again
    assert counting.begins == 2, "the poll kept reading after the client left"
    leaked = {t for t in asyncio.all_tasks() if not t.done()} - before
    assert leaked == set(), f"tasks left behind: {leaked}"


@pytest.mark.asyncio
async def test_a_disconnect_between_polls_ends_the_tail_at_once(engine: Engine) -> None:
    """The common moment: the tail is asleep between polls when the client goes. The
    interval is an hour, so only the cancellation can end it; it ends with no further read
    and no task left behind."""
    before = {t for t in asyncio.all_tasks() if not t.done()}
    counting = _CountingEngine(engine)
    received = await _disconnect_after(engine, counting, poll=3600.0, cancel_once_read_opened=None)
    assert len(received) == 1
    assert received[0].startswith(b"event: started")
    assert counting.begins == 1
    leaked = {t for t in asyncio.all_tasks() if not t.done()} - before
    assert leaked == set(), f"tasks left behind: {leaked}"


# --- the pre-W1 contracts still hold ------------------------------------------------------


@pytest.mark.asyncio
async def test_no_handle_and_no_engine_is_still_not_active(engine: Engine) -> None:  # noqa: ARG001
    gen = run_service.stream_run_events(registry=_EmptyRegistry(), run_id=_RUN)  # type: ignore[arg-type]
    with pytest.raises(RunNotFoundError):
        await gen.__anext__()


@pytest.mark.asyncio
async def test_a_registry_handle_is_drained_as_before(engine: Engine) -> None:
    class _Handle:
        def __init__(self) -> None:
            self.events: asyncio.Queue[RunEvent | None] = asyncio.Queue()

    class _Registry:
        def __init__(self, handle: _Handle) -> None:
            self._h = handle

        def get(self, _run_id: str) -> _Handle:
            return self._h

    handle = _Handle()
    ev = RunEvent.started("live")
    handle.events.put_nowait(ev)
    handle.events.put_nowait(None)
    got = [
        c
        async for c in run_service.stream_run_events(
            registry=_Registry(handle),  # type: ignore[arg-type]
            run_id=_RUN,
            rls_engine=engine,
        )
    ]
    assert got == [
        f"event: started\ndata: {ev.model_dump_json()}\n\n".encode(),
        b"event: end\ndata: {}\n\n",
    ]
