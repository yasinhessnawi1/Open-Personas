"""A summary that moves in steps: what stands verbatim, when one is made, and changing over."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation, ConversationMessage

_START = datetime(2026, 1, 1, tzinfo=UTC)


class _Chat:
    """One stored chat that two managers can take turns on, as two deployments would."""

    def __init__(self) -> None:
        self.conversation = Conversation(conversation_id="c", persona_id="p")
        self.summaries = 0

    def grow(self, messages: int) -> None:
        for _ in range(messages):
            i = self.conversation.turn_count
            self.conversation.messages.append(
                ConversationMessage(
                    role="assistant" if i % 2 else "user",
                    content=f"m{i}",
                    created_at=_START + timedelta(minutes=i),
                )
            )

    def ask(self, *, in_steps: bool) -> list[str]:
        """The prompt's history as texts."""

        def summarise(messages: list[ConversationMessage]) -> str:
            self.summaries += 1
            return " ".join(str(m.content) for m in messages)

        manager = ConversationHistoryManager(in_steps=in_steps)
        return [str(m.content) for m in manager.manage(self.conversation, summarise)]

    def verbatim(self, history: list[str]) -> list[str]:
        return [text for text in history if not text.startswith("Earlier")]

    def everything(self, history: list[str]) -> list[str]:
        """Every message the prompt tells of, summarised or verbatim, in order."""
        return " ".join(history).replace("Earlier in this conversation: ", "").split()


def test_between_two_steps_the_history_only_grows_at_its_end() -> None:
    chat = _Chat()
    before = chat.ask(in_steps=True)
    steps: list[int] = []
    for turn in range(1, 21):
        chat.grow(2)
        made = chat.summaries
        now = chat.ask(in_steps=True)
        assert chat.summaries - made <= 1
        if chat.summaries > made:
            steps.append(turn)
            assert len(chat.verbatim(now)) == 5
        else:
            assert now[: len(before)] == before
        assert len(chat.verbatim(now)) <= 10
        assert chat.everything(now) == [f"m{i}" for i in range(2 * turn)]
        before = now
    # Off, there is one summary for every message from the sixth on: 15 of them.
    assert steps == [6, 9, 12, 15, 18]


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("change_at", range(1, 12))
def test_changing_over_in_a_chat_loses_and_doubles_nothing(first: bool, change_at: int) -> None:
    chat = _Chat()
    for turn in range(1, 16):
        chat.grow(2)
        history = chat.ask(in_steps=first if turn < change_at else not first)
        assert chat.everything(history) == [f"m{i}" for i in range(2 * turn)]


def test_early_steps_at_the_start_make_one_summary_and_later_ones_add_to_it() -> None:
    chat = _Chat()
    manager = ConversationHistoryManager(in_steps=True)
    for turns, segments in ((6, 1), (8, 1), (10, 1), (12, 1), (14, 1), (18, 2), (20, 3)):
        chat.grow(turns - chat.conversation.turn_count)
        history = manager.manage(
            chat.conversation, lambda ms: " ".join(str(m.content) for m in ms), early=True
        )
        assert len(history) == 6
        texts = [str(m.content) for m in history]
        assert chat.everything(texts) == [f"m{i}" for i in range(turns)]
        assert len(chat.conversation.compacted_summary.split("\n\n")) == segments
        # Without ``early`` the next turn keeps to that step.
        assert manager.boundary(chat.conversation) == turns - 5


def test_early_changes_nothing_without_steps() -> None:
    chat = _Chat()
    chat.grow(8)
    manager = ConversationHistoryManager()
    assert manager.boundary(chat.conversation, early=True) == 0


def test_when_messages_were_taken_out_the_newest_still_stand() -> None:
    """An edit far up can leave the summary covering more than the chat still has."""
    chat = _Chat()
    chat.grow(24)
    chat.ask(in_steps=True)
    assert chat.conversation.compacted_up_to == 19
    del chat.conversation.messages[14:]
    assert chat.verbatim(chat.ask(in_steps=True)) == [f"m{i}" for i in range(9, 14)]
