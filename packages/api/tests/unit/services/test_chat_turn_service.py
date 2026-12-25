"""T2b (spec P1) — `start_chat_turn` + `stream_turn`: the detached chat-turn flow.

End-to-end over the real ``MessagesTurnSink`` + ``ChatTurnRegistry`` + a scripted
loop (community engine, no Postgres): persist-at-start, stream the live tail,
finalize + bill on clean completion, 409 on a second concurrent turn, and the
error path (partial persisted, error frame, no done, no bill).
"""

# ruff: noqa: ARG001, ARG002 — scripted loop_builder / loop / credits signatures mirror the real ones.

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.types import StreamChunk
from persona.schema.conversation import Conversation
from persona.schema.tools import ToolCall, ToolResult
from persona_api.background.chat_turn_worker import ChatTurnRegistry
from persona_api.background.restart_sweep import reconcile_in_flight_on_startup
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.db.models import personas as personas_t
from persona_api.errors import (
    ConcurrencyCappedError,
    TurnAlreadyActiveError,
    TurnTargetInvalidError,
)
from persona_api.services import chat_service
from persona_api.services.chat_turn_sink import MessagesTurnSink
from persona_runtime.agentic.events import RunEvent
from sqlalchemy import insert, select, update

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from persona_api.background.chat_turn_worker import ChatTurnHandle
    from sqlalchemy import Engine

_OWNER = "user_alice"
_PERSONA = "astrid"
_CONV = "conv_cafe"


@pytest.fixture
def engine(tmp_path: object) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "t.db")  # type: ignore[operator]
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="a@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: Astrid"))
        conn.execute(insert(conversations_t).values(id=_CONV, owner_id=_OWNER, persona_id=_PERSONA))
    return eng


class _ScriptedLoop:
    def __init__(self, deltas: list[str], *, tool: bool = False) -> None:
        self._deltas = deltas
        self._tool = tool

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **_kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        assert on_event is not None
        await on_event(RunEvent.tier("mid"))
        if self._tool:
            call = ToolCall(name="code_execution", args={"code": "x"}, call_id="c1")
            await on_event(RunEvent.tool_calling(-1, [call]))
            result = ToolResult(tool_name="code_execution", content="ok", call_id="c1")
            await on_event(RunEvent.tool_result(-1, "code_execution", result))
        for i, d in enumerate(self._deltas):
            yield StreamChunk(delta=d, is_final=i == len(self._deltas) - 1)


class _RaisingLoop:
    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **_kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        assert on_event is not None
        await on_event(RunEvent.tool_calling(-1, [ToolCall(name="x", args={}, call_id="c1")]))
        raise RuntimeError("loop blew up")
        yield  # pragma: no cover


class _RecordingCredits:
    def __init__(self) -> None:
        self.deducts: list[tuple[str, int, str]] = []

    def deduct(
        self, *, rls_engine: object, user_id: str, amount: int, reason: str, **_kwargs: object
    ) -> int:
        self.deducts.append((user_id, amount, reason))
        return 0


def _loop_builder(loop: object) -> Callable[[str], Awaitable[Any]]:
    async def _build(_persona_id: str) -> object:
        return loop

    return _build


def _rows(engine: Engine) -> list[dict[str, object]]:
    with engine.begin() as conn:
        return [
            dict(r)
            for r in conn.execute(
                select(messages_t)
                .where(messages_t.c.conversation_id == _CONV)
                .order_by(messages_t.c.created_at.asc())
            )
            .mappings()
            .all()
        ]


def _parse(frames: list[bytes]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for frame in frames:
        event = data = ""
        for line in frame.decode().splitlines():
            if line.startswith("event: "):
                event = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data = line.removeprefix("data: ")
        if event:
            out.append((event, json.loads(data) if data else {}))
    return out


@pytest.mark.asyncio
async def test_start_chat_turn_binds_scope_during_build_and_resets_after(engine: Engine) -> None:
    # Spec P4-D-3 caution #1: the early sandbox-context bind around the loop build
    # is tightly scoped — present DURING the build (so the filesystem MCP child can
    # be scoped at spawn) and reset AFTER (no leak into the rest of the task / next
    # request). The loop_builder records the context it observed at build time.
    from persona_api.sandbox import get_sandbox_request_context

    observed: dict[str, object] = {}

    async def _recording_builder(_persona_id: str) -> object:
        ctx = get_sandbox_request_context()
        observed["owner_id"] = ctx.owner_id if ctx else None
        observed["conversation_id"] = ctx.conversation_id if ctx else None
        return _ScriptedLoop(["Hi"])

    # No context bound before the call.
    assert get_sandbox_request_context() is None

    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine)
    handle = await chat_service.start_chat_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_recording_builder,  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message="hello",
        channel=None,
    )
    # Bound to THIS request during the build…
    assert observed == {"owner_id": _OWNER, "conversation_id": _CONV}
    # …and reset immediately after (no leak).
    assert get_sandbox_request_context() is None
    await handle.task
    assert get_sandbox_request_context() is None


@pytest.mark.asyncio
async def test_a_turn_that_never_starts_closes_its_connections(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9-408: they are open once the loop is built. When a later step of the start fails, no
    turn takes them over, so they are closed there and then."""

    class _WithConnections(_ScriptedLoop):
        closed = 0

        async def aclose(self) -> None:
            self.closed += 1

    def refuse(**_kwargs: object) -> object:
        raise TurnAlreadyActiveError("another turn was faster")

    loop = _WithConnections(["never said"])
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine)
    monkeypatch.setattr(registry, "start", refuse)

    with pytest.raises(TurnAlreadyActiveError):
        await chat_service.start_chat_turn(
            long_op_instance="api",
            rls_engine=engine,
            sink=sink,
            registry=registry,
            loop_builder=_loop_builder(loop),  # type: ignore[arg-type]
            owner_id=_OWNER,
            conversation_id=_CONV,
            user_message="hello",
            channel=None,
        )

    assert loop.closed == 1


@pytest.mark.asyncio
async def test_start_persists_user_and_in_progress_assistant_immediately(engine: Engine) -> None:
    # The registry must share the sink that opened the turn, so checkpoint/finalize
    # target the same row. Build them together.
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine)
    handle = await chat_service.start_chat_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_ScriptedLoop(["Hi"])),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message="hello",
        channel=None,
    )
    # Persisted at START — before the turn finished.
    rows = _rows(engine)
    assert [r["role"] for r in rows] == ["user", "assistant"]
    assert rows[0]["content"] == "hello"
    await handle.task


@pytest.mark.asyncio
async def test_stream_turn_emits_chunks_then_done_and_finalizes_complete(engine: Engine) -> None:
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine)
    handle = await chat_service.start_chat_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_ScriptedLoop(["Hello ", "there!"], tool=True)),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message="hello",
        channel=None,
    )
    frames = [f async for f in chat_service.stream_turn(handle)]
    await handle.task
    events = _parse(frames)
    kinds = [e for e, _ in events]
    assert kinds.index("tool_calling") < kinds.index("tool_result") < kinds.index("done")
    assert "tier" not in kinds  # tier rides done
    done = next(d for e, d in events if e == "done")
    assert done["tier"] == "mid"
    # Finalized: assistant row complete, full content persisted.
    assistant = _rows(engine)[1]
    assert assistant["streaming_status"] == "complete"
    assert assistant["content"] == "Hello there!"
    assert assistant["tier_used"] == "mid"


@pytest.mark.asyncio
async def test_second_concurrent_turn_is_blocked_409(engine: Engine) -> None:
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine)

    async def _start_one(loop: object) -> object:
        return await chat_service.start_chat_turn(
            long_op_instance="api",
            rls_engine=engine,
            sink=sink,
            registry=registry,
            loop_builder=_loop_builder(loop),  # type: ignore[arg-type]
            owner_id=_OWNER,
            conversation_id=_CONV,
            user_message="hi",
            channel=None,
        )

    handle = await _start_one(_ScriptedLoop(["x"]))
    # The turn is still registered until its task completes; a second start is 409.
    with pytest.raises(TurnAlreadyActiveError):
        await _start_one(_ScriptedLoop(["y"]))
    await handle.task


# -- R9-022: orphaned 'running' row — lazy self-heal + the TOCTOU race guard --
#
# The bug: a mid-stream crash/restart leaves an assistant row streaming_status=
# 'running' forever (the owning ChatTurnRegistry entry died with the process).
# The partial unique index (D-P1-one-active-turn) then 500s EVERY subsequent
# turn on that conversation — no recovery path. The fix has two seams tested
# here (the startup sweep, restart_sweep.py, is tested separately):
# (1) registry empty + a 'running' row present → heal it, then open the new
#     turn normally; (2) registry non-empty → the pre-existing 409 behaviour is
#     byte-identical, and the healer must NEVER touch a genuinely live row;
# (3) a true TOCTOU race (a competing turn opens between the heal-check and
#     this call's own INSERT) maps to the SAME 409, never a raw IntegrityError.


@pytest.mark.asyncio
async def test_orphaned_running_row_is_healed_then_new_turn_opens(engine: Engine) -> None:
    """Production shape: a PRIOR ``open_turn`` (user + running assistant) whose
    owning process died before ``finalize`` ever ran — called directly on the
    sink, exactly as ``start_chat_turn`` does, but with NO registry entry (the
    registry is in-process and cannot survive what killed it). The very next
    ``start_chat_turn`` on this conversation must heal it AND succeed, instead
    of tripping the partial-unique index forever."""
    sink = MessagesTurnSink(engine)
    orphan_assistant_id = sink.open_turn(
        conversation_id=_CONV, user_message="orphaned question", channel=None, images=None
    )

    registry = ChatTurnRegistry(sink=sink, rls_engine=engine)  # fresh — nothing registered
    handle = await chat_service.start_chat_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_ScriptedLoop(["hi again"])),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message="a fresh question",
        channel=None,
    )
    [f async for f in chat_service.stream_turn(handle)]
    await handle.task

    rows = _rows(engine)
    assert [r["role"] for r in rows] == ["user", "assistant", "user", "assistant"]
    orphan = next(r for r in rows if r["id"] == orphan_assistant_id)
    assert orphan["streaming_status"] == "interrupted"  # healed, never left running
    assert orphan["content"] == ""  # preserved as-is (it never got a checkpoint)
    new_assistant = rows[-1]
    assert new_assistant["streaming_status"] == "complete"  # the new turn ran clean
    assert new_assistant["content"] == "hi again"


@pytest.mark.asyncio
async def test_registry_active_turn_blocks_409_without_touching_the_running_row(
    engine: Engine,
) -> None:
    """When the registry DOES have a live turn, the 409 path must stay
    byte-identical to before — the healer must never run (healing a row that is
    genuinely, legitimately in flight would itself be a correctness bug)."""
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine)

    async def _start_one(loop: object) -> object:
        return await chat_service.start_chat_turn(
            long_op_instance="api",
            rls_engine=engine,
            sink=sink,
            registry=registry,
            loop_builder=_loop_builder(loop),  # type: ignore[arg-type]
            owner_id=_OWNER,
            conversation_id=_CONV,
            user_message="hi",
            channel=None,
        )

    handle = await _start_one(_ScriptedLoop(["x"]))
    running_id = handle.assistant_message_id  # type: ignore[attr-defined]
    with pytest.raises(TurnAlreadyActiveError):
        await _start_one(_ScriptedLoop(["y"]))

    # The genuinely in-flight row is untouched — still 'running', never 'interrupted'.
    row = next(r for r in _rows(engine) if r["id"] == running_id)
    assert row["streaming_status"] == "running"
    await handle.task  # type: ignore[attr-defined]


class _RacingSink(MessagesTurnSink):
    """A sink that injects a COMPETING 'running' row right after its own heal
    check — simulating a genuine concurrent writer landing a turn for the SAME
    conversation in the gap between the registry-check/heal and this call's own
    ``open_turn`` INSERT (the real TOCTOU window R9-022 point 3 closes)."""

    def __init__(self, engine: Engine, *, racer_conversation_id: str) -> None:
        super().__init__(engine)
        self._racer_conversation_id = racer_conversation_id
        self._raced = False

    def heal_orphaned_running(self, *, conversation_id: str) -> str | None:
        healed = super().heal_orphaned_running(conversation_id=conversation_id)
        if not self._raced and conversation_id == self._racer_conversation_id:
            self._raced = True
            # A DIFFERENT writer wins the race: its open_turn lands a 'running'
            # row for this conversation before ours does.
            with self._engine.begin() as conn:
                conn.execute(
                    insert(messages_t).values(
                        id="msg_racer_assistant",
                        conversation_id=conversation_id,
                        role="assistant",
                        content="",
                        streaming_status="running",
                        stream_events=[],
                    )
                )
        return healed


@pytest.mark.asyncio
async def test_toctou_race_on_open_turn_maps_to_409_not_a_raw_500(engine: Engine) -> None:
    """A genuine race between the heal-check and the INSERT (a competing turn
    opens in that exact gap) must surface as the SAME 409 (TurnAlreadyActiveError)
    the registry's early check produces — never a raw IntegrityError/500."""
    sink = _RacingSink(engine, racer_conversation_id=_CONV)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine)  # empty — no in-process turn

    with pytest.raises(TurnAlreadyActiveError):
        await chat_service.start_chat_turn(
            long_op_instance="api",
            rls_engine=engine,
            sink=sink,
            registry=registry,
            loop_builder=_loop_builder(_ScriptedLoop(["should not run"])),  # type: ignore[arg-type]
            owner_id=_OWNER,
            conversation_id=_CONV,
            user_message="hi",
            channel=None,
        )

    # The racer's row survives untouched; OUR turn never got to insert anything
    # (the whole open_turn transaction rolled back on the constraint violation).
    rows = _rows(engine)
    assert [r["id"] for r in rows] == ["msg_racer_assistant"]
    assert rows[0]["streaming_status"] == "running"


@pytest.mark.asyncio
async def test_error_turn_persists_partial_emits_error_no_done_no_bill(engine: Engine) -> None:
    creds = _RecordingCredits()
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(
        sink=sink,
        rls_engine=engine,
        credits_policy=creds,
        credits_per_turn=7,  # type: ignore[arg-type]
    )
    handle = await chat_service.start_chat_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_RaisingLoop()),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message="hello",
        channel=None,
    )
    events = _parse([f async for f in chat_service.stream_turn(handle)])
    await handle.task
    kinds = [e for e, _ in events]
    # The tool_calling that fired before the raise reached the client…
    assert "tool_calling" in kinds
    # …then an error frame, never a done; and NO bill (D-08-6 unchanged for errors).
    assert "error" in kinds
    assert "done" not in kinds
    assert creds.deducts == []
    assistant = _rows(engine)[1]
    assert assistant["streaming_status"] == "error"


@pytest.mark.asyncio
async def test_clean_completion_bills_once(engine: Engine) -> None:
    creds = _RecordingCredits()
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(
        sink=sink,
        rls_engine=engine,
        credits_policy=creds,
        credits_per_turn=7,  # type: ignore[arg-type]
    )
    handle = await chat_service.start_chat_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_ScriptedLoop(["done"])),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message="hi",
        channel=None,
    )
    [f async for f in chat_service.stream_turn(handle)]
    await handle.task
    assert creds.deducts == [(_OWNER, 7, "chat_turn")]


class _RecordingQueue:
    """Duck-typed JobQueue: records every enqueue, with A0's per-key dedup.

    Like ``JobQueue.enqueue``, a new key returns a record and a key already present
    returns ``None`` (the ``ON CONFLICT`` no-op).
    """

    can_be_worked = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._keys: set[str] = set()

    def enqueue(self, **kwargs: Any) -> object | None:  # noqa: ANN401
        self.calls.append(kwargs)
        key = str(kwargs["idempotency_key"])
        if key in self._keys:
            return None
        self._keys.add(key)
        return object()

    def title_keys(self) -> list[str]:
        return [str(c["idempotency_key"]) for c in self.calls if c["type"] == "title_refresh"]


def _title(engine: Engine) -> object:
    with engine.begin() as conn:
        return conn.execute(
            select(conversations_t.c.title).where(conversations_t.c.id == _CONV)
        ).scalar_one()


async def _run_turn(
    registry: ChatTurnRegistry, sink: MessagesTurnSink, engine: Engine, content: str
) -> None:
    handle = await chat_service.start_chat_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_ScriptedLoop(["reply"])),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message=content,
        channel=None,
    )
    [f async for f in chat_service.stream_turn(handle)]
    await handle.task


@pytest.mark.asyncio
async def test_a_first_web_turn_makes_no_title_call_and_queues_the_billed_title_job(
    engine: Engine,
) -> None:
    """R9-317: the unbilled instant title is gone; the billed ``title_refresh`` job names it.

    Nothing can inject a title model call into the turn any more (the seam is
    removed), the conversation keeps its untitled state when the turn ends, and the
    first completed exchange queues the threshold-2 job that every channel shares.
    """
    import inspect

    assert "title_builder" not in inspect.signature(chat_service.start_chat_turn).parameters
    queue = _RecordingQueue()
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine, job_queue=queue)  # type: ignore[arg-type]
    before = _title(engine)

    await _run_turn(registry, sink, engine, "my first question")

    assert _title(engine) == before
    assert queue.title_keys() == [f"title:{_CONV}:2"]


@pytest.mark.asyncio
async def test_editing_the_first_message_retitles_through_the_title_job(engine: Engine) -> None:
    """R9-317: an edit of the first message is re-titled by the billed job, after the rerun.

    The first exchange already spent ``title:{conv}:2``, so the edit queues its own
    key, named after the message it replaced, once the edited turn completes.
    """
    queue = _RecordingQueue()
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine, job_queue=queue)  # type: ignore[arg-type]
    await _run_turn(registry, sink, engine, "plan a trip to Oslo")
    first_user_id = str(_rows(engine)[0]["id"])

    handle = await chat_service.edit_and_rerun_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_ScriptedLoop(["new reply"])),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message_id=first_user_id,
        new_content="plan a trip to Bergen",
        job_queue=queue,  # type: ignore[arg-type]
    )
    [f async for f in chat_service.stream_turn(handle)]
    await handle.task

    edit_key = f"title:{_CONV}:edit:{first_user_id}"
    assert queue.title_keys() == [f"title:{_CONV}:2", f"title:{_CONV}:2", edit_key]
    (edit_job,) = [c for c in queue.calls if c["idempotency_key"] == edit_key]
    assert edit_job["owner_id"] == _OWNER
    assert edit_job["payload"]["edited_message_id"] == first_user_id


@pytest.mark.asyncio
async def test_editing_a_later_message_queues_no_edit_retitle(engine: Engine) -> None:
    queue = _RecordingQueue()
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine, job_queue=queue)  # type: ignore[arg-type]
    await _run_turn(registry, sink, engine, "plan a trip to Oslo")
    await _run_turn(registry, sink, engine, "for three days")
    last_user_id = str([r for r in _rows(engine) if r["role"] == "user"][-1]["id"])

    handle = await chat_service.edit_and_rerun_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_ScriptedLoop(["new reply"])),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message_id=last_user_id,
        new_content="for four days",
        job_queue=queue,  # type: ignore[arg-type]
    )
    [f async for f in chat_service.stream_turn(handle)]
    await handle.task

    assert not [k for k in queue.title_keys() if ":edit:" in k]


@pytest.mark.asyncio
async def test_editing_a_first_message_whose_turn_errored_queues_one_title_job(
    engine: Engine,
) -> None:
    """PR #73 review L1: no second billed title job for the same exchange.

    The first turn errored, so it queued nothing. The edited rerun is then the
    conversation's FIRST completed exchange and inserts ``title:{conv}:2`` itself;
    that job already reads the new wording, so the edit-keyed job would only bill
    the same title twice.
    """
    queue = _RecordingQueue()
    sink = MessagesTurnSink(engine)
    registry = ChatTurnRegistry(sink=sink, rls_engine=engine, job_queue=queue)  # type: ignore[arg-type]
    handle = await chat_service.start_chat_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_RaisingLoop()),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message="plan a trip to Oslo",
        channel=None,
    )
    [f async for f in chat_service.stream_turn(handle)]
    with contextlib.suppress(Exception):
        await handle.task
    assert queue.title_keys() == []
    first_user_id = str(_rows(engine)[0]["id"])

    handle = await chat_service.edit_and_rerun_turn(
        long_op_instance="api",
        rls_engine=engine,
        sink=sink,
        registry=registry,
        loop_builder=_loop_builder(_ScriptedLoop(["new reply"])),  # type: ignore[arg-type]
        owner_id=_OWNER,
        conversation_id=_CONV,
        user_message_id=first_user_id,
        new_content="plan a trip to Bergen",
        job_queue=queue,  # type: ignore[arg-type]
    )
    [f async for f in chat_service.stream_turn(handle)]
    await handle.task

    assert queue.title_keys() == [f"title:{_CONV}:2"]


# -- R9-429: a refused regenerate or edit leaves the old answer in place ----------
#
# Both used to hide the old answer first and start the new turn after. A turn that was
# then refused (the user had too many turns running at once) left an empty place.


class _ReadingLoop(_ScriptedLoop):
    """A scripted loop that keeps what the model was given to read."""

    read: list[str]

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        self.read = [str(m.content) for m in conversation.messages] + [user_message]
        async for chunk in super().turn(conversation, user_message, on_event, **kwargs):
            yield chunk


async def _one_exchange(engine: Engine) -> None:
    """A conversation with one question, "Oslo", and its answer, "reply"."""
    sink = MessagesTurnSink(engine)
    await _run_turn(ChatTurnRegistry(sink=sink, rls_engine=engine), sink, engine, "Oslo")


def _shown(engine: Engine) -> list[tuple[object, object]]:
    """The messages a person sees when they open the conversation."""
    rows = chat_service.get_conversation(rls_engine=engine, conversation_id=_CONV)["messages"]
    return [(r["role"], r["content"]) for r in rows]  # type: ignore[attr-defined]


async def _rerun(
    action: str, engine: Engine, loop_builder: Callable[[str], Awaitable[Any]]
) -> ChatTurnHandle:
    """Regenerate the answer on screen, or edit the question on screen to "Bergen"."""
    question, answer = (str(r["id"]) for r in _rows(engine) if r["superseded_at"] is None)
    sink = MessagesTurnSink(engine)
    same: dict[str, Any] = {
        "long_op_instance": "api",
        "rls_engine": engine,
        "sink": sink,
        "registry": ChatTurnRegistry(sink=sink, rls_engine=engine),
        "loop_builder": loop_builder,
        "owner_id": _OWNER,
        "conversation_id": _CONV,
    }
    if action == "regenerate":
        return await chat_service.regenerate_turn(assistant_message_id=answer, **same)
    return await chat_service.edit_and_rerun_turn(
        user_message_id=question, new_content="Bergen", **same
    )


def _at_the_cap(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Awaitable[Any]]:
    # The real count of running turns is Postgres SQL; test_concurrency_entry_points.py
    # has the same case against it.
    monkeypatch.setattr("persona.concurrency.admit_long_op", lambda **_kwargs: None)
    return _loop_builder(_ScriptedLoop(["never"]))


def _the_build_fails(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], Awaitable[Any]]:
    async def _build(_persona_id: str) -> object:
        raise RuntimeError("no model answers")

    return _build


def _another_turn_opens_first(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], Awaitable[Any]]:
    async def _build(_persona_id: str) -> object:
        with engine.begin() as conn:
            conn.execute(
                insert(messages_t).values(
                    id="msg_other_tab",
                    conversation_id=_CONV,
                    role="assistant",
                    content="",
                    created_at=datetime.now(UTC),
                    streaming_status="running",
                    stream_events=[],
                )
            )
        return _ScriptedLoop(["never"])

    return _build


@pytest.mark.parametrize("action", ["regenerate", "edit"])
@pytest.mark.parametrize(
    ("refuse", "error"),
    [
        pytest.param(_at_the_cap, ConcurrencyCappedError, id="at_the_cap"),
        pytest.param(_the_build_fails, RuntimeError, id="the_build_fails"),
        pytest.param(_another_turn_opens_first, TurnAlreadyActiveError, id="another_turn_first"),
    ],
)
@pytest.mark.asyncio
async def test_a_refused_rerun_leaves_the_old_answer_in_place(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    refuse: Callable[[Engine, pytest.MonkeyPatch], Callable[[str], Awaitable[Any]]],
    error: type[Exception],
    action: str,
) -> None:
    await _one_exchange(engine)

    with pytest.raises(error):
        await _rerun(action, engine, refuse(engine, monkeypatch))

    assert _shown(engine)[:2] == [("user", "Oslo"), ("assistant", "reply")]
    assert "Bergen" not in [r["content"] for r in _rows(engine)]


@pytest.mark.parametrize(("action", "asked"), [("regenerate", "Oslo"), ("edit", "Bergen")])
@pytest.mark.asyncio
async def test_a_rerun_takes_the_place_of_the_old_answer(
    engine: Engine, action: str, asked: str
) -> None:
    await _one_exchange(engine)
    loop = _ReadingLoop(["new reply"])

    handle = await _rerun(action, engine, _loop_builder(loop))
    [f async for f in chat_service.stream_turn(handle)]
    await handle.task

    assert loop.read == [asked]  # the model reads neither the old answer nor the old wording
    assert _shown(engine) == [("user", asked), ("assistant", "new reply")]
    assert "reply" in [r["content"] for r in _rows(engine)]  # hidden, never deleted


@pytest.mark.asyncio
async def test_an_edit_whose_answer_was_just_replaced_changes_nothing(engine: Engine) -> None:
    """Another request regenerates the answer while this edit is being prepared: the edit is
    refused (422) as a whole, so its question does not vanish without its answer."""
    await _one_exchange(engine)

    async def _replaced_meanwhile(_persona_id: str) -> object:
        with engine.begin() as conn:
            conn.execute(
                update(messages_t)
                .where(messages_t.c.role == "assistant")
                .values(superseded_at=datetime.now(UTC))
            )
        return _ScriptedLoop(["never"])

    with pytest.raises(TurnTargetInvalidError):
        await _rerun("edit", engine, _replaced_meanwhile)

    assert _shown(engine) == [("user", "Oslo")]
    assert len(_rows(engine)) == 2


# -- R9-429: a rerun that fails without a word gives the old answer back ----------
#
# The old rows are hidden as the turn opens, before the model is asked. A turn that then
# failed left an empty reply, and the old answer was gone for good.


class _BreaksOffLoop(_ScriptedLoop):
    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        async for chunk in super().turn(conversation, user_message, on_event, **kwargs):
            yield chunk
        raise RuntimeError("the model went away")


_OLD = [("user", "Oslo"), ("assistant", "reply")]
_CALLED: dict[str, object] = {"type": "tool_calling", "step": -1, "data": {}}


@pytest.mark.parametrize("action", ["regenerate", "edit"])
@pytest.mark.asyncio
async def test_a_rerun_that_fails_without_a_word_gives_the_old_answer_back(
    engine: Engine, action: str
) -> None:
    await _one_exchange(engine)

    for _ in range(2):  # a second failure gives back the same answer, not the first failure
        handle = await _rerun(action, engine, _loop_builder(_BreaksOffLoop([])))
        events = _parse([f async for f in chat_service.stream_turn(handle)])
        await handle.task

        assert "error" in [kind for kind, _ in events]
        assert _shown(engine) == _OLD


@pytest.mark.parametrize(("action", "asked"), [("regenerate", "Oslo"), ("edit", "Bergen")])
@pytest.mark.asyncio
async def test_a_rerun_that_breaks_off_halfway_keeps_its_text(
    engine: Engine, action: str, asked: str
) -> None:
    await _one_exchange(engine)

    handle = await _rerun(action, engine, _loop_builder(_BreaksOffLoop(["half"])))
    await handle.task

    assert _shown(engine) == [("user", asked), ("assistant", "half")]


@pytest.mark.parametrize(("action", "asked"), [("regenerate", "Oslo"), ("edit", "Bergen")])
@pytest.mark.parametrize("loop", [_BreaksOffLoop([], tool=True), _RaisingLoop()])
@pytest.mark.asyncio
async def test_a_rerun_that_used_a_tool_stays_so_the_tool_is_not_used_again(
    engine: Engine, action: str, asked: str, loop: object
) -> None:
    """It may have made a paid picture or sent a mail, also when no result came."""
    await _one_exchange(engine)

    handle = await _rerun(action, engine, _loop_builder(loop))
    await handle.task

    assert _shown(engine) == [("user", asked), ("assistant", "")]


def _dead_rerun(engine: Engine, action: str, *, used_a_tool: bool = False) -> None:
    """A Retry or an Edit whose process died before the first word."""
    question, answer = (str(r["id"]) for r in _rows(engine))
    edit = action == "edit"
    sink = MessagesTurnSink(engine)
    reply = sink.open_turn(
        conversation_id=_CONV,
        user_message="Trondheim" if edit else "Oslo",
        channel=None,
        images=None,
        persist_user_message=edit,
        edited_from=question if edit else None,
        replaces=(question, answer) if edit else (answer,),
    )
    if used_a_tool:
        sink.checkpoint(
            conversation_id=_CONV, assistant_message_id=reply, content="", events=[_CALLED]
        )
    assert _shown(engine) != _OLD


@pytest.mark.parametrize("action", ["regenerate", "edit"])
@pytest.mark.asyncio
async def test_the_restart_sweep_gives_the_old_answer_back(engine: Engine, action: str) -> None:
    await _one_exchange(engine)
    _dead_rerun(engine, action)

    counts = reconcile_in_flight_on_startup(engine=engine, long_op_instance="api")

    assert counts["messages"] == 1
    assert _shown(engine) == _OLD


@pytest.mark.parametrize(("action", "asked"), [("regenerate", "Oslo"), ("edit", "Bergen")])
@pytest.mark.asyncio
async def test_a_retry_or_edit_pressed_on_a_dead_rerun_is_about_the_old_rows(
    engine: Engine, action: str, asked: str
) -> None:
    await _one_exchange(engine)
    _dead_rerun(engine, action)
    loop = _ReadingLoop(["new reply"])

    handle = await _rerun(action, engine, _loop_builder(loop))
    await handle.task

    assert loop.read == [asked]
    assert _shown(engine) == [("user", asked), ("assistant", "new reply")]


@pytest.mark.parametrize("end", ["the restart sweep", "the next message"])
@pytest.mark.asyncio
async def test_a_dead_rerun_that_used_a_tool_stays(engine: Engine, end: str) -> None:
    await _one_exchange(engine)
    _dead_rerun(engine, "edit", used_a_tool=True)

    if end == "the restart sweep":
        reconcile_in_flight_on_startup(engine=engine, long_op_instance="api")
    else:
        MessagesTurnSink(engine).heal_orphaned_running(conversation_id=_CONV)

    assert _shown(engine) == [("user", "Trondheim"), ("assistant", "")]


class _WaitingLoop(_ScriptedLoop):
    """Says nothing until ``go`` is set."""

    def __init__(self, deltas: list[str]) -> None:
        super().__init__(deltas)
        self.go = asyncio.Event()

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        await self.go.wait()
        async for chunk in super().turn(conversation, user_message, on_event, **kwargs):
            yield chunk


@pytest.mark.parametrize(("action", "asked"), [("regenerate", "Oslo"), ("edit", "Bergen")])
@pytest.mark.parametrize("words", [["new reply"], []])
@pytest.mark.asyncio
async def test_a_live_rerun_that_another_process_took_for_dead_is_shown_when_it_answers(
    engine: Engine, action: str, asked: str, words: list[str]
) -> None:
    """The connectors run their own registry, so they end a turn of the api they do not know."""
    await _one_exchange(engine)
    loop = _WaitingLoop(words)
    handle = await _rerun(action, engine, _loop_builder(loop))

    sink = MessagesTurnSink(engine)  # a message from Telegram in the same conversation
    await _run_turn(ChatTurnRegistry(sink=sink, rls_engine=engine), sink, engine, "hello")
    later = [("user", "hello"), ("assistant", "reply")]
    assert _shown(engine) == [*_OLD, *later]

    loop.go.set()
    await handle.task

    answered = [("user", asked), ("assistant", "new reply")]
    assert _shown(engine) == [*(answered if words else _OLD), *later]


def test_a_dead_rerun_that_was_replaced_since_changes_nothing(engine: Engine) -> None:
    """The help text for a person in crisis can take a running rerun's place (R9-403)."""
    sink = MessagesTurnSink(engine)
    same: dict[str, Any] = {"conversation_id": _CONV, "channel": None, "images": None}
    old = sink.open_turn(user_message="Oslo", reply="reply", **same)
    running = sink.open_turn(
        user_message="Oslo", persist_user_message=False, replaces=(old,), **same
    )
    sink.open_turn(
        user_message="Oslo", persist_user_message=False, replaces=(running,), reply="help", **same
    )

    sink.heal_orphaned_running(conversation_id=_CONV)

    assert _shown(engine) == [("user", "Oslo"), ("assistant", "help")]
