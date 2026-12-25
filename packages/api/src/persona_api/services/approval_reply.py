"""A chat reply that answers an approval question (R9-405).

A persona that needs a yes asks for it in a chat, and the question stays open for days while the
chat goes on. The next message there may be the answer, or it may be about something else. It is
the answer only when both hold:

* the question is the newest thing the persona said in that chat, and
* the whole message is a decision (:func:`persona.approvals.is_decision_cue`).

Approving needs certainty, and the newest question saved is not always the one the person read: a
second one can arrive while they type, or they reply to an older one. So with more than one open
approval in the chat a yes or no does nothing, and the persona names them. With one, the question
is told by the id of the message that asked it, never by its text. When the id does not tell (a
question from before the ids were kept), the persona asks again.

Anything else is an ordinary message. The question stays open, on the Approvals page too, and an
ordinary message never counts toward a refusal.

One function for the web chat and the chat apps. The web renders the outcome itself; a chat app
sends :func:`answer_in_words`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from persona.approvals import DecisionType, ProposalStatus, is_decision_cue
from persona.jobs.worker_presence import APPROVAL_DONE_NO_LIVE_WORKER_NOTE
from sqlalchemy import select

from persona_api.approvals.resolver import ResolutionOutcome
from persona_api.approvals.store import ApprovalStore, on_the_same_screen, remember_asked_in
from persona_api.db.engine import rls_connection
from persona_api.db.models import messages as messages_t
from persona_api.services.origination_adapters import (
    reads_like_question,
    render_approval_message,
    render_which_one,
    resolve_persona_tag,
)
from persona_api.services.worker_gate import APPROVAL_DONE_NO_LIVE_WORKER
from persona_api.tasks.hold import (
    APPROVAL_HELD_AT_THE_CAP,
    APPROVAL_HELD_WHILE_PAUSED,
    APPROVAL_HOLD_FAILED,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.approvals import ActionProposal
    from sqlalchemy import Engine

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
        question: What the persona asks back, when the reply was not a plain yes or no, or when it
            was one and nobody can tell to what.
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
    asked = _asked_last(engine, owner_id=owner_id, conversation_id=conversation_id)
    if asked is None:
        return None
    if not any(
        is_decision_cue(
            reply, question=proposal.description, name=_name(engine, proposal.persona_id)
        )
        for proposal in asked.open_here
    ):
        return None
    if not asked.certain:
        return _ask_which(
            engine,
            sink,
            asked.open_here,
            owner_id=owner_id,
            conversation_id=conversation_id,
            reply=reply,
        )
    [proposal] = asked.open_here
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


def _name(engine: Engine, persona_id: str) -> str:
    persona = resolve_persona_tag(engine, persona_id)
    return persona.display_name if persona is not None else ""


def answer_in_words(answered: AnsweredApproval) -> str:
    """What a chat app replies to an answer. Never empty: some apps refuse an empty message."""
    if answered.question is not None:
        return answered.question
    outcome = answered.outcome
    if outcome.failed:
        said = "I tried, but it didn't work."
    elif outcome.executed:
        said = "OK, I went ahead."
    elif outcome.outcome is DecisionType.DENY and outcome.note != "race_lost":
        said = "OK, I'll leave it."
    else:
        return "That was already answered."
    return " ".join(filter(None, (said, _WAITS.get(outcome.note))))


@dataclass(frozen=True)
class _Asked:
    """The open approvals of a chat whose newest message is a question about one of them.

    ``certain`` when there is only one, the question is known by its id to be the one about it, and
    the reply came to the conversation that asked.
    """

    open_here: list[ActionProposal]
    certain: bool


def _asked_last(engine: Engine, *, owner_id: str, conversation_id: str) -> _Asked | None:
    """What the newest thing the persona said in this chat asked for, if it was a question."""
    approvals = ApprovalStore(engine)
    open_here = approvals.list_pending_for_conversation(owner_id, conversation_id)
    if not open_here:
        return None
    with rls_connection(engine, owner_id) as conn:
        newest = conn.execute(
            select(messages_t)
            .where(
                on_the_same_screen(messages_t.c.conversation_id, conversation_id),
                messages_t.c.role == "assistant",
                messages_t.c.superseded_at.is_(None),
            )
            .order_by(messages_t.c.created_at.desc(), messages_t.c.id.desc())
            .limit(1)
        ).first()
    if newest is None:
        return None
    asked_id = approvals.asked_by(owner_id, newest.id)
    if any(proposal.proposal_id == asked_id for proposal in open_here):
        certain = len(open_here) == 1 and newest.conversation_id == conversation_id
        return _Asked(open_here, certain=certain)
    # A reply of the model is never the question, however it begins: only a message the persona
    # sent by itself is.
    if newest.originated and any(reads_like_question(newest.content, p) for p in open_here):
        return _Asked(open_here, certain=False)
    return None


def _ask_which(
    engine: Engine,
    sink: MessagesTurnSink,
    open_here: list[ActionProposal],
    *,
    owner_id: str,
    conversation_id: str,
    reply: str,
) -> AnsweredApproval:
    """Do nothing yet, and ask. With one open approval a yes to this counts; with more, the
    Approvals page is the place, where each has its own button."""
    only = open_here[0] if len(open_here) == 1 else None
    question = (
        render_which_one(open_here) if only is None else render_approval_message("clarify", only)
    )
    message_id = sink.open_turn(
        conversation_id=conversation_id,
        user_message=reply,
        channel=None,
        images=None,
        reply=question,
    )
    if only is not None:
        with rls_connection(engine, owner_id) as conn:
            remember_asked_in(only.proposal_id, conn, conversation_id, message_id)
    return AnsweredApproval(
        outcome=ResolutionOutcome(outcome=None, note="which_one"),
        status=ProposalStatus.PENDING,
        question=question,
    )
