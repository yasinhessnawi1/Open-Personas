"""A confirm turn asks for a live worker before it promises background work (R9-353).

Two deterministic confirm branches in the loop tell the user that work is set up or under way:
the A4 contract confirm ("Done. I've set that up.") and the A5 initiative proposal confirm
("On it."). Both hand the work to the worker after the turn. With no live worker the work
would sit there while the user waits, so the host wires a ``background_work_gate``: it returns
the sentence to say instead, or ``None`` to go on. The loop asks it only on those branches, so
an ordinary turn costs no query, and a gate that raises lets the turn go on as before.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from _fakes import FakeStore, ScriptedBackend, ScriptedRound  # type: ignore[import-not-found]
from loguru import logger
from persona.backends import BackendConfig
from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation, ConversationMessage
from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector, SkillScanner
from persona.tools import Toolbox
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.task_origination import ContractDraft, RecognitionKind, RecognitionOutcome
from persona_runtime.tier import TierConfig, TierRegistry

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from persona.backends import StreamChunk
    from persona_runtime.agentic.events import RunEvent

pytestmark = pytest.mark.asyncio

_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]
_REFUSAL = "Background work can't run right now, so I couldn't start that."


class _OrdinaryRecognizer:
    async def recognize(self, message: str, *, language: str = "en") -> RecognitionOutcome:  # noqa: ARG002
        return RecognitionOutcome(kind=RecognitionKind.ORDINARY)


class _Gate:
    """Counts its calls and answers with ``answer`` (or raises ``error``)."""

    def __init__(self, answer: str | None = None, error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.calls = 0

    def __call__(self) -> str | None:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.answer


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


def _loop(
    backend: ScriptedBackend,
    *,
    gate: Callable[[], str | None] | None,
    pending_notice: str | None = None,
) -> ConversationLoop:
    registry = TierRegistry(
        {t: TierConfig(name=t, backend_config=_CFG) for t in ("frontier", "mid", "small")}
    )
    registry._cache = {"frontier": backend, "mid": backend, "small": backend}  # type: ignore[assignment]  # noqa: SLF001
    return ConversationLoop(
        persona=Persona(
            persona_id="astrid",
            identity=PersonaIdentity(name="Astrid", role="assistant", background="bg"),
        ),
        stores={k: FakeStore() for k in ("identity", "self_facts", "worldview", "episodic")},  # type: ignore[arg-type, misc]
        toolbox=Toolbox([], allow_list=None),
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
        standing_recognizer=_OrdinaryRecognizer(),  # type: ignore[arg-type]
        initiative_pending_provider=(lambda: pending_notice) if pending_notice else None,
        background_work_gate=gate,
    )


_DRAFT = ContractDraft(goal="track morning fares")


def _pending_proposal() -> Conversation:
    now = datetime.now(UTC)
    return Conversation(
        conversation_id="c1",
        persona_id="astrid",
        messages=[
            ConversationMessage(role="user", content="track fares every morning", created_at=now),
            ConversationMessage(
                role="assistant",
                content="When: every morning ...",
                created_at=now,
                metadata={"contract_proposal": _DRAFT.model_dump_json()},
            ),
        ],
    )


async def _turn(
    loop: ConversationLoop, conv: Conversation, message: str
) -> tuple[str, list[RunEvent]]:
    events: list[RunEvent] = []

    async def on_event(ev: RunEvent) -> None:
        events.append(ev)

    chunks: list[StreamChunk] = [c async for c in loop.turn(conv, message, on_event)]
    return "".join(c.delta or "" for c in chunks), events


# --- the A4 contract confirm ------------------------------------------------------------------


async def test_no_live_worker_means_no_task_and_the_user_is_told_plainly() -> None:
    backend = ScriptedBackend([ScriptedRound(text="never generated")])
    gate = _Gate(answer=_REFUSAL)
    conv = _pending_proposal()

    text, events = await _turn(_loop(backend, gate=gate), conv, "yes")

    assert [e for e in events if e.type == "task_originated"] == [], "nothing is handed over"
    assert text == _REFUSAL
    assert "set that up. I'll keep you posted" not in text
    assert gate.calls == 1
    assert backend.chat_stream_calls == 0, "a fixed reply, no model call (billed as before)"


async def test_the_refused_proposal_stays_pending_so_a_later_yes_sets_it_up() -> None:
    backend = ScriptedBackend([ScriptedRound(text="never generated")])
    conv = _pending_proposal()

    await _turn(_loop(backend, gate=_Gate(answer=_REFUSAL)), conv, "yes")
    last = conv.messages[-1]
    assert last.role == "assistant"
    assert last.content == _REFUSAL
    assert ContractDraft.model_validate_json(last.metadata["contract_proposal"]) == _DRAFT

    _text, events = await _turn(_loop(backend, gate=_Gate(answer=None)), conv, "yes")
    assert len([e for e in events if e.type == "task_originated"]) == 1


async def test_a_reply_that_is_not_a_yes_never_asks_the_gate() -> None:
    """Only a confirmation would queue work. Any other reply to a pending proposal is an
    ordinary turn: no query, and no refusal in place of the persona's answer."""
    backend = ScriptedBackend([ScriptedRound(text="No problem, I'll leave it.")])
    gate = _Gate(answer=_REFUSAL)

    text, events = await _turn(_loop(backend, gate=gate), _pending_proposal(), "no, leave it")

    assert gate.calls == 0
    assert _REFUSAL not in text
    assert [e for e in events if e.type == "task_originated"] == []


async def test_a_live_worker_confirms_as_before() -> None:
    backend = ScriptedBackend([ScriptedRound(text="never generated")])
    gate = _Gate(answer=None)

    text, events = await _turn(_loop(backend, gate=gate), _pending_proposal(), "yes")

    assert len([e for e in events if e.type == "task_originated"]) == 1
    assert "I've set that up" in text
    assert gate.calls == 1


async def test_a_gate_that_raises_confirms_as_before_and_warns(warnings: list[str]) -> None:
    backend = ScriptedBackend([ScriptedRound(text="never generated")])
    gate = _Gate(error=RuntimeError("database down"))

    text, events = await _turn(_loop(backend, gate=gate), _pending_proposal(), "yes")

    assert len([e for e in events if e.type == "task_originated"]) == 1
    assert "I've set that up" in text
    assert len([w for w in warnings if "background work gate" in w]) == 1


async def test_no_gate_wired_confirms_as_before() -> None:
    backend = ScriptedBackend([ScriptedRound(text="never generated")])
    text, events = await _turn(_loop(backend, gate=None), _pending_proposal(), "yes")
    assert len([e for e in events if e.type == "task_originated"]) == 1
    assert "I've set that up" in text


async def test_an_ordinary_turn_never_asks_the_gate() -> None:
    """The check runs only when a turn is about to hand work over, never on every turn."""
    backend = ScriptedBackend([ScriptedRound(text="hello there")])
    gate = _Gate(answer=_REFUSAL)
    conv = Conversation(conversation_id="c1", persona_id="astrid", messages=[])

    text, _events = await _turn(_loop(backend, gate=gate), conv, "how are you?")

    assert gate.calls == 0
    assert text == "hello there"


# --- the A5 initiative proposal confirm -------------------------------------------------------


async def test_no_live_worker_leaves_the_initiative_proposal_pending_and_says_so() -> None:
    backend = ScriptedBackend([ScriptedRound(text="never generated")])
    gate = _Gate(answer=_REFUSAL)
    conv = Conversation(conversation_id="c1", persona_id="astrid", messages=[])

    text, events = await _turn(_loop(backend, gate=gate, pending_notice="notice-1"), conv, "yes")

    assert [e for e in events if e.type == "initiative_verb"] == [], "the proposal stays pending"
    assert text == _REFUSAL
    assert gate.calls == 1


async def test_a_live_worker_confirms_the_initiative_proposal_as_before() -> None:
    backend = ScriptedBackend([ScriptedRound(text="never generated")])
    gate = _Gate(answer=None)
    conv = Conversation(conversation_id="c1", persona_id="astrid", messages=[])

    text, events = await _turn(_loop(backend, gate=gate, pending_notice="notice-1"), conv, "yes")

    verbs = [e for e in events if e.type == "initiative_verb"]
    assert len(verbs) == 1
    assert verbs[0].data["notice_id"] == "notice-1"
    assert text.startswith("On it.")


async def test_declining_an_initiative_proposal_never_asks_the_gate() -> None:
    """A no queues nothing, so it needs no worker."""
    backend = ScriptedBackend([ScriptedRound(text="never generated")])
    gate = _Gate(answer=_REFUSAL)
    conv = Conversation(conversation_id="c1", persona_id="astrid", messages=[])

    _text, events = await _turn(_loop(backend, gate=gate, pending_notice="notice-1"), conv, "no")

    assert len([e for e in events if e.type == "initiative_verb"]) == 1
    assert gate.calls == 0
