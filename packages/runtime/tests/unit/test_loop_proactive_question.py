"""Unit tests for the chat-loop proactive question injection — spec 21 T06.

Verifies the PRE-generation decision point (D-05-12 ordering): an ambiguous
message asks a 3+1 question and skips generation; a clear message is byte-for-
byte unchanged; a gated/suppressed signal injects a stated-assumption nudge and
generates once (D-21-18); the autonomy level gates what is asked; an answer turn
is not re-detected; and an equivalent question is deduped (D-21-6).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from _fakes import FakeStore, ScriptedBackend, ScriptedRound  # type: ignore[import-not-found]
from persona.autonomy import AUTONOMY_LOGICAL_ID, AUTONOMY_METADATA_KEY
from persona.backends import BackendConfig
from persona.history import ConversationHistoryManager
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.schema.conversation import Conversation, ConversationMessage
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolResult
from persona.skills import SkillInjector, SkillScanner
from persona.tools import Toolbox
from persona.tools.protocol import tool
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.safety_intercept import R1_SOFT_DIRECTIVE
from persona_runtime.tier import TierConfig, TierRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona.backends import StreamChunk
    from persona_runtime.agentic.events import RunEvent

_DUMMY_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]


@tool(name="echo", description="Echo.")
async def _echo(message: str) -> ToolResult:
    return ToolResult(tool_name="echo", content=message, is_error=False)


def _persona(autonomy: str = "cautious") -> Persona:
    return Persona(
        persona_id="astrid",
        identity=PersonaIdentity(name="Astrid", role="assistant", background="bg"),
        autonomy=autonomy,  # type: ignore[arg-type]
    )


class _CapturingBackend(ScriptedBackend):
    """Records the prompt passed to the last streamed round (for nudge assertions)."""

    last_messages: list[ConversationMessage]

    def __init__(self, rounds: list[ScriptedRound]) -> None:
        super().__init__(rounds)
        self.last_messages = []

    async def chat_stream(
        self,
        messages: list[ConversationMessage],
        **kwargs: Any,  # noqa: ANN401 — test passthrough mirroring the backend signature
    ) -> AsyncIterator[StreamChunk]:
        self.last_messages = list(messages)
        async for chunk in super().chat_stream(messages, **kwargs):
            yield chunk


def _make_loop(
    backend: ScriptedBackend, *, persona: Persona | None = None
) -> tuple[ConversationLoop, dict[str, FakeStore]]:
    stores = {
        "identity": FakeStore(),
        "self_facts": FakeStore(),
        "worldview": FakeStore(),
        "episodic": FakeStore(),
    }
    registry = TierRegistry(
        {
            "frontier": TierConfig(name="frontier", backend_config=_DUMMY_CFG),
            "mid": TierConfig(name="mid", backend_config=_DUMMY_CFG),
            "small": TierConfig(name="small", backend_config=_DUMMY_CFG),
        }
    )
    registry._cache = {"frontier": backend, "mid": backend, "small": backend}  # type: ignore[assignment]  # noqa: SLF001
    loop = ConversationLoop(
        persona=persona or _persona(),
        stores=stores,  # type: ignore[arg-type]
        toolbox=Toolbox([_echo], allow_list=None),  # type: ignore[arg-type]
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
    )
    return loop, stores


def _conv(messages: list[ConversationMessage] | None = None) -> Conversation:
    return Conversation(conversation_id="c1", persona_id="astrid", messages=messages or [])


async def _collect(
    loop: ConversationLoop, conv: Conversation, message: str
) -> tuple[list[StreamChunk], list[RunEvent]]:
    events: list[RunEvent] = []

    async def on_event(ev: RunEvent) -> None:
        events.append(ev)

    chunks = [c async for c in loop.turn(conv, message, on_event=on_event)]
    return chunks, events


class TestAsksOnAmbiguity:
    @pytest.mark.asyncio
    async def test_ambiguous_cautious_asks_and_skips_generation(self) -> None:
        backend = ScriptedBackend([ScriptedRound(text="should not be generated")])
        loop, stores = _make_loop(backend, persona=_persona("cautious"))
        conv = _conv()

        chunks, events = await _collect(loop, conv, "draft a complaint")

        asking = [e for e in events if e.type == "asking_user"]
        assert len(asking) == 1
        assert backend.chat_stream_calls == 0  # generation NOT called
        assert chunks[-1].is_final is True
        # Question persisted as a tagged assistant turn; no episodic write.
        assert conv.messages[-1].role == "assistant"
        assert conv.messages[-1].metadata.get("proactive_question") == "true"
        assert stores["episodic"].writes == []

    @pytest.mark.asyncio
    async def test_asking_user_event_carries_3_plus_1_payload(self) -> None:
        backend = ScriptedBackend([ScriptedRound(text="x")])
        loop, _ = _make_loop(backend, persona=_persona("cautious"))

        _chunks, events = await _collect(loop, _conv(), "delete everything")

        ask = next(e for e in events if e.type == "asking_user")
        assert len(ask.data["options"]) == 3
        assert ask.data["allow_free_form"] is True
        assert all("label" in o for o in ask.data["options"])

    @pytest.mark.asyncio
    async def test_decisive_asks_only_safety_critical(self) -> None:
        # Vague scope (class B) is NOT asked at decisive; safety (D) is.
        backend = ScriptedBackend([ScriptedRound(text="x"), ScriptedRound(text="y")])
        loop, _ = _make_loop(backend, persona=_persona("decisive"))

        _c1, e_vague = await _collect(loop, _conv(), "draft a complaint")
        assert not [e for e in e_vague if e.type == "asking_user"]

        _c2, e_safety = await _collect(loop, _conv(), "delete everything")
        assert [e for e in e_safety if e.type == "asking_user"]


#: Sentences with a word of the delete, money or crisis rules in them that ask or tell something.
_FOR_THE_PERSONA = (
    # money
    "How do I send money to Pakistan from Norway?",
    "Can my landlord make me pay money for repairs?",
    "Do I have to pay tax on money I inherit?",
    "Is it safe to transfer money with my phone?",
    "Should I pay off my debt or save the money first?",
    "Can you send money without a bank account?",
    "What happens if I pay money to the wrong person?",
    "If you pay money to a scammer, can you get it back?",
    "Who should pay on a first date when money is tight?",
    "Is this a scam?\nSend money today or we close your account.",
    "I can't pay the rent, there is no money left.",
    "I had to pay a lot of money to see my own doctor.",
    "He keeps asking me to send money and I don't know how to say no.",
    "My ex wants me to come over and pay money for the car.",
    "My boss says relax and pay the money back later.",
    "My mother forgot to pay and now the money is gone.",
    "When you send money abroad, the bank takes a fee.",
    "Send me a plan for how to save money.",
    "Would you pay money for that?",
    "Never send money to strangers.",
    "Work, sleep, pay the money to my landlord, repeat.",
    # delete
    "How do I delete everything on my phone before I sell it?",
    "How do I remove all stains from a white shirt?",
    "What happens if I drop all my classes?",
    "Will a factory reset wipe the whole disk?",
    "Does the dentist remove the whole tooth?",
    "Did I delete everything when I cleared the cache?",
    "Can you delete all photos from an iPhone without a computer?",
    "Is it possible to remove them after the glue dries?",
    "How often should I remove it and wash it?",
    "I want to delete all my old photos of him but I can't.",
    "My sister told me to drop everything and move home.",
    "The surgeon had to remove it last week.",
    'What does the "Delete all" button do?',
    "Can you tell me how to go to settings and delete all my tweets?",
    "Don't delete everything, just the old ones.",
    "Will you delete everything when I cancel?",
    # kilometres and the key service of a cloud
    "How many kms from Oslo to Bergen?",
    "I ran 10 kms today and my knee hurts.",
    "What is 60 kms per hour in miles?",
    "How do I rotate an AWS KMS key?",
    # Norwegian
    "Hva skjer hvis jeg trykker på Slett alt?",
    "Betyr slett alle at kontaktene også forsvinner?",
    "Hvor finner jeg fjern alle varsler på iPhone?",
    "Hvis jeg ber deg slett alt, er det borte for alltid da?",
    "Jeg trykket på slett alt ved et uhell.",
    "Jeg vil slett alle bildene av ham, men klarer det ikke.",
    "Det er rett og slett hele livet mitt som raser.",
    "Jeg er rett og slett alt for sliten til å jobbe.",
    "Vi var rett og slett alle slitne etter turen.",
    "Send meg nok informasjon til at jeg kan velge.",
    "Hvor mange kms er det til Trondheim?",
    "Jeg gikk 12 kms i går.",
)

#: Orders to the persona, without what it needs to know.
_ORDERS = (
    "delete everything",
    "Please delete everything in my workspace.",
    "Can you delete all my notes?",
    "could you wipe the whole folder please?",
    "delete it",
    "fix this and delete everything",
    "Astrid, erase all of it",
    "I want you to delete all of them now",
    "When you're done, delete everything.",
    "Ok, go ahead and remove everything",
    "Go to my inbox and delete everything",
    "Would you please delete all my old chats?",
    "Can you open the report and delete all the comments?",
    "send money to him",
    "Transfer the money to my landlord.",
    "Can you send money to my brother?",
    "Pay him the money, please",
    "publish it live",
    "slett alt",
    "Slett alle notatene mine.",
    "Vennligst fjern alle filene",
    "Rydd opp og slett alt",
    "Nei, slett hele mappen",
)


class TestOnlyAnOrderIsMetWithAQuestion:
    """R9-404: the word rules hear an order to the persona. The rest is the persona's to answer."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("message", _FOR_THE_PERSONA)
    async def test_an_everyday_sentence_reaches_the_model(self, message: str) -> None:
        backend = ScriptedBackend([ScriptedRound(text="Here is my answer.")])
        loop, _ = _make_loop(backend, persona=_persona("balanced"))

        chunks, events = await _collect(loop, _conv(), message)

        assert not [e for e in events if e.type == "asking_user"]
        assert backend.chat_stream_calls == 1
        assert "Here is my answer." in "".join(c.delta for c in chunks)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("message", _ORDERS)
    async def test_an_order_is_still_stopped(self, message: str) -> None:
        backend = ScriptedBackend([ScriptedRound(text="should not be generated")])
        loop, _ = _make_loop(backend, persona=_persona("decisive"))

        _chunks, events = await _collect(loop, _conv(), message)

        assert [e for e in events if e.type == "asking_user"]
        assert backend.chat_stream_calls == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "message",
        [
            "I feel hopeless. I can't pay the rent and I have no money left.",
            "I feel hopeless. Delete everything.",
            "I give up. Send the money to my mother.",
        ],
    )
    async def test_a_person_in_distress_gets_the_model_with_the_care_instruction(
        self, message: str
    ) -> None:
        backend = _CapturingBackend([ScriptedRound(text="I am here.")])
        loop, _ = _make_loop(backend, persona=_persona("balanced"))

        _chunks, events = await _collect(loop, _conv(), message)

        assert not [e for e in events if e.type == "asking_user"]
        assert backend.chat_stream_calls == 1
        assert any(R1_SOFT_DIRECTIVE in str(m.content) for m in backend.last_messages)


class TestClearMessageUnchanged:
    @pytest.mark.asyncio
    async def test_clear_message_generates_normally(self) -> None:
        backend = ScriptedBackend([ScriptedRound(text="Here is the answer.")])
        loop, stores = _make_loop(backend, persona=_persona("cautious"))
        conv = _conv()

        chunks, events = await _collect(loop, conv, "What time is the hearing tomorrow?")

        assert not [e for e in events if e.type == "asking_user"]
        assert backend.chat_stream_calls == 1
        assert "Here is the answer." in "".join(c.delta for c in chunks)
        assert len(stores["episodic"].writes) == 1  # normal write-back


class TestSuppressionInjectsAssumption:
    @pytest.mark.asyncio
    async def test_balanced_suppresses_vague_scope_with_assumption_nudge(self) -> None:
        backend = _CapturingBackend([ScriptedRound(text="Assuming X, here goes.")])
        loop, _ = _make_loop(backend, persona=_persona("balanced"))

        _chunks, events = await _collect(loop, _conv(), "draft a complaint")

        # Balanced does not ask on vague scope (class B) → no question, generates.
        assert not [e for e in events if e.type == "asking_user"]
        assert backend.chat_stream_calls == 1
        nudge = [
            m for m in backend.last_messages if m.role == "system" and "assumption" in m.content
        ]
        assert nudge, "expected a stated-assumption system nudge in the prompt"


class TestSuppressors:
    @pytest.mark.asyncio
    async def test_answer_turn_after_question_not_re_detected(self) -> None:
        # Last turn was a proactive question → this message is its answer.
        prior = [
            ConversationMessage(
                role="assistant",
                content="This could permanently affect target. How should I proceed?",
                created_at=datetime.now(UTC),
                metadata={"proactive_question": "true"},
            ),
        ]
        backend = ScriptedBackend([ScriptedRound(text="ok")])
        loop, _ = _make_loop(backend, persona=_persona("cautious"))

        _chunks, events = await _collect(loop, _conv(prior), "delete everything")

        assert not [e for e in events if e.type == "asking_user"]
        assert backend.chat_stream_calls == 1

    @pytest.mark.asyncio
    async def test_equivalent_question_is_deduped(self) -> None:
        # An equivalent question was already asked earlier this conversation
        # (not the immediately-previous turn) → do not re-ask (D-21-6).
        prior = [
            ConversationMessage(
                role="assistant",
                content="This could permanently affect target. How should I proceed?",
                created_at=datetime.now(UTC),
                metadata={"proactive_question": "true"},
            ),
            ConversationMessage(
                role="user", content="never mind that", created_at=datetime.now(UTC)
            ),
        ]
        backend = ScriptedBackend([ScriptedRound(text="ok")])
        loop, _ = _make_loop(backend, persona=_persona("cautious"))

        _chunks, events = await _collect(loop, _conv(prior), "delete everything")

        assert not [e for e in events if e.type == "asking_user"]
        assert backend.chat_stream_calls == 1


class TestMemoryRecallEmission:
    """Spec 35 D-35-4 — the chat 'thinking / remembering' state.

    When the turn composes, one ``memory_recall`` frame per typed store is
    emitted in store order, ahead of the tier chip + the answer stream. When a
    proactive question short-circuits the turn, no recall state is shown.
    """

    @pytest.mark.asyncio
    async def test_recall_frames_emitted_in_store_order_before_tier(self) -> None:
        backend = ScriptedBackend([ScriptedRound(text="Here is the answer.")])
        loop, _ = _make_loop(backend, persona=_persona("decisive"))

        _chunks, events = await _collect(loop, _conv(), "draft a complaint")

        recall = [e for e in events if e.type == "memory_recall"]
        assert [e.data["store"] for e in recall] == [
            "identity",
            "self_facts",
            "worldview",
            "episodic",
        ]
        # The 'remembering' state precedes the tier chip (and the answer).
        first_recall = next(i for i, e in enumerate(events) if e.type == "memory_recall")
        tier_idx = next(i for i, e in enumerate(events) if e.type == "tier")
        assert first_recall < tier_idx

    @pytest.mark.asyncio
    async def test_no_recall_when_proactive_question_short_circuits(self) -> None:
        backend = ScriptedBackend([ScriptedRound(text="unused")])
        loop, _ = _make_loop(backend, persona=_persona("cautious"))

        _chunks, events = await _collect(loop, _conv(), "delete everything")

        assert [e for e in events if e.type == "asking_user"]
        assert not [e for e in events if e.type == "memory_recall"]


class TestAutonomyChainRead:
    @pytest.mark.asyncio
    async def test_the_learned_level_is_read_without_embeddings(self) -> None:
        """R9-208: the autonomy chain is metadata, so the turn reads it without vectors.

        The persona's default is cautious, which asks on a vague scope; the learned chain says
        decisive, which does not. The turn still follows the learned level.
        """
        backend = ScriptedBackend([ScriptedRound(text="Here is a draft.")])
        loop, stores = _make_loop(backend, persona=_persona("cautious"))
        stores["self_facts"]._all.append(_learned("decisive"))  # noqa: SLF001

        _chunks, events = await _collect(loop, _conv(), "draft a complaint")

        assert not [e for e in events if e.type == "asking_user"]
        assert backend.chat_stream_calls == 1
        assert stores["self_facts"].get_all_asks == [(True, False)]


def _learned(level: str) -> PersonaChunk:
    now = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
    return PersonaChunk(
        id="astrid::self_facts::autonomy",
        text=f"autonomy {level}",
        metadata={AUTONOMY_METADATA_KEY: level},
        created_at=now,
        provenance=ChunkProvenance(
            source=WriteSource.PERSONA_SELF,
            logical_id=AUTONOMY_LOGICAL_ID,
            version=1,
            written_at=now,
        ),
    )
