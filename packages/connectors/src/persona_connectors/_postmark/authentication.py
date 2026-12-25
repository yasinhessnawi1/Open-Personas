"""Sender authenticity: B2, the second layer (Spec C5, D-C5-5, R9-072, R9-411).

Decides whether the ``From`` of a B1-authenticated inbound email is genuine. We do **not**
check DKIM ourselves. Postmark scans every mail with SpamAssassin and writes the result into
the mail's header as ``X-Spam-Tests``. That line decides, and it is trusted only because B1
(:mod:`_postmark.webhook`) proved the payload is Postmark's: everything here is meaningless
on a payload B1 rejected.

**Only the line that Postmark wrote counts (R9-411).** Postmark lists a mail's header lines as
they stand in the mail, the newest first. Its own lines are at the top, then the trace of the
mail's arrival (``Received-SPF``, ``Received: from ...``), then the lines the mail came with.
So :func:`read_spam_tests` reads the line only when there is exactly one and it stands above
the trace of arrival. In any other case it is not certain who wrote it, and the sender is not
authentic. Postmark documents that it may skip a scan
(postmarkapp.com/developer/user-guide/inbound/parse-an-email): such a mail has no line of
Postmark's, and it is refused as well. No other line is asked, whatever it says.

**The proof is SpamAssassin's ``DKIM_VALID_AU``.** ``DKIM_VALID`` fires for *any* validly
signed domain, with no relation to ``From``, so it is not enough. ``DKIM_VALID_AU`` fires only
when the valid signature is of the **AU**thor's domain, the one in ``From:``. That is DMARC's
DKIM leg (RFC 7489 section 3.1.1).

**Why SPF alone is deliberately insufficient (do not "fix" this by accepting SPF_PASS).**
``Received-SPF`` and SpamAssassin's ``SPF_PASS`` report on the **envelope** sender
(``smtp.mailfrom=``), not on the ``From:`` header. The two are independent fields, and
``sender_id`` (so the link and every turn) keys off ``From``. SPF is parsed below **for
diagnostics only** and must never by itself authorise a sender.

Owned surface: api-free; stdlib + pydantic only.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "SpamTests",
    "parse_received_spf_verdict",
    "parse_spam_test_tokens",
    "read_spam_tests",
    "sender_is_authentic",
]

_SPAM_TESTS = "x-spam-tests"

# The SpamAssassin token that means "a valid DKIM signature aligned with the From/Author
# domain". Matched as a whole token only (see parse_spam_test_tokens): never a substring match
# against the weaker ``DKIM_VALID``, which lacks the ``_AU`` suffix and is NOT sufficient.
_DKIM_VALID_AU = "DKIM_VALID_AU"

# Received-SPF's leading word is the verdict (e.g. "Pass (mx.postmark.com: domain of ...)").
# Diagnostics only: see the module docstring for why SPF never authorises a sender alone.
_RECEIVED_SPF_VERDICT = re.compile(r"^\s*([a-zA-Z]+)")


class SpamTests(BaseModel):
    """What Postmark's own ``X-Spam-Tests`` line says about one mail.

    Attributes:
        tokens: The tests it lists, in capitals. Empty when there is no line to read.
        problem: Why there is no line to read: ``absent``, ``repeated`` (it is there more than
            once) or ``misplaced`` (it does not stand where Postmark writes it). ``None`` when
            the line was read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens: frozenset[str] = frozenset()
    problem: Literal["absent", "repeated", "misplaced"] | None = None


def _is_arrival_trace(name: str, value: str) -> bool:
    """Whether this line records the mail's arrival; the lines the mail came with follow it.

    Postmark also writes a ``Received: by ...`` line of its own above its scan. That one does
    not say where the mail came from, so it does not mark the arrival.
    """
    if name == "received-spf":
        return True
    return name == "received" and value.lstrip().lower().startswith("from")


def read_spam_tests(header_lines: Sequence[tuple[str, str]]) -> SpamTests:
    """Read the ``X-Spam-Tests`` line that Postmark wrote, if it is certain that it did.

    Args:
        header_lines: The mail's header lines as ``(name in lower case, value)``, in the order
            in which Postmark lists them.
    """
    positions = [index for index, (name, _) in enumerate(header_lines) if name == _SPAM_TESTS]
    if not positions:
        return SpamTests(problem="absent")
    if len(positions) > 1:
        return SpamTests(problem="repeated")
    arrival = next(
        (index for index, line in enumerate(header_lines) if _is_arrival_trace(*line)), None
    )
    if arrival is None or positions[0] > arrival:
        return SpamTests(problem="misplaced")
    return SpamTests(tokens=parse_spam_test_tokens(header_lines[positions[0]][1]))


def sender_is_authentic(spam_tests: SpamTests) -> bool:
    """Whether the ``From`` is authentic: Postmark's scan says ``DKIM_VALID_AU``.

    Fail-closed in every other case. **Trust precondition:** call this only on a
    B1-authenticated payload (:func:`_postmark.webhook.guard_inbound` enforces the order).
    """
    return _DKIM_VALID_AU in spam_tests.tokens


def parse_spam_test_tokens(x_spam_tests: str | None) -> frozenset[str]:
    """The uppercased, whole-token set from a SpamAssassin ``X-Spam-Tests`` header.

    Postmark's documented format is a bare comma-separated token list (e.g.
    ``"DKIM_SIGNED,DKIM_VALID,DKIM_VALID_AU,SPF_PASS"``), with no per-token scores (those live
    in ``X-Spam-Status`` instead). Splitting on ``,`` and comparing whole tokens (never a
    substring search) is what keeps ``DKIM_VALID`` and ``DKIM_VALID_AU`` from being confused
    for each other in either direction. An absent/empty header yields an empty set.
    """
    if not x_spam_tests:
        return frozenset()
    return frozenset(token.strip().upper() for token in x_spam_tests.split(",") if token.strip())


def parse_received_spf_verdict(received_spf: str | None) -> str | None:
    """The leading verdict word of a ``Received-SPF`` header, lowercased (``None`` if absent).

    E.g. ``"Pass (mx.postmark.com: domain of ... designates ...)"`` gives ``"pass"``.
    **Diagnostics only:** this reports the envelope sender's SPF result, not the ``From:``
    header's alignment, and must never by itself authorise a sender (see the module docstring).
    """
    if not received_spf:
        return None
    match = _RECEIVED_SPF_VERDICT.match(received_spf)
    return match.group(1).lower() if match else None
