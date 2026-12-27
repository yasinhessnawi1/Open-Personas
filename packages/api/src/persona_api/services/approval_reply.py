"""A chat reply that answers an approval question (R9-405).

A persona that needs a yes asks for it in a chat, and the question stays open for days while the
chat goes on. The next message there may be the answer, or it may be about something else. It is
the answer only when both hold:

* the question is the newest thing the persona said in that chat, and
* the whole message is a decision (:func:`persona.approvals.is_decision_cue`).

Approving needs certainty, so the persona only acts when nothing else can be meant: one approval of
this person is open, in any chat and with any persona; its question is the newest thing said here;
and the person had it before they answered. The web tells that with the id of the last message on
the page, since a question can arrive there unseen. For a chat app it is the time at which the app
had taken the question, which must be before the reply came. The question is known by the id of the
message that asked it, never by its text. In every other case nothing is done and the persona asks.
On a channel outside ``APPROVING_CHANNELS`` (email, SMS, WhatsApp) nothing is ever approved: the
persona points to the Approvals page.

A message whose words show distress is never the answer, however it begins. The crisis encoder
alone does not count here: it is also worried by a plain "no", which must refuse.

Anything else is an ordinary message. The question stays open, on the Approvals page too, and an
ordinary message never counts toward a refusal.

One function for the web chat and the chat apps. The web renders the outcome itself; a chat app
sends :func:`answer_in_words`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from persona.approvals import DecisionType, ProposalStatus, is_decision_cue
from persona.jobs.worker_presence import (
    APPROVAL_DONE_NO_LIVE_WORKER_NOTE,
    DECLINE_KEPT_NO_LIVE_WORKER_NOTE,
)
from persona_runtime.safety_intercept import classify_user_message
from sqlalchemy import select

from persona_api.approvals.resolver import ACTION_CHANGED, ResolutionOutcome
from persona_api.approvals.store import ApprovalStore, on_the_same_screen, remember_asked_in
from persona_api.db.engine import rls_connection
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.services.origination_adapters import (
    reads_like_question,
    render_approval_message,
    render_which_one,
    resolve_persona_tag,
)
from persona_api.services.origination_delivery import takes_approvals
from persona_api.services.worker_gate import (
    APPROVAL_DONE_NO_LIVE_WORKER,
    DECLINE_KEPT_NO_LIVE_WORKER,
)
from persona_api.tasks.hold import (
    APPROVAL_HELD_AT_THE_CAP,
    APPROVAL_HELD_WHILE_PAUSED,
    APPROVAL_HOLD_FAILED,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.approvals import ActionProposal
    from sqlalchemy import Engine, Row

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
    DECLINE_KEPT_NO_LIVE_WORKER: DECLINE_KEPT_NO_LIVE_WORKER_NOTE,
}


@dataclass(frozen=True)
class AnsweredApproval:
    """What a reply did to the approval it answered.

    Attributes:
        outcome: What the resolver did.
        status: The proposal's stored status afterwards.
        question: What the persona asks back, when the reply was not a plain yes or no, or when it
            was one and nobody can tell to what.
        question_id: The id of the message that holds ``question``, for the page to send back.
    """

    outcome: ResolutionOutcome
    status: ProposalStatus
    question: str | None = None
    question_id: str | None = None


async def answer_approval(
    *,
    engine: Engine,
    sink: MessagesTurnSink,
    build_service: Callable[[], ApprovalResolutionService],
    owner_id: str,
    conversation_id: str,
    reply: str,
    last_shown_id: str | None = None,
    received_at: datetime | None = None,
    approvals_url: str = "",
) -> AnsweredApproval | None:
    """Resolve the open question of this conversation with ``reply``, if it is an answer to it.

    ``None`` when it is not: the caller then runs an ordinary turn with the message, and the
    open question stays as it is. A reply that is an answer is saved in the chat and goes through
    the same ``resolve(channel="chat")`` as every other surface (one floor, one status CAS).

    ``last_shown_id`` is the last message the person's page showed (web). ``received_at`` is when
    their message came (chat apps). With neither, the persona asks.
    """
    store = ApprovalStore(engine)
    waiting = store.list_pending_for_owner(owner_id)
    if not any(
        is_decision_cue(reply, question=p.description, name=_name(engine, p.persona_id))
        for p in waiting
    ):
        return None
    # "no, i can't go on" opens like an answer. A person in distress gets the model's careful
    # answer, and the question stays open.
    if classify_user_message(reply).in_distress:
        return None
    newest = _said_last(engine, owner_id, conversation_id)
    if newest is None:
        return None
    asked_id = store.asked_by(owner_id, newest.id)
    if asked_id not in {p.proposal_id for p in waiting} and not (
        # A reply of the model is never the question, however it begins: only a message the
        # persona sent by itself is.
        newest.originated and any(reads_like_question(newest.content, p) for p in waiting)
    ):
        return None
    if not takes_approvals(engine, owner_id, conversation_id):
        named = _with_names(engine, owner_id, conversation_id, waiting)
        text = render_which_one(named, page_only=True, approvals_url=approvals_url)
        return _ask_back(sink, text, conversation_id, reply)
    here = store.list_pending_for_conversation(owner_id, conversation_id)
    if len(waiting) > 1 or len(here) != 1:
        named = _with_names(engine, owner_id, conversation_id, waiting)
        return _ask_back(sink, render_which_one(named), conversation_id, reply)
    [proposal] = here
    question = store.question(owner_id, proposal.proposal_id)
    delivered_at = question.delivered_at
    seen = last_shown_id == newest.id or (
        received_at is not None and delivered_at is not None and delivered_at < received_at
    )
    if question.message_id != newest.id or newest.conversation_id != conversation_id or not seen:
        text = render_approval_message("clarify", proposal)
        asked = _ask_back(sink, text, conversation_id, reply)
        with rls_connection(engine, owner_id) as conn:
            remember_asked_in(proposal, conn, conversation_id, str(asked.question_id))
        return asked
    # Saved so the chat shows it. No assistant row: what the persona says next is the question
    # asked once more, or what the task's next leg has to tell.
    sink.append_user_message(conversation_id=conversation_id, content=reply)
    outcome = await build_service().resolve(
        owner_id,
        proposal.proposal_id,
        reply,
        channel="chat",
        now=datetime.now(UTC),
        version=question.version,
    )
    proposal = store.get_proposal(owner_id, proposal.proposal_id)
    asked_again = {DecisionType.CLARIFY.value: "clarify", ACTION_CHANGED: "reconfirm"}.get(
        outcome.outcome.value if outcome.outcome is not None else outcome.note
    )
    if asked_again is None:
        return AnsweredApproval(outcome=outcome, status=proposal.status)
    return AnsweredApproval(
        outcome=outcome,
        status=proposal.status,
        question=render_approval_message(asked_again, proposal),
        question_id=store.question(owner_id, proposal.proposal_id).message_id,
    )


def _name(engine: Engine, persona_id: str) -> str:
    persona = resolve_persona_tag(engine, persona_id)
    return persona.display_name if persona is not None else ""


def _with_names(
    engine: Engine, owner_id: str, conversation_id: str, proposals: list[ActionProposal]
) -> list[tuple[ActionProposal, str]]:
    """Each proposal with the name of the persona that asked, "" for the one of this chat."""
    with rls_connection(engine, owner_id) as conn:
        here = conn.execute(
            select(conversations_t.c.persona_id).where(conversations_t.c.id == conversation_id)
        ).scalar()
    return [(p, "" if p.persona_id == here else _name(engine, p.persona_id)) for p in proposals]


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


def _said_last(engine: Engine, owner_id: str, conversation_id: str) -> Row[Any] | None:
    """The newest thing a persona said on the screen this conversation is read on."""
    with rls_connection(engine, owner_id) as conn:
        return conn.execute(
            select(messages_t)
            .where(
                on_the_same_screen(messages_t.c.conversation_id, conversation_id),
                messages_t.c.role == "assistant",
                messages_t.c.superseded_at.is_(None),
            )
            .order_by(messages_t.c.created_at.desc(), messages_t.c.id.desc())
            .limit(1)
        ).first()


def _ask_back(
    sink: MessagesTurnSink, question: str, conversation_id: str, reply: str
) -> AnsweredApproval:
    """Do nothing yet, and ask. Both sides are saved in the chat."""
    question_id = sink.open_turn(
        conversation_id=conversation_id,
        user_message=reply,
        channel=None,
        images=None,
        reply=question,
    )
    return AnsweredApproval(
        outcome=ResolutionOutcome(outcome=None, note="which_one"),
        status=ProposalStatus.PENDING,
        question=question,
        question_id=question_id,
    )
