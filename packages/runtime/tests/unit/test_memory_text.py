"""Where a long memory is cut, in the scripts people write in."""

from __future__ import annotations

import re
import unicodedata

import pytest
from persona.skills import count_tokens
from persona_runtime.memory_text import ANSWER_TOKENS, CUT_MARK, short_memory

_LONG = {
    "hindi": "\u092f\u0939 \u090f\u0915 \u0935\u093e\u0915\u094d\u092f \u0939\u0948\u0964 ",
    "urdu": "\u06cc\u06c1 \u0627\u06cc\u06a9 \u062c\u0645\u0644\u06c1 \u06c1\u06d2\u06d4 ",
    "arabic": "\u0647\u0644 \u0647\u0630\u0627 \u0633\u0624\u0627\u0644\u061f ",
    "chinese": "\u8fd9\u662f\u4e00\u4e2a\u53e5\u5b50\u3002",
    "chinese, loud": "\u8fd9\u662f\u4e00\u4e2a\u53e5\u5b50\uff01",
    "japanese": "\u3053\u308c\u306f\u6587\u3067\u3059\u304b\uff1f",
    "english": "This is a sentence. ",
}


def _kept(answer: str) -> str:
    """What is left of ``answer``, without the mark."""
    assert count_tokens(answer) > ANSWER_TOKENS
    text = short_memory(f"USER: Q\nASSISTANT: {answer}").partition("ASSISTANT: ")[2]
    assert text.endswith(f" {CUT_MARK}")
    kept = text.removesuffix(f" {CUT_MARK}")
    assert answer.startswith(kept)
    assert ANSWER_TOKENS // 2 <= count_tokens(kept) <= ANSWER_TOKENS
    return kept


@pytest.mark.parametrize("script", _LONG)
def test_the_cut_is_after_a_sentence_in_every_script(script: str) -> None:
    sentence = _LONG[script]
    kept = _kept(sentence * 900)
    assert kept.endswith(sentence.rstrip()[-1])
    assert count_tokens(kept) > ANSWER_TOKENS * 0.9


@pytest.mark.parametrize("script", _LONG)
def test_an_early_sentence_end_does_not_leave_only_the_opening(script: str) -> None:
    sentence = _LONG[script]
    body = sentence.rstrip()[:-1] + (" " if sentence.endswith(" ") else "")
    kept = _kept(sentence + body * 900)
    if sentence.endswith(" "):
        assert (sentence + body * 900)[len(kept)] == " ", "between words"


def test_a_table_on_one_line_is_cut_between_its_cells() -> None:
    assert _kept("Sure. " + "| name | 12 " * 900).endswith(("|", "name", "12"))


def test_a_few_words_before_a_text_without_spaces_do_not_stand_alone() -> None:
    _kept("Look here: " + "x" * 9000)


@pytest.mark.parametrize(
    "unit",
    [
        "e\u0301",
        "\u0915\u094d\u0937\u093f",
        "\U0001f469\u200d\U0001f4bb",
        "\U0001f44d\U0001f3fd",
        "\u2764\ufe0f",
        "\U0001f1f3\U0001f1f4",
    ],
    ids=["accent", "conjunct", "joined emoji", "skin tone", "variation", "flag"],
)
def test_a_text_without_spaces_is_never_cut_inside_a_character(unit: str) -> None:
    for lead in ("", "a", "ab", "abc"):
        kept = _kept(lead + unit * 3000)
        assert (len(kept) - len(lead)) % len(unit) == 0
        assert unicodedata.category(unit[0])[0] != "M"


def test_a_place_is_looked_for_near_the_start_only(monkeypatch: pytest.MonkeyPatch) -> None:
    longest = 0

    def _counted(text: str) -> list[int]:
        nonlocal longest
        longest = max(longest, len(text))
        return [m.start() for m in re.finditer(" ", text)]

    monkeypatch.setattr("persona_runtime.memory_text._sentence_ends", _counted)
    short = short_memory("word " * 40_000)
    assert longest <= 20_000
    assert ANSWER_TOKENS // 2 <= count_tokens(short) <= ANSWER_TOKENS + 5
