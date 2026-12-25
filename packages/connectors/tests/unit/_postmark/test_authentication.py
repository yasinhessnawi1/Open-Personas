"""Sender authenticity: B2, the second layer (Spec C5, D-C5-5, R9-072, R9-411).

B2 decides whether a B1-authenticated inbound email's ``From`` is genuine, from ONE line: the
``X-Spam-Tests`` line that Postmark itself wrote, and in it SpamAssassin's ``DKIM_VALID_AU``
(a valid DKIM signature aligned with the ``From:`` domain). SPF alone (``SPF_PASS`` /
``Received-SPF``) is deliberately never sufficient, because it authenticates the envelope
sender, not ``From:``.

**The B1→B2 trust chain:** B2 trusts that line ONLY because B1 already proved the payload is
genuinely Postmark's. The order is asserted via the negative here: a payload with a passing
line is STILL rejected when B1 fails, and the line is never even read.
"""

from __future__ import annotations

import base64

import pytest
from persona_connectors._postmark.authentication import (
    SpamTests,
    parse_received_spf_verdict,
    parse_spam_test_tokens,
    read_spam_tests,
    sender_is_authentic,
)
from persona_connectors._postmark.webhook import PostmarkWebhookAuth, guard_inbound
from pydantic import SecretStr

# Postmark's OWN documented example X-Spam-Tests value (postmarkapp.com/developer/user-guide/
# inbound/parse-an-email): DKIM signed, valid, AND aligned.
_ALIGNED = "DKIM_SIGNED,DKIM_VALID,DKIM_VALID_AU,SPF_PASS"
# Valid + signed DKIM, but NOT aligned with From: (no _AU).
_UNALIGNED = "DKIM_SIGNED,DKIM_VALID,SPF_PASS"
_RECEIVED_SPF_PASS = (
    "Pass (mx.postmark.com: domain of sender.com designates 1.2.3.4 as permitted sender)"
)

_EXPECTED = PostmarkWebhookAuth(username="hook", password=SecretStr("s3cret"))

_BY_POSTMARK = ("received", "by in1.inbound.example (Postfix, from userid 996) id 47CC34")
_ARRIVAL = ("received", "from mail.sender.com (mail.sender.com [1.2.3.4]) by in1.inbound.example")


def _mail(
    spam_tests: str | None, *, came_with: tuple[tuple[str, str], ...] = ()
) -> list[tuple[str, str]]:
    """A mail's header lines in the order in which Postmark lists them.

    Its own lines first (``spam_tests=None`` is a mail it did not scan), then the trace of the
    mail's arrival, then the lines the mail came with.
    """
    scan = [("x-spam-status", "No"), ("x-spam-tests", spam_tests)] if spam_tests else []
    return [
        ("return-path", "<bob@sender.com>"),
        _BY_POSTMARK,
        *scan,
        ("received-spf", _RECEIVED_SPF_PASS),
        _ARRIVAL,
        *came_with,
        ("dkim-signature", "v=1; a=rsa-sha256; d=sender.com; ..."),
        ("message-id", "<1@sender.com>"),
    ]


# --- which line is read ---


def test_postmarks_own_line_is_read_and_an_aligned_signature_is_authentic() -> None:
    spam_tests = read_spam_tests(_mail(_ALIGNED))
    assert spam_tests.problem is None
    assert spam_tests.tokens == {"DKIM_SIGNED", "DKIM_VALID", "DKIM_VALID_AU", "SPF_PASS"}
    assert sender_is_authentic(spam_tests) is True


def test_postmarks_documented_sample_is_read() -> None:
    """The documented sample lists no ``Received`` line; ``Received-SPF`` marks the arrival."""
    sample = [
        ("x-spam-checker-version", "SpamAssassin 3.3.1 (2010-03-16) on inbound1"),
        ("x-spam-status", "No"),
        ("x-spam-score", "-0.1"),
        ("x-spam-tests", _ALIGNED),
        ("received-spf", _RECEIVED_SPF_PASS),
        ("dkim-signature", "v=1; ..."),
        ("mime-version", "1.0"),
        ("message-id", "<1@sender.com>"),
    ]
    assert sender_is_authentic(read_spam_tests(sample)) is True


@pytest.mark.parametrize("own", [_ALIGNED, _UNALIGNED], ids=["aligned", "not aligned"])
def test_a_mail_with_the_line_twice_is_not_authentic(own: str) -> None:
    """Whatever the two lines say, and whichever of them is Postmark's."""
    spam_tests = read_spam_tests(_mail(own, came_with=(("x-spam-tests", _ALIGNED),)))
    assert spam_tests == SpamTests(problem="repeated")
    assert sender_is_authentic(spam_tests) is False


def test_a_line_that_the_mail_came_with_is_not_postmarks() -> None:
    """Postmark may skip a scan. The only line is then not Postmark's, and it proves nothing."""
    spam_tests = read_spam_tests(_mail(None, came_with=(("x-spam-tests", _ALIGNED),)))
    assert spam_tests == SpamTests(problem="misplaced")
    assert sender_is_authentic(spam_tests) is False


@pytest.mark.parametrize("trace", [_ARRIVAL, ("received-spf", _RECEIVED_SPF_PASS)])
def test_either_trace_of_arrival_ends_postmarks_part(trace: tuple[str, str]) -> None:
    lines = [_BY_POSTMARK, trace, ("x-spam-tests", _ALIGNED)]
    assert read_spam_tests(lines).problem == "misplaced"


def test_without_a_trace_of_arrival_the_line_is_not_trusted() -> None:
    """Then nothing shows where the lines begin that the mail came with."""
    lines = [_BY_POSTMARK, ("x-spam-tests", _ALIGNED), ("message-id", "<1@sender.com>")]
    assert read_spam_tests(lines).problem == "misplaced"


def test_a_mail_without_the_line_is_not_authentic() -> None:
    spam_tests = read_spam_tests(_mail(None))
    assert spam_tests == SpamTests(problem="absent")
    assert sender_is_authentic(spam_tests) is False


@pytest.mark.parametrize("verdict", ["pass", "fail", "none"])
@pytest.mark.parametrize("own", [_ALIGNED, _UNALIGNED, None])
def test_an_authentication_results_line_has_no_say(own: str | None, verdict: str) -> None:
    """Postmark does not write this line, so it neither lets a mail in nor keeps one out."""
    came_with = (("authentication-results", f"mx.sender.com; dkim=pass; dmarc={verdict}"),)
    assert sender_is_authentic(read_spam_tests(_mail(own, came_with=came_with))) is (
        own == _ALIGNED
    )


# --- what the line has to say ---


def test_spam_test_tokens_are_parsed_as_whole_tokens() -> None:
    """Postmark folds a long line, so a token may start with white space."""
    tokens = parse_spam_test_tokens("DKIM_SIGNED,DKIM_VALID,DKIM_VALID_AU,\tSPF_PASS")
    assert tokens == {"DKIM_SIGNED", "DKIM_VALID", "DKIM_VALID_AU", "SPF_PASS"}


def test_received_spf_verdict_is_the_leading_word_lowercased() -> None:
    assert parse_received_spf_verdict(_RECEIVED_SPF_PASS) == "pass"
    assert parse_received_spf_verdict(None) is None


def test_dkim_valid_without_au_alignment_is_not_authentic() -> None:
    """A validly-signed DKIM (DKIM_VALID) that is NOT aligned with From: (no _AU) must be
    rejected: this is the case DMARC alignment exists to catch, and it proves DKIM_VALID is
    never substring-matched into DKIM_VALID_AU."""
    assert sender_is_authentic(read_spam_tests(_mail(_UNALIGNED))) is False


def test_spf_pass_alone_is_not_authentic() -> None:
    """SPF authenticates the envelope, not From: it is never sufficient on its own."""
    assert sender_is_authentic(read_spam_tests(_mail("SPF_PASS"))) is False


# --- the B1→B2 order, proven via the negative ---


@pytest.mark.asyncio
async def test_b1_failure_short_circuits_before_the_line_is_read() -> None:
    """The trust chain: a payload with a passing line is STILL rejected when B1 (webhook auth)
    fails, and B2 is NEVER consulted, because :func:`guard_inbound` short-circuits before the
    handler that would read it."""
    consulted: list[bool] = []

    async def handle() -> bool:
        verdict = sender_is_authentic(read_spam_tests(_mail(_ALIGNED)))
        consulted.append(verdict)
        return verdict

    result = await guard_inbound(expected=_EXPECTED, authorization=None, handle=handle)  # B1 fails
    assert result is None  # rejected by B1
    assert consulted == []  # B2 never reached


@pytest.mark.asyncio
async def test_b1_pass_then_the_line_is_read() -> None:
    """The positive control: with B1 passing, the handler runs and B2 is consulted."""
    consulted: list[bool] = []

    async def handle() -> bool:
        verdict = sender_is_authentic(read_spam_tests(_mail(_ALIGNED)))
        consulted.append(verdict)
        return verdict

    good = "Basic " + base64.b64encode(b"hook:s3cret").decode()
    result = await guard_inbound(expected=_EXPECTED, authorization=good, handle=handle)
    assert result is True
    assert consulted == [True]  # B2 reached only after B1 passed
