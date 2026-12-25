"""A chat reply that answers an approval question (R9-405).

A persona that needs a yes asks for it in a chat, and the question stays open for days while the
chat goes on. The next message there may be the answer, or it may be about something else. It is
the answer only when both hold:

* the question is the newest thing the persona said in that chat, and
* the whole message is a decision (:func:`persona.approvals.is_decision_cue`).

Which question that is, is told by the id of the message that asked it. Several approvals can wait
in one chat and their questions can read the same, so the text never decides. When the id does not
tell (a question from before the ids were kept), nothing is done and the person is asked.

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
from persona_api.approvals.store import ApprovalStore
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
    if not asked.maybe:
        return None
    persona = resolve_persona_tag(engine, asked.maybe[0].persona_id)
    name = persona.display_name if persona is not None else ""
    if not any(
        is_decision_cue(reply, question=proposal.description, name=name) for proposal in asked.maybe
    ):
        return None
    if not asked.certain:
        return _ask_which(
            engine,
            sink,
            asked.maybe,
            owner_id=owner_id,
            conversation_id=conversation_id,
            reply=reply,
        )
    [proposal] = asked.maybe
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
    """The open approvals the persona's newest message may have asked for."""

    maybe: list[ActionProposal]
    certain: bool = False


def _asked_last(engine: Engine, *, owner_id: str, conversation_id: str) -> _Asked:
    """What the newest thing the persona said in this chat asked for, if it was a question."""
    approvals = ApprovalStore(engine)
    pending = approvals.list_pending_for_conversation(owner_id, conversation_id)
    if not pending:
        return _Asked([])
    with rls_connection(engine, owner_id) as conn:
        newest = conn.execute(
            select(messages_t.c.id, messages_t.c.content, messages_t.c.originated)
            .where(
                messages_t.c.conversation_id == conversation_id,
                messages_t.c.role == "assistant",
                messages_t.c.superseded_at.is_(None),
            )
            .order_by(messages_t.c.created_at.desc(), messages_t.c.id.desc())
            .limit(1)
        ).first()
    if newest is None:
        return _Asked([])
    asked_id = approvals.asked_by(owner_id, newest.id)
    for proposal in pending:
        if proposal.proposal_id == asked_id:
            return _Asked([proposal], certain=True)
    # A reply of the model is never the question, however it begins: only a message the persona
    # sent by itself is.
    if not newest.originated:
        return _Asked([])
    return _Asked(
        [proposal for proposal in pending if reads_like_question(newest.content, proposal)]
    )


def _ask_which(
    engine: Engine,
    sink: MessagesTurnSink,
    maybe: list[ActionProposal],
    *,
    owner_id: str,
    conversation_id: str,
    reply: str,
) -> AnsweredApproval:
    """Do nothing yet, and ask. With one candidate a yes to this counts; with more, the Approvals
    page is the place, because their questions read the same here."""
    only = maybe[0] if len(maybe) == 1 else None
    question = render_which_one(maybe) if only is None else render_approval_message("clarify", only)
    message_id = sink.open_turn(
        conversation_id=conversation_id,
        user_message=reply,
        channel=None,
        images=None,
        reply=question,
    )
    if only is not None:
        ApprovalStore(engine).remember_asked_in(
            owner_id, only.proposal_id, conversation_id, message_id
        )
    return AnsweredApproval(
        outcome=ResolutionOutcome(outcome=None, note="which_one"),
        status=ProposalStatus.PENDING,
        question=question,
    )
