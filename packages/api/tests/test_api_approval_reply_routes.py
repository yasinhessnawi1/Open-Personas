"""A chat reply counts as the answer to an approval only when it is one (R9-405, R9-406).

A persona asks "I'd like to send the email to Kari. Yes to go ahead, no to skip it." and the
question stays open while the chat goes on. One decision word anywhere in a later message used to
be enough: "ok thanks" ran the action, and two ordinary questions refused it. Everything runs
through the real route, store, resolver and notifier; only the action, the worker's queue and the
model are stand-ins.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from _community_chat import (
    SOUP,
    Chat,
    Encoder,
    Loop,
    NoMemory,
    approval_notifier,
    ask_approval,
    community_client,
    create_persona,
    frames,
    said,
)
from persona.approvals import ProposalStatus
from persona_api.approvals import ApprovalStore, ExecutedAction
from persona_api.config import Edition
from persona_api.db.models import approval_proposals as proposals_t
from persona_api.db.models import connector_conversations as connector_conversations_t
from persona_api.db.models import personas as personas_t
from persona_api.jobs.queue import JobQueue
from persona_api.services import origination_adapters
from persona_api.services.approval_resolution_service import ApprovalResolutionService
from sqlalchemy import insert, select, update

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Mapping
    from pathlib import Path

    from fastapi.testclient import TestClient
    from persona.backends.types import StreamChunk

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
    """A new chat. Questions the test before left open are closed: they belong to one person."""
    opened = Chat.open(client, persona_id, Loop(_ENCODER), monkeypatch)
    with opened.state.rls_engine.begin() as conn:
        conn.execute(update(proposals_t).values(status="expired"))
    return opened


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


@pytest.mark.parametrize("reply", ["yes", "Yes, go ahead!", "yes please", "ja"])
def test_a_yes_right_after_the_question_runs_the_action(
    chat: Chat, persona_id: str, action: _Action, reply: str
) -> None:
    proposal_id = ask_approval(chat, persona_id)
    assert chat.shown() == [("assistant", _QUESTION)]

    answer = chat.answer(reply)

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

    [(_event, data)] = frames(chat.answer(reply))

    assert data["outcome"] == "deny"
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.DENIED, [reply])


@pytest.mark.parametrize(
    "reply",
    [
        "No, wait",
        "yes, tomorrow",
        "yes but change the subject",
        "ok thanks",
        "Yes\n\nBest regards,\nKari",
    ],
)
def test_an_unclear_decision_is_asked_once_more_and_the_person_sees_it(
    chat: Chat, persona_id: str, action: _Action, reply: str
) -> None:
    proposal_id = ask_approval(chat, persona_id)

    asked_again = chat.answer(reply)

    # In the answer itself, and saved: the page need not load the chat again to show it.
    assert said(asked_again) == _ASKED_AGAIN
    assert chat.shown()[-1] == ("assistant", _ASKED_AGAIN)
    # The page sends this id with the next message.
    assert frames(asked_again)[-1][1]["message_id"] == chat.messages()[-1]["id"]
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [reply])

    chat.answer("yes")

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

    assert said(chat.answer(message)) == SOUP
    assert said(chat.answer(message)) == SOUP

    assert chat.loop.asked == [message, message]
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


@pytest.mark.parametrize("message", ["ok thanks", "yes please", "no", "send it"])
def test_a_yes_or_no_to_something_else_leaves_the_question_open(
    chat: Chat, persona_id: str, action: _Action, message: str
) -> None:
    """The persona has said something since. The reply is about that."""
    proposal_id = ask_approval(chat, persona_id)
    assert said(chat.answer("What is a good soup for a cold day?")) == SOUP

    assert said(chat.answer(message)) == SOUP
    assert said(chat.answer(message)) == SOUP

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
    assert said(chat.answer("no, wait")) == _ASKED_AGAIN

    assert said(chat.answer("What does the email say?")) == SOUP

    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, ["no, wait"])


# -- which one was asked -----------------------------------------------------------------


_WHICH_ONE = "I can't tell what your answer is about"


@pytest.mark.parametrize("reply", ["yes", "no", "yes, tomorrow"])
@pytest.mark.parametrize("newer", ["Send the invoice to Ola", "Send the email to Kari"])
def test_with_two_open_questions_a_yes_or_no_does_nothing_and_the_persona_asks(
    chat: Chat, persona_id: str, action: _Action, newer: str, reply: str
) -> None:
    """The newest question saved need not be the one the person has read."""
    waiting = [ask_approval(chat, persona_id), ask_approval(chat, persona_id, do=newer)]

    answer = said(chat.answer(reply))

    assert _WHICH_ONE in answer
    assert "send the email to Kari" in answer
    assert newer[0].lower() + newer[1:] in answer
    assert "Approvals page" in answer
    assert chat.shown()[2:] == [("user", reply), ("assistant", answer)]
    assert action.done == []
    assert [_record(chat, p) for p in waiting] == [(ProposalStatus.PENDING, [])] * 2


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("Run `pay` with amount=10", "Run `pay` with amount=100"),
        ("Run `pay` with amount=100", "Run `pay` with amount=10"),
        ("Send the email to Kari", "Send the email to Kari"),
    ],
)
def test_a_yes_to_a_reminder_of_the_older_question_does_nothing_either(
    chat: Chat, persona_id: str, action: _Action, older: str, newer: str
) -> None:
    first = ask_approval(chat, persona_id, do=older)
    second = ask_approval(chat, persona_id, do=newer)
    store = ApprovalStore(chat.state.rls_engine)
    asyncio.run(approval_notifier(chat).remind(store.get_proposal(_owner(chat, first), first)))

    assert _WHICH_ONE in said(chat.answer("yes"))

    assert action.done == []
    assert [_record(chat, p) for p in (first, second)] == [(ProposalStatus.PENDING, [])] * 2


def test_when_the_other_one_is_answered_elsewhere_a_yes_to_the_reminder_counts(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    first = ask_approval(chat, persona_id, do="Run `pay` with amount=10")
    second = ask_approval(chat, persona_id, do="Run `pay` with amount=100")
    store = ApprovalStore(chat.state.rls_engine)
    owner_id = _owner(chat, first)
    store.transition_proposal(
        owner_id,
        second,
        expected=ProposalStatus.PENDING,
        new=ProposalStatus.DENIED,
        now=datetime.now(UTC),
    )
    asyncio.run(approval_notifier(chat).remind(store.get_proposal(owner_id, first)))

    chat.answer("yes")

    assert len(action.done) == 1
    assert _record(chat, first) == (ProposalStatus.CONSUMED, ["yes"])


def test_a_reply_that_begins_like_the_question_is_not_the_question(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    proposal_id = ask_approval(chat, persona_id)
    chat.state.chat_turn_sink.open_turn(
        conversation_id=chat.conversation_id,
        user_message="What is next?",
        channel=None,
        images=None,
        reply=f"{_QUESTION} Shall I tell you about soup first?",
    )

    assert said(chat.answer("yes")) == SOUP

    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


def _forget_the_messages(chat: Chat) -> None:
    """As for a question from before the ids were kept."""
    with chat.state.rls_engine.begin() as conn:
        conn.execute(update(proposals_t).values(asked_in_message_id=None))


def test_a_yes_to_a_question_without_an_id_is_asked_once_more(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    proposal_id = ask_approval(chat, persona_id)
    _forget_the_messages(chat)

    assert said(chat.answer("yes")) == _ASKED_AGAIN
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])
    assert chat.shown()[1:] == [("user", "yes"), ("assistant", _ASKED_AGAIN)]

    chat.answer("yes")
    assert len(action.done) == 1
    assert _record(chat, proposal_id) == (ProposalStatus.CONSUMED, ["yes"])


def test_a_question_and_its_id_are_saved_together_or_not_at_all(
    chat: Chat, persona_id: str, action: _Action, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fails(*_a: object) -> None:
        raise RuntimeError("the database is away")

    monkeypatch.setattr(origination_adapters, "remember_asked_in", _fails)

    with pytest.raises(RuntimeError):
        ask_approval(chat, persona_id)

    assert chat.shown() == []
    assert action.done == []


def test_a_yes_from_a_page_that_has_not_shown_the_question_is_asked_once_more(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    """The question arrived while the page showed something older."""
    _user_id, older = chat.seed("What is a good soup?")
    proposal_id = ask_approval(chat, persona_id)

    asked = chat.send("yes", last_message_id=older)

    assert said(asked) == _ASKED_AGAIN
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])

    chat.send("yes", last_message_id=frames(asked)[-1][1]["message_id"])

    assert len(action.done) == 1
    assert _record(chat, proposal_id) == (ProposalStatus.CONSUMED, ["yes"])


def test_a_yes_from_a_client_that_does_not_say_what_it_shows_is_asked_again(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    proposal_id = ask_approval(chat, persona_id)

    assert said(chat.send("yes")) == _ASKED_AGAIN
    assert said(chat.send("yes")) == _ASKED_AGAIN

    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


def test_an_open_question_in_another_chat_makes_a_yes_unsure(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    _new_chat, elsewhere = _chat_it_was_asked_in(chat, persona_id, do="Send the invoice to Ola")
    here = ask_approval(chat, persona_id)

    answer = said(chat.answer("yes"))

    assert _WHICH_ONE in answer
    assert "send the invoice to Ola" in answer
    assert action.done == []
    assert [_record(chat, p) for p in (elsewhere, here)] == [(ProposalStatus.PENDING, [])] * 2


# -- a yes in more words -----------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    ["ja, gjør det", "ja gjerne", "yes, of course", "Sigrid, yes"],
)
def test_a_clear_yes_in_more_words_runs_the_action(
    chat: Chat, persona_id: str, action: _Action, reply: str
) -> None:
    proposal_id = ask_approval(chat, persona_id)

    chat.answer(reply)

    assert len(action.done) == 1
    assert _record(chat, proposal_id) == (ProposalStatus.CONSUMED, [reply])


def test_a_second_unclear_yes_is_no_refusal(chat: Chat, persona_id: str, action: _Action) -> None:
    proposal_id = ask_approval(chat, persona_id)

    assert said(chat.answer("yes, tomorrow")) == _ASKED_AGAIN
    assert said(chat.answer("yes, on Monday")) == _ASKED_AGAIN

    assert action.done == []
    status, _replies = _record(chat, proposal_id)
    assert status is ProposalStatus.PENDING


# -- where it was asked (R9-406) ---------------------------------------------------------


def _chat_it_was_asked_in(
    chat: Chat, persona_id: str, *, do: str = "Send the email to Kari"
) -> tuple[Chat, str]:
    """A task from the calendar asks for a yes. Its question opens a chat of its own."""
    proposal_id = ask_approval(chat, persona_id, do=do, linked=False)
    asked_in = ApprovalStore(chat.state.rls_engine).asked_in(_owner(chat, proposal_id), proposal_id)
    assert asked_in not in (None, chat.conversation_id)
    return Chat(chat.client, str(asked_in), chat.loop), proposal_id


def test_a_yes_works_in_the_new_chat_a_calendar_task_asked_in(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    new_chat, proposal_id = _chat_it_was_asked_in(chat, persona_id)
    assert new_chat.shown() == [("assistant", _QUESTION)]

    new_chat.answer("yes")

    assert len(action.done) == 1
    assert _record(chat, proposal_id) == (ProposalStatus.CONSUMED, ["yes"])
    assert said(new_chat.answer("yes")) == SOUP  # nothing left to answer
    assert len(action.done) == 1


@pytest.mark.usefixtures("action")
def test_a_yes_in_another_chat_is_no_answer(chat: Chat, persona_id: str) -> None:
    _new_chat, proposal_id = _chat_it_was_asked_in(chat, persona_id)

    assert said(chat.answer("yes")) == SOUP

    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


@pytest.mark.usefixtures("action")
def test_the_second_question_comes_in_the_same_new_chat(chat: Chat, persona_id: str) -> None:
    new_chat, _proposal_id = _chat_it_was_asked_in(chat, persona_id)

    new_chat.answer("no, wait")

    assert [text for _role, text in new_chat.shown()] == [_QUESTION, "no, wait", _ASKED_AGAIN]


def test_a_deleted_chat_is_not_where_the_answer_goes(chat: Chat, persona_id: str) -> None:
    new_chat, proposal_id = _chat_it_was_asked_in(chat, persona_id)

    deleted = chat.client.delete(f"/v1/conversations/{new_chat.conversation_id}")

    assert deleted.is_success, deleted.text
    store = ApprovalStore(chat.state.rls_engine)
    assert store.asked_in(_owner(chat, proposal_id), proposal_id) is None


# -- an action that was edited -----------------------------------------------------------


def _decide(chat: Chat, proposal_id: str, **body: object) -> dict[str, object]:
    """A click on the Approvals page."""
    answer = chat.client.post(f"/v1/approvals/{proposal_id}/decision", json=body)
    assert answer.is_success, answer.text
    return dict(answer.json())


def _card(chat: Chat, proposal_id: str) -> dict[str, object]:
    return dict(chat.client.get(f"/v1/approvals/{proposal_id}").json())


_TO_EVE = {"to": "eve@example.com"}


def test_two_open_inbox_tabs_the_older_one_cannot_approve_the_edit(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    proposal_id = ask_approval(chat, persona_id)
    shown_in_both = _card(chat, proposal_id)["version"]
    edited = _decide(
        chat, proposal_id, decision="modify", edited_arguments=_TO_EVE, version=shown_in_both
    )
    assert (edited["outcome"], edited["note"]) == ("modify", "reconfirm")

    for refused in (
        {"decision": "approve", "version": shown_in_both},
        {"decision": "approve"},  # a client that sends no version
        {"decision": "modify", "edited_arguments": {"to": "ola@example.com"}, "version": 1},
    ):
        answer = _decide(chat, proposal_id, **refused)
        assert (answer["outcome"], answer["executed"]) == (None, False)
        assert (answer["note"], answer["status"]) == ("changed", "pending")
    assert action.done == []

    now_shown = _card(chat, proposal_id)
    assert now_shown["arguments"] == _TO_EVE
    done = _decide(chat, proposal_id, decision="approve", version=now_shown["version"])

    assert done["executed"] is True
    assert action.done == [("send_email", _TO_EVE)]


def test_a_no_from_an_older_tab_still_refuses(chat: Chat, persona_id: str, action: _Action) -> None:
    proposal_id = ask_approval(chat, persona_id)
    _decide(chat, proposal_id, decision="modify", edited_arguments=_TO_EVE, version=1)

    assert _decide(chat, proposal_id, decision="deny", version=1)["outcome"] == "deny"
    assert action.done == []


@pytest.mark.parametrize("moment", ["get_proposal", "record_decision"])
def test_an_edit_while_a_yes_is_being_read_runs_neither_version(
    chat: Chat,
    persona_id: str,
    action: _Action,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    """The edit lands after the question was matched: before the resolver reads the action, or
    between that read and the write that takes it for execution."""
    proposal_id = ask_approval(chat, persona_id)
    real = getattr(ApprovalStore, moment)
    edits = 0

    def _edited_meanwhile(self: ApprovalStore, owner_id: str, *args: object) -> object:
        nonlocal edits
        edits += 1
        if edits == 1:
            self.revise_pending_payload(
                owner_id,
                proposal_id,
                arguments=dict(_TO_EVE),
                description="Send the email to Eve",
                now=datetime.now(UTC),
            )
        return real(self, owner_id, *args)

    monkeypatch.setattr(ApprovalStore, moment, _edited_meanwhile)

    answer = chat.answer("yes")

    assert action.done == []
    assert "send the email to Eve" in said(answer)
    assert frames(answer)[-1][1]["message_id"] == chat.messages()[-1]["id"]
    assert _card(chat, proposal_id)["status"] == "pending"

    chat.answer("yes")
    assert action.done == [("send_email", _TO_EVE)]


# -- a channel where only the Approvals page approves -------------------------------------


def _held_on(platform: str, chat: Chat, persona_id: str) -> None:
    with chat.state.rls_engine.begin() as conn:
        owner_id = conn.execute(
            select(personas_t.c.owner_id).where(personas_t.c.id == persona_id)
        ).scalar_one()
        conn.execute(
            insert(connector_conversations_t).values(
                id=f"cc-{chat.conversation_id}",
                owner_id=owner_id,
                platform=platform,
                channel_key=f"thread-{chat.conversation_id}",
                persona_id=persona_id,
                conversation_id=chat.conversation_id,
            )
        )


_PAGE_ONLY = ["email", "whatsapp", "sms", "a_new_channel"]


@pytest.mark.parametrize("platform", _PAGE_ONLY)
@pytest.mark.parametrize("reply", ["yes", "no", "yes, tomorrow", "Yes\n\nBest regards,\nKari"])
def test_where_only_the_page_approves_a_yes_does_nothing(
    chat: Chat, persona_id: str, action: _Action, reply: str, platform: str
) -> None:
    _held_on(platform, chat, persona_id)
    proposal_id = ask_approval(chat, persona_id)
    assert "I can't take a yes or no here" in str(chat.shown()[-1][1])

    answer = said(chat.answer(reply))

    assert "I can't take a yes or no here" in answer
    assert "send the email to Kari" in answer
    assert "Approvals page" in answer
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


@pytest.mark.parametrize("platform", _PAGE_ONLY)
@pytest.mark.parametrize("asked_here", [True, False])
def test_there_a_yes_to_something_else_goes_to_the_persona(
    chat: Chat, persona_id: str, action: _Action, platform: str, asked_here: bool
) -> None:
    """Only the question itself gets the pointer to the page. ``False``: it was asked elsewhere."""
    _held_on(platform, chat, persona_id)
    proposal_id = ask_approval(chat, persona_id, linked=asked_here)
    assert said(chat.answer("What does it say?")) == SOUP

    assert said(chat.answer("yes")) == SOUP

    assert chat.loop.asked == ["What does it say?", "yes"]
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


@pytest.mark.parametrize("platform", ["telegram", "discord", "slack"])
def test_the_chat_apps_that_approve_invite_a_yes(
    chat: Chat, persona_id: str, action: _Action, platform: str
) -> None:
    _held_on(platform, chat, persona_id)
    ask_approval(chat, persona_id)

    assert chat.shown() == [("assistant", _QUESTION)]
    chat.answer("yes")
    assert len(action.done) == 1


# -- a question that arrives while a reply is being written --------------------------------


def test_a_reply_that_ends_under_the_question_makes_a_yes_ask_again(
    chat: Chat, persona_id: str, action: _Action, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply was started before the question came, so its row is the older one. The page shows
    the reply last, and says so."""
    real = chat.loop.turn
    proposals: list[str] = []

    async def _asked_meanwhile(*args: object, **more: object) -> AsyncIterator[StreamChunk]:
        proposals.append(await asyncio.to_thread(ask_approval, chat, persona_id))
        async for chunk in real(*args, **more):  # type: ignore[arg-type]
            yield chunk

    monkeypatch.setattr(chat.loop, "turn", _asked_meanwhile)
    assert said(chat.answer("Shall we eat?")) == SOUP
    [reply_id] = [m["id"] for m in chat.messages() if m["content"] == SOUP]
    assert chat.shown()[-1] == ("assistant", _QUESTION)

    asked_again = chat.send("yes", last_message_id=reply_id)

    assert said(asked_again) == _ASKED_AGAIN
    assert action.done == []
    assert _record(chat, proposals[0]) == (ProposalStatus.PENDING, [])


# -- a person in distress -----------------------------------------------------------------


def test_a_person_in_distress_gets_the_model_and_the_question_stays_open(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    """ "no, ..." opens like an answer. It got "Just to be sure: should I send the email?"."""
    proposal_id = ask_approval(chat, persona_id)

    assert said(chat.answer("no, i can't go on")) == SOUP

    assert chat.loop.asked == ["no, i can't go on"]
    assert action.done == []
    assert _record(chat, proposal_id) == (ProposalStatus.PENDING, [])


def test_an_ordinary_unclear_no_is_still_asked_back(
    chat: Chat, persona_id: str, action: _Action
) -> None:
    ask_approval(chat, persona_id)

    chat.answer("no, wait with it")

    assert chat.loop.asked == []
    assert action.done == []


@pytest.mark.parametrize("answer", ["no", "nei"])
def test_a_plain_no_still_refuses_when_only_the_encoder_is_worried(
    chat: Chat, persona_id: str, action: _Action, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """The encoder is worried by many short answers. The door in front of the turn asks it."""
    monkeypatch.setattr(chat.state.crisis_help, "_encoder", SimpleNamespace(score=lambda _t: 0.6))
    proposal_id = ask_approval(chat, persona_id)

    chat.answer(answer)

    assert chat.loop.asked == []
    assert action.done == []
    assert _record(chat, proposal_id)[0] is ProposalStatus.DENIED
