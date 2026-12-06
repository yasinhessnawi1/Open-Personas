"""``python -m tools.compaction_eval``: see :mod:`tools.compaction_eval.cli`."""

from __future__ import annotations

import sys

from tools.compaction_eval.cli import main

if __name__ == "__main__":
    sys.exit(main(silence_logs=True))
