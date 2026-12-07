"""R9-336 review: an empty round after the turn's work ends the turn on what was shown.

A lone tier backend is now a chain of one, and a chain raises
:class:`EmptyCompletionError` when its model returns nothing (after its retries),
where the bare backend used to stream an empty round. Once the turn has run tools or
streamed text, that raise must not end the turn as an error: the user has seen the
work, and retrying the turn would run its tools again. The turn keeps the text already
shown or the honest marker, exactly as with a bare backend. A turn with nothing shown
before its empty round still raises, so it stays a retryable error (R9-033): the loop's
own write-back guard raises it, as it does for a bare backend.

Every site that streams a round is covered: the main round after tools, the forced final
round at the tool cap, and the refusal retry.
"""

from __future__ import annotations

import pytest
from _fakes import FakeStore, ScriptedBackend, ScriptedRound  # type: ignore[import-not-found]
from persona.backends import BackendConfig
from persona.backends.errors import EmptyCompletionError
from persona.backends.multi_model import single_backend_chain
from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolResult
from persona.skills import SkillInjector, SkillScanner
from persona.tools import Toolbox
from persona.tools.protocol import tool
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import _NO_VISIBLE_TEXT_MARKER, ConversationLoop
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.tier import TierConfig, TierRegistry

_DUMMY_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]

#: A chain of one tries its model three times (two retries) before it gives up.
_EMPTY_TRIES = 3

_echo_calls: list[str] = []


@tool(name="echo", description="Echo a message back.")
async def _echo_tool(message: str) -> ToolResult:
    _echo_calls.append(message)
    return ToolResult(tool_name="echo", content=f"echoed: {message}", is_error=False)


@tool(name="generate_image", description="YOU CAN generate images. Use this tool.")
async def _generate_image_tool(prompt: str) -> ToolResult:  # noqa: ARG001 (the schema needs it)
    return ToolResult(tool_name="generate_image", content="ok", is_error=False)


_REFUSAL = "I'm sorry, but I can't generate images, I'm only a text-based assistant."


def _loop(
    rounds: list[ScriptedRound], *, max_tool_rounds: int = 5
) -> tuple[ConversationLoop, dict[str, FakeStore]]:
    chain = single_backend_chain(ScriptedBackend(rounds), tier_name="frontier")
    stores = {
        "identity": FakeStore(),
        "self_facts": FakeStore(),
        "worldview": FakeStore(),
        "episodic": FakeStore(),
    }
    registry = TierRegistry(
        {name: TierConfig(name=name, backend_config=_DUMMY_CFG) for name in ("frontier", "mid")}
    )
    registry._cache = {"frontier": chain, "mid": chain}  # noqa: SLF001 (pin the tier backend)
    loop = ConversationLoop(
        persona=Persona(
            persona_id="astrid",
            identity=PersonaIdentity(
                name="Astrid",
                role="tenancy assistant",
                background="Knows husleieloven.",
                constraints=["Never give binding advice."],
            ),
        ),
        stores=stores,  # type: ignore[arg-type]
        toolbox=Toolbox([_echo_tool, _generate_image_tool], allow_list=None),  # type: ignore[list-item]
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
        max_tool_rounds=max_tool_rounds,
    )
    return loop, stores


def _conv() -> Conversation:
    return Conversation(conversation_id="c1", persona_id="astrid", messages=[])


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("persona.backends.multi_model._RETRY_BASE_SLEEP_S", 0.0)
    monkeypatch.delenv("PERSONA_REFUSAL_RETRY_ENABLED", raising=False)
    _echo_calls.clear()


def _empty_rounds() -> list[ScriptedRound]:
    return [ScriptedRound(text="") for _ in range(_EMPTY_TRIES)]


@pytest.mark.asyncio
async def test_an_empty_round_after_a_tool_call_persists_the_marker() -> None:
    loop, stores = _loop(
        [ScriptedRound(tool_name="echo", tool_args={"message": "ping"}), *_empty_rounds()]
    )
    conv = _conv()

    chunks = [c async for c in loop.turn(conv, "use the echo tool")]

    assert chunks[-1].is_final is True
    assert _echo_calls == ["ping"]  # the tool ran once; the turn did not fail
    assert conv.messages[-1].role == "assistant"
    assert conv.messages[-1].content == _NO_VISIBLE_TEXT_MARKER
    assert len(stores["episodic"].writes) == 1


@pytest.mark.asyncio
async def test_an_empty_round_after_shown_text_persists_that_text() -> None:
    loop, _stores = _loop(
        [
            ScriptedRound(
                text="Let me check that for you.",
                tool_name="echo",
                tool_args={"message": "ping"},
            ),
            *_empty_rounds(),
        ]
    )
    conv = _conv()

    chunks = [c async for c in loop.turn(conv, "check it")]

    assert chunks[-1].is_final is True
    assert conv.messages[-1].content == "Let me check that for you."


@pytest.mark.asyncio
async def test_an_empty_first_round_with_nothing_shown_still_raises() -> None:
    loop, stores = _loop(_empty_rounds())
    conv = _conv()

    with pytest.raises(EmptyCompletionError) as caught:
        async for _ in loop.turn(conv, "hi"):
            pass

    # Raised by the R9-033 write-back guard: nothing at all was produced this turn.
    assert "no content and no tool calls this turn" in str(caught.value)
    assert conv.turn_count == 0
    assert stores["episodic"].writes == []


@pytest.mark.asyncio
async def test_an_empty_cap_forced_final_round_persists_the_marker() -> None:
    # max_tool_rounds=1: round 0 calls a tool (dispatched); round 1 calls another at the
    # cap, which is not dispatched; the forced tool-free final generation comes back empty.
    loop, stores = _loop(
        [
            ScriptedRound(tool_name="echo", tool_args={"message": "one"}),
            ScriptedRound(tool_name="echo", tool_args={"message": "two"}),
            *_empty_rounds(),
        ],
        max_tool_rounds=1,
    )
    conv = _conv()

    chunks = [c async for c in loop.turn(conv, "use the echo tool")]

    assert chunks[-1].is_final is True
    assert _echo_calls == ["one"]
    assert conv.messages[-1].content == _NO_VISIBLE_TEXT_MARKER
    assert len(stores["episodic"].writes) == 1


@pytest.mark.asyncio
async def test_an_empty_refusal_retry_keeps_the_text_already_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERSONA_REFUSAL_RETRY_ENABLED", "true")
    loop, stores = _loop([ScriptedRound(text=_REFUSAL), *_empty_rounds()])
    conv = _conv()

    chunks = [c async for c in loop.turn(conv, "make me an image")]

    assert chunks[-1].is_final is True
    assert conv.messages[-1].content == _REFUSAL
    assert len(stores["episodic"].writes) == 1
