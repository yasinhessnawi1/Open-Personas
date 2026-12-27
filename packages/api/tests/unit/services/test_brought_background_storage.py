"""The record of what a turn recalled: stored with the reply, read back, and shown to no client.

The real sink and loader over the community engine.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.schema.conversation import Conversation, ConversationMessage
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.db.models import personas as personas_t
from persona_api.routes.conversations import _message_view
from persona_api.services import chat_service
from persona_api.services.chat_service import _load_conversation
from persona_api.services.chat_turn_sink import MessagesTurnSink
from persona_api.services.message_metadata import channel_for_client
from persona_runtime.background import BROUGHT_KEY, Brought
from sqlalchemy import insert, select

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_RECORD = Brought(code="c0de", episodic=("memory-id",), graph=(("node-id", "recent", "kai"),))


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "t.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id="u1", email="a@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id="p1", owner_id="u1", yaml="name: Astrid"))
        conn.execute(insert(conversations_t).values(id="c1", owner_id="u1", persona_id="p1"))
    yield eng
    eng.dispose()


def _turn(
    engine: Engine,
    said: str,
    status: str,
    *,
    replaces: tuple[str, ...] = (),
    held: dict[str, str] | None = None,
    record: Brought = _RECORD,
) -> str:
    sink = MessagesTurnSink(engine)
    reply_id = sink.open_turn(
        conversation_id="c1", user_message=said, channel=None, images=None, replaces=replaces
    )
    now = datetime.now(UTC)
    reply = ConversationMessage(
        role="assistant",
        content="reply",
        created_at=now,
        metadata={**(held or {}), **record.as_metadata()},
    )
    sink.finalize(
        conversation_id="c1",
        assistant_message_id=reply_id,
        conversation=Conversation(conversation_id="c1", persona_id="p1", messages=[reply]),
        status=status,
        content="reply",
        events=[],
        held=held if status != "complete" else None,
    )
    return reply_id


def _loaded(engine: Engine) -> list[ConversationMessage]:
    with engine.begin() as conn:
        return _load_conversation(conn, "c1").messages


def test_the_record_comes_back_with_the_reply(engine: Engine) -> None:
    _turn(engine, "hello", "complete")
    user, reply = _loaded(engine)
    assert Brought.read(reply.metadata) == _RECORD
    assert not user.metadata


@pytest.mark.parametrize("status", ["cancelled", "error", "interrupted"])
def test_a_turn_that_did_not_finish_leaves_no_record(engine: Engine, status: str) -> None:
    _turn(engine, "hello", status)
    assert all(BROUGHT_KEY not in m.metadata for m in _loaded(engine))


def test_a_client_gets_nothing_of_it(engine: Engine) -> None:
    _turn(engine, "hello", "complete")
    with engine.begin() as conn:
        stored = conn.execute(select(messages_t.c.channel)).scalars().all()
    assert "memory-id" in str(stored)
    detail = chat_service.get_conversation(rls_engine=engine, conversation_id="c1")
    views = [_message_view(m) for m in detail["messages"]]  # type: ignore[attr-defined]
    shown = "".join(v.model_dump_json() for v in views)
    assert len(views) == 2
    for secret in ("memory-id", "node-id", "c0de", BROUGHT_KEY):
        assert secret not in shown
    assert [v.channel for v in views] == [None, None]


def test_the_rest_of_the_channel_is_passed_on_as_it_is() -> None:
    record = _RECORD.as_metadata()
    for same in ({"edited_from": "m1"}, {"runtime_metadata": {"a": "b"}}, {}):
        assert channel_for_client(same) == same
    assert channel_for_client(None) is None
    mixed = {"x": 1, "runtime_metadata": {"a": "b", **record}}
    assert channel_for_client(mixed) == {"x": 1, "runtime_metadata": {"a": "b"}}
    assert channel_for_client({"runtime_metadata": record}) is None
    assert BROUGHT_KEY in mixed["runtime_metadata"], "the stored value is not changed"  # type: ignore[operator]


_HELD = {"contract_proposal": "{}", "held_question": "Shall I?"}


def test_a_held_decision_and_the_record_are_stored_side_by_side(engine: Engine) -> None:
    _turn(engine, "hello", "complete", held=_HELD)
    _, reply = _loaded(engine)
    assert reply.metadata == {**_HELD, **_RECORD.as_metadata()}


@pytest.mark.parametrize("status", ["cancelled", "error"])
def test_an_unfinished_turn_keeps_the_held_decision_and_no_record(
    engine: Engine, status: str
) -> None:
    _turn(engine, "hello", status, held=_HELD)
    assert _loaded(engine)[-1].metadata == _HELD


def test_help_in_a_crisis_keeps_the_held_decision_and_has_no_record(engine: Engine) -> None:
    MessagesTurnSink(engine).open_turn(
        conversation_id="c1",
        user_message="hello",
        channel=None,
        images=None,
        reply="help",
        held=_HELD,
    )
    assert _loaded(engine)[-1].metadata == _HELD


def test_a_replaced_answer_takes_its_record_with_it(engine: Engine) -> None:
    """Retry and Edit: the old rows are hidden, and the next prompt reads the new record."""
    _turn(engine, "one", "complete")
    old = _turn(engine, "two", "complete", record=Brought(code="old", episodic=("old-id",)))
    with engine.begin() as conn:
        asked = conn.execute(
            select(messages_t.c.id).where(messages_t.c.content == "two")
        ).scalar_one()
    new = Brought(code="new", episodic=("new-id",), stands=("c0de",))
    _turn(engine, "two, edited", "complete", replaces=(str(asked), old), record=new)
    records = [Brought.read(m.metadata) for m in _loaded(engine) if m.role == "assistant"]
    assert records == [_RECORD, new]
