"""TC0: what a stopped answer leaves behind: its row, one charge, and the next prompt.

A person who presses Stop pays for the part used, once, at the normal price
(D-OWNER-12-25-d). The saved message, the credit entry and what the next turn is told must
agree on that part. The REAL loop, chat-turn worker, sink and conversation loader over the
community engine; the doubles are the model, which reports usage counted from the real
prompt, and the ledger, which keeps the real one's rule of one entry per billing key. How the
part is priced is pinned in the runtime's ``test_loop_stopped_turn_price.py``, and the real
ledger in ``tests/integration/test_r9_316_deleted_conversation_billing.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends import BackendConfig
from persona.backends.types import StreamChunk, TokenUsage
from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolCall, ToolResult
from persona.skills import SkillInjector, SkillScanner, count_tokens
from persona.tools import Toolbox
from persona_api.background import chat_turn_worker
from persona_api.background.chat_turn_worker import ChatTurnHandle, ChatTurnRegistry
from persona_api.db.community import (
    create_community_schema,
    ensure_owner,
    make_community_engine,
)
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.db.models import personas as personas_t
from persona_api.errors import TurnNotActiveError
from persona_api.middleware.rls_context import current_user_id
from persona_api.routes import conversations as routes
from persona_api.services.chat_service import _load_conversation
from persona_api.services.chat_turn_sink import MessagesTurnSink
from persona_runtime.agentic.events import RunEvent
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.tier import TierConfig, TierRegistry
from sqlalchemy import insert, select

# Reuse the runtime loop-test fakes (the established cross-suite harness-reuse pattern).
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "runtime" / "tests"))
from _fakes import FakeStore  # type: ignore[import-not-found]  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Sequence

    from persona.schema.conversation import ConversationMessage
    from sqlalchemy import Engine

_OWNER = "user_alice"
_PERSONA = "astrid"
_CONV = "conv_stop"
_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]

#: Long enough that an answer costs several credits, so the part and the whole differ.
_QUESTION = "The harbour was quiet when the ferry came in, and nobody was waiting. " * 500
_ANSWER = ["Then the lamps went out along the pier, one after the other. " * 60] * 4
_HALF = "".join(_ANSWER[:2])


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "t.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="a@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: Astrid"))
        conn.execute(insert(conversations_t).values(id=_CONV, owner_id=_OWNER, persona_id=_PERSONA))
    token = current_user_id.set(_OWNER)
    try:
        yield eng
    finally:
        current_user_id.reset(token)


def _conversation(engine: Engine) -> Conversation:
    with engine.begin() as conn:
        return _load_conversation(conn, _CONV)


def _prompt(engine: Engine) -> list[tuple[str, object]]:
    return [(m.role, m.content) for m in _conversation(engine).messages]


# ----------------------------------------------------------------- the next prompt


def _saved_turn(
    engine: Engine, user: str, reply: str, status: str, events: Sequence[RunEvent] = ()
) -> None:
    sink = MessagesTurnSink(engine)
    assistant_id = sink.open_turn(
        conversation_id=_CONV, user_message=user, channel=None, images=None
    )
    sink.finalize(
        conversation_id=_CONV,
        assistant_message_id=assistant_id,
        conversation=Conversation(conversation_id=_CONV, persona_id=_PERSONA, messages=[]),
        status=status,
        content=reply,
        events=[event.model_dump(mode="json") for event in events],
    )


@pytest.mark.parametrize("saved", ["", "  \n"])
def test_a_reply_stopped_before_any_text_is_not_an_empty_message(
    engine: Engine, saved: str
) -> None:
    """Sent on as it is, the empty row is an empty message, which a provider may refuse."""
    _saved_turn(engine, "first", saved, "cancelled")
    _saved_turn(engine, "second", "the answer", "complete")
    # The row keeps its place: roles still alternate, and compacted_up_to still points
    # at the same messages.
    assert _prompt(engine) == [
        ("user", "first"),
        ("assistant", "(This reply was stopped before any text was written.)"),
        ("user", "second"),
        ("assistant", "the answer"),
    ]


def test_every_other_row_reaches_the_prompt_exactly_as_saved(engine: Engine) -> None:
    _saved_turn(engine, "one ", " an answer\n", "complete")
    _saved_turn(engine, "  ", "a partial, stopped mid ", "cancelled")
    _saved_turn(engine, "three", "", "error")
    _saved_turn(engine, "four", "cut o", "interrupted")
    with engine.begin() as conn:
        saved = conn.execute(
            select(messages_t.c.role, messages_t.c.content).order_by(messages_t.c.created_at)
        ).all()
    assert len(saved) == 8
    assert _prompt(engine) == [(role, content) for role, content in saved]


def _calls(*names: str) -> RunEvent:
    return RunEvent.tool_calling(-1, [ToolCall(name=n, args={}, call_id=n) for n in names])


def _result(name: str, *, is_error: bool = False) -> RunEvent:
    return RunEvent.tool_result(
        -1, name, ToolResult(tool_name=name, content="x", is_error=is_error)
    )


def test_the_next_prompt_says_what_the_tools_of_a_stopped_reply_did(engine: Engine) -> None:
    """Otherwise the persona sends the same mail again."""
    events = [
        _calls("send_email"),
        _result("send_email"),
        _calls("web_search", "send_email", "create_task"),
        _result("web_search", is_error=True),
    ]
    _saved_turn(engine, "one", "I am on it.", "cancelled", events)
    _saved_turn(engine, "two", "", "cancelled", events[:2])
    _saved_turn(engine, "three", "Sent.", "complete", events[:2])
    replies = [content for role, content in _prompt(engine) if role == "assistant"]
    assert replies == [
        "I am on it.\n\n(This reply was stopped. Tools that finished: send_email. "
        "Tools that failed: web_search. Tools whose result is unknown, they may have acted: "
        "send_email, create_task.)",
        "(This reply was stopped before any text was written. Tools that finished: send_email.)",
        "Sent.",
    ]


# ----------------------------------------------------------------- the charge


class _Model:
    """Writes ``_ANSWER``; waits for ``go`` after ``hold`` pieces, then reports real usage."""

    provider_name = "anthropic"
    model_name = "claude-sonnet-4-6"
    supports_native_tools = False
    supports_vision = False

    def __init__(self, hold: int | None = None) -> None:
        self._hold = hold
        self.held = asyncio.Event()
        self.go = asyncio.Event()
        self.sent: list[ConversationMessage] = []

    async def chat_stream(
        self, messages: list[ConversationMessage], **_kwargs: object
    ) -> AsyncIterator[StreamChunk]:
        self.sent = messages
        for index in range(len(_ANSWER) + 1):
            if index == self._hold:
                self.held.set()
                await self.go.wait()
            if index < len(_ANSWER):
                yield StreamChunk(delta=_ANSWER[index])
        prompt = sum(count_tokens(str(m.content)) for m in messages)
        written = count_tokens("".join(_ANSWER))
        usage = TokenUsage(
            prompt_tokens=prompt, completion_tokens=written, total_tokens=prompt + written
        )
        yield StreamChunk(delta="", is_final=True, usage=usage)


class _Ledger:
    """One entry per billing key, like the real ledger; a charge without a key always adds."""

    def __init__(self, *, broken: bool = False) -> None:
        self.keyed: dict[str, int] = {}
        self.unkeyed: list[int] = []
        self._broken = broken

    def deduct(self, *, amount: int, **_kwargs: object) -> int:
        self.unkeyed.append(amount)
        return 100

    def deduct_idempotent(self, *, amount: int, billing_key: str, **_kwargs: object) -> int:
        if self._broken:
            msg = "the ledger is unreachable"
            raise RuntimeError(msg)
        self.keyed.setdefault(billing_key, amount)
        return 100


def _loop(model: _Model) -> ConversationLoop:
    tiers = ("frontier", "mid", "small")
    registry = TierRegistry({t: TierConfig(name=t, backend_config=_CFG) for t in tiers})
    registry._cache = dict.fromkeys(tiers, model)  # type: ignore[arg-type]  # noqa: SLF001
    return ConversationLoop(
        persona=Persona(
            persona_id=_PERSONA,
            identity=PersonaIdentity(name="Astrid", role="assistant", background="bg"),
        ),
        stores={k: FakeStore() for k in ("identity", "self_facts", "worldview", "episodic")},  # type: ignore[arg-type]
        toolbox=Toolbox([], allow_list=None),
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
    )


def _registry(engine: Engine, ledger: _Ledger) -> ChatTurnRegistry:
    return ChatTurnRegistry(
        sink=MessagesTurnSink(engine),
        rls_engine=engine,
        credits_policy=ledger,  # type: ignore[arg-type]
        credits_per_turn=1,
        proportional_credits=True,
    )


def _start(
    registry: ChatTurnRegistry,
    engine: Engine,
    loop: Any,  # noqa: ANN401 - the real loop or a double
    question: str = _QUESTION,
    **kwargs: Any,  # noqa: ANN401
) -> ChatTurnHandle:
    """Start a turn as the chat service does: load, save both rows, launch."""
    conversation = _conversation(engine)
    message_id = MessagesTurnSink(engine).open_turn(
        conversation_id=_CONV, user_message=question, channel=None, images=None
    )
    return registry.start(
        conversation_id=_CONV,
        owner_id=_OWNER,
        assistant_message_id=message_id,
        loop=loop,
        conversation=conversation,
        user_message=question,
        **kwargs,
    )


async def _ended(handle: ChatTurnHandle) -> list[str | None]:
    """The turn's last frames, once its stream has ended."""
    assert handle.task is not None
    await asyncio.wait_for(handle.task, timeout=20)
    kinds: list[str | None] = []
    while not handle.events.empty():
        item = handle.events.get_nowait()
        kinds.append(None if item is None else item[0])
    return kinds


def _row(engine: Engine, message_id: str) -> tuple[str, str]:
    with engine.begin() as conn:
        status, content = conn.execute(
            select(messages_t.c.streaming_status, messages_t.c.content).where(
                messages_t.c.id == message_id
            )
        ).one()
    return str(status), str(content)


@pytest.mark.asyncio
async def test_a_stopped_answer_is_charged_once_and_everything_agrees_on_the_part(
    engine: Engine,
) -> None:
    whole = _Ledger()
    await _ended(_start(_registry(engine, whole), engine, _loop(_Model())))
    [full] = whole.unkeyed
    with engine.begin() as conn:
        conn.execute(messages_t.delete())

    ledger = _Ledger()
    registry = _registry(engine, ledger)
    model = _Model(hold=2)
    handle = _start(registry, engine, _loop(model))
    await model.held.wait()
    assert registry.request_stop(_CONV) is True
    assert registry.request_stop(_CONV) is True  # pressed twice before it lands
    kinds = await _ended(handle)

    # The message: the part that was written, marked as stopped. The stream just ends.
    assert _row(engine, handle.assistant_message_id) == ("cancelled", _HALF)
    assert set(kinds[:-1]) <= {"chunk", "event"}
    assert kinds[-1] is None
    # The credit entry: one, named after that message, for part of the full price.
    assert list(ledger.keyed) == [f"chat_turn:{handle.assistant_message_id}"]
    [paid] = ledger.keyed.values()
    assert 1 < paid < full
    assert ledger.unkeyed == []

    # The next turn goes on from that part and is charged as usual.
    model = _Model()
    following = await _ended(_start(registry, engine, _loop(model), "and then?"))
    assert "done" in following
    assert _prompt(engine)[:2] == [("user", _QUESTION), ("assistant", _HALF)]
    told = [(m.role, m.content) for m in model.sent]
    assert ("assistant", _HALF) in told
    assert told[-1] == ("user", "and then?")
    assert len(ledger.unkeyed) == 1
    assert len(ledger.keyed) == 1


@pytest.mark.asyncio
async def test_a_turn_stopped_before_it_used_anything_is_free(engine: Engine) -> None:
    ledger = _Ledger()
    registry = _registry(engine, ledger)
    model = _Model(hold=0)
    handle = _start(registry, engine, _loop(model))
    await model.held.wait()
    assert registry.request_stop(_CONV) is True
    await _ended(handle)

    assert _row(engine, handle.assistant_message_id) == ("cancelled", "")
    assert (ledger.keyed, ledger.unkeyed) == ({}, [])


@pytest.mark.asyncio
async def test_a_turn_cancelled_by_a_delete_is_still_free(engine: Engine) -> None:
    """The delete routes call ``request_cancel``: nobody pressed Stop."""
    ledger = _Ledger()
    registry = _registry(engine, ledger)
    model = _Model(hold=2)
    handle = _start(registry, engine, _loop(model))
    await model.held.wait()
    assert registry.request_cancel(_CONV) is True
    await _ended(handle)

    assert _row(engine, handle.assistant_message_id) == ("cancelled", _HALF)
    assert (ledger.keyed, ledger.unkeyed) == ({}, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("ticks", range(6))
async def test_a_stop_at_any_moment_around_the_last_word_gives_one_charge(
    engine: Engine, ticks: int
) -> None:
    """The last chunk arrives and the stop lands ``ticks`` event-loop steps later."""

    async def _follow_up() -> None:
        for _ in range(2):
            await asyncio.sleep(0)

    ledger = _Ledger()
    registry = _registry(engine, ledger)
    model = _Model(hold=len(_ANSWER))
    handle = _start(registry, engine, _loop(model), on_complete=_follow_up)
    await model.held.wait()
    model.go.set()
    for _ in range(ticks):
        await asyncio.sleep(0)
    stopped = registry.request_stop(_CONV)
    kinds = await _ended(handle)

    status, content = _row(engine, handle.assistant_message_id)
    assert content == "".join(_ANSWER)
    if ticks == 0:
        assert stopped is True
        assert (status, len(ledger.keyed), ledger.unkeyed) == ("cancelled", 1, [])
    else:
        # One step later the answer is whole. A stop while its memory is saved comes too late:
        # the turn ends as a complete one (R9-504 moved that save off the event loop).
        assert (status, ledger.keyed, len(ledger.unkeyed)) == ("complete", {}, 1)
        assert "done" in kinds


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True])
async def test_a_stop_while_the_memory_is_saved_loses_and_doubles_nothing(
    engine: Engine, *, deleted: bool
) -> None:
    """The person's stop comes too late, and a deleted conversation still counts as cancelled."""
    begun, may_end = threading.Event(), threading.Event()
    ledger = _Ledger()
    registry = _registry(engine, ledger)
    loop = _loop(_Model())
    store = loop._stores["episodic"]  # noqa: SLF001
    real = store.write
    saved: list[str] = []

    def slow(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        begun.set()
        may_end.wait(10)
        saved.append(current_user_id.get() or "nobody")
        real(*args, **kwargs)

    store.write = slow  # type: ignore[method-assign]
    handle = _start(registry, engine, loop)
    assert await asyncio.to_thread(begun.wait, 10)
    assert (registry.request_cancel if deleted else registry.request_stop)(_CONV) is True
    await asyncio.sleep(0.05)
    assert handle.task is not None
    assert not handle.task.done()
    may_end.set()
    await _ended(handle)

    assert saved == [_OWNER], "once, in the scope of its owner"
    status, content = _row(engine, handle.assistant_message_id)
    assert content == "".join(_ANSWER)
    charges = len(ledger.keyed) + len(ledger.unkeyed)
    assert (status, charges) == (("cancelled", 0) if deleted else ("complete", 1))


@pytest.mark.asyncio
async def test_a_stop_after_the_answer_was_priced_charges_the_full_figure_once(
    engine: Engine,
) -> None:
    held = asyncio.Event()

    class _Priced:
        """The loop between its write-back and the end of the turn."""

        last_turn_served = True
        last_turn_cost_cents = 5.3
        last_turn_cost_basis = "estimate_static"

        async def turn(self, *_args: object, **_kwargs: object) -> AsyncIterator[StreamChunk]:
            yield StreamChunk(delta="the whole answer")
            held.set()
            await asyncio.Event().wait()

        def price_turn_so_far(self) -> None: ...

    ledger = _Ledger()
    registry = _registry(engine, ledger)
    handle = _start(registry, engine, _Priced())
    await held.wait()
    assert registry.request_stop(_CONV) is True
    await _ended(handle)
    assert (list(ledger.keyed.values()), ledger.unkeyed) == ([6], [])


@pytest.mark.asyncio
async def test_a_charge_that_fails_still_ends_the_stream_and_frees_the_conversation(
    engine: Engine,
) -> None:
    ledger = _Ledger(broken=True)
    registry = _registry(engine, ledger)
    model = _Model(hold=2)
    handle = _start(registry, engine, _loop(model))
    await model.held.wait()
    assert registry.request_stop(_CONV) is True
    kinds = await _ended(handle)

    assert kinds[-1] is None
    assert _row(engine, handle.assistant_message_id) == ("cancelled", _HALF)
    assert registry.get(_CONV) is None


# ----------------------------------------------------------------- OpenRouter's own figure


class _Routed(_Model):
    """An OpenRouter model: it can be asked what a stopped call cost, once ``ready``."""

    provider_name = "openrouter"
    model_name = "vendor/unlisted"

    def __init__(self, answers: list[float | None]) -> None:
        super().__init__(hold=2)
        self._answers = answers
        self.asked: list[str] = []
        self.ready = asyncio.Event()

    async def chat_stream(
        self, messages: list[ConversationMessage], **kwargs: object
    ) -> AsyncIterator[StreamChunk]:
        async for chunk in super().chat_stream(messages, **kwargs):
            yield chunk.model_copy(update={"generation_id": "gen-1"})

    async def stopped_call_cost_usd(self, generation_id: str) -> float | None:
        await self.ready.wait()
        self.asked.append(generation_id)
        return self._answers.pop(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "credits"),
    [([None, 0.065], 7), ([None, None], 1)],  # no catalog here: the estimate is the minimum
    ids=["the-real-cost", "never-known"],
)
async def test_the_real_cost_is_charged_once_and_nobody_waits_for_it(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[float | None],
    credits: int,  # noqa: A002
) -> None:
    monkeypatch.setattr(chat_turn_worker, "_STOPPED_COST_WAITS_S", (0.0, 0.0))
    ledger = _Ledger()
    registry = _registry(engine, ledger)
    model = _Routed(answers)
    handle = _start(registry, engine, _loop(model))
    await model.held.wait()
    assert registry.request_stop(_CONV) is True
    kinds = await _ended(handle)

    # The stream has ended and the conversation is free before the cost is known.
    assert kinds[-1] is None
    assert registry.get(_CONV) is None
    assert ledger.keyed == {}

    model.ready.set()
    await asyncio.wait_for(asyncio.gather(*registry._unsettled), timeout=5)  # noqa: SLF001
    assert model.asked == ["gen-1", "gen-1"]
    assert ledger.keyed == {f"chat_turn:{handle.assistant_message_id}": credits}
    assert ledger.unkeyed == []


@pytest.mark.asyncio
async def test_a_shutdown_charges_the_estimate_instead_of_nothing(engine: Engine) -> None:
    ledger = _Ledger()
    registry = _registry(engine, ledger)
    model = _Routed([])
    handle = _start(registry, engine, _loop(model))
    await model.held.wait()
    assert registry.request_stop(_CONV) is True
    await _ended(handle)
    assert ledger.keyed == {}

    await registry.aclose()
    assert ledger.keyed == {f"chat_turn:{handle.assistant_message_id}": 1}


# ----------------------------------------------------------------- which turn is stopped


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["request_stop", "request_cancel"])
async def test_a_stop_before_the_turns_first_step_ends_it(engine: Engine, how: str) -> None:
    """A task cancelled before it ran never cleans up: every later message was refused."""
    ledger = _Ledger()
    registry = _registry(engine, ledger)
    handle = _start(registry, engine, _loop(_Model()))
    assert getattr(registry, how)(_CONV) is True  # nothing awaited since the start
    assert await _ended(handle) == [None]

    assert _row(engine, handle.assistant_message_id) == ("cancelled", "")
    assert registry.get(_CONV) is None
    assert (ledger.keyed, ledger.unkeyed) == ({}, [])
    assert "done" in await _ended(_start(registry, engine, _loop(_Model()), "again"))


@pytest.mark.asyncio
async def test_a_late_stop_does_not_end_the_next_answer(engine: Engine) -> None:
    registry = _registry(engine, _Ledger())
    model = _Model(hold=2)
    handle = _start(registry, engine, _loop(model))
    await model.held.wait()
    state = SimpleNamespace(rls_engine=engine, chat_turn_registry=registry)
    request: Any = SimpleNamespace(app=SimpleNamespace(state=state), state=SimpleNamespace())
    user: Any = SimpleNamespace(id=_OWNER)

    with pytest.raises(TurnNotActiveError):
        await routes.cancel_active_turn(_CONV, request, message_id="msg_before", user=user)
    assert handle.cancel_requested is False

    # The id the turn's own stream gives the browser.
    message_id = routes._turn_response_headers(request, handle)["X-Turn-Message-Id"]  # noqa: SLF001
    await routes.cancel_active_turn(_CONV, request, message_id=message_id, user=user)
    await _ended(handle)
    assert _row(engine, handle.assistant_message_id) == ("cancelled", _HALF)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("how", "status", "charges"),
    [("request_stop", "complete", 1), ("request_cancel", "cancelled", 0)],
)
async def test_a_turn_that_finishes_a_task_change_first(
    engine: Engine, how: str, status: str, charges: int
) -> None:
    """The loop holds a cancel back while it pauses a task, then says that it is paused."""
    held = asyncio.Event()

    class _Pausing:
        last_turn_served = True
        last_turn_cost_cents = 0.5
        last_turn_cost_basis = "estimate_static"

        async def turn(self, *_args: object, **_kwargs: object) -> AsyncIterator[StreamChunk]:
            held.set()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.Event().wait()
            yield StreamChunk(delta="Paused.")

    ledger = _Ledger()
    registry = _registry(engine, ledger)
    handle = _start(registry, engine, _Pausing())
    await held.wait()
    assert getattr(registry, how)(_CONV) is True
    await _ended(handle)
    assert _row(engine, handle.assistant_message_id) == (status, "Paused.")
    assert (len(ledger.unkeyed), ledger.keyed) == (charges, {})


@pytest.mark.asyncio
async def test_a_summary_finished_before_the_stop_is_kept(engine: Engine) -> None:
    """The stopped turn paid for it, so the next turn must not make it again."""
    held = asyncio.Event()

    class _Summarised:
        last_turn_cost_cents = 0.5
        last_turn_cost_basis = "estimate_static"

        async def turn(
            self, conversation: Conversation, *_args: object, **_kwargs: object
        ) -> AsyncIterator[StreamChunk]:
            conversation.compacted_summary = "They planned the trip."
            conversation.compacted_up_to = 4
            held.set()
            await asyncio.Event().wait()
            yield StreamChunk(delta="never")

        def price_turn_so_far(self) -> None: ...

    registry = _registry(engine, _Ledger())
    handle = _start(registry, engine, _Summarised())
    await held.wait()
    assert registry.request_stop(_CONV) is True
    await _ended(handle)
    saved = _conversation(engine)
    assert (saved.compacted_summary, saved.compacted_up_to) == ("They planned the trip.", 4)
