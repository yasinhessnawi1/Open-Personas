"""A chat reply that answers an approval question (R9-405).

A persona that needs a yes asks for it in a chat, and the question stays open for days while the
chat goes on. The next message there may be the answer, or it may be about something else. It is
the answer only when both hold:

* the question is the newest thing the persona said in that chat, and
* the whole message is a decision (:func:`persona.approvals.is_decision_cue`).

Anything else is an ordinary message. The question stays open, on the Approvals page too, and an
ordinary message never counts toward a refusal.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from persona.approvals import DecisionType, is_decision_cue
from sqlalchemy import select

from persona_api.approvals.store import ApprovalStore
from persona_api.db.engine import rls_connection
from persona_api.db.models import messages as messages_t
from persona_api.services.origination_adapters import (
    is_approval_question,
    render_approval_message,
)

if TYPE_CHECKING:
    from persona.approvals import ActionProposal, ProposalStatus
    from sqlalchemy import Engine

    from persona_api.approvals.resolver import ResolutionOutcome
    from persona_api.services.approval_resolution_service import ApprovalResolutionService
    from persona_api.services.chat_turn_sink import MessagesTurnSink

__all__ = ["AnsweredApproval", "answer_approval"]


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
    service: ApprovalResolutionService,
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
    outcome = await service.resolve(
        owner_id, proposal.proposal_id, reply, channel="chat", now=datetime.now(UTC)
    )
    asked_again = outcome.outcome is DecisionType.CLARIFY
    return AnsweredApproval(
        outcome=outcome,
        status=ApprovalStore(engine).get_proposal(owner_id, proposal.proposal_id).status,
        question=render_approval_message("clarify", proposal) if asked_again else None,
    )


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
