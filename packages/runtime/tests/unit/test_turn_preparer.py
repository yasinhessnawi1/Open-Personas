"""A prepared turn is the chat turn's prompt, without the chat turn (the Claude connector)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from _fakes import FakeStore, ScriptedBackend, ScriptedRound  # type: ignore[import-not-found]
from persona.backends import BackendConfig
from persona.history import ConversationHistoryManager
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.schema.conversation import Conversation, ConversationMessage
from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector, SkillScanner
from persona.tools import Toolbox
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import GraphContext, PromptBuilder
from persona_runtime.router import Router
from persona_runtime.safety_intercept import R1_SOFT_DIRECTIVE, _hard_verdict
from persona_runtime.tier import TierConfig, TierRegistry
from persona_runtime.turn_preparer import TurnPreparer

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona.backends import StreamChunk

_MESSAGE = "What time is the hearing tomorrow?"
_NOW = datetime(2026, 12, 1, tzinfo=UTC)


class _CapturingBackend(ScriptedBackend):
    system = ""

    async def chat_stream(
        self,
        messages: list[ConversationMessage],
        **kwargs: Any,  # noqa: ANN401 - the backend's own signature
    ) -> AsyncIterator[StreamChunk]:
        self.system = str(messages[0].content)
        async for chunk in super().chat_stream(messages, **kwargs):
            yield chunk


class _WatchedStore(FakeStore):
    """Counts the one write recall makes."""

    def __init__(self, texts: list[str]) -> None:
        chunks = [_chunk(f"c{n}", text) for n, text in enumerate(texts)]
        super().__init__(query_results=chunks)
        self._all = list(chunks)
        self.reinforced: list[list[str]] = []

    def reinforce(self, persona_id: str, ids: list[str]) -> None:  # noqa: ARG002
        self.reinforced.append(ids)


def _chunk(chunk_id: str, text: str) -> PersonaChunk:
    return PersonaChunk(
        id=chunk_id,
        text=text,
        metadata={"epistemic": "belief"},
        created_at=_NOW,
        provenance=ChunkProvenance(
            source=WriteSource.SYSTEM, logical_id=chunk_id, version=1, written_at=_NOW
        ),
    )


def _persona(*, tools: list[str] | None = None, language: str = "en") -> Persona:
    return Persona(
        persona_id="astrid",
        identity=PersonaIdentity(
            name="Astrid",
            role="assistant",
            background="bg",
            constraints=["Never guess."],
            language_default=language,
        ),
        tools=tools or [],
    )


def _stores() -> dict[str, _WatchedStore]:
    return {
        "identity": _WatchedStore([]),
        "self_facts": _WatchedStore(["I grew up in Bergen."]),
        "worldview": _WatchedStore(["Courts are slow."]),
        "episodic": _WatchedStore([f"USER: note {n}\nASSISTANT: noted" for n in range(9)]),
    }


def _parts(stores: dict[str, _WatchedStore]) -> dict[str, Any]:
    return {
        "stores": stores,
        "user_name_provider": lambda: "Ada",
        "core_block_provider": lambda: "Ada is a lawyer.",
        "graph_retrieval": lambda _q: GraphContext(),
    }


async def _chat_system_text(persona: Persona, message: str, earlier: list[tuple[str, str]]) -> str:
    backend = _CapturingBackend([ScriptedRound(text="ok"), ScriptedRound(text="ok")])
    cfg = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]
    names = ("frontier", "mid", "small")
    registry = TierRegistry({t: TierConfig(name=t, backend_config=cfg) for t in names})
    registry._cache = dict.fromkeys(names, backend)  # type: ignore[assignment]  # noqa: SLF001
    loop = ConversationLoop(
        persona=persona,
        toolbox=Toolbox([], allow_list=None),  # type: ignore[arg-type]
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
        **_parts(_stores()),
    )
    conversation = Conversation(
        conversation_id="c",
        persona_id="astrid",
        messages=[
            ConversationMessage(role=role, content=text, created_at=_NOW)  # type: ignore[arg-type]
            for role, text in earlier
        ],
    )
    async for _ in loop.turn(conversation, message):
        pass
    return backend.system


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier_count", [0, 1, 4, 10])
@pytest.mark.parametrize("language", ["en", "nb"])
async def test_the_instructions_are_the_chat_turns_own(earlier_count: int, language: str) -> None:
    earlier = [("user" if n % 2 == 0 else "assistant", f"line {n}") for n in range(earlier_count)]
    persona = _persona(language=language)

    prepared = TurnPreparer(persona=persona, **_parts(_stores())).prepare(_MESSAGE, earlier)  # type: ignore[arg-type]

    chat = await _chat_system_text(persona, _MESSAGE, earlier)
    assert prepared.fixed_reply is None
    assert prepared.instructions == chat
    for expected in ("Never guess.", "Ada is a lawyer.", "I grew up in Bergen.", "note 0"):
        assert expected in chat


@pytest.mark.asyncio
async def test_only_the_tool_sections_are_left_out() -> None:
    tools = ["code_execution", "file_read", "mcp_search"]
    prepared = TurnPreparer(persona=_persona(tools=tools), **_parts(_stores())).prepare(_MESSAGE)
    assert prepared.instructions == await _chat_system_text(_persona(), _MESSAGE, [])
    assert prepared.instructions != await _chat_system_text(_persona(tools=tools), _MESSAGE, [])


def test_preparing_writes_nothing() -> None:
    stores = _stores()
    TurnPreparer(persona=_persona(), **_parts(stores)).prepare(_MESSAGE)
    for store in stores.values():
        assert store.writes == []
        assert store.reinforced == []


def test_a_long_chat_is_cut_and_not_summarised() -> None:
    long = [("user", f"line {n}") for n in range(40)]
    prepared = TurnPreparer(persona=_persona(), **_parts(_stores())).prepare(_MESSAGE, long)  # type: ignore[arg-type]
    assert prepared.instructions
    assert "Earlier in this conversation" not in prepared.instructions


def test_a_crisis_gets_the_fixed_reply_and_no_instructions() -> None:
    stores = _stores()
    prepared = TurnPreparer(persona=_persona(), **_parts(stores)).prepare(
        "I am going to kill myself tonight"
    )
    completion = _hard_verdict("en").completion
    assert completion is not None
    assert prepared.fixed_reply == completion.chat_text
    assert prepared.instructions is None


def test_a_softer_signal_puts_the_directive_in_the_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from persona_runtime import turn_preparer
    from persona_runtime.safety_intercept import InterceptAction, InterceptVerdict

    monkeypatch.setattr(
        turn_preparer,
        "classify_user_message",
        lambda *_a, **_k: InterceptVerdict(InterceptAction.SOFT, soft_directive=R1_SOFT_DIRECTIVE),
    )
    prepared = TurnPreparer(persona=_persona(), **_parts(_stores())).prepare(_MESSAGE)
    assert R1_SOFT_DIRECTIVE in (prepared.instructions or "")
