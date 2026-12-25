"""Rename a path that Windows may still hold open for a moment after it is closed (R9-332).

On Windows a folder or file cannot be renamed while any handle on it is open, and closing
a handle is not always the end of it: SQLite (under Chroma) and the antivirus or search
indexer scanning a just-written file can keep one open for a short while after the owner
has closed everything. The rename then fails with ``PermissionError`` (``WinError 5``,
access denied) although nothing is wrong. :func:`rename_when_released` tries again a few
times with a short, growing wait, and raises the last error if the path is still held.

Elsewhere a ``PermissionError`` from a rename is a real permission problem that waiting
does not fix, so by default it is raised at once.
"""

from __future__ import annotations

import sys
import time
from typing import TYPE_CHECKING

from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["WINDOWS_ATTEMPTS", "rename_when_released"]

_LOG = get_logger("released_rename")

#: Tries in all on Windows; with the waits below the last one starts about 3.5 s after the first.
WINDOWS_ATTEMPTS = 8
_FIRST_DELAY_S = 0.05
_MAX_DELAY_S = 1.0


def rename_when_released(
    src: Path,
    dest: Path,
    *,
    attempts: int | None = None,
    first_delay_s: float = _FIRST_DELAY_S,
    max_delay_s: float = _MAX_DELAY_S,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    """Rename ``src`` to ``dest``, retrying a ``PermissionError`` up to ``attempts`` tries.

    ``attempts`` defaults to :data:`WINDOWS_ATTEMPTS` on Windows and to one try elsewhere.
    The wait starts at ``first_delay_s`` and doubles up to ``max_delay_s``. Any other error
    is raised at once, and so is the ``PermissionError`` of the last try. Returns ``dest``.
    """
    if attempts is None:
        attempts = WINDOWS_ATTEMPTS if sys.platform == "win32" else 1
    if attempts < 1:
        msg = f"attempts must be at least 1, got {attempts}"
        raise ValueError(msg)
    delay = first_delay_s
    for attempt in range(1, attempts + 1):
        try:
            return src.rename(dest)
        except PermissionError as exc:
            if attempt == attempts:
                raise
            _LOG.debug(
                "rename of {src} refused (try {n} of {total}), retrying in {d}s: {err}",
                src=str(src),
                n=attempt,
                total=attempts,
                d=delay,
                err=str(exc),
            )
            sleep(delay)
            delay = min(delay * 2, max_delay_s)
    raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises
