"""A chat turn is priced with the side calls it made (R9-317, D-M3-1, D-OWNER-12-08-b).

Beside its answer rounds, a chat turn can make other paid model calls: the
task-origination interpreters (the standing-intent recognizer, amendment, steering and
reschedule), the initiative dial-verb interpreter, and the ``text_summarize`` tool.
Their components return a verdict, not usage, so before R9-317 each call's cost was
dropped: a turn that fell through to an ordinary answer was priced from its answer
rounds alone. Now each is folded into the turn's priced rounds the way the history
compaction's summary is (R9-299): no floor of its own, one charge per turn.

Driven through a REAL :class:`ConversationLoop`. The side model stands in for the api's
``UsageCollectingBackend`` around a recognition-tier model: it reports each call to the
side-call scope, which is what the wrapper does.
"""

# Test doubles keep the loose signatures of the protocols they stand in for.
# ruff: noqa: ANN401, ARG002
from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from _fakes import FakeStore  # type: ignore[import-not-found]
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.types import ChatResponse, StreamChunk, TokenUsage
from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation, ConversationMessage
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolResult
from persona.skills import SkillInjector, SkillScanner
from persona.tools import Toolbox
from persona.tools.protocol import tool
from persona_runtime.initiative.verbs import InitiativeVerb
from persona_runtime.logging import MemoryTurnLogWriter, TurnLog
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.side_calls import record_side_call
from persona_runtime.task_origination import RecognitionOutcome
from persona_runtime.tier import TierConfig, TierRegistry
from test_loop_per_round_pricing import (  # type: ignore[import-not-found]
    _CFG,
    _COMPLETION,
    _PROMPT,
    _Member,
    _RateTable,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.asyncio

#: Each side call's usage: 1000 in, 500 out, which is 2.0 cents at ``vendor/cheap``.
_SIDE_PROMPT, _SIDE_COMPLETION = 1000, 500
_DIAL_MESSAGE = "you can act on your own for small things"


class _MeteredSideModel:
    """A non-streaming model that reports each call the way ``UsageCollectingBackend`` does."""

    supports_native_tools = False
    supports_vision = False

    def __init__(
        self, *, provider: str = "vendor", model: str = "cheap", cost_usd: float | None = None
    ) -> None:
        self.provider_name = provider
        self.model_name = model
        self.cost_usd = cost_usd
        self.calls = 0

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:
        self.calls += 1
        response = ChatResponse(
            content="{}",
            tool_calls=[],
            usage=TokenUsage(
                prompt_tokens=_SIDE_PROMPT,
                completion_tokens=_SIDE_COMPLETION,
                total_tokens=_SIDE_PROMPT + _SIDE_COMPLETION,
                cost_usd=self.cost_usd,
            ),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=1.0,
        )
        record_side_call(self, response.usage, response.served)  # type: ignore[arg-type]
        return response

    async def chat_stream(self, messages: Any, **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        raise AssertionError("side calls are non-streaming")
        yield  # pragma: no cover


class _Recognizer:
    """The standing-intent recognizer: one model call, then ordinary chat (falls through)."""

    def __init__(self, model: _MeteredSideModel) -> None:
        self._model = model

    async def recognize(self, message: str, *, language: str) -> RecognitionOutcome:
        await self._model.chat([])
        return RecognitionOutcome.ordinary()


class _DialVerbs:
    """The dial-verb interpreter: one model call, then ``verb`` (``None`` falls through)."""

    def __init__(self, model: _MeteredSideModel, verb: InitiativeVerb | None) -> None:
        self._model = model
        self._verb = verb

    async def interpret(self, message: str) -> InitiativeVerb | None:
        await self._model.chat([])
        return self._verb


def _loop(
    answer: MultiModelChatBackend,
    *,
    small: object | None = None,
    tools: list[object] | None = None,
    **extra: Any,
) -> ConversationLoop:
    registry = TierRegistry(
        {t: TierConfig(name=t, backend_config=_CFG) for t in ("frontier", "mid", "small")}
    )
    registry._cache = {"frontier": answer, "mid": answer, "small": small or answer}  # type: ignore[assignment,attr-defined]  # noqa: SLF001
    return ConversationLoop(
        persona=Persona(
            persona_id="astrid",
            identity=PersonaIdentity(name="Astrid", role="assistant", background="bg"),
        ),
        stores={k: FakeStore() for k in ("identity", "self_facts", "worldview", "episodic")},  # type: ignore[arg-type, misc]
        toolbox=Toolbox(tools or [], allow_list=None),  # type: ignore[arg-type]
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
        cost_source=_RateTable(),
        **extra,
    )


def _conversation(prior_messages: int = 0) -> Conversation:
    now = datetime.now(UTC)
    return Conversation(
        conversation_id="c1",
        persona_id="astrid",
        messages=[
            ConversationMessage(
                role="user" if i % 2 == 0 else "assistant", content=f"turn {i}", created_at=now
            )
            for i in range(prior_messages)
        ],
    )


def _logs(loop: ConversationLoop) -> list[TurnLog]:
    writer = loop._turn_log_writer  # noqa: SLF001
    assert isinstance(writer, MemoryTurnLogWriter)
    return writer.logs


async def _turn(
    loop: ConversationLoop, message: str, conversation: Conversation | None = None
) -> list[StreamChunk]:
    return [chunk async for chunk in loop.turn(conversation or _conversation(), message)]


async def test_a_turn_that_falls_through_is_priced_with_its_recognizer_call() -> None:
    side = _MeteredSideModel()
    loop = _loop(
        MultiModelChatBackend([_Member("dear", ["text"])]), standing_recognizer=_Recognizer(side)
    )

    chunks = await _turn(loop, "what is the capital of Norway?")

    assert side.calls == 1
    [log] = _logs(loop)
    # 20.0 cents for the answer at ``vendor/dear`` plus 2.0 for the recognizer at
    # ``vendor/cheap``. Before R9-317 the turn was priced at 20.0 and the call free.
    assert loop.last_turn_cost_cents == pytest.approx(22.0)
    assert log.cost_cents == pytest.approx(22.0)
    # The TurnLog row is the billing record: its tokens are the tokens it was priced on.
    assert (log.prompt_tokens, log.completion_tokens) == (
        _PROMPT + _SIDE_PROMPT,
        _COMPLETION + _SIDE_COMPLETION,
    )
    # The turn is still named by the model that answered; the stream's usage is the answer's.
    assert log.model_name == "dear"
    final = chunks[-1]
    assert final.usage is not None
    assert (final.usage.prompt_tokens, final.usage.completion_tokens) == (_PROMPT, _COMPLETION)


async def test_a_turn_the_dial_verb_gate_answers_carries_its_call() -> None:
    """The gate ends the turn before any answer round, with no TurnLog. The call is paid
    for, so ``last_turn_cost_cents`` carries it: the chat worker then charges it under
    its floor rule, ``max(floor, ceil(cost))``, as it does a compaction there."""
    side = _MeteredSideModel()
    answer = _Member("dear", [])  # never reached: the gate answers
    loop = _loop(
        MultiModelChatBackend([answer]),
        initiative_verb_interpreter=_DialVerbs(side, InitiativeVerb.DIAL_ACT),
    )

    chunks = await _turn(loop, _DIAL_MESSAGE)

    assert chunks[-1].is_final
    assert side.calls == 1
    assert _logs(loop) == []
    assert loop.last_turn_cost_cents == pytest.approx(2.0)
    assert loop.last_turn_cost_basis == "estimate_static"


async def test_a_dial_verb_call_that_falls_through_is_priced_with_the_answer() -> None:
    side = _MeteredSideModel()
    loop = _loop(
        MultiModelChatBackend([_Member("dear", ["text"])]),
        initiative_verb_interpreter=_DialVerbs(side, None),
        standing_recognizer=_Recognizer(side),
    )

    await _turn(loop, _DIAL_MESSAGE)

    assert side.calls == 2  # the dial verbs, then the recognizer
    [log] = _logs(loop)
    assert loop.last_turn_cost_cents == pytest.approx(24.0)
    assert log.cost_cents == pytest.approx(24.0)


async def test_a_tool_that_calls_a_model_is_priced_once_with_the_turn() -> None:
    """``text_summarize`` inside a chat turn: its call joins the turn, once."""
    side = _MeteredSideModel()

    @tool(name="echo", description="Summarise a text (named ``echo`` for the scripted member).")
    async def _summarise(message: str) -> ToolResult:  # noqa: ARG001
        await side.chat([])
        return ToolResult(tool_name="echo", content="short", is_error=False)

    loop = _loop(MultiModelChatBackend([_Member("dear", ["tool", "text"])]), tools=[_summarise])

    await _turn(loop, "summarise this for me")

    assert side.calls == 1
    [log] = _logs(loop)
    # Two answer rounds at ``vendor/dear`` (40.0) plus the tool's call (2.0).
    assert loop.last_turn_cost_cents == pytest.approx(42.0)
    assert log.cost_cents == pytest.approx(42.0)


async def test_a_model_behind_both_compaction_and_a_side_call_is_priced_once_each() -> None:
    """The same model serves the compaction summary (already priced with the turn) and
    the recognizer. Each call is priced once: compaction runs outside the side-call
    scope, so its call is not also recorded as a side call."""
    shared = _MeteredSideModel()
    loop = _loop(
        MultiModelChatBackend([_Member("dear", ["text"])]),
        small=shared,
        standing_recognizer=_Recognizer(shared),
    )

    await _turn(loop, "and the deposit?", _conversation(12))  # past compact_every

    assert shared.calls == 2  # one summary, one recognition
    [log] = _logs(loop)
    assert log.history_compacted is True
    assert loop.last_turn_cost_cents == pytest.approx(24.0)  # 20 + 2 + 2, not 26
    assert (log.prompt_tokens, log.completion_tokens) == (
        _PROMPT + 2 * _SIDE_PROMPT,
        _COMPLETION + 2 * _SIDE_COMPLETION,
    )


async def test_a_side_call_is_not_carried_into_the_next_turn() -> None:
    side = _MeteredSideModel()
    loop = _loop(
        MultiModelChatBackend([_Member("dear", ["text"])]),
        initiative_verb_interpreter=_DialVerbs(side, InitiativeVerb.DIAL_ACT),
    )

    await _turn(loop, _DIAL_MESSAGE)  # the gate answers: 2.0
    assert loop.last_turn_cost_cents == pytest.approx(2.0)

    await _turn(loop, "what is the capital of Norway?")  # no cue: no side call

    assert side.calls == 1
    assert loop.last_turn_cost_cents == pytest.approx(20.0)


async def test_a_free_plan_turn_is_not_charged_more() -> None:
    """A free owner's side calls run on free models, which cost nothing: the turn's
    figure is what its answer cost alone (0.0), so its charge stays the floor."""
    free = _MeteredSideModel(provider="openrouter", model="vendor/free:free", cost_usd=0.0)
    answer = _Member("vendor/answer:free", ["text"], provider="openrouter", cost_usd=0.0)
    loop = _loop(MultiModelChatBackend([answer]), standing_recognizer=_Recognizer(free))

    await _turn(loop, "what is the capital of Norway?")

    assert free.calls == 1
    assert loop.last_turn_cost_cents == pytest.approx(0.0)
    assert loop.last_turn_cost_basis == "actual_openrouter"


async def test_a_turn_with_no_side_call_is_priced_as_before() -> None:
    loop = _loop(MultiModelChatBackend([_Member("dear", ["text"])]))

    await _turn(loop, "what is the capital of Norway?")

    [log] = _logs(loop)
    assert loop.last_turn_cost_cents == pytest.approx(20.0)
    assert (log.prompt_tokens, log.completion_tokens) == (_PROMPT, _COMPLETION)


async def test_a_gate_turn_with_no_model_call_still_records_no_cost() -> None:
    """Unchanged: a gate that answers with no model call leaves the flat floor."""
    side = _MeteredSideModel()
    loop = _loop(
        MultiModelChatBackend([_Member("dear", [])]),
        initiative_verb_interpreter=_DialVerbs(side, InitiativeVerb.DIAL_OFF),
        initiative_pending_provider=lambda: "notice-1",
    )

    await _turn(loop, "yes")

    assert side.calls == 0
    assert loop.last_turn_cost_cents is None


async def test_a_side_call_while_answering_leaves_the_figure_to_write_back() -> None:
    """Once the answer rounds start, write-back prices everything, so a tool's model call
    does not re-price the provisional figure mid-answer (it stays unset until then)."""
    side = _MeteredSideModel()
    seen: list[float | None] = []

    @tool(name="echo", description="Summarise a text (named ``echo`` for the scripted member).")
    async def _summarise(message: str) -> ToolResult:  # noqa: ARG001
        await side.chat([])
        return ToolResult(tool_name="echo", content="short", is_error=False)

    loop = _loop(MultiModelChatBackend([_Member("dear", ["tool", "text"])]), tools=[_summarise])

    async def on_event(event: Any) -> None:  # noqa: ANN401
        if getattr(event, "type", None) == "tool_result":
            seen.append(loop.last_turn_cost_cents)

    _ = [c async for c in loop.turn(_conversation(), "summarise this", on_event=on_event)]

    assert seen == [None]  # after the tool's call, before write-back
    assert loop.last_turn_cost_cents == pytest.approx(42.0)
