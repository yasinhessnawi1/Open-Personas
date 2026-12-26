"""How many old memories a message brings with the cache-friendly prompt, and how long they are.

A memory is a whole question with its whole answer. The question says what it is about and is
short; the answer can be pages. What is brought into a chat stays there and is paid for with
every message.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from typing import TYPE_CHECKING

from persona.skills import count_tokens

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["ANSWER_TOKENS", "CUT_MARK", "NEW_MEMORIES", "QUESTION_TOKENS", "short_memory"]

#: How many new memories a message brings while others stand in the chat: the best ones of the
#: usual search. The first message, and the first after a summary step, bring all it found.
NEW_MEMORIES = 1

#: The most tokens of the question, and of the answer or of a text without a speaker. A usual
#: answer stays whole: cut at 100 to 250 tokens, the end that a question asks for is often gone.
QUESTION_TOKENS = 300
ANSWER_TOKENS = 600

#: No cut is looked for behind this many characters: a whole pasted file would take a second.
_MOST_CHARACTERS = 20_000

#: Stands where the rest was left out. The notice of the layout explains it.
CUT_MARK = "[...]"

_USER, _ANSWER = "USER: ", "\nASSISTANT: "
# Latin, Arabic, Urdu and Hindi marks end a sentence before a space; Chinese and Japanese ones
# (the ideographic and the full-width marks) need none. Closing quotes belong to the sentence.
_SENTENCE_END = re.compile(
    r"[.!?\u061f\u06d4\u0964\u0965][\"')\]\u2019\u201d]*(?=\s)"
    r"|[\u3002\uff01\uff1f\uff61][\"')\u2019\u201d\u300d\u300f\uff09]*"
    r"|(?=\n)"
)
_JOINER = "\u200d"
_VIRAMA = 9  # the combining class of the sign that joins two consonants, as in Hindi


def short_memory(text: str) -> str:
    """``text`` of a memory, with what is too long cut at the end of a sentence."""
    if not text.startswith(_USER) or _ANSWER not in text:
        return _cut(text, ANSWER_TOKENS)
    question, _, answer = text.partition(_ANSWER)
    return f"{_cut(question, QUESTION_TOKENS)}{_ANSWER}{_cut(answer, ANSWER_TOKENS)}"


def _cut(text: str, limit: int) -> str:
    """``text`` in ``limit`` tokens, cut at the best place that keeps at least half of them."""
    if count_tokens(text) <= limit:
        return text
    text = text[:_MOST_CHARACTERS]
    kept = ""
    for places in (_sentence_ends, _word_ends, _character_ends):
        kept = _longest(text, places(text), limit)
        if count_tokens(kept) >= limit // 2:
            break
    return f"{kept.rstrip()} {CUT_MARK}"


def _longest(text: str, ends: Sequence[int], limit: int) -> str:
    """The longest start of ``text`` up to one of ``ends`` that fits; empty when none does."""
    fit = bisect_right(ends, limit, key=lambda end: count_tokens(text[:end]))
    return text[: ends[fit - 1]] if fit else ""


def _sentence_ends(text: str) -> list[int]:
    return [m.end() for m in _SENTENCE_END.finditer(text)]


def _word_ends(text: str) -> list[int]:
    return [m.start() for m in re.finditer(r"\s+", text)]


def _character_ends(text: str) -> list[int]:
    """Every place between two characters as a reader sees them."""
    flags = 0  # how many halves of flags stand right before the place
    ends = []
    for i in range(1, len(text)):
        before, after = text[i - 1], text[i]
        flags = flags + 1 if _is_flag_half(before) else 0
        joined = before == _JOINER or unicodedata.combining(before) == _VIRAMA
        if not (joined or _belongs_to_the_last(after) or (flags % 2 and _is_flag_half(after))):
            ends.append(i)
    return ends


def _belongs_to_the_last(char: str) -> bool:
    """Whether ``char`` is an accent, a vowel sign, a joiner, a skin tone or half a surrogate."""
    return (
        unicodedata.category(char) in {"Mn", "Mc", "Me", "Cs"}
        or char == _JOINER
        or "\U0001f3fb" <= char <= "\U0001f3ff"
    )


def _is_flag_half(char: str) -> bool:
    return "\U0001f1e6" <= char <= "\U0001f1ff"
