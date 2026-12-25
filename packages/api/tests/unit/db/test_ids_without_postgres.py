"""A row gets its id on SQLite too, also from an insert that names none.

The id columns had a server default that only Postgres can run. On SQLite, the database of a
self-hosted install unless another is chosen, every insert that relied on it failed. The job
queue was one of them, and a chat queues a job after each answer: the answer was saved, and then
the stream ended without ``done``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from persona.backends.types import StreamChunk
from persona.schema.conversation import Conversation
from persona_api.background.chat_turn_worker import ChatTurnRegistry
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import metadata
from persona_api.jobs.queue import JobQueue

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_OWNER = "user_ids"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "ids.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="ids@example.com")
    yield eng
    eng.dispose()


def test_every_id_that_postgres_makes_is_also_made_in_python() -> None:
    only_postgres = [
        f"{table.name}.{column.name}"
        for table in metadata.tables.values()
        for column in table.columns
        if column.server_default is not None
        and "gen_random_uuid" in str(getattr(column.server_default, "arg", ""))
        and column.default is None
    ]
    assert only_postgres == []


def test_a_job_is_queued_once_on_sqlite(engine: Engine) -> None:
    queue = JobQueue(engine)
    first = queue.enqueue(type="t", owner_id=_OWNER, payload={"a": 1}, idempotency_key="k")
    again = queue.enqueue(type="t", owner_id=_OWNER, payload={"a": 2}, idempotency_key="k")
    other = queue.enqueue(type="t", owner_id=_OWNER, payload={"a": 3}, idempotency_key="l")

    assert first is not None
    assert first.id
    assert first.payload == {"a": 1}
    assert again is None
    assert other is not None
    assert other.id != first.id


class _Loop:
    last_turn_served = True
    last_turn_cost_cents = 0.0
    last_turn_cost_basis = "estimate_static"

    async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
        yield StreamChunk(delta="Soup.", is_final=True)


class _Sink:
    def checkpoint(self, **_kwargs: object) -> None:
        return None

    def finalize(self, **_kwargs: object) -> None:
        return None


@pytest.mark.asyncio
async def test_a_chat_answer_ends_with_done_on_sqlite(engine: Engine) -> None:
    registry = ChatTurnRegistry(
        sink=_Sink(),  # type: ignore[arg-type]
        job_queue=JobQueue(engine),
        delivers_streamed_text_on_error=True,
    )
    handle = registry.start(
        conversation_id="conv_ids",
        owner_id=_OWNER,
        assistant_message_id="msg_ids",
        loop=_Loop(),  # type: ignore[arg-type]
        conversation=Conversation(conversation_id="conv_ids", persona_id="p_ids", messages=[]),
        user_message="hello",
    )
    assert handle.task is not None
    await handle.task

    sent = []
    while (item := handle.events.get_nowait()) is not None:
        sent.append(item[0])
    assert sent[-1] == "done"
