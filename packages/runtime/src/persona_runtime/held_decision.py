"""A decision that waits for a yes or no while the person is in distress.

The question a gate asks ("Shall I go ahead?") rides on the metadata of the persona's last message,
and only the last message counts. A message in distress gets a careful answer from the model
instead of a gate, so that answer takes the decision over: it is neither approved nor lost.

A yes after the careful answer may be about that answer ("is someone with you?"), so it does not
approve either. The persona first asks its own question once more (:func:`ask_again`). Any other
reply is about the careful answer: the model answers it, and the decision lapses as it always does
when the person talks about something else.

A suggestion of the persona waits in its own ledger, not on a message, so it does not lapse. There
the mark alone is held (:func:`hold_suggestion`), and for a few replies more
(:func:`still_hold_suggestion`), so that no yes or no in the careful talk decides the suggestion.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from persona.schema.conversation import Conversation

__all__ = [
    "HELD_QUESTION_KEY",
    "ask_again",
    "decision_waits",
    "hold",
    "hold_decision",
    "hold_suggestion",
    "is_held",
    "still_hold_suggestion",
]

#: What a waiting decision is made of. The same names the gates of the loop write.
_DECISION_KEYS = (
    "contract_proposal",
    "contract_clarify_asked",
    "cancel_proposal",
    "reschedule_proposal",
)

#: Marks a decision that a message took over from an earlier one, and holds the question that was
#: asked. It names the decision, never why it was held: the row must not say what a message was.
HELD_QUESTION_KEY = "held_question"

#: How many replies the mark has outlived that worried nobody, and how many it may.
_QUIET_REPLIES_KEY = "held_quiet_replies"
_MAX_QUIET_REPLIES = 2

_IS_IT_ABOUT = "Is your yes about this?\n\n"
_SUGGESTION_QUESTION = "Shall I go ahead with what I suggested?"


def _last_said(conversation: Conversation) -> tuple[str, dict[str, str]]:
    """The text and the metadata of the persona's last message."""
    for message in reversed(conversation.messages):
        if message.role == "assistant":
            text = message.content if isinstance(message.content, str) else ""
            return text, message.metadata
    return "", {}


def hold(text: str, metadata: dict[str, str], *, suggestion_waits: bool = False) -> dict[str, str]:
    """The metadata for a careful answer that follows a message with ``text`` and ``metadata``."""
    waiting = {key: metadata[key] for key in _DECISION_KEYS if key in metadata}
    if waiting:
        question = metadata.get(HELD_QUESTION_KEY, text).removeprefix(_IS_IT_ABOUT)
        return {**waiting, HELD_QUESTION_KEY: question}
    return hold_suggestion() if suggestion_waits else {}


def hold_decision(conversation: Conversation, *, suggestion_waits: bool = False) -> dict[str, str]:
    """The metadata for the careful answer: the decision that waits, or nothing."""
    text, metadata = _last_said(conversation)
    return hold(text, metadata, suggestion_waits=suggestion_waits)


def hold_suggestion() -> dict[str, str]:
    """The metadata for a careful answer while only a suggestion of the persona waits."""
    return {HELD_QUESTION_KEY: _SUGGESTION_QUESTION}


def still_hold_suggestion(conversation: Conversation) -> dict[str, str]:
    """The metadata for the answer to a quiet reply in a careful talk: the mark, or nothing.

    It ends after a few such replies, or an open suggestion would keep a chat careful for days.
    """
    quiet = int(_last_said(conversation)[1].get(_QUIET_REPLIES_KEY, "0"))
    if quiet >= _MAX_QUIET_REPLIES:
        return {}
    return {**hold_suggestion(), _QUIET_REPLIES_KEY: str(quiet + 1)}


def decision_waits(conversation: Conversation) -> bool:
    """Whether the persona's last message asked for a decision, so a yes or no is about that."""
    metadata = _last_said(conversation)[1]
    return any(key in metadata for key in _DECISION_KEYS)


def is_held(conversation: Conversation) -> bool:
    """Whether the persona's last message was a careful answer that held a decision."""
    return HELD_QUESTION_KEY in _last_said(conversation)[1]


def ask_again(
    conversation: Conversation, *, suggestion_waits: bool
) -> tuple[str, dict[str, str]] | None:
    """The question to ask once more and its metadata, or ``None`` when no decision waits.

    The metadata has no mark, so a yes to this question approves as it always did.
    """
    _, metadata = _last_said(conversation)
    question = metadata.get(HELD_QUESTION_KEY)
    if question is None:
        return None
    waiting = {key: metadata[key] for key in _DECISION_KEYS if key in metadata}
    if not waiting and not suggestion_waits:
        return None  # the suggestion was settled elsewhere
    return f"{_IS_IT_ABOUT}{question}", waiting
