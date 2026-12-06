"""Deterministic archive records: the large tool results the eval tasks read.

Each record is about 4,000 characters, the size the PR #55 review simulated a long run
with. The lines a task needs (``record <id> <field>: <value>`` and ``next record: <id>``)
sit in the MIDDLE of the record, after roughly 1,400 characters of filler: the pruner keeps
only a 400-character head of an old tool result, so a field there survives neither
pruning nor a careless summary, exactly like a detail deep inside a fetched web page.

Everything is generated from a seeded :class:`random.Random`, so the same seed always
yields byte-identical records. The filler vocabulary is chosen so it never produces a
token any checker looks for (record ids, seal codes, region names, verification words).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    import random
    from collections.abc import Mapping

__all__ = [
    "FACT_PATTERN",
    "NEXT_PATTERN",
    "RECORD_HEADER_PATTERN",
    "make_record_ids",
    "record_text",
]

#: A field line, as the fake model and the fake summariser read it.
FACT_PATTERN: Final = re.compile(r"record ([A-Z]{3}-\d{4}) ([a-z][a-z ]*[a-z]): (\S+)")
#: The pointer to the next record; ``none`` ends the chain.
NEXT_PATTERN: Final = re.compile(r"next record: ([A-Z]{3}-\d{4}|none)")
#: A record's first line.
RECORD_HEADER_PATTERN: Final = re.compile(r"RECORD ([A-Z]{3}-\d{4})")

_FILLER_BEFORE_CHARS: Final = 1400
_FILLER_AFTER_CHARS: Final = 2400

_SUBJECTS: Final = (
    "the clerk",
    "a reviewer",
    "the archive team",
    "an auditor",
    "the night shift",
    "a courier",
    "the regional office",
    "a temporary assistant",
)
_VERBS: Final = (
    "noted",
    "re-filed",
    "cross-checked",
    "photocopied",
    "annotated",
    "set aside",
    "catalogued",
    "misplaced and then recovered",
)
_OBJECTS: Final = (
    "the shipping manifest",
    "a water-damaged folder",
    "the quarterly binder",
    "two loose receipts",
    "the index cards",
    "a stapled memo",
    "the overflow box",
    "a faded carbon copy",
)
_TAILS: Final = (
    "before lunch",
    "after the fire drill",
    "with a pencil mark in the margin",
    "on shelf {n}",
    "under reference number {n}",
    "at desk {n}",
    "while the scanner was out of service",
    "and logged {n} pages in the day book",
)


def _sentence(rng: random.Random) -> str:
    tail = rng.choice(_TAILS).format(n=rng.randint(10, 9999))
    text = f"{rng.choice(_SUBJECTS)} {rng.choice(_VERBS)} {rng.choice(_OBJECTS)} {tail}."
    return text[0].upper() + text[1:]


def _filler(rng: random.Random, target_chars: int) -> str:
    """Paragraphs of archive small talk, at least ``target_chars`` long."""
    paragraphs: list[str] = []
    length = 0
    while length < target_chars:
        paragraph = " ".join(_sentence(rng) for _ in range(5))
        paragraphs.append(paragraph)
        length += len(paragraph) + 2
    return "\n\n".join(paragraphs)


def make_record_ids(rng: random.Random, prefix: str, count: int) -> tuple[str, ...]:
    """``count`` distinct record ids with ``prefix`` (three capitals), in chain order."""
    if not re.fullmatch(r"[A-Z]{3}", prefix):
        msg = f"a record prefix is three capitals, got {prefix!r}"
        raise ValueError(msg)
    numbers = rng.sample(range(1000, 10000), count)
    return tuple(f"{prefix}-{number}" for number in numbers)


def record_text(
    rng: random.Random,
    *,
    record_id: str,
    index: int,
    title: str,
    fields: Mapping[str, str],
    next_id: str | None,
) -> str:
    """One record: header, filler, the field block, more filler."""
    lines = [f"record {record_id} {label}: {value}" for label, value in fields.items()]
    pointer = (
        f"next record: {next_id}"
        if next_id is not None
        else "next record: none (this is the last record in the chain)"
    )
    block = "\n".join(["--- record fields ---", *lines, pointer, "---"])
    return "\n\n".join(
        [
            f"RECORD {record_id}\nArchive: {title}, item {index + 1}",
            _filler(rng, _FILLER_BEFORE_CHARS),
            block,
            _filler(rng, _FILLER_AFTER_CHARS),
        ]
    )
