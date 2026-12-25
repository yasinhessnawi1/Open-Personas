"""A decision that waits for a yes or no while the person is in distress.

The question a gate asks ("Shall I go ahead?") rides on the metadata of the persona's last message,
and only the last message counts. A message in distress gets a careful answer from the model
instead of a gate, so that answer takes the decision over: it is neither approved nor lost.

A yes after the careful answer may be about that answer ("is someone with you?"), so it does not
approve either. The persona first asks its own question once more (:func:`ask_again`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from persona.schema.conversation import Conversation

__all__ = ["HELD_QUESTION_KEY", "ask_again", "hold_decision"]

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


def _last_said(conversation: Conversation) -> tuple[str, dict[str, str]]:
    """The text and the metadata of the persona's last message."""
    for message in reversed(conversation.messages):
        if message.role == "assistant":
            text = message.content if isinstance(message.content, str) else ""
            return text, message.metadata
    return "", {}


def hold_decision(conversation: Conversation) -> dict[str, str]:
    """The metadata for the careful answer: the decision that waits, or nothing."""
    text, metadata = _last_said(conversation)
    waiting = {key: metadata[key] for key in _DECISION_KEYS if key in metadata}
    if not waiting:
        return {}
    return {**waiting, HELD_QUESTION_KEY: metadata.get(HELD_QUESTION_KEY, text)}


def ask_again(conversation: Conversation) -> tuple[str, dict[str, str]] | None:
    """The question to ask once more and its metadata, or ``None`` when no decision is held.

    The metadata has no mark, so a yes to this question approves as it always did.
    """
    _, metadata = _last_said(conversation)
    question = metadata.get(HELD_QUESTION_KEY)
    if question is None:
        return None
    waiting = {key: metadata[key] for key in _DECISION_KEYS if key in metadata}
    return f"Is your yes about this?\n\n{question}", waiting
