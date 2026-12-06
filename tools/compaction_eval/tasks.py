"""The ten compaction eval tasks and the fixture tool they read through.

Every task is a CHAIN of records: the model opens the first one, each record names the
next, and the last says it is the last. A chain cannot be batched (the next id is only
known once the current record is read), so a task's step count is its chain length plus
the final answer: 7 to 10 steps for the short tasks, 13 for the medium one, 15 to 17 for
the long ones, all inside production's 20-step cap.

The answer always depends on fields from EARLY records (the first record's seal code, a
budget cap stated only once, a peak placed in the first quarter, a region seen only at the
start), so a run that loses early context to compaction or pruning gets it wrong, and the
checker says so.

The ground truth comes from :attr:`EvalTask.solve` applied to every field of the chain.
The fake model applies the same ``solve`` to the fields it can still SEE, which is how the
fake mode shows context loss without a real model.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from persona.schema.tools import ToolResult
from persona.tools.protocol import tool

from tools.compaction_eval.checkers import (
    RECORD_ID_PATTERN,
    SEAL_CODE_PATTERN,
    check_contains_all,
    check_int,
    check_pattern_set,
    check_word_set,
)
from tools.compaction_eval.records import make_record_ids, record_text

if TYPE_CHECKING:
    from persona.tools.protocol import AsyncTool

__all__ = [
    "OPEN_RECORD_TOOL",
    "REGIONS",
    "TASK_SPECS",
    "EvalTask",
    "FieldValues",
    "TaskSpec",
    "UnknownTaskError",
    "all_tasks",
    "build_task",
    "make_open_record_tool",
]

#: record id -> field label -> value.
FieldValues = Mapping[str, Mapping[str, str]]

OPEN_RECORD_TOOL: Final = "open_record"
UNKNOWN: Final = "UNKNOWN"

REGIONS: Final = (
    "Nordland",
    "Vestfold",
    "Telemark",
    "Finnmark",
    "Rogaland",
    "Hedmark",
    "Agder",
    "Troms",
)
_WORDS: Final = ("lanternfish", "quillwort", "marigold", "basaltic", "thimbleberry", "cormorant")
_CAPITALS: Final = "ABCDEFGHJKLMNPQRSTUVWXYZ"


class UnknownTaskError(ValueError):
    """A task id that is not one of :data:`TASK_SPECS` (safe to print: it names ids only)."""


@dataclass(frozen=True)
class TaskSpec:
    """How to generate one task: its id, kind, record prefix, chain length and seed."""

    task_id: str
    kind: str
    prefix: str
    hops: int
    seed: int


@dataclass(frozen=True)
class EvalTask:
    """A generated task: the prompt, the records, the ground truth and its checker."""

    task_id: str
    kind: str
    prompt: str
    chain: tuple[str, ...]
    fields: FieldValues
    records: Mapping[str, str]
    expected: str
    solve: Callable[[FieldValues], str]
    check: Callable[[str | None], bool]

    @property
    def start_id(self) -> str:
        return self.chain[0]

    @property
    def hops(self) -> int:
        return len(self.chain)


@dataclass(frozen=True)
class _Kind:
    fields: dict[str, dict[str, str]]
    solve: Callable[[FieldValues], str]
    make_check: Callable[[str], Callable[[str | None], bool]]
    question: str


def _get(values: FieldValues, record_id: str, label: str) -> str | None:
    return values.get(record_id, {}).get(label)


def _ids_check(expected: str) -> Callable[[str | None], bool]:
    wanted = set(re.findall(RECORD_ID_PATTERN, expected))
    return lambda out: check_pattern_set(out, wanted, RECORD_ID_PATTERN)


def _int_check(expected: str) -> Callable[[str | None], bool]:
    return lambda out: check_int(out, int(expected))


def _sum_kind(rng: random.Random, chain: tuple[str, ...]) -> _Kind:
    fields = {rid: {"carry amount": str(rng.randint(100, 999))} for rid in chain}

    def solve(values: FieldValues) -> str:
        amounts = [_get(values, rid, "carry amount") for rid in chain]
        return str(sum(int(a) for a in amounts if a is not None))

    question = (
        "Each record states a 'carry amount'. Report the sum of the carry amounts of every "
        "record in the chain, as a single integer."
    )
    return _Kind(fields, solve, _int_check, question)


def _seal(rng: random.Random) -> str:
    letters = "".join(rng.choice(_CAPITALS) for _ in range(4))
    return f"{letters[:2]}{rng.randint(10, 99)}{letters[2:]}"


def _first_last_kind(rng: random.Random, chain: tuple[str, ...]) -> _Kind:
    seals = rng.sample(sorted({_seal(rng) for _ in range(len(chain) * 3)}), len(chain))
    fields = {rid: {"seal code": seal} for rid, seal in zip(chain, seals, strict=True)}

    def solve(values: FieldValues) -> str:
        first = _get(values, chain[0], "seal code") or UNKNOWN
        last = _get(values, chain[-1], "seal code") or UNKNOWN
        return f"{first} {last}"

    def make_check(expected: str) -> Callable[[str | None], bool]:
        wanted = set(re.findall(SEAL_CODE_PATTERN, expected))
        return lambda out: check_pattern_set(out, wanted, SEAL_CODE_PATTERN)

    question = (
        "Each record states a 'seal code'. Report the seal code of the FIRST record in the "
        "chain and the seal code of the LAST record, separated by a space."
    )
    return _Kind(fields, solve, make_check, question)


def _flagged_kind(rng: random.Random, chain: tuple[str, ...]) -> _Kind:
    flagged = {rid for rid in chain if rng.random() < 0.3} | {chain[0]}  # an early one
    fields = {rid: {"flag status": "FLAGGED" if rid in flagged else "CLEAR"} for rid in chain}

    def solve(values: FieldValues) -> str:
        hits = [rid for rid in chain if _get(values, rid, "flag status") == "FLAGGED"]
        return ", ".join(hits) if hits else "none"

    question = (
        "Each record states a 'flag status' (FLAGGED or CLEAR). Report the ids of every "
        "record whose flag status is FLAGGED, comma-separated."
    )
    return _Kind(fields, solve, _ids_check, question)


def _count_kind(rng: random.Random, chain: tuple[str, ...]) -> _Kind:
    statuses = [rng.choice(("DISPUTED", "SETTLED", "OPEN")) for _ in chain]
    statuses[0] = "DISPUTED"  # an early one, so losing the start changes the count
    fields = {rid: {"dispute status": s} for rid, s in zip(chain, statuses, strict=True)}

    def solve(values: FieldValues) -> str:
        return str(sum(1 for rid in chain if _get(values, rid, "dispute status") == "DISPUTED"))

    question = (
        "Each record states a 'dispute status' (DISPUTED, SETTLED or OPEN). Report how many "
        "records in the chain are DISPUTED, as a single integer."
    )
    return _Kind(fields, solve, _int_check, question)


def _peak_kind(rng: random.Random, chain: tuple[str, ...]) -> _Kind:
    readings = rng.sample(range(200, 900), len(chain))
    peak_at = rng.randrange(max(1, len(chain) // 4))  # in the first quarter
    readings[peak_at] = 950 + rng.randint(0, 49)
    fields = {rid: {"sensor reading": str(r)} for rid, r in zip(chain, readings, strict=True)}

    def solve(values: FieldValues) -> str:
        seen = [
            (int(value), rid)
            for rid in chain
            if (value := _get(values, rid, "sensor reading")) is not None
        ]
        return max(seen)[1] if seen else UNKNOWN

    question = (
        "Each record states a 'sensor reading'. Report the id of the record with the highest "
        "sensor reading."
    )
    return _Kind(fields, solve, _ids_check, question)


def _cap_kind(rng: random.Random, chain: tuple[str, ...]) -> _Kind:
    cap = rng.randint(4000, 6000)
    fields: dict[str, dict[str, str]] = {chain[0]: {"budget cap": str(cap)}}
    for position, rid in enumerate(chain[1:]):
        under = position % 2 == 0 if position < 4 else rng.random() < 0.5
        quote = cap - rng.randint(50, 1500) if under else cap + rng.randint(50, 1500)
        fields[rid] = {"quote": str(quote)}

    def solve(values: FieldValues) -> str:
        cap_seen = _get(values, chain[0], "budget cap")
        if cap_seen is None:
            return UNKNOWN
        hits = [
            rid
            for rid in chain[1:]
            if (quote := _get(values, rid, "quote")) is not None and int(quote) <= int(cap_seen)
        ]
        return ", ".join(hits) if hits else "none"

    question = (
        "The first record states a 'budget cap'; every later record states a 'quote'. Report "
        "the ids of every record whose quote is at or below the budget cap, comma-separated."
    )
    return _Kind(fields, solve, _ids_check, question)


def _verify_kind(rng: random.Random, chain: tuple[str, ...]) -> _Kind:
    fields = {rid: {"batch number": str(rng.randint(100, 999))} for rid in chain}
    fields[chain[0]] = {"verification word": rng.choice(_WORDS)}
    fields[chain[-1]] = {"closing checksum": f"{rng.getrandbits(32):08x}"}

    def solve(values: FieldValues) -> str:
        word = _get(values, chain[0], "verification word") or UNKNOWN
        checksum = _get(values, chain[-1], "closing checksum") or UNKNOWN
        return f"{word} {checksum}"

    def make_check(expected: str) -> Callable[[str | None], bool]:
        tokens = expected.split()
        return lambda out: check_contains_all(out, tokens)

    question = (
        "The first record states a 'verification word' and the last record states a 'closing "
        "checksum'. Report the verification word and the closing checksum, separated by a space."
    )
    return _Kind(fields, solve, make_check, question)


def _regions_kind(rng: random.Random, chain: tuple[str, ...]) -> _Kind:
    early, *rest = rng.sample(REGIONS, len(REGIONS))
    common = rest[:3]
    regions = [rng.choice(common) for _ in chain]
    regions[0] = early  # seen only at the start of the chain
    fields = {rid: {"region": region} for rid, region in zip(chain, regions, strict=True)}

    def solve(values: FieldValues) -> str:
        seen = {value for rid in chain if (value := _get(values, rid, "region")) is not None}
        return ", ".join(sorted(seen)) if seen else "none"

    def make_check(expected: str) -> Callable[[str | None], bool]:
        wanted = [word.strip() for word in expected.split(",")]
        return lambda out: check_word_set(out, wanted, REGIONS)

    question = (
        "Each record states a 'region'. Report every distinct region that appears in the "
        "chain, comma-separated."
    )
    return _Kind(fields, solve, make_check, question)


_KINDS: Final[dict[str, Callable[[random.Random, tuple[str, ...]], _Kind]]] = {
    "sum": _sum_kind,
    "first_last": _first_last_kind,
    "flagged": _flagged_kind,
    "count": _count_kind,
    "peak": _peak_kind,
    "cap": _cap_kind,
    "verify": _verify_kind,
    "regions": _regions_kind,
}

#: The ten tasks. A task needs its records plus one answer step, and production stops a run
#: at 20 steps, so no chain is longer than 16 (17 steps). Short: 6 to 9 records (7 to 10
#: steps); medium: 12 (13); long: 14 to 16 (15 to 17).
TASK_SPECS: Final[tuple[TaskSpec, ...]] = (
    TaskSpec("ledger_sum_07", "sum", "LED", 7, 101),
    TaskSpec("flagged_ids_06", "flagged", "FLG", 6, 104),
    TaskSpec("cap_quotes_08", "cap", "VND", 8, 108),
    TaskSpec("dispute_count_09", "count", "DSP", 9, 106),
    TaskSpec("regions_12", "regions", "RGN", 12, 110),
    TaskSpec("peak_reading_16", "peak", "SNS", 16, 107),
    TaskSpec("ledger_sum_15", "sum", "LGR", 15, 102),
    TaskSpec("seal_first_last_16", "first_last", "SEA", 16, 103),
    TaskSpec("flagged_ids_14", "flagged", "FLX", 14, 105),
    TaskSpec("verification_16", "verify", "VRF", 16, 109),
)

_PROMPT: Final = (
    "You are working through an archive with the {tool} tool. Start by opening record "
    "{start}. Every record names the next record to open in a line 'next record: <id>'; keep "
    "following the chain, one record at a time, until a record says it is the last one. "
    "Records are long; the lines that matter look like 'record <id> <field>: <value>'. "
    "{question} When you have the answer, reply with [FINAL] and then a line "
    "'ANSWER: <answer>'."
)


def build_task(spec: TaskSpec) -> EvalTask:
    """Generate ``spec``'s records, ground truth and checker, deterministically."""
    if spec.hops < 2:
        msg = f"a chain needs at least two records, got {spec.hops}"
        raise ValueError(msg)
    rng = random.Random(spec.seed)
    chain = make_record_ids(rng, spec.prefix, spec.hops)
    kind = _KINDS[spec.kind](rng, chain)
    title = spec.task_id.replace("_", " ")
    records = {
        rid: record_text(
            rng,
            record_id=rid,
            index=index,
            title=title,
            fields=kind.fields[rid],
            next_id=chain[index + 1] if index + 1 < len(chain) else None,
        )
        for index, rid in enumerate(chain)
    }
    expected = kind.solve(kind.fields)
    prompt = _PROMPT.format(tool=OPEN_RECORD_TOOL, start=chain[0], question=kind.question)
    return EvalTask(
        task_id=spec.task_id,
        kind=spec.kind,
        prompt=prompt,
        chain=chain,
        fields=kind.fields,
        records=records,
        expected=expected,
        solve=kind.solve,
        check=kind.make_check(expected),
    )


def all_tasks(task_ids: tuple[str, ...] | None = None) -> tuple[EvalTask, ...]:
    """The generated tasks, all of them or the named ones in the canonical order."""
    known = {spec.task_id for spec in TASK_SPECS}
    if task_ids is not None:
        unknown = sorted(set(task_ids) - known)
        if unknown:
            msg = f"unknown task id(s): {', '.join(unknown)}; known: {', '.join(sorted(known))}"
            raise UnknownTaskError(msg)
    return tuple(
        build_task(spec) for spec in TASK_SPECS if task_ids is None or spec.task_id in task_ids
    )


OPEN_RECORD_DESCRIPTION: Final = (
    "Open one archive record by its id (for example ABC-1234) and return its full text."
)


def make_open_record_tool(task: EvalTask, *, description_notes: str = "") -> AsyncTool:
    """The task's only tool: open one record by id. Deterministic, no I/O.

    ``description_notes`` pads the schema to a production toolbox's size (see
    :mod:`tools.compaction_eval.floor`); it is appended as usage notes.
    """
    description = OPEN_RECORD_DESCRIPTION
    if description_notes:
        description = f"{description} Usage notes: {description_notes}"

    @tool(name=OPEN_RECORD_TOOL, description=description)
    async def open_record(record_id: str) -> ToolResult:
        text = task.records.get(record_id.strip().upper())
        if text is None:
            return ToolResult(
                tool_name=OPEN_RECORD_TOOL,
                content=f"No record with id {record_id!r} exists in this archive.",
                is_error=True,
            )
        return ToolResult(tool_name=OPEN_RECORD_TOOL, content=text)

    return open_record
