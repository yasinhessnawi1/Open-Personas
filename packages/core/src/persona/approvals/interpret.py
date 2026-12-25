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
  fallback. It approves only on a fixed list of whole replies (:data:`APPROVING_REPLIES`),
  denies on bare tokens (``no``/``nei``) and marks **every other form ambiguous** (``"no, wait"`` /
  ``"nei, vent"`` / ``"ja, men endre…"`` never become an approval). The api composes
  model-primary with this as the fallback (model down → clear cases still work, unclear ones
  clarify-then-deny — fail-safe).

Core, pure, model-free here; the model call + the api wiring are T7/T8.
"""

from __future__ import annotations

from collections.abc import Mapping  # noqa: TC003 — Pydantic needs runtime access
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from persona.approvals.records import DecisionType, Materiality, classify_modification

if TYPE_CHECKING:
    from persona.approvals.records import ActionProposal

__all__ = [
    "APPROVING_REPLIES",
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

#: Every reply that approves, whole and word for word (R9-405). An approval runs an action, so it
#: needs certainty, and asking once more is cheap: "ok", "sure", "yes, tomorrow" and a yes with a
#: signature under it are asked again. A phrase belongs here only if it can mean nothing else.
APPROVING_REPLIES: frozenset[str] = frozenset(
    {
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
)

#: Words that say yes, but only a phrase above approves.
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
#: Hedge / reconsideration markers: with one of them "no, wait" and "nei, vent" never refuse.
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
#: Words that change nothing beside a no: "no thanks", "ikke gjør det".
_FILLER: frozenset[str] = frozenset(
    {
        "please",
        "thanks",
        "thank",
        "you",
        "it",
        "that",
        "this",
        "ahead",
        "takk",
        "vær",
        "så",
        "snill",
        "den",
        "det",
        "gjør",
    }
)
#: Explicit change/edit markers (NO/EN): a *deliberate* modify signal on a pending approval. Used
#: only by :func:`is_decision_cue` (the A6 chat-twin gate), never by the floor.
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
#: Small words of an answer that is not plain: "not ok", "det er greit", "no, not now".
_COMPANY: frozenset[str] = frozenset(
    {
        "for",
        "the",
        "i",
        "is",
        "not",
        "now",
        "yet",
        "later",
        "jeg",
        "nå",
        "da",
        "er",
        "bare",
        "klart",
    }
)
#: A reply that opens with yes or no and has at most this many words in its first line is about
#: the question ("yes, tomorrow"). A longer one has moved on to something else.
_SHORT_ANSWER_WORDS = 5

_CERTAIN = 0.95
_AMBIGUOUS_CONFIDENCE = 0.2


def _tokenise(reply: str) -> list[str]:
    """Lower-case word tokens, punctuation stripped (apostrophes kept, for "don't")."""
    straight = reply.replace("\u2019", "'").replace("\u00b4", "'")
    return "".join(ch.lower() if (ch.isalnum() or ch == "'") else " " for ch in straight).split()


def _phrase(text: str) -> str:
    """``text`` without case, spare spaces and the marks . , and !"""
    return " ".join(text.lower().translate(str.maketrans(".,!", "   ")).split())


def _approves(reply: str, name: str) -> bool:
    """Whether the whole reply is one of the approving phrases.

    The persona's full name may stand in front, with a comma ("Astrid Berg, yes"), unless the name
    says something itself ("Later, yes").
    """
    if len(reply.strip().splitlines()) != 1:
        return False
    called, comma, rest = reply.partition(",")
    listed = _AFFIRM | _DENY | _HEDGE | _MODIFY_MARKERS | _FILLER | _COMPANY
    if comma and _phrase(name) == _phrase(called) and not listed.issuperset(_tokenise(name)):
        reply = rest
    return _phrase(reply) in APPROVING_REPLIES


def is_decision_cue(reply: str, *, question: str = "", name: str = "") -> bool:
    """True if a reply is an answer to a pending approval: a yes, a no, a change, or unclear.

    The A6 chat-twin's cue-gate, deterministic (no model). It decides nothing: the resolver's floor
    reads the reply, runs the action only on an approving phrase and asks again when the answer is
    unclear. Anything that is no answer runs a normal chat turn and leaves the proposal PENDING.

    One decision word somewhere in a message is not enough (R9-405): "What do you want to write to
    him?" has one, and two such messages refused the action. A question is never an answer.

    Args:
        reply: The user's message.
        question: What was asked, in words. A reply may repeat it ("yes, send the email to Kari").
        name: The persona's name. In a chat app a reply may start with it ("Astrid, yes").
    """
    if "?" in reply:
        return False
    unsaid = _FILLER | set(_tokenise(name))
    content = [token for token in _tokenise(reply) if token not in unsaid]
    decisions = _AFFIRM | _DENY | _MODIFY_MARKERS
    if not any(token in decisions for token in content):
        return False
    if decisions | _HEDGE | _COMPANY | set(_tokenise(question)) >= set(content):
        return True
    first_line = [t for t in _tokenise(reply.strip().splitlines()[0]) if t not in unsaid]
    return content[0] in decisions - _ALSO_REQUESTS and (
        len(first_line) <= _SHORT_ANSWER_WORDS or any(t in _MODIFY_MARKERS for t in content)
    )


class LexiconReplyInterpreter:
    """A conservative deterministic NO/EN interpreter: a fixed phrase or a bare no, else ambiguous.

    The safety contract: it decides ``approve`` **only** for a whole reply that is one of
    :data:`APPROVING_REPLIES`, so a mis-parse can never upgrade to an approval. ``deny`` is a little
    wider, bare negation tokens and politeness fillers, because a wrong refusal runs nothing.
    Anything else is ``ambiguous`` and the floor asks. Implements the :class:`ReplyInterpreter`
    Protocol (``proposal`` is unused: fixed phrases need no context); the api composes the model
    interpreter for the genuinely natural-language cases.
    """

    def __init__(self, *, name: str = "") -> None:
        self._name = name

    async def interpret(
        self,
        reply: str,
        proposal: ActionProposal | None = None,  # noqa: ARG002 - Protocol parity, context-free
    ) -> RawInterpretation:
        if _approves(reply, self._name):
            return RawInterpretation(intent=InterpretedIntent.APPROVE, confidence=_CERTAIN)
        unsaid = _FILLER | set(_tokenise(self._name))
        content = [token for token in _tokenise(reply) if token not in unsaid]
        if content and _DENY.issuperset(content):
            return RawInterpretation(intent=InterpretedIntent.DENY, confidence=_CERTAIN)
        # "ok, don't do it" holds a refusal, so it counts toward one. "yes, tomorrow" does not.
        refuses = not _DENY.isdisjoint(content) or "do not" in " ".join(content)
        return RawInterpretation(
            intent=InterpretedIntent.AMBIGUOUS,
            confidence=_AMBIGUOUS_CONFIDENCE,
            opens_with_yes=bool(content) and content[0] in _AFFIRM and not refuses,
        )
