"""What a reply to an approval question comes to, reply by reply (R9-405).

Approving needs certainty: a plain yes and nothing else. All that is not plain asks again.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from persona.approvals import (
    DecisionType,
    LexiconReplyInterpreter,
    is_decision_cue,
    resolve_reply,
)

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


_APPROVES = [
    "yes",
    "Yes!",
    "y",
    "ok",
    "Okay.",
    "yep",
    "sure",
    "go ahead",
    "Yes, go ahead!",
    "yes please",
    "ok thanks",
    "ok, thank you",
    "send it",
    "do it",
    "approve",
    "confirmed",
    "yes, of course",
    "yes \U0001f44d",
    "Yes \U0001f44d\U0001f3fd",
    "ja",
    "Ja!",
    "ja takk",
    "ja, gjør det",
    "ja gjerne",
    "greit",
    "godkjent",
    "kjør",
    "ok, gjør det",
    "Astrid, yes",
    "Astrid Berg, ja",
    "astrid yes",
    "Hei Astrid, ja",
    "Yes\nSent from my iPhone",
    "Yes\n-- \nBob Smith\n+47 123 45 678",
    "Yes\n\nBest regards,\nBob",
    "Ja\n\nMvh\nKari Nordmann\nwww.firma.no",
    "Ja\n\nMed vennlig hilsen\nKari Nordmann\ntlf: 922 33 444\nkari@firma.no",
    "Ja\nMvh Kari",
]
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
    "Nei\n\nHilsen Kari",
]
_ASKS = [
    # under a sign-off
    "Yes\nRegards,\nKari\nNo, on second thought, no",
    "Ja\nMvh Kari\nNei, forresten, la det være",
    "Yes\nBest regards,\nKari\nP.S. only if it costs less than 500 kr",
    "Ja\nHilsen Kari, hvis prisen er under 500",
    "Yes\ncheers\nafter Friday",
    "Yes\nCheers\nAfter Friday",
    "Yes\nRegards\nKari\nTomorrow",
    "Yes\nRegards\nKari\nBob",
    "Yes\nRegards\nKari\n31.12.2026",
    "Yes\nRegards\nKari\n2026-12-31",
    "Yes\nRegards\nKari\n500",
    "Ja\nMvh Kari\nPS: beløpet skal være 200",
    "Ja\nMvh\nKun Hvis Billig",
    "Ja\n\nmen endre beløpet\nMvh Kari",
    "Ja\nKari",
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
    "Ja, bare det er klart",
    "Bare det er greit",
    "ok, da gjør jeg det",
    "ok, det er greit",
    "sure, sounds good",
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
    # signs that can turn a yes
    "yes \U0001f44e",
    "Yes\U0001f44e\U0001f3fd",
    "yes \U0001f644",
    "ja \U0001f621",
    "yes/no",
    "~~yes~~",
    "yes, Astrid",
]
_ORDINARY = [
    "ok, er det greit",
    "ok, is that good",
    "ok, is it done",
    "is that ok",
    "er det greit",
    "ok do you",
    "yes?",
    "Yes, and what is the weather?",
    "What do you want to write to him?",
    "Hva vil du skrive?",
    "thanks",
    "takk",
    "",
    "\U0001f44d",
    "later",
    "send me the draft first",
    "cancel my meeting tomorrow",
    "send it to Astrid",
    "Yes\nSent from my iPhone after Friday",
    "ok so I was thinking about my trip to Rome",
    "Astrid, what is the weather",
    "Jeg vil heller snakke om middag",
    "I don't know yet",
]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        *((reply, "approve") for reply in _APPROVES),
        *((reply, "refuse") for reply in _REFUSES),
        *((reply, "ask") for reply in _ASKS),
        *((reply, "ordinary message") for reply in _ORDINARY),
    ],
)
def test_what_a_reply_comes_to(reply: str, expected: str) -> None:
    assert _reads(reply) == expected


@pytest.mark.parametrize("asked_before", [0, 1])
@pytest.mark.parametrize("reply", [*_REFUSES, *_ASKS, *_ORDINARY])
def test_only_a_plain_yes_ever_approves(reply: str, asked_before: int) -> None:
    assert _outcome(reply, asked_before=asked_before) != "approve"


@pytest.mark.parametrize(
    "extra",
    [
        "banana",
        "500",
        "Kari",
        "if",
        "hvis",
        "unless",
        "not",
        "no",
        "ikke",
        "bare",
        "maybe",
        "Friday",
        "etter",
        "?",
        "\U0001f44e",
        "after Friday",
        "After Friday",
        "only if it is cheap",
        "Bare hvis det er billig",
        "No, on second thought, no",
        "31.12.2026",
    ],
)
@pytest.mark.parametrize("reply", _APPROVES)
def test_a_yes_with_anything_unknown_in_it_never_approves(reply: str, extra: str) -> None:
    answer, _, below = reply.partition("\n")
    # In the last line of a signature these two are more of the name or of the phone number.
    signed_more = below and extra in ("Kari", "500")
    for changed in (
        f"{extra}: {reply}" if signed_more else f"{reply} {extra}",
        f"{extra} {reply}",
        f"{answer} {extra}\n{below}",
        f"{answer}, {extra}\n{below}",
        f"{answer}\n{extra}\n{below}",
        f"{extra}\n{reply}",
        f"{reply}\n{extra}",
        f"{reply}\n\n{extra}\n",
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
        ("Not A Lawyer", "Not A Lawyer, ok", "approve"),
        ("Later Coach", "ok later", "ask"),
        ("Later Coach", "Later, ok", "ask"),
        ("Later Coach", "Later ok", "ask"),
        ("Will Smith", "Will send it", "ordinary message"),
        ("No Name", "No, send it", "ask"),
        ("Maybe", "Maybe, ok", "ask"),
        ("Hvis Kari", "hvis ok", "ordinary message"),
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
