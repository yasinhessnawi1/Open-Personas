"""Long-op concurrency cap wired at the chat + agentic entry points (Spec R7, T9).

Proves the wiring around the durable-count admission at the two long-op entry points:

- Over-cap ⇒ ``ConcurrencyCappedError`` (the shipped 429 + ``Retry-After`` handler),
  raised BEFORE any persist — no orphan ``running`` message/run row is written (a
  post-persist refusal would wedge the one-active-turn / run surfaces), and a
  regenerate or an edit leaves the old answer where it was (R9-429).
- The worker's terminal ``finally`` release actually frees the slot (deletes the
  ``inflight_ops`` row) — the completion path the durable cap depends on.

(The admit/release/crash-safety semantics themselves are proven with real parallelism
in ``test_concurrency_caps.py``; this file proves the entry-point + worker wiring.)
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from persona_api.background.chat_turn_worker import ChatTurnHandle, ChatTurnRegistry
from persona_api.background.run_worker import RunHandle, RunRegistry
from persona_api.errors import ConcurrencyCappedError
from persona_api.jobs.queue import JobQueue
from persona_api.services import chat_service, work_dispatch_service
from persona_api.services.chat_turn_sink import MessagesTurnSink
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_USER = "u_entry"
_PERSONA = "p_entry"


@pytest.fixture
def seeded_engine(pg_engine: Engine) -> Engine:
    with pg_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:i, :e) ON CONFLICT DO NOTHING"),
            {"i": _USER, "e": f"{_USER}@x.test"},
        )
        conn.execute(
            text(
                "INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :u, 'y') "
                "ON CONFLICT DO NOTHING"
            ),
            {"p": _PERSONA, "u": _USER},
        )
    return pg_engine


def _fill_inflight(engine: Engine, op_class: str, n: int) -> None:
    with engine.begin() as conn:
        for i in range(n):
            conn.execute(
                text("INSERT INTO inflight_ops (id, user_id, op_class) VALUES (:id, :u, :c)"),
                {"id": f"{op_class}_{i}", "u": _USER, "c": op_class},
            )


def _count(engine: Engine, table: str, where: str) -> int:
    with engine.begin() as conn:
        return int(conn.execute(text(f"SELECT count(*) FROM {table} WHERE {where}")).scalar_one())


@pytest.mark.asyncio
async def test_chat_entry_over_cap_raises_before_persist(seeded_engine: Engine) -> None:
    """A user at the chat long-op cap → ConcurrencyCappedError, and NO message row is
    written (the refusal fires before ``open_turn``)."""
    engine = seeded_engine
    cap = 3
    _fill_inflight(engine, "chat", cap)

    registry = MagicMock()
    registry.get.return_value = None  # no active turn for this conversation
    sink = MagicMock()
    loop_builder = AsyncMock()  # must never be awaited — the refusal is pre-build

    with pytest.raises(ConcurrencyCappedError) as ei:
        await chat_service.start_chat_turn(
            long_op_instance="api",
            rls_engine=engine,
            sink=sink,
            registry=registry,
            loop_builder=loop_builder,
            owner_id=_USER,
            conversation_id="c_entry",
            user_message="hi",
            channel=None,
            max_concurrent_long_ops=cap,
        )
    assert ei.value.context["user_id"] == _USER
    assert "retry_after_s" in ei.value.context  # feeds the 429 Retry-After header
    sink.open_turn.assert_not_called()  # no persist happened
    loop_builder.assert_not_awaited()  # no loop build happened
    # The over-cap admit wrote no extra inflight row (count stays at the cap).
    assert _count(engine, "inflight_ops", f"user_id='{_USER}' AND op_class='chat'") == cap


@pytest.mark.parametrize(
    ("rerun", "target"),
    [
        pytest.param(
            chat_service.regenerate_turn, {"assistant_message_id": "answer"}, id="regenerate"
        ),
        pytest.param(
            chat_service.edit_and_rerun_turn,
            {"user_message_id": "question", "new_content": "Bergen"},
            id="edit",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_rerun_over_the_cap_leaves_the_old_answer(
    seeded_engine: Engine,
    rerun: Callable[..., Awaitable[ChatTurnHandle]],
    target: dict[str, str],
) -> None:
    """R9-429: the old answer used to be hidden before the cap was checked, so a user with
    too many turns running lost it and got nothing in its place."""
    engine = seeded_engine
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO conversations (id, owner_id, persona_id) VALUES ('c', :u, :p)"),
            {"u": _USER, "p": _PERSONA},
        )
        conn.execute(
            text(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES "
                "('question', 'c', 'user', 'Oslo', now()), "
                "('answer', 'c', 'assistant', 'reply', now() + interval '1 second')"
            )
        )
    cap = 3
    _fill_inflight(engine, "chat", cap)
    sink = MessagesTurnSink(engine)

    with pytest.raises(ConcurrencyCappedError):
        await rerun(
            long_op_instance="api",
            rls_engine=engine,
            sink=sink,
            registry=ChatTurnRegistry(sink=sink, rls_engine=engine),
            loop_builder=AsyncMock(),
            owner_id=_USER,
            conversation_id="c",
            max_concurrent_long_ops=cap,
            **target,
        )

    assert _count(engine, "messages", "superseded_at IS NULL") == 2
    assert _count(engine, "messages", "true") == 2


def test_one_off_dispatch_does_not_take_the_agentic_long_op_slot(seeded_engine: Engine) -> None:
    """Spec W1 (D-W1-24): a one-off is an ad hoc task on the worker, bounded by the worker's
    per-user claim cap and the leg box, not by the interactive long-op slot. A user at the
    old agentic cap still dispatches, no inflight row is written, and no run row exists yet
    (the worker opens it when it claims the leg)."""
    engine = seeded_engine
    cap = 3
    _fill_inflight(engine, "agentic", cap)

    dispatched = work_dispatch_service.dispatch_ad_hoc(
        rls_engine=engine,
        queue=JobQueue(engine),
        owner_id=_USER,
        persona_id=_PERSONA,
        brief="do it",
    )
    assert dispatched.kind == "ad_hoc"
    assert _count(engine, "inflight_ops", f"user_id='{_USER}' AND op_class='agentic'") == cap
    assert _count(engine, "runs", f"owner_id='{_USER}'") == 0
    assert _count(engine, "jobs", f"owner_id='{_USER}' AND type='task_leg'") == 1


def test_chat_worker_finally_release_frees_slot(seeded_engine: Engine) -> None:
    """The chat worker's terminal release deletes the reserved inflight_ops row."""
    engine = seeded_engine
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inflight_ops (id, user_id, op_class) VALUES ('tok_chat', :u, 'chat')"
            ),
            {"u": _USER},
        )
    registry = ChatTurnRegistry(sink=MagicMock(), rls_engine=engine)
    handle = ChatTurnHandle("c_entry", _USER, "m1")
    handle.op_token = "tok_chat"

    registry._release_op_slot(handle)

    assert _count(engine, "inflight_ops", "id='tok_chat'") == 0, "release must delete the slot row"


def test_run_worker_finally_release_frees_slot(seeded_engine: Engine) -> None:
    """The run worker's terminal release deletes the reserved inflight_ops row."""
    engine = seeded_engine
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inflight_ops (id, user_id, op_class) VALUES ('tok_run', :u, 'agentic')"
            ),
            {"u": _USER},
        )
    registry = RunRegistry(engine)
    handle = RunHandle("run_entry", _USER)
    handle.op_token = "tok_run"

    registry._release_op_slot(handle)

    assert _count(engine, "inflight_ops", "id='tok_run'") == 0, "release must delete the slot row"
