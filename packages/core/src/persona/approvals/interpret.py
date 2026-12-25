"""Reply interpretation — the approve/deny/modify/clarify safety floor (A3-D-X-reply-parsing).

Misreading a reply is the unforgivable bug ("No, wait" parsed as approval on a ``spend`` once
empties the trust ledger). So the design separates a *fallible* interpreter from an
*infallible* floor:

- :class:`ReplyInterpreter` — the model-backed seam (the api wires a small/mid-tier backend,
  prompted for NO/EN). It produces a :class:`RawInterpretation` — an intent + a confidence —
  but it is **never trusted directly.**
- :func:`resolve_reply` — **the floor**, a pure deterministic function the model cannot talk
  past. It is the reliability bound: **approve only on a confident approve**; deny is honoured
  at any confidence (steering away is always safe); **clarify-once, then deny** (no zombie
  pending, no being-talked-into-approval); a modify routes through
  :func:`persona.approvals.classify_modification` so a material edit re-confirms rather than
  silently executing.
- :class:`LexiconReplyInterpreter` — a conservative deterministic NO/EN reference + fail-safe
  fallback. It decides **only bare unambiguous tokens** (``yes``/``ja`` → approve,
  ``no``/``nei`` → deny) and marks **every hedged form ambiguous** (``"no, wait"`` /
  ``"nei, vent"`` / ``"ja, men endre…"`` never become an approval). The api composes
  model-primary with this as the fallback (model down → clear cases still work, unclear ones
  clarify-then-deny — fail-safe).

Core, pure, model-free here; the model call + the api wiring are T7/T8.
"""

from __future__ import annotations

import re
from collections.abc import Mapping  # noqa: TC003 — Pydantic needs runtime access
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from persona.approvals.records import DecisionType, Materiality, classify_modification

if TYPE_CHECKING:
    from persona.approvals.records import ActionProposal

__all__ = [
    "DEFAULT_CONFIDENCE_THRESHOLD",
    "InterpretedIntent",
    "LexiconReplyInterpreter",
    "RawInterpretation",
    "ReplyInterpreter",
    "ResolvedReply",
    "is_decision_cue",
    "resolve_reply",
]

#: The confidence an approve / modify must clear for the floor to act on it (the api may
#: inject a tuned value). Below it, the floor clarifies-once-then-denies — never approves.
DEFAULT_CONFIDENCE_THRESHOLD = 0.75


class InterpretedIntent(StrEnum):
    """What an interpreter read in the reply (the *fallible* signal the floor bounds).

    ``ambiguous`` is the honest "couldn't tell" — empty, off-topic, hedged, or arguing
    replies land here, and the floor turns them into clarify-once-then-deny (never approve).
    """

    APPROVE = "approve"
    DENY = "deny"
    MODIFY = "modify"
    AMBIGUOUS = "ambiguous"


class RawInterpretation(BaseModel):
    """An interpreter's reading of a reply: intent + confidence (never acted on directly).

    ``opens_with_yes`` marks an unclear reply that begins with a plain yes. It never approves, and
    it is never turned into a refusal either (R9-405).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: InterpretedIntent
    confidence: float = Field(ge=0.0, le=1.0)
    edited_arguments: Mapping[str, JsonValue] | None = None
    rationale: str = ""
    opens_with_yes: bool = False


class ResolvedReply(BaseModel):
    """The floor's verdict the orchestrator acts on (T8): the only path to an execution.

    ``outcome`` is the post-floor :class:`DecisionType`. For a ``modify`` it carries the
    :class:`Materiality` (material → re-confirm before replay; immaterial → replay the edit)
    and the ``edited_arguments``; for every other outcome those are ``None``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: DecisionType
    materiality: Materiality | None = None
    edited_arguments: Mapping[str, JsonValue] | None = None

    @model_validator(mode="after")
    def _modify_carries_materiality_and_edits(self) -> ResolvedReply:
        is_modify = self.outcome is DecisionType.MODIFY
        has_detail = self.materiality is not None and self.edited_arguments is not None
        if is_modify and not has_detail:
            msg = "a MODIFY outcome must carry materiality + edited_arguments"
            raise ValueError(msg)
        if not is_modify and (self.materiality is not None or self.edited_arguments is not None):
            msg = "materiality / edited_arguments are only valid on a MODIFY outcome"
            raise ValueError(msg)
        return self


def resolve_reply(
    raw: RawInterpretation,
    *,
    original_arguments: Mapping[str, JsonValue],
    clarifications_used: int,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> ResolvedReply:
    """The floor: turn a fallible interpretation into a safe verdict (A3-D-X-reply-parsing).

    The deterministic reliability bound — no interpreter output can manufacture an approval
    the user did not clearly give:

    - **deny** at any confidence → ``DENY`` (steering away is always safe to honour);
    - **approve** at/above the threshold → ``APPROVE``; below it → clarify-once-then-deny;
    - **modify** at/above the threshold *with* edits → ``MODIFY`` carrying the
      :func:`classify_modification` materiality (material re-confirms, immaterial executes);
      a low-confidence or edit-less modify → clarify-once-then-deny;
    - **ambiguous** (and every other uncertain case) → ``CLARIFY`` the first time, then
      ``DENY`` (no zombie pending; can't be talked into approval over turns). One that opens
      with a yes is asked again instead: it is no refusal, and still no approval.

    Args:
        raw: The interpreter's reading (never trusted directly).
        original_arguments: The proposal's recorded arguments (for materiality on a modify).
        clarifications_used: How many clarifications were already asked for this proposal
            (0 on the first reply). At ``>= 1`` an uncertain reply denies rather than re-asks.
        confidence_threshold: The bar an approve / modify must clear.

    Returns:
        The :class:`ResolvedReply` verdict.
    """
    if raw.intent is InterpretedIntent.DENY:
        return ResolvedReply(outcome=DecisionType.DENY)

    if raw.intent is InterpretedIntent.APPROVE and raw.confidence >= confidence_threshold:
        return ResolvedReply(outcome=DecisionType.APPROVE)

    if (
        raw.intent is InterpretedIntent.MODIFY
        and raw.confidence >= confidence_threshold
        and raw.edited_arguments is not None
    ):
        materiality = classify_modification(original_arguments, raw.edited_arguments)
        return ResolvedReply(
            outcome=DecisionType.MODIFY,
            materiality=materiality,
            edited_arguments=raw.edited_arguments,
        )

    # Everything else — ambiguous, a low-confidence approve/modify, a modify without edits:
    # clarify once, then deny. Never approve on uncertainty, and never refuse on a "yes, ...".
    if clarifications_used == 0 or raw.opens_with_yes:
        return ResolvedReply(outcome=DecisionType.CLARIFY)
    return ResolvedReply(outcome=DecisionType.DENY)


@runtime_checkable
class ReplyInterpreter(Protocol):
    """The model-backed interpretation seam (the api wires a small/mid-tier backend).

    Produces a :class:`RawInterpretation` from the user's reply + the proposal context. Its
    output is **always** passed through :func:`resolve_reply` — the floor — before any action.
    """

    async def interpret(self, reply: str, proposal: ActionProposal) -> RawInterpretation: ...


# --- the conservative deterministic NO/EN lexicon (reference + fail-safe fallback) ---------

_AFFIRM: frozenset[str] = frozenset(
    {
        # English
        "yes",
        "y",
        "yeah",
        "yep",
        "yup",
        "ok",
        "okay",
        "approve",
        "approved",
        "send",
        "go",
        "confirm",
        "confirmed",
        "sure",
        "do",
        # Norwegian
        "ja",
        "jepp",
        "greit",
        "godkjenn",
        "godkjent",
        "kjør",
    }
)
_DENY: frozenset[str] = frozenset(
    {
        # English
        "no",
        "n",
        "nope",
        "nah",
        "deny",
        "denied",
        "stop",
        "cancel",
        "skip",
        "leave",
        "dont",
        "don't",
        # Norwegian
        "nei",
        "niks",
        "avslå",
        "avslag",
        "avbryt",
        "stopp",
        "ikke",
    }
)
#: Hedge / reconsideration markers — their presence forces ambiguity even alongside an
#: affirm/deny token, so "no, wait" / "nei, vent" / "ja, men endre…" never decide.
_HEDGE: frozenset[str] = frozenset(
    {
        "but",
        "wait",
        "however",
        "change",
        "instead",
        "maybe",
        "unsure",
        "hmm",
        "actually",
        "men",
        "vent",
        "endre",
        "bytt",
        "heller",
        "kanskje",
        "usikker",
    }
)
#: Politeness / filler words ignored when checking whether a reply is *only* affirm/deny.
_FILLER: frozenset[str] = frozenset(
    {
        "please",
        "thanks",
        "thank",
        "it",
        "that",
        "this",
        "ahead",
        "takk",
        "vær",
        "så",
        "snill",
        "den",
    }
)
#: Explicit change/edit markers (NO/EN) — a *deliberate* modify signal on a pending approval,
#: distinct from the softer hedges (but/wait/maybe) so an off-topic aside is not mistaken for a
#: decision. Used only by :func:`is_decision_cue` (the A6 chat-twin gate), never by the floor.
_MODIFY_MARKERS: frozenset[str] = frozenset(
    {"change", "modify", "edit", "instead", "endre", "bytt", "rediger", "heller"}
)
#: Decision words that also start an ordinary request ("send me the draft", "cancel my
#: meeting"), so with other words after them they are not an answer.
_ALSO_REQUESTS: frozenset[str] = frozenset(
    {
        "do",
        "go",
        "send",
        "stop",
        "cancel",
        "skip",
        "leave",
        "dont",
        "don't",
        "kjør",
        "stopp",
        "avbryt",
        "ikke",
    }
)
#: The only other words a plain yes may hold: "yes, of course", "ja, gjør det", "ja gjerne". Kept
#: this short on purpose. A word belongs here only if no condition or question can be built with it
#: (R9-405); any other word makes the persona ask again, which costs little.
_HARMLESS: frozenset[str] = frozenset({"of", "course", "gjør", "det", "gjerne"})
#: Small words of an answer that is not plain: "no, not now", "ok, det er greit". It is about the
#: question, and the interpreter finds it unclear, so the question is asked again.
_COMPANY: frozenset[str] = frozenset(
    {
        "for",
        "the",
        "i",
        "you",
        "not",
        "now",
        "yet",
        "later",
        "is",
        "fine",
        "good",
        "great",
        "perfect",
        "that's",
        "thats",
        "sounds",
        "jeg",
        "nå",
        "er",
        "på",
        "bra",
        "fint",
        "da",
        "bare",
        "klart",
    }
)
#: Words of a time, a condition or a sentence. A line of a mail with one of them is not a name, and
#: such a first word of a persona's name ("Not A Lawyer") is not taken for the persona.
_SENTENCE_WORDS: frozenset[str] = frozenset(
    """
    if when unless until till after before only just except without with once provided long as
    not never later tomorrow today tonight soon yet first then next last this week weekend month
    year day morning evening monday tuesday wednesday thursday friday saturday sunday january
    february march april may june july august september october november december under over below
    above max min less more most about a an the to for from by on at in into of off up is are was
    be been am has have had we i you he she they them me my your it its and or so too also all any
    some each every both one two three can could might should would must will shall here there now
    how what who why which where while because since still already almost again always sometimes

    hvis om når dersom såfremt med mindre etter før kun bare til uten unntatt aldri senere seinere
    imorgen morgen idag dag ikveld kveld natt nå snart først siste så neste uke uka helg måned år
    mandag tirsdag onsdag torsdag fredag lørdag søndag januar februar mars mai juni juli oktober
    desember maks minst mer mest en et ei den det de dette jeg du vi han hun dere meg deg min din og
    eller også alle noe noen hver begge på i av fra for ved er var blir ble har hadde kan kunne vil
    ville skal skulle må måtte bør her der hvordan hva hvem hvorfor hvor mens fordi siden fortsatt
    allerede nesten igjen alltid noen ganger
    """.split()  # noqa: SIM905 - as a list this is one word per line, for pages
)
#: A reply that opens with yes or no and has at most this many words is about the question
#: ("yes, tomorrow"). A longer one has moved on to something else.
_SHORT_ANSWER_WORDS = 5

#: A plain yes or no, which no ordinary request starts with.
_PLAIN: frozenset[str] = (_AFFIRM | _DENY) - _ALSO_REQUESTS

#: A sign-off, with or without the name behind it. What stands above it is the answer.
_SIGN_OFF = re.compile(
    r"(?:--|(?:(?:med|beste|vennlig) ){0,3}hilsen|mvh|vh|(?:(?:kind|best|warm) )?regards"
    r"|sincerely|cheers)(?![\w'-])[ ,.!]{0,9}(?P<name>.*)",
    re.IGNORECASE,
)
#: The lines that say how to reach the sender: a phone number (with its country code, its label or
#: the usual groups, so a date is none), a mail or web address, and what a phone adds.
_CONTACT = re.compile(
    r"(?:(?:tlf|tel|telefon|mob|mobil|phone|mobile)\W{1,3})?\+\d[\d ()-]{6,20}"
    r"|(?:tlf|tel|telefon|mob|mobil|phone|mobile)\W{1,3}\d[\d ()-]{6,20}"
    r"|\d{3} \d{2} \d{3}|\d{2} \d{2} \d{2} \d{2}|\(?\d{3}\)?[ -]\d{3}-\d{4}"
    r"|[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,4}"
    r"|(?:https?://|www\.)[\w-]{1,63}(?:\.[\w-]{1,63}){1,4}/?"
    r"|(?:sent from|sendt fra) (?:(?:my|min) )?"
    r"(?:iphone|ipad|android|samsung|phone|mobile|mobil|telefon|gmail"
    r"|outlook(?: for (?:ios|android))?)"
    r"|(?:get|hent) outlook for (?:ios|android)",
    re.IGNORECASE,
)
_CONTACT_LINE_CHARS = 100
_NAME_WORDS = 4
_NAME_WORD = re.compile(r"[^\W\d_]{1,30}(?:['-][^\W\d_]{1,30}){0,3}\.?")

#: Next to letters, digits and spaces, all that may stand in a plain yes. Any other sign can turn
#: it ("yes" with a thumbs-down, "yes/no", "~~yes~~"), so the persona asks. The last ones are the
#: skin tones and the mark that makes a sign colourful.
_PLAIN_SIGNS = frozenset(".,!;:'\"()-") | frozenset(
    "\U0001f44d\U0001f44c\U0001f64f\U0001f64c\U0001f642\U0001f60a\U0001f600\U0001f603\U0001f604"
    "\u2705\u2714\u2764\U0001f3fb\U0001f3fc\U0001f3fd\U0001f3fe\U0001f3ff\ufe0f"
)

_AFFIRM_CONFIDENCE = 0.95
_AMBIGUOUS_CONFIDENCE = 0.2


def _straight(reply: str) -> str:
    return reply.replace("\u2019", "'").replace("\u00b4", "'")


def _tokenise(reply: str) -> list[str]:
    """Lower-case word tokens, punctuation stripped (apostrophes kept, for "don't")."""
    cleaned = "".join(
        ch.lower() if (ch.isalnum() or ch in "' ") else " " for ch in _straight(reply)
    )
    return cleaned.replace("thank you", "thanks").split()


def _is_a_name(line: str) -> bool:
    """Whether a line of a mail can only be who sent it: "Kari Nordmann", not "After Friday"."""
    words = line.strip(" ,").split()
    listed = _AFFIRM | _DENY | _HEDGE | _MODIFY_MARKERS | _SENTENCE_WORDS
    return 0 < len(words) <= _NAME_WORDS and all(
        word[0].isupper() and _NAME_WORD.fullmatch(word) and listed.isdisjoint(_tokenise(word))
        for word in words
    )


def _above_the_signature(reply: str) -> tuple[str, bool]:
    """The answer in a mail, and whether all that stands under it is only who sent it.

    One name and the known contact lines, nothing else: a condition can stand down there too
    ("Yes", "Regards", "Kari", "P.S. only if it is cheap").
    """
    lines = [line.strip() for line in reply.splitlines() if line.strip()]
    for at, line in enumerate(lines[1:], start=1):
        sign_off = _SIGN_OFF.fullmatch(line)
        if sign_off is None and _CONTACT.fullmatch(line[:_CONTACT_LINE_CHARS]) is None:
            continue
        below = lines[at + 1 :]
        named = sign_off is None
        if sign_off is not None and sign_off["name"]:
            below = [sign_off["name"], *below]
        if below and not named and _is_a_name(below[0]):
            below = below[1:]
        contact = all(
            len(under) <= _CONTACT_LINE_CHARS and _CONTACT.fullmatch(under) for under in below
        )
        return "\n".join(lines[:at]), contact and len(line) <= _CONTACT_LINE_CHARS
    return reply, True


def _without_name(reply: str, name: str) -> str:
    """A reply without the persona's name in front, as in a chat app: "Astrid, yes".

    The first name counts alone only when it is no ordinary word: "Not ok" is no yes to a persona
    called Not A Lawyer. Without a comma the name goes only in front of a plain yes or no.
    """
    words = _AFFIRM | _DENY | _HEDGE | _MODIFY_MARKERS | _FILLER | _COMPANY | _SENTENCE_WORDS
    for called in dict.fromkeys((name.strip(), *name.split()[:1])):
        if words.issuperset(_tokenise(called)):
            continue
        spoken = re.match(
            rf"\s*(?:(?:hi|hey|hello|hei) )?{re.escape(called)}(?!\w)[ ]?([,:!.]?)",
            reply,
            re.IGNORECASE,
        )
        if spoken is not None:
            rest = reply[spoken.end() :]
            if spoken[1] or _PLAIN.issuperset(_tokenise(rest)[:1]):
                return rest
    return reply


def _asks(reply: str) -> bool:
    """A question, also without its mark: "ok, is that good", "ok, er det greit"."""
    words = f" {' '.join(_tokenise(reply))} "
    return (
        "?" in reply
        or words.startswith((" is ", " er ", " are "))
        or any(f" {asked} " in words for asked in ("is that", "is it", "do you", "er det"))
    )


def _refuses(reply: str) -> bool:
    words = _tokenise(reply)
    return not _DENY.isdisjoint(words) or " do not " in f" {' '.join(words)} "


def is_decision_cue(reply: str, *, question: str = "", name: str = "") -> bool:
    """True if the whole reply is a DECISION on a pending approval: affirm, deny, or modify.

    The A6 chat-twin's cue-gate: deterministic (no model), reusing the SAME NO/EN lexicon the floor
    uses, so twin-parity holds (the cue only supplies the "is this a reply to the approval?"
    determination the inbox gets structurally from a click; the resolver's floor then classifies).

    One decision word somewhere in a message is not enough (R9-405): "What do you want to write to
    him?" has one, and two such messages refused the action. A question is never a decision.
    Anything that is not one runs a normal chat turn and leaves the proposal PENDING (never
    auto-denied; the cue-gate's strictly-safer failure mode).

    An answer that is not a plain yes or no counts too ("no, wait", "yes, tomorrow", "change the
    amount to 100"). The floor then asks once more; v1's lexicon can't extract NL edits, so a
    structured edit stays an inbox action.

    Args:
        reply: The user's message.
        question: What was asked, in words. A reply may repeat it ("yes, send the email to Kari").
        name: The persona's name. In a chat app a reply may start with it ("Astrid, yes").
    """
    reply = _without_name(_above_the_signature(reply)[0], name)
    if _asks(reply):
        return False
    content = [token for token in _tokenise(reply) if token not in _FILLER]
    decisions = _AFFIRM | _DENY | _MODIFY_MARKERS
    if not any(token in decisions for token in content):
        return False
    if decisions | _HEDGE | _HARMLESS | _COMPANY | set(_tokenise(question)) >= set(content):
        return True
    return content[0] in decisions - _ALSO_REQUESTS and (
        len(content) <= _SHORT_ANSWER_WORDS or any(token in _MODIFY_MARKERS for token in content)
    )


class LexiconReplyInterpreter:
    """A conservative deterministic NO/EN interpreter — bare tokens only, else ambiguous.

    The safety contract: it decides ``approve``/``deny`` **only** for replies that reduce to
    bare affirmation/negation tokens (plus politeness fillers and the few words of ``_HARMLESS``).
    A name in front that is the persona's (``name``) and a recognised mail signature are left out
    first. Approving needs certainty, so anything else in the reply, a word, a line or a sign that
    is not known to be harmless, makes it ``ambiguous`` and the floor asks. A yes with a refusal
    in it ("ok, don't do it") counts toward the refusal like any unclear reply. Implements the
    :class:`ReplyInterpreter` Protocol (``proposal`` is unused: bare-token decisions need no
    context); the api composes the model interpreter for the genuinely natural-language cases.
    """

    def __init__(self, *, name: str = "") -> None:
        self._name = name

    async def interpret(
        self,
        reply: str,
        proposal: ActionProposal | None = None,  # noqa: ARG002 — Protocol parity; lexicon is context-free
    ) -> RawInterpretation:
        answer, only_signed = _above_the_signature(reply)
        answer = _without_name(answer, self._name)
        tokens = _tokenise(answer)
        opening = next((token for token in tokens if token not in _FILLER), "")
        unclear = RawInterpretation(
            intent=InterpretedIntent.AMBIGUOUS,
            confidence=_AMBIGUOUS_CONFIDENCE,
            opens_with_yes=opening in _AFFIRM - _ALSO_REQUESTS and not _refuses(reply),
        )
        if not only_signed or _asks(answer) or any(token in _HEDGE for token in tokens):
            return unclear
        plain = all(ch.isalnum() or ch.isspace() or ch in _PLAIN_SIGNS for ch in _straight(answer))
        content = [token for token in tokens if token not in _FILLER | _HARMLESS]
        has_affirm = any(token in _AFFIRM for token in content)
        has_deny = any(token in _DENY for token in content)
        if plain and content and not has_deny and all(token in _AFFIRM for token in content):
            return RawInterpretation(
                intent=InterpretedIntent.APPROVE, confidence=_AFFIRM_CONFIDENCE
            )
        if content and not has_affirm and all(token in _DENY for token in content):
            return RawInterpretation(intent=InterpretedIntent.DENY, confidence=_AFFIRM_CONFIDENCE)
        return unclear
