"""K3-D-6 — the voice graph posture: a tighter profile, overlapped or skipped.

Voice has no TTFT slack — V5 measured first-token ~1607 ms, already over the
~600 ms gate (V5 close-out). So graph-awareness on a voice turn must add **zero
serial wall-clock** to the pre-model path. Two halves, one mechanism (Spec 18
profile philosophy — the standard chat profile from T2–T5 is untouched; voice
gets the tighter slice):

1. **The profile** (:func:`voice_graph_settings` + :data:`VOICE_NODE_BUDGET`):
   traversal OFF (the cheapest big latency win — no neighbour-expansion hops), a
   raised relevance floor (fewer, surer nodes under pressure), and a small node
   budget.
2. **Overlap-or-skip** (:func:`start_graph_retrieval` + :func:`take_graph_if_ready`):
   the query is kicked off in a worker thread at turn onset so it runs
   CONCURRENTLY with V5's existing pre-model work, and its result is taken **only
   if it already finished** by prompt-assembly time. A query that overruns the
   window is dropped for that turn (the turn proceeds **graph-off**) — never
   awaited on the critical path. So graph-awareness on voice is either free
   (overlapped) or absent (skipped), never a tax.

The query runs on a small pool of its own (R9-323), not the loop's default
executor: the turn's store read goes through ``asyncio.to_thread``, and a query
whose result may be dropped must not queue ahead of it when the shared pool is
full. A failed query logs its exception type once and is always read, so a
barge-in never leaves an unread error behind; the log sits on the pool's own
future (R9-324), so a query that fails after its turn dropped it still names its
cause and how long it ran apart from how long it waited. A query the turn no
longer wants is cancelled in the pool at once: one dropped as late at prompt
assembly (:func:`take_graph_if_ready`), and one left behind by a turn that ended
before assembly, such as a barge-in (:func:`drop_graph_retrieval`, which the
caller runs on every exit). So a queued query never takes a worker for a turn
that has moved on. The late drops are counted and reported
(:class:`LateDropMeter`) so an operator can see graph memory going off under a
slow graph backend.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import math
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from persona.logging import get_logger

from persona_runtime.prompt import GraphContext

if TYPE_CHECKING:
    import concurrent.futures
    from collections.abc import Callable

    from persona.graph.config import GraphSettings

__all__ = [
    "DEFAULT_GRAPH_QUERY_WORKERS",
    "VOICE_NODE_BUDGET",
    "LateDropMeter",
    "configure_graph_executor",
    "drop_graph_retrieval",
    "shutdown_graph_executor",
    "start_graph_retrieval",
    "take_graph_if_ready",
    "voice_graph_settings",
]

#: The voice node budget (D-K3-6): fewer nodes than chat's ``result_budget`` — a
#: tighter slice for the latency-bound path. Passed to selection as ``max_items``.
VOICE_NODE_BUDGET = 4

#: How much the relevance floor is raised for voice vs chat (fewer, surer nodes
#: under pressure). Added to the base ``inject_similarity_floor``.
_VOICE_FLOOR_BUMP = 0.06

_log = get_logger("runtime.graph_voice")

#: Default workers in the voice graph pool (R9-323). A voice turn runs one query
#: and a worker process holds few calls, so two is enough; the bound keeps a slow
#: graph backend from piling up threads. The voice service sets the real count
#: from ``PERSONA_VOICE_GRAPH_QUERY_WORKERS`` (:func:`configure_graph_executor`).
DEFAULT_GRAPH_QUERY_WORKERS = 2

#: The shortest gap between two late-drop reports (:class:`LateDropMeter`).
_LATE_DROP_REPORT_INTERVAL_S = 60.0

#: A late-drop report after the first is a warning only when at least this share
#: of the queries taken since the last report were late (:class:`LateDropMeter`)...
_LATE_SHARE_WARNING = 0.8

#: ...out of at least this many, so a quiet minute with a handful of turns does not warn.
_LATE_SHARE_MIN_TAKES = 10

#: How many links of a failure's cause chain its log line names (types only).
_MAX_CAUSES_LOGGED = 3

#: The clock a failed query's queue and run times are measured with; a seam for the tests.
_monotonic = time.monotonic

# Lazily created so importing this module starts no threads, and replaced after a
# shutdown so a later kick-off in the same process still has a pool.
_GRAPH_POOL: ThreadPoolExecutor | None = None
_GRAPH_POOL_WORKERS = DEFAULT_GRAPH_QUERY_WORKERS
_GRAPH_POOL_LOCK = threading.Lock()

# The pool's future behind each voice graph future still in flight, so a dropped
# query is cancelled in the pool at once (R9-324). Read and written on the event
# loop's thread only; an entry is removed when its future is done. Both sides are
# weak, so an entry also goes once nothing holds the turn's future, as when the
# loop closes before a running query ends and the done callback never runs. The
# pool future must be weak too: its own done callbacks hold the turn's future, so
# a strong value would keep its key alive for ever. While it matters the pool
# future is alive: the pool holds a queued one, the turn's future a pending one.
_POOL_FUTURES: weakref.WeakKeyDictionary[
    asyncio.Future[GraphContext], weakref.ref[concurrent.futures.Future[GraphContext]]
] = weakref.WeakKeyDictionary()


def configure_graph_executor(max_workers: int) -> None:
    """Set the voice graph pool's worker count (R9-323).

    Takes effect when the pool is next built: at the first query, or after
    :func:`shutdown_graph_executor`. The voice launcher calls it once at
    construction, before any call can start a query.
    """
    if max_workers < 1:
        msg = f"the voice graph pool needs at least 1 worker, got {max_workers}"
        raise ValueError(msg)
    global _GRAPH_POOL_WORKERS  # noqa: PLW0603 (module singleton, see _graph_pool)
    with _GRAPH_POOL_LOCK:
        _GRAPH_POOL_WORKERS = max_workers


def _graph_pool() -> ThreadPoolExecutor:
    global _GRAPH_POOL  # noqa: PLW0603 (module singleton, lazy init under a lock)
    with _GRAPH_POOL_LOCK:
        if _GRAPH_POOL is None:
            _GRAPH_POOL = ThreadPoolExecutor(
                max_workers=_GRAPH_POOL_WORKERS, thread_name_prefix="voice-graph"
            )
        return _GRAPH_POOL


def shutdown_graph_executor() -> None:
    """Release the voice graph pool (idempotent). Call where the process closes up.

    Queued queries are cancelled and a running one is not waited on: its result
    is only ever taken if ready, so nothing needs it once the calls have ended.
    The next :func:`start_graph_retrieval` builds a fresh pool.
    """
    global _GRAPH_POOL  # noqa: PLW0603 (module singleton, see _graph_pool)
    with _GRAPH_POOL_LOCK:
        pool, _GRAPH_POOL = _GRAPH_POOL, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


class LateDropMeter:
    """Counts graph queries dropped as late, and reports them at a bounded rate.

    Every drop is noted at debug. A report goes out at the first drop, then at
    most once per ``interval_s`` while drops keep coming, naming how many of the
    queries taken since the last report were late, their share, and the drops in
    the whole process. Only a query that answered in time counts as taken in
    time: a failed or cancelled one gave its turn no graph either.

    The first report in a process is a warning: graph memory is going off on
    some calls. After that a report is a warning only when at least
    :data:`_LATE_SHARE_WARNING` of at least :data:`_LATE_SHARE_MIN_TAKES` queries
    were late, so graph memory was off for most turns, and INFO otherwise
    (R9-324). A backend that is healthy but routinely a little slower than the
    turn's store read drops some queries every minute for ever, and does not
    warn every minute; one that becomes slow later still warns, even if it never
    fails. A failing backend also warns on every failure.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        interval_s: float = _LATE_DROP_REPORT_INTERVAL_S,
    ) -> None:
        self._clock = clock
        self._interval_s = interval_s
        self._lock = threading.Lock()
        self._total = 0
        self._late_since = 0
        self._taken_since = 0
        self._reports = 0
        self._last_report = -math.inf

    @property
    def total(self) -> int:
        """Late drops in this process so far."""
        return self._total

    def note_in_time(self) -> None:
        """Record one query that answered by prompt assembly (the share's denominator)."""
        with self._lock:
            self._taken_since += 1

    def note(self) -> None:
        """Record one late drop, and report when a report is due."""
        with self._lock:
            self._total += 1
            self._late_since += 1
            self._taken_since += 1
            total = self._total
            late, taken = self._late_since, self._taken_since
            now = self._clock()
            due = now - self._last_report >= self._interval_s
            first = self._reports == 0
            if due:
                self._reports += 1
                self._last_report = now
                self._late_since = 0
                self._taken_since = 0
        _log.debug("voice graph query not ready by assembly; dropped ({total})", total=total)
        if due:
            self._report(late=late, taken=taken, total=total, first=first)

    @staticmethod
    def _report(*, late: int, taken: int, total: int, first: bool) -> None:
        mostly_late = taken >= _LATE_SHARE_MIN_TAKES and late >= _LATE_SHARE_WARNING * taken
        message = (
            "voice graph queries dropped as late: {late} of {taken} taken since {since} "
            "({share}%), {total} in this process; those turns ran graph-off"
        )
        fields = {
            "late": late,
            "taken": taken,
            "since": "start" if first else "the last report",
            "share": round(100 * late / taken),
            "total": total,
        }
        if first or mostly_late:
            _log.warning(message, **fields)
        else:
            _log.info(message, **fields)


_LATE_DROPS = LateDropMeter()


def voice_graph_settings(base: GraphSettings) -> GraphSettings:
    """The voice profile: traversal OFF + a raised relevance floor (D-K3-6).

    Returns a copy of ``base`` with traversal disabled (``seed_count`` and
    ``budget`` zeroed — the documented no-code-change off switch, config.py) and
    the injection floor bumped. ``base`` is unmodified, so the standard chat
    profile is untouched — voice gets the tighter slice from the same mechanism.
    The node count is applied separately as the ``VOICE_NODE_BUDGET`` selection
    cap.
    """
    return base.model_copy(
        update={
            "traversal_seed_count": 0,
            "traversal_budget": 0,
            "inject_similarity_floor": min(1.0, base.inject_similarity_floor + _VOICE_FLOOR_BUMP),
        }
    )


def start_graph_retrieval(
    graph_retrieval: Callable[[str], GraphContext], query: str
) -> asyncio.Future[GraphContext]:
    """Kick off the (sync) graph query on the voice graph pool, concurrently.

    Returns a future for ``graph_retrieval(query)`` running off the event-loop
    thread, so it overlaps the rest of the pre-model work. The caller takes the
    result with :func:`take_graph_if_ready`; it is never awaited on the critical
    path. Call at turn onset (as soon as the transcribed message is known).

    The query is handed to the executor HERE, before this returns (R9-319). The
    earlier ``create_task(to_thread(...))`` only reached the executor at the
    caller's first ``await``, so the synchronous routing and selection work right
    after the kick-off was never overlapped, and the query's window shrank to the
    store retrieval alone. The caller's context is copied now, exactly as
    :func:`asyncio.to_thread` copies it, so the owner scope and the K4 recent
    window still cross into the worker thread.

    The pool is the module's own (R9-323), so the query never queues ahead of
    the turn's store read in the default executor. A done callback reads every
    outcome: a failure logs one warning and its error is never left unread.

    If the process closes the pool between the lookup and the submit, the turn
    gets a finished future holding an empty bundle: it runs graph-off.
    """
    loop = asyncio.get_running_loop()
    call = functools.partial(contextvars.copy_context().run, graph_retrieval, query)
    timing = _QueryTiming(submitted=_monotonic())
    try:
        pool_future = _graph_pool().submit(_run_timed, timing, call)
    except RuntimeError:
        # "cannot schedule new futures after shutdown": the process is closing.
        _log.debug("voice graph pool closed at kick-off; the turn runs graph-off")
        closed: asyncio.Future[GraphContext] = loop.create_future()
        closed.set_result(GraphContext())
        return closed
    # On the pool's future, so the outcome is read even after the turn has
    # dropped the query (R9-324). Registered before the wrap, so the line is
    # written before the loop's future completes.
    pool_future.add_done_callback(functools.partial(_log_failure, timing=timing))
    future = asyncio.wrap_future(pool_future, loop=loop)
    _POOL_FUTURES[future] = weakref.ref(pool_future)
    future.add_done_callback(_settle)
    return future


def take_graph_if_ready(task: asyncio.Future[GraphContext]) -> GraphContext:
    """The overlapped graph result if it already finished, else graph-off.

    Non-blocking by construction: if the query has not completed by the time the
    prompt is assembled, the turn proceeds with an **empty** bundle (no graph
    block) rather than waiting — the zero-serial guarantee and the degrade-to-off
    fallback in one. A query that errored also degrades to off (graph is additive
    presence, never a failure path on voice).

    A query not ready is cancelled (R9-323): one still queued never runs, so it
    gives its place in the small pool back. The pool's own future is cancelled
    here, before this returns (R9-324), so a worker that frees up before the
    turn's next await cannot pick the dropped query up. One already running
    finishes and is ignored; if it fails, its error type is still logged. Each
    drop is counted by the process's :class:`LateDropMeter`.
    """
    if task.done():
        if task.cancelled() or task.exception() is not None:
            return GraphContext()
        _LATE_DROPS.note_in_time()
        return task.result()
    # Not ready by assembly time: drop the graph for this turn. Cancelling marks
    # the future done (nothing is left unread) and stops a queued query; an
    # owner-scoped read has no side effects, so one already running may finish.
    _cancel(task)
    _LATE_DROPS.note()
    return GraphContext()


def drop_graph_retrieval(task: asyncio.Future[GraphContext]) -> None:
    """Give up a query the turn will never take (R9-324). Safe to call on any exit.

    A turn can end before prompt assembly: a barge-in cancels it at an await, or
    an error ends it. Its query would still take a worker in the small pool once
    one frees up. The caller runs this in a ``finally`` around the window between
    :func:`start_graph_retrieval` and :func:`take_graph_if_ready`: a query still
    queued is cancelled in the pool at once and never runs; one already running
    finishes and is ignored. It is not a late drop, so it is not counted. A query
    already finished or taken is left as it is.
    """
    if not task.done():
        _cancel(task)


def _cancel(task: asyncio.Future[GraphContext]) -> None:
    """Cancel the pool's future now, then the turn's, so no worker can pick it up after."""
    pool_ref = _POOL_FUTURES.pop(task, None)
    pool_future = pool_ref() if pool_ref is not None else None
    if pool_future is not None:
        pool_future.cancel()
    task.cancel()


class _QueryTiming:
    """When a query was handed to the pool and when a worker began it."""

    __slots__ = ("started", "submitted")

    def __init__(self, *, submitted: float) -> None:
        self.submitted = submitted
        self.started: float | None = None


def _run_timed(timing: _QueryTiming, call: Callable[[], GraphContext]) -> GraphContext:
    """Note when a worker begins the query, then run it (in the worker thread)."""
    timing.started = _monotonic()
    return call()


def _settle(future: asyncio.Future[GraphContext]) -> None:
    """Forget the pool future, and mark any error read. Never raises.

    Reading the exception means a turn that never takes the graph (a barge-in)
    leaves no "Future exception was never retrieved". The failure itself is
    logged once, by :func:`_log_failure` on the pool's future.
    """
    _POOL_FUTURES.pop(future, None)
    if not future.cancelled():
        future.exception()


def _log_failure(future: concurrent.futures.Future[GraphContext], *, timing: _QueryTiming) -> None:
    """Log a failed query by its type, its causes' types and its times. Never raises.

    Runs on the pool's future, as a rule in the worker thread that finished the
    query, so a query that fails after its turn dropped it as late is logged too.
    The run time starts when a worker began the query, so a fast refusal queued
    behind a slow query is not mistaken for a slow backend; the queue time is
    logged beside it. Only types are logged, never a message: it could carry
    the caller's words.
    """
    try:
        if future.cancelled():
            return
        error = future.exception()
        if error is not None:
            ended = _monotonic()
            started = timing.started if timing.started is not None else ended
            _log.warning(
                "voice graph query failed after running {ran:.1f} s (queued {queued:.1f} s); "
                "the turn runs graph-off ({error}{causes})",
                ran=ended - started,
                queued=started - timing.submitted,
                error=type(error).__name__,
                causes="".join(f", caused by {name}" for name in _cause_types(error)),
            )
    except Exception:  # noqa: BLE001, S110 (a log line must never break the pool)
        pass


def _cause_types(error: BaseException) -> list[str]:
    """The type names down ``error``'s cause chain, as a traceback would show it, bounded."""
    names: list[str] = []
    seen = {id(error)}
    link = _cause_of(error)
    while link is not None and id(link) not in seen and len(names) < _MAX_CAUSES_LOGGED:
        seen.add(id(link))
        names.append(type(link).__name__)
        link = _cause_of(link)
    return names


def _cause_of(error: BaseException) -> BaseException | None:
    """The explicit cause, else the implicit context unless ``raise ... from None`` hid it."""
    if error.__cause__ is not None:
        return error.__cause__
    return None if error.__suppress_context__ else error.__context__
