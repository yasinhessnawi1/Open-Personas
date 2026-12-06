"""Automatic answer checks for the compaction eval tasks.

A run's output is free text from a model. The task prompt asks for a final line
``ANSWER: <answer>``; every checker reads the text after the LAST ``ANSWER:`` marker
(case-insensitive) and falls back to the whole output when the marker is missing, so a
model that forgot the format can still be scored on what it said.

Checks are strict on content and lenient on formatting: an integer may carry thousands
separators, ids may be listed in any order or separator, and words match case-insensitively
on word boundaries. A set answer must be exactly the expected set: a missing member and an
extra one both fail.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "RECORD_ID_PATTERN",
    "SEAL_CODE_PATTERN",
    "answer_section",
    "check_contains_all",
    "check_int",
    "check_pattern_set",
    "check_word_set",
    "has_answer_marker",
]

#: Every fixture record id: three capitals, a dash, four digits (``LED-4821``).
RECORD_ID_PATTERN: Final[str] = r"\b[A-Z]{3}-\d{4}\b"
#: A seal code: two capitals, two digits, two capitals (``QX47LM``).
SEAL_CODE_PATTERN: Final[str] = r"\b[A-Z]{2}\d{2}[A-Z]{2}\b"

_ANSWER_MARKER: Final = re.compile(r"answer\s*:", re.IGNORECASE)
_INTEGER: Final = re.compile(r"-?\d[\d,]*")


def has_answer_marker(output: str | None) -> bool:
    """Whether the output carries the ``ANSWER:`` line the task asked for.

    A run's success requires it: the fallback to the whole output exists so the checkers
    stay usable on free text, not so an unformatted reply can pass.
    """
    return bool(output) and _ANSWER_MARKER.search(output or "") is not None


def answer_section(output: str | None) -> str:
    """The text after the last ``ANSWER:`` marker, or the whole output without one."""
    if not output:
        return ""
    matches = list(_ANSWER_MARKER.finditer(output))
    if not matches:
        return output
    return output[matches[-1].end() :]


def check_int(output: str | None, expected: int) -> bool:
    """True when the first integer of the answer section equals ``expected``."""
    match = _INTEGER.search(answer_section(output))
    if match is None:
        return False
    digits = match.group(0).replace(",", "")
    try:
        return int(digits) == expected
    except ValueError:
        return False


def check_pattern_set(output: str | None, expected: Iterable[str], pattern: str) -> bool:
    """True when the tokens matching ``pattern`` in the answer are exactly ``expected``."""
    found = set(re.findall(pattern, answer_section(output)))
    return found == set(expected)


def check_word_set(output: str | None, expected: Iterable[str], candidates: Iterable[str]) -> bool:
    """True when the candidate words named in the answer are exactly ``expected``.

    ``candidates`` is the closed vocabulary the task draws from; naming a candidate the
    chain never mentioned is an extra member and fails, as it should.
    """
    section = answer_section(output).lower()
    named = {word for word in candidates if re.search(rf"\b{re.escape(word.lower())}\b", section)}
    return named == set(expected)


def check_contains_all(output: str | None, tokens: Iterable[str]) -> bool:
    """True when every token appears in the answer section (case-insensitive, whole word)."""
    section = answer_section(output).lower()
    return all(re.search(rf"\b{re.escape(token.lower())}\b", section) for token in tokens)
