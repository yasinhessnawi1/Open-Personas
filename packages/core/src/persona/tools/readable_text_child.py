"""The process that takes the text out of one web page. Started by ``readable_text.py``.

``python readable_text_child.py CODEC`` reads the page from its input and writes the text to
its output, as UTF-8. It limits itself before it loads a library, so only the standard library
is imported at the top.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

# The address space: far more than a page of 1 MB takes.
_MEMORY_BYTES = 1024 * 1024 * 1024
# The processor time. The parent stops the process earlier, unless the parent is gone.
_CPU_SECONDS = 30
# The most that is written.
_OUTPUT_BYTES = 8 * 1024 * 1024


def _limit_this_process() -> None:
    """Limit this process, for good. Only on Linux: elsewhere the parent's limit is the one."""
    if sys.platform != "linux":
        return
    import resource

    for kind, limit in (
        (resource.RLIMIT_AS, _MEMORY_BYTES),
        (resource.RLIMIT_CPU, _CPU_SECONDS),
        (resource.RLIMIT_FSIZE, _OUTPUT_BYTES),
        (resource.RLIMIT_CORE, 0),
    ):
        _, allowed = resource.getrlimit(kind)
        if allowed != resource.RLIM_INFINITY:
            limit = min(limit, allowed)
        resource.setrlimit(kind, (limit, limit))
    # When the container runs out of memory, this process goes and not the one that serves.
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")


def _readable(page: str) -> str:
    """The text of the page. The options are fixed (D-03-24), so an update changes nothing."""
    import trafilatura

    text = trafilatura.extract(
        page,
        output_format="txt",
        include_comments=False,
        include_tables=False,
        favor_precision=True,
    )
    return text or ""


if __name__ == "__main__":
    _limit_this_process()
    html = sys.stdin.buffer.read().decode(sys.argv[1], "replace").removeprefix("\ufeff")
    sys.stdout.buffer.write(_readable(html).encode("utf-8", "replace"))
