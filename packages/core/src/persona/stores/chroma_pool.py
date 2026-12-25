"""Room for Chroma's pool of loaded vector indexes (R9-345).

Chroma 1.x keeps each collection's HNSW index in an in-process pool, sized from the process's
file handle limit divided by five (four data files and one metadata file per index). It splits
that pool across 64 cache shards. On Windows it reads the old msvcrt stdio limit, 512 unless
raised, so the pool holds 102 indexes, about one per shard: two collections whose ids land on
the same shard push each other out. An index pushed out is closed without being saved, because
Chroma saves an index only every 1000 additions. Chroma rebuilds an index from its log only on
a collection's first read in a process, so once a collection has been read, the next query after
its index is pushed out fails with ``Error creating hnsw segment reader: Nothing found on disk``
(chroma-core/chroma#7946). Nothing is lost, because Chroma keeps its log until an index is saved:
the queries work again once the collection is written to or the process restarts, which rebuilds
the index from that log.

Raising the limits before the first client is made gives the pool room. On Windows that is the
msvcrt limit Chroma reads (2048 is its ceiling, giving a pool of 409, about six per shard) and the
ucrt limit the index files are opened through. Elsewhere it is the soft open-file limit, up to
the hard one. This narrows the problem and does not remove it: one process that loads a few
hundred indexes at once can still overfill a shard, and only a fix in Chroma closes that.
"""

from __future__ import annotations

import functools
import sys
from typing import TYPE_CHECKING, Protocol

from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    # (name, how to load it, the limit wanted). Loaded one at a time, so a runtime that cannot
    # be loaded costs only its own raise.
    CrtLoader = tuple[str, Callable[[], "_Crt"], int]

_log = get_logger("stores.chroma")

__all__ = ["WANTED_FILE_HANDLES", "WINDOWS_MSVCRT_CEILING", "widen_index_pool"]

# Chroma divides this by five for its pool: 1638 indexes, about 25 per shard.
WANTED_FILE_HANDLES: int = 8192
# The most the old msvcrt accepts. Chroma reads this one on Windows, so its pool tops out at 409.
WINDOWS_MSVCRT_CEILING: int = 2048


@functools.cache
def widen_index_pool() -> None:
    """Raise this process's file handle limits once, before Chroma sizes its index pool.

    Only ever raises a limit, never lowers one. A limit that cannot be raised is logged and left
    as it was; Chroma then runs as it did before.
    """
    _raise_windows_stdio_limits()
    _raise_open_file_limit()


class _Crt(Protocol):
    """The two calls of a C runtime this module uses (a ``ctypes`` library, or a fake in tests)."""

    def _getmaxstdio(self) -> int: ...
    def _setmaxstdio(self, new_max: int, /) -> int: ...


def _windows_crt_loaders() -> tuple[CrtLoader, ...]:
    if sys.platform != "win32":
        return ()
    import ctypes  # noqa: PLC0415 - Windows only

    # ucrt opens the index files; msvcrt is the one Chroma reads to size its pool.
    return (
        ("ucrt", lambda: ctypes.cdll.ucrtbase, WANTED_FILE_HANDLES),
        ("msvcrt", lambda: ctypes.windll.msvcrt, WINDOWS_MSVCRT_CEILING),
    )


def _raise_windows_stdio_limits(loaders: Sequence[CrtLoader] | None = None) -> None:
    # The platform checks are returns, not if/else around calls, so mypy skips each body on the
    # other system instead of flagging names that exist only on one.
    if sys.platform != "win32":
        return
    for name, load, wanted in _windows_crt_loaders() if loaders is None else loaders:
        # Nothing here may stop the backend from starting: Chroma then runs as it did before.
        try:
            crt = load()
            current = int(crt._getmaxstdio())
            if current >= wanted:
                continue
            raised = crt._setmaxstdio(wanted) != -1
        except (OSError, AttributeError, ValueError) as exc:
            _log.warning(
                "could not raise the {name} file limit for Chroma's index pool (error={error}); "
                "a query may fail with 'Nothing found on disk'",
                name=name,
                error=str(exc),
            )
            continue
        if not raised:
            _log.warning(
                "could not raise the {name} file limit for Chroma's index pool "
                "(have={current}, wanted={wanted}); a query may fail with 'Nothing found on disk'",
                name=name,
                current=current,
                wanted=wanted,
            )


def _raise_open_file_limit() -> None:
    if sys.platform == "win32":
        return
    import resource  # noqa: PLC0415 - not on Windows

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = WANTED_FILE_HANDLES
    if hard != resource.RLIM_INFINITY:
        wanted = min(wanted, hard)
    if wanted < WANTED_FILE_HANDLES:
        _log.info(
            "the hard open-file limit caps Chroma's index pool (hard={hard}, wanted={wanted}); "
            "raise the hard limit to give the pool more room",
            hard=hard,
            wanted=WANTED_FILE_HANDLES,
        )
    if soft == resource.RLIM_INFINITY or soft >= wanted:
        return
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    except (ValueError, OSError) as exc:
        _log.warning(
            "could not raise the open-file limit for Chroma's index pool "
            "(have={soft}, wanted={wanted}, error={error}); a query may fail with "
            "'Nothing found on disk'",
            soft=soft,
            wanted=wanted,
            error=str(exc),
        )
