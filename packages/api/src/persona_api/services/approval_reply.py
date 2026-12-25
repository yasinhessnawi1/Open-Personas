"""A chat reply that answers an approval question (R9-405).

A persona that needs a yes asks for it in a chat, and the question stays open for days while the
chat goes on. The next message there may be the answer, or it may be about something else. It is
the answer only when both hold:

* the question is the newest thing the persona said in that chat, and
* the whole message is a decision (:func:`persona.approvals.is_decision_cue`).

Anything else is an ordinary message. The question stays open, on the Approvals page too, and an
ordinary message never counts toward a refusal.

One function for the web chat and the chat apps. The web renders the outcome itself; a chat app
sends :func:`answer_in_words`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from persona.approvals import DecisionType, is_decision_cue
from persona.jobs.worker_presence import APPROVAL_DONE_NO_LIVE_WORKER_NOTE
from sqlalchemy import select

from persona_api.approvals.store import ApprovalStore
from persona_api.db.engine import rls_connection
from persona_api.db.models import messages as messages_t
from persona_api.services.origination_adapters import (
    is_approval_question,
    render_approval_message,
)
from persona_api.services.worker_gate import APPROVAL_DONE_NO_LIVE_WORKER
from persona_api.tasks.hold import (
    APPROVAL_HELD_AT_THE_CAP,
    APPROVAL_HELD_WHILE_PAUSED,
    APPROVAL_HOLD_FAILED,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.approvals import ActionProposal, ProposalStatus
    from sqlalchemy import Engine

    from persona_api.approvals.resolver import ResolutionOutcome
    from persona_api.services.approval_resolution_service import ApprovalResolutionService
    from persona_api.services.chat_turn_sink import MessagesTurnSink

__all__ = ["AnsweredApproval", "answer_approval", "answer_in_words"]

#: Why the task waits after the answer, in the web's words (``approvals.held`` in its catalogue).
_WAITS = {
    APPROVAL_HELD_WHILE_PAUSED: (
        "The task is paused, so it carries on from here when you resume it."
    ),
    APPROVAL_HELD_AT_THE_CAP: (
        "The task has used its budget, so it carries on from here when you raise the cap with "
        "Raise cap on the task page."
    ),
    APPROVAL_HOLD_FAILED: (
        "The task could not be set to carry on by itself. Pick it up from the task page when you "
        "want it to continue."
    ),
    APPROVAL_DONE_NO_LIVE_WORKER: APPROVAL_DONE_NO_LIVE_WORKER_NOTE,
}


@dataclass(frozen=True)
class AnsweredApproval:
    """What a reply did to the approval it answered.

    Attributes:
        outcome: What the resolver did.
        status: The proposal's stored status afterwards.
        question: The question asked once more, when the reply was not a plain yes or no.
    """

    outcome: ResolutionOutcome
    status: ProposalStatus
    question: str | None


async def answer_approval(
    *,
    engine: Engine,
    sink: MessagesTurnSink,
    build_service: Callable[[], ApprovalResolutionService],
    owner_id: str,
    conversation_id: str,
    reply: str,
) -> AnsweredApproval | None:
    """Resolve ``reply`` against the approval it answers, or return ``None``.

    ``None`` means the reply is an ordinary message: the caller runs a normal chat turn, and any
    open question stays as it is. A reply that is an answer is saved in the chat and goes through
    the same ``resolve(channel="chat")`` as every other surface (one floor, one status CAS).
    """
    proposal = _question_it_answers(engine, owner_id=owner_id, conversation_id=conversation_id)
    if proposal is None or not is_decision_cue(reply, question=proposal.description):
        return None
    # Saved so the chat shows it. No assistant row: what the persona says next is the question
    # asked once more, or what the task's next leg has to tell.
    sink.append_user_message(conversation_id=conversation_id, content=reply)
    outcome = await build_service().resolve(
        owner_id, proposal.proposal_id, reply, channel="chat", now=datetime.now(UTC)
    )
    asked_again = outcome.outcome is DecisionType.CLARIFY
    return AnsweredApproval(
        outcome=outcome,
        status=ApprovalStore(engine).get_proposal(owner_id, proposal.proposal_id).status,
        question=render_approval_message("clarify", proposal) if asked_again else None,
    )


def answer_in_words(answered: AnsweredApproval) -> str:
    """What a chat app replies to an answer. Never empty: some apps refuse an empty message."""
    if answered.question is not None:
        return answered.question
    outcome = answered.outcome
    if outcome.executed:
        said = "OK, I went ahead."
    elif outcome.outcome is DecisionType.DENY and outcome.note != "race_lost":
        said = "OK, I'll leave it."
    else:
        return "That was already answered."
    return " ".join(filter(None, (said, _WAITS.get(outcome.note))))


def _question_it_answers(
    engine: Engine, *, owner_id: str, conversation_id: str
) -> ActionProposal | None:
    """The open approval whose question is the newest thing the persona said in this chat."""
    pending = ApprovalStore(engine).list_pending_for_conversation(owner_id, conversation_id)
    if not pending:
        return None
    with rls_connection(engine, owner_id) as conn:
        newest = conn.execute(
            select(messages_t.c.content)
            .where(
                messages_t.c.conversation_id == conversation_id,
                messages_t.c.role == "assistant",
                messages_t.c.superseded_at.is_(None),
            )
            .order_by(messages_t.c.created_at.desc(), messages_t.c.id.desc())
            .limit(1)
        ).scalar()
    said = str(newest or "")
    return next((proposal for proposal in pending if is_approval_question(said, proposal)), None)
