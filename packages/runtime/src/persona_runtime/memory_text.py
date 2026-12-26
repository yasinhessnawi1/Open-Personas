"""How many old memories a message brings with the cache-friendly prompt, and how long they are.

A memory is a whole question with its whole answer. The question says what it is about and is
short; the answer can be pages. What is brought into a chat stays there and is paid for with
every message.
"""

from __future__ import annotations

import re

from persona.skills import count_tokens

__all__ = ["ANSWER_TOKENS", "CUT_MARK", "NEW_MEMORIES", "QUESTION_TOKENS", "short_memory"]

#: How many new memories a message brings while others stand in the chat: the best ones of the
#: usual search. The first message, and the first after a summary step, bring all it found.
NEW_MEMORIES = 1

#: The most tokens of the question, and of the answer or of a text without a speaker. A usual
#: answer stays whole: cut at 100 to 250 tokens, the end that a question asks for is often gone.
QUESTION_TOKENS = 300
ANSWER_TOKENS = 600

#: Stands where the rest was left out. The notice of the layout explains it.
CUT_MARK = "[...]"

_USER, _ANSWER = "USER: ", "\nASSISTANT: "
_SENTENCE_END = re.compile(r"(?<=[.!?\u3002])\s+|\n+")


def short_memory(text: str) -> str:
    """``text`` of a memory, with what is too long cut at the end of a sentence."""
    if not text.startswith(_USER) or _ANSWER not in text:
        return _cut(text, ANSWER_TOKENS)
    question, _, answer = text.partition(_ANSWER)
    return f"{_cut(question, QUESTION_TOKENS)}{_ANSWER}{_cut(answer, ANSWER_TOKENS)}"


def _cut(text: str, limit: int) -> str:
    if count_tokens(text) <= limit:
        return text
    ends = [m.start() for m in _SENTENCE_END.finditer(text)]
    # One sentence that is too long is cut between words, and one word anywhere.
    ends = ends if ends and _fits(text, ends[0], limit) else []
    ends = ends or [m.start() for m in re.finditer(r"\s+", text)]
    if not ends or not _fits(text, ends[0], limit):
        ends = list(range(1, len(text)))
    low, high = 0, len(ends) - 1
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if _fits(text, ends[middle], limit) else (low, middle - 1)
    return f"{text[: ends[low]].rstrip()} {CUT_MARK}"


def _fits(text: str, end: int, limit: int) -> bool:
    return count_tokens(text[:end]) <= limit
