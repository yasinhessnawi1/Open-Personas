"""R9-336 review: an empty round after the turn's work ends the turn on what was shown.

A lone tier backend is now a chain of one, and a chain raises
:class:`EmptyCompletionError` when its model returns nothing (after its retries),
where the bare backend used to stream an empty round. Once the turn has run tools or
streamed text, that raise must not end the turn as an error: the user has seen the
work, and retrying the turn would run its tools again. The turn keeps the text already
shown or the honest marker, exactly as with a bare backend. A turn with nothing shown
before its empty round still raises, so it stays a retryable error (R9-033).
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


def _loop(rounds: list[ScriptedRound]) -> tuple[ConversationLoop, dict[str, FakeStore]]:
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
        toolbox=Toolbox([_echo_tool], allow_list=None),  # type: ignore[list-item]
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
        max_tool_rounds=5,
    )
    return loop, stores


def _conv() -> Conversation:
    return Conversation(conversation_id="c1", persona_id="astrid", messages=[])


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("persona.backends.multi_model._RETRY_BASE_SLEEP_S", 0.0)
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

    with pytest.raises(EmptyCompletionError):
        async for _ in loop.turn(conv, "hi"):
            pass

    assert conv.turn_count == 0
    assert stores["episodic"].writes == []
