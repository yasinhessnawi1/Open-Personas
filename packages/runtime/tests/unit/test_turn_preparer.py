"""A prepared turn is the chat turn's prompt, without the chat turn (the Claude connector)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from _fakes import FakeStore, ScriptedBackend, ScriptedRound  # type: ignore[import-not-found]
from loguru import logger as loguru_logger
from persona.backends import BackendConfig
from persona.history import ConversationHistoryManager
from persona.recall.config import RecallSettings
from persona.recall.rerank import IdentityReranker
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.schema.conversation import Conversation, ConversationMessage
from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector, SkillScanner, count_tokens
from persona.stores.lifecycle import EpisodicSettings
from persona.tools import Toolbox
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import (
    DEFAULT_PROMPT_TOKENS,
    GraphContext,
    GraphKnowledgeItem,
    GraphRecency,
    PromptBuilder,
    memory_statement,
)
from persona_runtime.router import Router
from persona_runtime.safety_intercept import R1_SOFT_DIRECTIVE, _hard_verdict
from persona_runtime.tier import TierConfig, TierRegistry
from persona_runtime.turn_preparer import PreparedTurn, TurnPreparer
from persona_runtime.unified_recall import make_unified_recall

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


# ----- what it remembers, and what it says about that ------------------------------------

_REMEMBERS = "You do remember across conversations"
_SUMMARY = "Ada is a lawyer."


class _Ranked(_WatchedStore):
    """``query`` gives the memories in the order of ``best``; the numbers are their age order."""

    def __init__(self, texts: list[str], best: list[int] | None = None) -> None:
        super().__init__(texts)
        aged = [
            c.model_copy(update={"created_at": _NOW + timedelta(hours=n)})
            for n, c in enumerate(self._all)
        ]
        self._all = aged
        self._query_results = [aged[n] for n in (best or range(len(aged)))]


class _Broken(_WatchedStore):
    """Every search by meaning raises. ``recent`` raises too unless it is told not to."""

    def __init__(self, texts: list[str], *, recent: bool = False) -> None:
        super().__init__(texts)
        self._recent = recent

    def query(self, persona_id: str, query: str, top_k: int, **_: Any) -> list[PersonaChunk]:  # noqa: ANN401, ARG002
        msg = f"SELECT ... WHERE words = {query!r}"
        raise RuntimeError(msg)

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        if not self._recent:
            msg = "the database is gone"
            raise RuntimeError(msg)
        return super().recent(persona_id, limit)


@pytest.fixture(params=[False, True], ids=["two paths", "unified recall"])
def unified(request: pytest.FixtureRequest) -> bool:
    return bool(request.param)


def _prepare(
    episodic: _WatchedStore,
    *,
    unified: bool,
    earlier: list[tuple[str, str]] | None = None,
    gate: bool = False,
    message: str = _MESSAGE,
    **changes: Any,  # noqa: ANN401 - the preparer's own arguments
) -> PreparedTurn:
    parts = {**_parts({**_stores(), "episodic": episodic}), **changes}
    if unified:
        limits = {} if gate else dict.fromkeys(_GATE, 0.0)
        parts["unified_recall"] = make_unified_recall(
            reranker=IdentityReranker(),
            settings=RecallSettings(**limits),  # type: ignore[arg-type]
            episodic_settings=EpisodicSettings(),
            persona_id="astrid",
            owner_provider=lambda: "ada",
            episodic_query=lambda q, k: episodic.query("astrid", q, k),
            resolve_display=list,
            now=lambda: _NOW + timedelta(days=1),
        )
    return TurnPreparer(persona=_persona(), **parts).prepare(message, earlier or [])  # type: ignore[arg-type]


_GATE = ("abstain_floor", "abstain_margin_floor", "abstain_mass_floor")


def _long(count: int, words: int = 110) -> list[str]:
    """Memories of about 700 tokens each: six are more than the default prompt holds."""
    more = "The boat was late again. " * words
    return [f"USER: memory {n} of Demo Fjord AS. {more}\nASSISTANT: noted" for n in range(count)]


def _standing(prepared: PreparedTurn) -> set[int]:
    return {int(n) for n in re.findall(r"memory (\d+) of Demo", prepared.instructions or "")}


def test_6_several_long_memories_do_not_all_go_at_once(unified: bool) -> None:
    """6: over budget, the connector used to drop every memory together."""
    prepared = _prepare(_Ranked(_long(6)), unified=unified)
    assert 0 < len(_standing(prepared)) < 6  # noqa: PLR2004
    assert prepared.memory == "found"
    assert _REMEMBERS in (prepared.instructions or "")
    assert count_tokens(prepared.instructions or "") <= DEFAULT_PROMPT_TOKENS


def test_6_with_the_size_of_the_chat_they_all_have_room(unified: bool) -> None:
    """6: the operator's size counts here as it does in a chat."""
    prepared = _prepare(_Ranked(_long(6)), unified=unified, prompt_tokens=16384)
    assert _standing(prepared) == set(range(6))


def test_6_the_least_relevant_memory_goes_first() -> None:
    """6: the best hit stands to the end, and the newest memory is the next to stay."""
    store = _Ranked(_long(6), best=[2, 4, 1, 3, 0, 5])
    seen: list[set[int]] = []
    for size in range(7000, 1000, -50):
        left = _standing(_prepare(store, unified=False, prompt_tokens=size))
        if not seen or seen[-1] != left:
            seen.append(left)
    assert [len(left) for left in seen] == [6, 5, 4, 3, 2, 1, 0]
    assert seen[4:6] == [{2, 5}, {2}]


def test_6_a_memory_too_long_for_the_prompt_does_not_take_the_others_with_it(
    unified: bool,
) -> None:
    """6: one saved turn can be longer than the whole prompt."""
    texts = [_long(1, words=1200)[0], "USER: memory 1 of Demo Fjord AS.\nASSISTANT: noted"]
    prepared = _prepare(_Ranked(texts), unified=unified)
    assert _standing(prepared) == {1}
    assert prepared.memory == "found"


@pytest.mark.parametrize("summary", [None, _SUMMARY])
def test_found_and_all_cut_away_is_unavailable(unified: bool, summary: str | None) -> None:
    """Something is there, so "none" would be untrue, and nothing of it stands here."""
    prepared = _prepare(
        _Ranked(_long(1, words=1200)), unified=unified, core_block_provider=lambda: summary
    )
    assert _standing(prepared) == set()
    assert prepared.memory == "unavailable"
    _says_nothing_is_readable(prepared)


def _says_nothing_is_readable(prepared: PreparedTurn) -> None:
    said = prepared.instructions or ""
    assert _REMEMBERS not in said
    assert "cannot be read right now" in said
    assert "Do not claim to remember" in said


def test_2_a_new_chat_gets_the_newest_turns(unified: bool) -> None:
    """2: "last time" is like no memory in meaning, so the search does not bring the newest."""
    texts = [f"USER: memory {n} of Demo Fjord AS.\nASSISTANT: noted" for n in range(40)]
    store = _Ranked(texts)  # the search finds the oldest ones first
    first = _prepare(store, unified=unified, message="What did we talk about last time?")
    assert {38, 39} <= _standing(first)
    assert first.memory == "found"


def test_the_gate_still_decides_when_nothing_fits() -> None:
    """The newest memories are not a way around the gate of the unified recall."""
    prepared = _prepare(_Ranked(_long(3, words=1)), unified=True, gate=True)
    assert _standing(prepared) == set()
    assert prepared.memory == "none"


def test_3_a_failed_recall_still_answers_and_claims_nothing(
    unified: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """3: everything that searches by meaning is down, the persona's own facts included."""
    lines: list[str] = []
    sink = loguru_logger.add(lambda line: lines.append(str(line)), level="DEBUG")
    stores = {k: _Broken([c.text for c in s._all]) for k, s in _stores().items()}  # noqa: SLF001
    try:
        prepared = _prepare(stores["episodic"], unified=unified, stores=stores)
    finally:
        loguru_logger.remove(sink)
    assert prepared.memory == "unavailable"
    _says_nothing_is_readable(prepared)
    assert "I grew up in Bergen." in (prepared.instructions or "")
    logged = "".join(lines) + caplog.text
    assert "RuntimeError" in logged
    assert _MESSAGE not in logged


def test_3_a_failed_graph_search_is_a_failed_recall_too() -> None:
    """3: and what the other search found still counts."""

    def broken(_query: str) -> GraphContext:
        raise RuntimeError

    nothing = _prepare(_WatchedStore([]), unified=False, graph_retrieval=broken)
    assert nothing.memory == "unavailable"
    some = _prepare(_Ranked(_long(1, words=1)), unified=False, graph_retrieval=broken)
    assert some.memory == "found"


def test_3_a_search_that_fails_alone_is_a_failed_recall(unified: bool) -> None:
    """3: nothing else raises here, so the search itself has to say that it failed."""
    prepared = _prepare(_Broken([], recent=True), unified=unified)
    assert prepared.memory == "unavailable"
    _says_nothing_is_readable(prepared)


def test_3_the_newest_turns_count_when_only_the_search_by_meaning_fails(unified: bool) -> None:
    """3: an earlier conversation does stand there, so this is no "unavailable"."""
    prepared = _prepare(_Broken(_long(1, words=1), recent=True), unified=unified)
    assert _standing(prepared) == {0}
    assert prepared.memory == "found"


@pytest.mark.parametrize("summary", [None, _SUMMARY])
def test_4_nothing_found_does_not_push_her_to_remember(unified: bool, summary: str | None) -> None:
    """4: a new persona. The summary of the person alone is not an earlier conversation."""
    prepared = _prepare(_WatchedStore([]), unified=unified, core_block_provider=lambda: summary)
    said = prepared.instructions or ""
    assert prepared.memory == "none"
    assert _REMEMBERS not in said
    assert "draw on what you know" not in said
    assert "never invent one" in said
    assert ("is true and you may use it" in said) is (summary is not None)
    assert (_SUMMARY in said) is (summary is not None)


def test_knowledge_alone_is_found() -> None:
    item = GraphKnowledgeItem(
        concept_name="boat", content="Owns a boat.", recency=GraphRecency.RECENT
    )
    prepared = _prepare(
        _WatchedStore([]), unified=False, graph_retrieval=lambda _q: GraphContext(items=(item,))
    )
    assert prepared.memory == "found"
    assert "Owns a boat." in (prepared.instructions or "")


def test_a_crisis_says_nothing_about_memory() -> None:
    prepared = _prepare(
        _Ranked(_long(1)), unified=False, message="I am going to kill myself tonight"
    )
    assert prepared.fixed_reply
    assert prepared.memory is None


def test_what_is_said_about_memory_has_no_long_dash() -> None:
    for state in ("none", "unavailable"):
        said = memory_statement(state, summary=True)  # type: ignore[arg-type]
        assert not {"\u2013", "\u2014"} & set(said)
