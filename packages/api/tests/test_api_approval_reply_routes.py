"""A chat reply counts as the answer to an approval only when it is one (R9-405, R9-406).

A persona asks "I'd like to send the email to Kari. Yes to go ahead, no to skip it." and the
question stays open while the chat goes on. One decision word anywhere in a later message used to
be enough: "ok thanks" ran the action, and two ordinary questions refused it. Everything runs
through the real route, store, resolver and notifier; only the action, the worker's queue and the
model are stand-ins.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from _community_chat import (
    SOUP,
    Chat,
    Encoder,
    Loop,
    NoMemory,
    ask_approval,
    community_client,
    create_persona,
    frames,
    said,
)
from persona.approvals import ProposalStatus
from persona_api.approvals import ApprovalStore, ExecutedAction
from persona_api.config import Edition
from persona_api.jobs.queue import JobQueue
from persona_api.services.approval_resolution_service import ApprovalResolutionService

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from fastapi.testclient import TestClient

_QUESTION = (
    "I'd like to send the email to Kari. Yes to go ahead, no to skip it, or tell me what to change."
    " You can also answer on the Approvals page."
)
_ASKED_AGAIN = (
    "Just to be sure: should I send the email to Kari? Yes or no is enough."
    " You can also answer on the Approvals page."
)
_ENCODER = Encoder()


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    with community_client(tmp_path_factory.mktemp("approval-reply"), _ENCODER) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def persona_id(client: TestClient) -> str:
    return create_persona(client)


@pytest.fixture
def chat(client: TestClient, persona_id: str, monkeypatch: pytest.MonkeyPatch) -> Chat:
    return Chat.open(client, persona_id, Loop(_ENCODER), monkeypatch)


class _Action:
    """Stands in for the tool that sends the email."""

    def __init__(self) -> None:
        self.done: list[tuple[str, dict[str, object]]] = []

    async def execute(self, tool_name: str, arguments: Mapping[str, object]) -> ExecutedAction:
        self.done.append((tool_name, dict(arguments)))
        return ExecutedAction(summary="sent")


@pytest.fixture
def action(chat: Chat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Action:
    """The app's own approval service, with the action and the queue as stand-ins."""
    sent = _Action()
    service = ApprovalResolutionService(
        engine=chat.state.rls_engine,
        factory=SimpleNamespace(build_action_executor=lambda _persona_id: sent),  # type: ignore[arg-type]
        edition=Edition.community,
        memory_backend=SimpleNamespace(),  # type: ignore[arg-type]
        audit_root=tmp_path,
    )
    monkeypatch.setattr(service, "_episodic", NoMemory())
    monkeypatch.setattr(JobQueue, "enqueue", lambda *_a, **_k: None)  # Postgres only
    monkeypatch.setattr(chat.state, "build_approval_resolver", lambda: service, raising=False)
    return sent


def _record(chat: Chat, proposal_id: str) -> tuple[ProposalStatus, list[str]]:
    """The proposal's status, and every reply that was counted as an answer to it."""
    store = ApprovalStore(chat.state.rls_engine)
    owner_id = _owner(chat, proposal_id)
    replies = [d.verbatim_reply for d in store.list_decisions(owner_id, proposal_id)]
    return store.get_proposal(owner_id, proposal_id).status, replies


def _owner(chat: Chat, proposal_id: str) -> str:
    return ApprovalStore(chat.state.rls_engine).get_proposal("", proposal_id).owner_id


# -- an answer ---------------------------------------------------------------------------


@pytest.mark.parametrize("reply", ["yes", "Yes, go ahead!", "ok thanks", "ja"])
def test_a_yes_right_after_the_question_runs_the_action(
    chat: Chat, persona_id: str, action: _Action, reply: str
) -> None:
    proposal_id = ask_approval(chat, persona_id)
    assert chat.shown() == [("assistant", _QUESTION)]

    answer = chat.send(reply)

    assert action.done == [("send_email", {"to": "kari@example.com"})]
    assert _record(chat, proposal_id) == (ProposalStatus.CONSUMED, [reply])
    [(event, data)] = frames(answer)
    assert (event, data["kind"], data["outcome"]) == ("done", "approval_resolved", "approve")
    assert chat.shown() == [("assistant", _QUESTION), ("user", reply)]
    assert chat.loop.asked == []


@pytest.mark.parametrize("reply", ["no", "No thanks.", "skip it", "nei"])
def test_a_no_right_after_the_question_refuses_it(
    chat: Chat, persona_id: str, action: _Action, reply: str
) -> None:
    proposal_id = ask_approval(chat, persona_id)

    [(_event, data)] = frames(chat.send(reply))

    assert data["outcome"] == "deny"
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.DENIED, [reply])


@pytest.mark.parametrize("reply", ["No, wait", "yes, tomorrow", "yes but change the subject"])
def test_an_unclear_decision_is_asked_once_more_and_the_person_sees_it(
    chat: Chat, persona_id: str, action: _Action, reply: str
) -> None:
    proposal_id = ask_approval(chat, persona_id)

    asked_again = chat.send(reply)

    # In the answer itself, and saved: the page need not load the chat again to show it.
    assert said(asked_again) == _ASKED_AGAIN
    assert chat.shown()[-1] == ("assistant", _ASKED_AGAIN)
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [reply])

    chat.send("yes")

    assert len(action.done) == 1
    assert _record(chat, proposal_id) == (ProposalStatus.CONSUMED, [reply, "yes"])


# -- an ordinary message -----------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "What do you want to write to him?",
        "Do you have the final numbers?",
        "do you have the final numbers",
        "I don't know yet, what does it say?",
        "Yes, and what is the weather?",
        "How do I get from Oslo to Bergen?",
        "send me the draft first",
        "ok so I was thinking about my trip to Rome",
    ],
)
def test_a_message_right_after_the_question_that_is_no_decision(
    chat: Chat, persona_id: str, action: _Action, message: str
) -> None:
    proposal_id = ask_approval(chat, persona_id)

    assert said(chat.send(message)) == SOUP
    assert said(chat.send(message)) == SOUP

    assert chat.loop.asked == [message, message]
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


@pytest.mark.parametrize("message", ["ok thanks", "yes please", "no", "send it"])
def test_a_yes_or_no_to_something_else_leaves_the_question_open(
    chat: Chat, persona_id: str, action: _Action, message: str
) -> None:
    """The persona has said something since. The reply is about that."""
    proposal_id = ask_approval(chat, persona_id)
    assert said(chat.send("What is a good soup for a cold day?")) == SOUP

    assert said(chat.send(message)) == SOUP
    assert said(chat.send(message)) == SOUP

    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


def test_a_yes_with_a_picture_is_more_than_an_answer(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    proposal_id = ask_approval(chat, persona_id)
    picture = {"workspace_path": "uploads/cat.png", "media_type": "image/png"}

    assert said(chat.send("yes", images=[picture])) == SOUP

    assert chat.loop.asked == ["yes"]
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


def test_an_ordinary_message_after_the_second_question_is_no_refusal(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    proposal_id = ask_approval(chat, persona_id)
    assert said(chat.send("no, wait")) == _ASKED_AGAIN

    assert said(chat.send("What does the email say?")) == SOUP

    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, ["no, wait"])


def test_a_yes_answers_the_question_asked_last(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    """Two tasks of one chat wait for a yes."""
    first = ask_approval(chat, persona_id, do="Send the invoice to Ola")
    second = ask_approval(chat, persona_id)

    chat.send("yes")

    assert len(action.done) == 1
    assert _record(chat, first) == (ProposalStatus.PENDING, [])
    assert _record(chat, second) == (ProposalStatus.CONSUMED, ["yes"])


# -- where it was asked (R9-406) ---------------------------------------------------------


def _chat_it_was_asked_in(chat: Chat, persona_id: str) -> tuple[Chat, str]:
    """A task from the calendar asks for a yes. Its question opens a chat of its own."""
    proposal_id = ask_approval(chat, persona_id, linked=False)
    asked_in = ApprovalStore(chat.state.rls_engine).asked_in(_owner(chat, proposal_id), proposal_id)
    assert asked_in not in (None, chat.conversation_id)
    return Chat(chat.client, str(asked_in), chat.loop), proposal_id


def test_a_yes_works_in_the_new_chat_a_calendar_task_asked_in(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    new_chat, proposal_id = _chat_it_was_asked_in(chat, persona_id)
    assert new_chat.shown() == [("assistant", _QUESTION)]

    new_chat.send("yes")

    assert len(action.done) == 1
    assert _record(chat, proposal_id) == (ProposalStatus.CONSUMED, ["yes"])
    assert said(new_chat.send("yes")) == SOUP  # nothing left to answer
    assert len(action.done) == 1


@pytest.mark.usefixtures("action")
def test_a_yes_in_another_chat_is_no_answer(chat: Chat, persona_id: str) -> None:
    _new_chat, proposal_id = _chat_it_was_asked_in(chat, persona_id)

    assert said(chat.send("yes")) == SOUP

    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


@pytest.mark.usefixtures("action")
def test_the_second_question_comes_in_the_same_new_chat(chat: Chat, persona_id: str) -> None:
    new_chat, _proposal_id = _chat_it_was_asked_in(chat, persona_id)

    new_chat.send("no, wait")

    assert [text for _role, text in new_chat.shown()] == [_QUESTION, "no, wait", _ASKED_AGAIN]


def test_a_deleted_chat_is_not_where_the_answer_goes(chat: Chat, persona_id: str) -> None:
    new_chat, proposal_id = _chat_it_was_asked_in(chat, persona_id)

    deleted = chat.client.delete(f"/v1/conversations/{new_chat.conversation_id}")

    assert deleted.is_success, deleted.text
    store = ApprovalStore(chat.state.rls_engine)
    assert store.asked_in(_owner(chat, proposal_id), proposal_id) is None
