"""R4 T3 + R9-020: unit tests for conversation-title sanitisation.

Root cause of the reported bug: the titling PROMPT was never stored; a
small/background-tier model echoed its own instruction (or leaked reasoning
about it) into ``message.content`` and that echo was stored verbatim as the
title. ``sanitize_title_candidate`` is the guard the ``title_refresh`` job
applies before it writes: ``None`` means a bad generation, and the job keeps
the existing title. (R9-317 removed the instant first-turn title and, with it,
the first-words fallback only that path used.)
"""

from __future__ import annotations

from persona_api.services.chat_service import sanitize_title_candidate

# The exact class of string the bug produced: the titling instruction echoed
# back (or reasoned about) instead of an actual title.
_INSTRUCTION_ECHO = (
    "We need to output a title of at most 5 words, no quotes, no punctuation, no prose"
)


def test_candidate_clean_title_is_returned() -> None:
    assert sanitize_title_candidate("Norwegian tenancy question") == "Norwegian tenancy question"


def test_candidate_rejects_instruction_echo_with_none() -> None:
    assert sanitize_title_candidate(_INSTRUCTION_ECHO) is None


def test_candidate_rejects_empty_and_whitespace_with_none() -> None:
    assert sanitize_title_candidate("") is None
    assert sanitize_title_candidate("   \n  ") is None


def test_candidate_rejects_punctuation_only_with_none() -> None:
    assert sanitize_title_candidate('"..."') is None
    assert sanitize_title_candidate("?!.") is None


def test_candidate_strips_quotes_punctuation_and_caps_words() -> None:
    assert sanitize_title_candidate('"Lease question."') == "Lease question"
    assert (
        sanitize_title_candidate("one two three four five six seven eight nine ten")
        == "one two three four five six seven eight"
    )


def test_candidate_takes_only_the_first_non_empty_line() -> None:
    assert (
        sanitize_title_candidate("\n\nBudget planning\nplus some trailing reasoning prose")
        == "Budget planning"
    )
