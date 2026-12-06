"""Reusing finished runs from earlier result directories (``--resume``).

A paid matrix that stops part way (a provider outage, the cap) should not pay twice for
the runs it already finished. :func:`load_prior` reads each directory's ``results.jsonl``
and keeps, per (task, arm, repeat), the LAST finished record. A record whose status is
``error`` is not finished: that run is executed again. Records outside the current matrix
(another task list, another arm, a higher repeat) are ignored.

The new invocation's spend cap covers only what it spends itself; what the earlier runs
cost is reported beside it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from tools.compaction_eval.summary import load_records

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from tools.compaction_eval.summary import RunRecord

__all__ = ["Prior", "ResumeError", "load_prior"]

_UNFINISHED = "error"


class ResumeError(ValueError):
    """A resume directory has no results to read (safe to print: it names a path)."""


@dataclass(frozen=True)
class Prior:
    """The finished runs to reuse and what they cost."""

    records: tuple[RunRecord, ...]
    read: int
    cost_usd: float

    @property
    def keys(self) -> frozenset[tuple[str, str, int]]:
        return frozenset(r.key for r in self.records)


def load_prior(
    directories: Iterable[Path],
    *,
    task_ids: Sequence[str],
    arm_labels: Sequence[str],
    repeats: int,
) -> Prior:
    """The finished records of ``directories`` that belong to this matrix.

    Raises:
        ResumeError: a directory has no ``results.jsonl``.
    """
    every: list[RunRecord] = []
    for directory in directories:
        path = directory / "results.jsonl"
        if not path.is_file():
            msg = f"no results.jsonl in {directory}"
            raise ResumeError(msg)
        every.extend(load_records(path))
    tasks, arms = set(task_ids), set(arm_labels)
    latest: dict[tuple[str, str, int], RunRecord] = {}
    for record in every:
        in_matrix = record.task_id in tasks and record.arm in arms and record.repeat < repeats
        if in_matrix and record.status != _UNFINISHED:
            latest[record.key] = record
    return Prior(
        records=tuple(latest.values()),
        read=len(every),
        cost_usd=sum(r.cost_usd for r in every),
    )
