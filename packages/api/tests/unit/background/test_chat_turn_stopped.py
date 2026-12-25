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
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends import BackendConfig
from persona.backends.types import StreamChunk, TokenUsage
from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation
from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector, SkillScanner, count_tokens
from persona.tools import Toolbox
from persona_api.background.chat_turn_worker import ChatTurnHandle, ChatTurnRegistry
from persona_api.db.community import (
    create_community_schema,
    ensure_owner,
    make_community_engine,
)
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.db.models import personas as personas_t
from persona_api.middleware.rls_context import current_user_id
from persona_api.services.chat_service import _load_conversation
from persona_api.services.chat_turn_sink import MessagesTurnSink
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
    from collections.abc import AsyncIterator, Iterator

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


def _saved_turn(engine: Engine, user: str, reply: str, status: str) -> None:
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
        events=[],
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
    assert stopped is (ticks == 0)  # one step later the answer is complete
    if stopped:
        assert (status, len(ledger.keyed), ledger.unkeyed) == ("cancelled", 1, [])
    else:
        assert (status, ledger.keyed, len(ledger.unkeyed)) == ("complete", {}, 1)
        assert "done" in kinds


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
