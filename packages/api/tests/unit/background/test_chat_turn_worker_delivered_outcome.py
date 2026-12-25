"""A delivered-but-unsaved turn keeps its outcome on its message row (R9-333).

R9-316 / ASK-50 tells the web user, through the ``turn_unsaved`` error frame, that a
charged turn's answer was delivered, so they do not send it again and pay twice. The
frame only reaches a client that is still listening. A page refresh, or a reattach
after the stream dropped just before the frame, reads the saved row instead, and an
``error`` row alone cannot say whether its answer was delivered. So the worker writes
the outcome onto the row itself: the row's persisted event log (``stream_events``,
served to the web as ``events``) ends with a ``turn_outcome`` entry carrying the
frame's code, exactly when the frame says ``turn_unsaved``. Every other terminal row
is written as before.

This needs no migration: ``stream_events`` is a JSON column already on the row and
already read back by the conversation GET, and its hybrid log already carries
worker-authored ``kind`` entries next to the RunEvent dumps. ``streaming_status`` could
not carry it without one (its CHECK constraint fixes the vocabulary), and ``error``
alone cannot tell the two failures apart.

The row survives only when the conversation does: a write-back refused because the
conversation was deleted (or forgotten) cascades the row away with it, so there is
nothing to come back to. The case this covers is a write-back that failed while the
conversation still exists (a database fault on the ``turn_logs`` insert).
"""

# ruff: noqa: ARG002 (scripted-loop signatures mirror ConversationLoop.turn).

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from persona.backends.types import StreamChunk
from persona.schema.conversation import Conversation
from persona_api.background.chat_turn_worker import (
    TURN_OUTCOME_KIND,
    ChatTurnRegistry,
    turn_outcome_entry,
)
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import personas as personas_t
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import chat_service
from persona_api.services.chat_turn_sink import MessagesTurnSink
from persona_api.services.user_facing_errors import TURN_UNSAVED_CODE
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from persona_runtime.agentic.events import RunEvent
    from sqlalchemy import Engine

_OWNER = "user_r9_333"
_PERSONA = "p_r9_333"
_CONV = "conv_r9_333"
_MSG = "msg_r9_333"

_DELIVERED = {"kind": TURN_OUTCOME_KIND, "code": TURN_UNSAVED_CODE}


class _WriteBackError(Exception):
    """Stands in for a ``turn_logs`` insert that failed on a database fault."""


class _FailingLoop:
    """Streams an answer, then fails: after serving it (write-back) or before."""

    def __init__(self, *, served: bool, deltas: tuple[str, ...] = ("the whole answer",)) -> None:
        self._served = served
        self._deltas = deltas
        self.last_turn_served = False
        self.last_turn_cost_cents: float | None = None
        self.last_turn_cost_basis: str | None = None

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **_kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        for delta in self._deltas:
            yield StreamChunk(delta=delta)
        if self._served:
            self.last_turn_cost_cents = 5.3
            self.last_turn_cost_basis = "estimate_static"
            self.last_turn_served = True
        raise _WriteBackError("turn_logs insert failed")


class _CompleteLoop:
    last_turn_served = True
    last_turn_cost_cents = 5.3
    last_turn_cost_basis = "estimate_static"

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **_kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        yield StreamChunk(delta="ok", is_final=True)


class _RecordingSink:
    """Records each finalize's status and event log."""

    def __init__(self) -> None:
        self.finals: list[tuple[str, list[dict[str, object]]]] = []

    def checkpoint(self, **_kwargs: object) -> None:
        return None

    def finalize(self, **kwargs: object) -> None:
        events = kwargs["events"]
        assert isinstance(events, list)
        self.finals.append((str(kwargs["status"]), list(events)))


async def _drive(registry: ChatTurnRegistry, loop: object, *, message_id: str = _MSG) -> None:
    handle = registry.start(
        conversation_id=_CONV,
        owner_id=_OWNER,
        assistant_message_id=message_id,
        loop=loop,  # type: ignore[arg-type]
        conversation=Conversation(conversation_id=_CONV, persona_id=_PERSONA, messages=[]),
        user_message="hello",
    )
    assert handle.task is not None
    await handle.task


def _web(sink: object) -> ChatTurnRegistry:
    return ChatTurnRegistry(sink=sink, delivers_streamed_text_on_error=True)  # type: ignore[arg-type]


def _connector(sink: object) -> ChatTurnRegistry:
    return ChatTurnRegistry(sink=sink, delivers_streamed_text_on_error=False)  # type: ignore[arg-type]


def test_the_outcome_entry_carries_the_frames_code() -> None:
    assert turn_outcome_entry(TURN_UNSAVED_CODE) == _DELIVERED


@pytest.mark.asyncio
async def test_a_delivered_unsaved_turn_ends_its_saved_log_with_the_outcome() -> None:
    sink = _RecordingSink()
    await _drive(_web(sink), _FailingLoop(served=True))

    [(status, events)] = sink.finals
    assert status == "error"
    assert events[-1] == _DELIVERED
    # The streamed text is still all there, ahead of the outcome.
    assert events[:-1] == [{"kind": "text", "delta": "the whole answer"}]


@pytest.mark.asyncio
async def test_a_failure_before_serving_saves_no_outcome() -> None:
    sink = _RecordingSink()
    await _drive(_web(sink), _FailingLoop(served=False, deltas=("partial",)))

    [(status, events)] = sink.finals
    assert status == "error"
    assert all(entry.get("kind") != TURN_OUTCOME_KIND for entry in events)


@pytest.mark.asyncio
async def test_a_connector_served_failure_saves_no_outcome() -> None:
    """A connector drops the streamed text on an error frame: nothing was delivered."""
    sink = _RecordingSink()
    await _drive(_connector(sink), _FailingLoop(served=True))

    [(status, events)] = sink.finals
    assert status == "error"
    assert all(entry.get("kind") != TURN_OUTCOME_KIND for entry in events)


@pytest.mark.asyncio
async def test_a_clean_turn_saves_no_outcome() -> None:
    sink = _RecordingSink()
    await _drive(_web(sink), _CompleteLoop())

    [(status, events)] = sink.finals
    assert status == "complete"
    assert all(entry.get("kind") != TURN_OUTCOME_KIND for entry in events)


# The saved row, end to end on the community (sqlite) schema: the real sink writes it and
# the conversation GET's service reads it back, as a refresh or a reattach would.


@pytest.fixture
def engine(tmp_path: object) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "t.db")  # type: ignore[operator]
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="r9-333@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: Astrid"))
        conn.execute(insert(conversations_t).values(id=_CONV, owner_id=_OWNER, persona_id=_PERSONA))
    token = current_user_id.set(_OWNER)
    try:
        yield eng
    finally:
        current_user_id.reset(token)


def _saved_reply(engine: Engine) -> dict[str, object]:
    row = chat_service.get_conversation(rls_engine=engine, conversation_id=_CONV)
    messages = row["messages"]
    assert isinstance(messages, list)
    reply = messages[-1]
    assert isinstance(reply, dict)
    assert reply["role"] == "assistant"
    return reply


@pytest.mark.asyncio
async def test_a_refresh_reads_the_delivered_outcome_from_the_saved_row(engine: Engine) -> None:
    sink = MessagesTurnSink(engine)
    message_id = sink.open_turn(
        conversation_id=_CONV, user_message="hello", channel=None, images=None
    )
    await _drive(_web(sink), _FailingLoop(served=True), message_id=message_id)

    reply = _saved_reply(engine)
    assert reply["streaming_status"] == "error"
    assert reply["content"] == "the whole answer"
    events = reply["stream_events"]
    assert isinstance(events, list)
    assert events[-1] == _DELIVERED


@pytest.mark.asyncio
async def test_an_ordinary_failed_row_reads_back_without_an_outcome(engine: Engine) -> None:
    sink = MessagesTurnSink(engine)
    message_id = sink.open_turn(
        conversation_id=_CONV, user_message="hello", channel=None, images=None
    )
    await _drive(_web(sink), _FailingLoop(served=False), message_id=message_id)

    reply = _saved_reply(engine)
    assert reply["streaming_status"] == "error"
    events = reply["stream_events"]
    assert isinstance(events, list)
    assert all(entry.get("kind") != TURN_OUTCOME_KIND for entry in events)
