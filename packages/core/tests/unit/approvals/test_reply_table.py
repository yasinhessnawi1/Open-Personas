"""What a reply to an approval question comes to, reply by reply (R9-405).

Approving needs certainty: a plain yes and nothing else. All that is not plain asks again.
"""

from __future__ import annotations

import asyncio
import itertools
import time

import pytest
from persona.approvals import (
    DecisionType,
    InterpretedIntent,
    LexiconReplyInterpreter,
    is_decision_cue,
    resolve_reply,
)
from persona.approvals.interpret import APPROVING_REPLIES

_NAME = "Astrid Berg"
_READS = {
    DecisionType.APPROVE: "approve",
    DecisionType.DENY: "refuse",
    DecisionType.CLARIFY: "ask",
}


def _outcome(reply: str, *, name: str = _NAME, asked_before: int = 0) -> str:
    """As the resolver reads it, whether or not the reply is taken for an answer."""
    raw = asyncio.run(LexiconReplyInterpreter(name=name).interpret(reply))
    resolved = resolve_reply(raw, original_arguments={}, clarifications_used=asked_before)
    return _READS[resolved.outcome]


def _reads(reply: str, *, name: str = _NAME) -> str:
    if not is_decision_cue(reply, name=name):
        return "ordinary message"
    return _outcome(reply, name=name)


#: The whole list. A phrase that is added has to be added here too, on purpose.
_PHRASES = {
    "yes",
    "yes please",
    "yes do it",
    "yes go ahead",
    "yes of course",
    "go ahead",
    "do it",
    "approve",
    "approved",
    "ja",
    "ja takk",
    "ja gjerne",
    "ja gjør det",
    "ja godkjent",
    "godkjent",
    "godkjenn",
}
_REFUSES = [
    "no",
    "No.",
    "no thanks",
    "nope",
    "skip it",
    "no, leave it",
    "don't",
    "no \U0001f44e",
    "nei",
    "nei takk",
    "ikke gjør det",
    "nei, ikke gjør det",
    "avbryt",
    "Astrid, nei",
]
_ASKS = [
    # a yes that is not one of the phrases
    "ok",
    "Okay.",
    "ok thanks",
    "ok, thank you",
    "sure",
    "sure, sounds good",
    "yep",
    "y",
    "greit",
    "send it",
    "kjør",
    "ok, gjør det",
    "ok, det er greit",
    "ok, da gjør jeg det",
    "Bare det er greit",
    "Ja, bare det er klart",
    "ok, er det greit",
    "ok, is that good",
    "is that ok",
    # a second line, whatever it says
    "Yes\nRegards,\nKari\nNo, on second thought, no",
    "Ja\nMvh Kari\nNei, forresten, la det være",
    "Yes\nBest regards,\nKari\nP.S. only if it costs less than 500 kr",
    "Ja\nHilsen Kari, hvis prisen er under 500",
    "Yes\ncheers\nafter Friday",
    "Yes\nCheers\nAfter Friday",
    "Yes\n\nBest regards,\nBob",
    "Ja\nMvh Kari",
    "Ja\nMvh\nHalv Pris",
    "Ja\nMvh\nKun Hvis Billig",
    "Yes\nkari@ny.no",
    "Ja\n99 99 99 99",
    "Ja\nwww.annethotell.no",
    "Yes\nSent from my iPhone",
    "Yes\nSent from my iPhone after Friday",
    "Ja\nKari",
    "Ja\n\nmen endre beløpet\nMvh Kari",
    "Yes\nyes",
    # a condition or a time
    "yes, tomorrow",
    "yes, not yet",
    "yes but change the date",
    "ok for now",
    "ok if cheap",
    "yes, after lunch",
    "yes, 500",
    "ja, i morgen",
    "ja, men ikke nå",
    "ja, vent",
    "ja, hvis billig",
    # a yes and a no
    "OK, don't do it",
    "OK, don\u2019t do it",
    "ok, no",
    "ok, do not",
    "don\u2019t send it",
    "yes no",
    "ja, nei",
    "yeah, nah",
    "no, wait",
    "nei, vent",
    "Nei\n\nHilsen Kari",
    # signs
    "yes :(",
    "yes :)",
    "yes \U0001f44d",
    "yes \U0001f44e",
    "ja \U0001f621",
    "yes/no",
    "~~yes~~",
    "yes; go",
    "(yes)",
    # the name behind it, the first name only, or without a comma
    "yes, Astrid Berg",
    "Astrid, yes",
    "Astrid Berg yes",
]
_ORDINARY = [
    "yes?",
    "ok?",
    "er det greit?",
    "Yes, and what is the weather?",
    "What do you want to write to him?",
    "Hva vil du skrive?",
    "thanks",
    "takk",
    "",
    "   ",
    "\U0001f44d",
    "later",
    "fine",
    "send me the draft first",
    "cancel my meeting tomorrow",
    "send it to Kari instead of her brother, he is away until Monday?",
    "ok so I was thinking about my trip to Rome",
    "Astrid, what is the weather",
    "Jeg vil heller snakke om middag",
    "I don't know yet",
]
#: Where a second person could find a yes that means something else.
_EXTRAS = [
    "banana",
    "500",
    "Kari",
    "ok",
    "thanks",
    "if",
    "hvis",
    "not",
    "no",
    "ikke",
    "bare",
    "later",
    "?",
    ":(",
    "\U0001f44d",
    "\U0001f44e",
    "After Friday",
    "kari@ny.no",
    "99 99 99 99",
    "Mvh Kari",
]


def test_the_phrases_that_approve_are_exactly_these() -> None:
    assert _PHRASES == APPROVING_REPLIES
    for phrase in _PHRASES:
        for written in (phrase, phrase.upper(), f" {phrase}! ", phrase.replace(" ", ", ") + "."):
            assert _reads(written) == "approve", written
            assert _reads(f"{_NAME}, {written}") == "approve", written


def test_of_all_short_replies_only_the_phrases_approve() -> None:
    """Every reply of up to three words, out of all words of the phrases and the known others."""
    words = {word for phrase in _PHRASES for word in phrase.split()}
    words |= {"ok", "sure", "send", "not", "no", "ikke", "nei", "later", "thanks", "that", "if"}
    replies = (
        " ".join(chosen) for size in (1, 2, 3) for chosen in itertools.product(words, repeat=size)
    )
    interpreter = LexiconReplyInterpreter(name=_NAME)

    async def _approving() -> set[str]:
        return {
            reply
            for reply in replies
            if (await interpreter.interpret(reply)).intent is InterpretedIntent.APPROVE
        }

    assert asyncio.run(_approving()) == _PHRASES


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        *((reply, "refuse") for reply in _REFUSES),
        *((reply, "ask") for reply in _ASKS),
        *((reply, "ordinary message") for reply in _ORDINARY),
    ],
)
def test_what_a_reply_comes_to(reply: str, expected: str) -> None:
    assert _reads(reply) == expected
    for asked_before in (0, 1):
        assert _outcome(reply, asked_before=asked_before) != "approve"


@pytest.mark.parametrize("extra", _EXTRAS)
def test_a_phrase_with_anything_more_never_approves(extra: str) -> None:
    for phrase in _PHRASES:
        for changed in (
            f"{phrase} {extra}",
            f"{extra} {phrase}",
            f"{extra}, {phrase}",
            f"{phrase}\n{extra}",
            f"{extra}\n{phrase}",
            f"{_NAME}, {phrase} {extra}",
        ):
            for asked_before in (0, 1):
                assert _outcome(changed, asked_before=asked_before) != "approve", changed


@pytest.mark.parametrize(
    "reply", ["OK, don't do it", "OK, don\u2019t do it", "ok, no", "ok, do not", "ja, nei"]
)
def test_a_yes_that_holds_a_refusal_counts_toward_the_refusal(reply: str) -> None:
    assert _outcome(reply, asked_before=0) == "ask"
    assert _outcome(reply, asked_before=1) == "refuse"


@pytest.mark.parametrize("reply", ["yes, tomorrow", "ja, i morgen", "ok for now", "yes, not yet"])
def test_a_yes_that_is_unclear_twice_is_no_refusal(reply: str) -> None:
    assert _outcome(reply, asked_before=1) == "ask"


@pytest.mark.parametrize(
    ("name", "reply", "expected"),
    [
        ("Not A Lawyer", "Not ok", "ask"),
        ("Not A Lawyer", "Not yes", "ask"),
        ("Not", "Not, yes", "ask"),
        ("Not A Lawyer", "Not A Lawyer, yes", "approve"),
        ("Later Coach", "ok later", "ask"),
        ("Later", "Later, yes", "ask"),
        ("Later Coach", "Later ok", "ask"),
        ("Will Smith", "Will send it", "ask"),
        ("No Name", "No, send it", "ask"),
        ("Maybe", "Maybe, ok", "ask"),
        ("Hvis Kari", "hvis ja", "ask"),
        ("Dr. Hansen", "Dr. Hansen, yes", "approve"),
        ("", "yes", "approve"),
    ],
)
def test_a_name_with_a_meaning_is_not_taken_for_the_persona(
    name: str, reply: str, expected: str
) -> None:
    assert _reads(reply, name=name) == expected


@pytest.mark.parametrize(
    "shape", ["-", "--\n", "yes\n--\n", "yes\nmvh ", "\n", "Astrid ", "hilsen ", "+47 ", "a."]
)
def test_a_long_reply_is_read_in_no_time(shape: str) -> None:
    began = time.perf_counter()
    for reply in (shape * 20_000, "yes\n" + shape * 20_000):
        is_decision_cue(reply, name=_NAME)
        _outcome(reply)
    assert time.perf_counter() - began < 4
