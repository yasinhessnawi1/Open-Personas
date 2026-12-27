"""Whoever has a loop or a toolbox built closes its connections when the work ends (R9-408).

Building one opens the persona's connections to MCP servers, and they belong to that one piece of
work. Every owner here is the shipped one. Only what it runs is a stand-in: it ends the way the
test says and counts how often it is closed. The connections themselves are in
``test_api_tool_connections.py``, with the real loop, client and library.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.types import StreamChunk
from persona.jobs.delegation import DelegatedTurnPayload
from persona.schema.conversation import Conversation
from persona.schema.tools import ToolCall, ToolResult
from persona_api.approvals.action_executor import ToolboxActionExecutor
from persona_api.background.chat_turn_worker import ChatTurnRegistry
from persona_api.background.run_worker import RunRegistry
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import personas as personas_t
from persona_api.db.models import runs as runs_t
from persona_api.jobs.handlers.delegated_turn import DelegatedTurnHandler, DelegatedTurnOutcome
from persona_api.services.turn_charge import TurnCharger
from persona_api.tasks.leg_runner import RuntimeFactoryLegRunnerBuilder
from persona_runtime.agentic.run import Run, RunStatus
from sqlalchemy import insert

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

    from sqlalchemy import Engine

_OWNER = "user_alice"
_PERSONA = "astrid"
_RUN = "run_1"


class _Work:
    """A loop or a toolbox that works, ends as told and counts how often it was closed."""

    def __init__(self, *, breaks: bool = False, waits: bool = False, closes: bool = True) -> None:
        self._breaks = breaks
        self._waits = waits
        self._closes = closes
        self.at_work = asyncio.Event()
        self.closed = 0

    async def _do(self) -> None:
        assert self.closed == 0, "closed before its work was over"
        self.at_work.set()
        if self._breaks:
            raise RuntimeError("the work broke")
        if self._waits:
            await asyncio.Event().wait()

    async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
        await self._do()
        yield StreamChunk(delta="done", is_final=True)

    async def run(self, task: str, **_k: object) -> Run:
        await self._do()
        now = datetime.now(UTC)
        return Run(
            persona_id=_PERSONA,
            task=task,
            status=RunStatus.COMPLETED,
            steps=[],
            output="done",
            error=None,
            started_at=now,
            finished_at=now,
        )

    async def dispatch(self, call: ToolCall) -> ToolResult:
        await self._do()
        return ToolResult(tool_name=call.name, content="done", call_id=call.call_id)

    async def aclose(self) -> None:
        self.closed += 1
        if not self._closes:
            raise RuntimeError("the connection could not be closed")


class _Factory:
    """Builds the one piece of work, whichever kind is asked for."""

    def __init__(self, work: _Work) -> None:
        self._work = work

    async def build_conversation_loop(self, _persona_id: str, **_kwargs: object) -> _Work:
        return self._work

    async def build_agentic_loop(self, _persona_id: str, **_k: object) -> _Work:
        return self._work

    async def build_toolbox(self) -> _Work:
        return self._work


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    engine = make_community_engine(tmp_path / "t.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_OWNER, email="a@example.com")
    with engine.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: Astrid"))
        conn.execute(
            insert(runs_t).values(
                id=_RUN, owner_id=_OWNER, persona_id=_PERSONA, task="t", status="running"
            )
        )
    return engine


def _chat_turn(work: _Work, engine: Engine) -> asyncio.Task[Any]:
    """A chat turn, from the web app and from the chat apps."""
    sink = SimpleNamespace(checkpoint=lambda **_k: None, finalize=lambda **_k: None)
    handle = ChatTurnRegistry(sink=sink, rls_engine=engine).start(  # type: ignore[arg-type]
        conversation_id="conv_1",
        owner_id=_OWNER,
        assistant_message_id="msg_1",
        loop=work,  # type: ignore[arg-type]
        conversation=Conversation(conversation_id="conv_1", persona_id=_PERSONA, messages=[]),
        user_message="hello",
    )
    assert handle.task is not None
    return handle.task


def _run(work: _Work, engine: Engine) -> asyncio.Task[Any]:
    """A run inside this process."""
    handle = RunRegistry(engine).start(run_id=_RUN, owner_id=_OWNER, loop=work, task_text="t")  # type: ignore[arg-type]
    assert handle.task is not None
    return handle.task


def _task_leg(work: _Work, _engine: Engine) -> asyncio.Task[Any]:
    """One step of a background task."""
    runner = RuntimeFactoryLegRunnerBuilder(_Factory(work)).build("task_1", _PERSONA, box=None)  # type: ignore[arg-type]
    return asyncio.create_task(runner.run("go on", on_event=None, cancel_token=None))  # type: ignore[arg-type]


def _delegated_turn(work: _Work, _engine: Engine) -> asyncio.Task[Any]:
    """What a voice call hands over."""
    handler = DelegatedTurnHandler(
        runtime_factory=_Factory(work),  # type: ignore[arg-type]
        origination_service=None,  # type: ignore[arg-type]
        steering_service=None,  # type: ignore[arg-type]
        rls_engine=None,  # type: ignore[arg-type]
        turn_charger=TurnCharger(credits_policy=None, rls_engine=None),
    )

    async def resolved(**_k: object) -> tuple[DelegatedTurnOutcome, str]:
        return DelegatedTurnOutcome.SUCCEEDED, "Done."

    handler._load_conversation = lambda cid, pid: Conversation(  # type: ignore[method-assign]  # noqa: SLF001
        conversation_id=cid, persona_id=pid, messages=[]
    )
    handler._resolve_outcome = resolved  # type: ignore[assignment, method-assign]  # noqa: SLF001
    handler._record_outcome = lambda **_k: None  # type: ignore[method-assign]  # noqa: SLF001
    payload = DelegatedTurnPayload(
        conversation_id="conv_1", verbatim_ask="remind me", persona_id=_PERSONA
    )
    context = SimpleNamespace(owner_id=_OWNER, job_id="job_1")
    return asyncio.create_task(handler.handle(payload, context))  # type: ignore[arg-type]


def _approved_action(work: _Work, _engine: Engine) -> asyncio.Task[Any]:
    """The one tool call a person said yes to."""
    executor = ToolboxActionExecutor(_Factory(work).build_toolbox)  # type: ignore[arg-type]
    return asyncio.create_task(executor.execute("ping", {}))


_OWNERS = pytest.mark.parametrize(
    "start",
    [
        pytest.param(_chat_turn, id="a chat turn"),
        pytest.param(_run, id="a run"),
        pytest.param(_task_leg, id="a task step"),
        pytest.param(_delegated_turn, id="a turn a call handed over"),
        pytest.param(_approved_action, id="an approved action"),
    ],
)


@_OWNERS
@pytest.mark.parametrize("breaks", [False, True], ids=["finished", "broken"])
@pytest.mark.asyncio
async def test_finished_and_broken_work_closes_its_connections_once(
    start: Callable[[_Work, Engine], asyncio.Task[Any]], breaks: bool, engine: Engine
) -> None:
    work = _Work(breaks=breaks)
    await asyncio.wait({start(work, engine)})
    assert work.at_work.is_set()
    assert work.closed == 1


@_OWNERS
@pytest.mark.asyncio
async def test_stopped_work_closes_its_connections_and_stays_stopped(
    start: Callable[[_Work, Engine], asyncio.Task[Any]], engine: Engine
) -> None:
    """What Stop and the end of the process do: closing must not swallow the cancel."""
    work = _Work(waits=True)
    task = start(work, engine)
    await work.at_work.wait()
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()
    assert work.closed == 1


@_OWNERS
@pytest.mark.asyncio
async def test_a_connection_that_cannot_be_closed_does_not_undo_the_work(
    start: Callable[[_Work, Engine], asyncio.Task[Any]], engine: Engine
) -> None:
    work = _Work(closes=False)
    task = start(work, engine)
    await asyncio.wait({task})
    assert work.closed == 1
    assert task.exception() is None


@pytest.mark.asyncio
async def test_a_stop_while_closing_does_not_lose_what_an_action_did(engine: Engine) -> None:
    """The email went out: whoever records that must hear it, however slow the closing is."""
    gate = asyncio.Event()

    class _SlowToClose(_Work):
        async def aclose(self) -> None:
            await gate.wait()
            await super().aclose()

    work = _SlowToClose()
    action = _approved_action(work, engine)
    done, _ = await asyncio.wait({action}, timeout=5)
    assert done == {action}
    assert not action.result().failed
    assert work.closed == 0

    gate.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert work.closed == 1
