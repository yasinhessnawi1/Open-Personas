"""What a chat turn with a side call is charged (R9-317, D-OWNER-12-08-b).

End to end from the model call to the ledger: a REAL :class:`ConversationLoop` whose
initiative dial-verb interpreter is the REAL :class:`ModelInitiativeVerbInterpreter`
over a model wrapped in the REAL :class:`UsageCollectingBackend` (as the runtime factory
composes it), driven by the REAL chat-turn worker, which computes the charge.

The rule is the chat worker's one formula, unchanged: ``max(floor, ceil(cost))`` with
``cost`` the turn's priced rounds, now including its side calls. So:

* a turn the gate answers, whose call costs less than the floor, pays the floor, as it
  did before (when it had no recorded cost and paid the flat floor);
* one whose call costs more pays that call, rounded up;
* a turn that falls through pays its answer and its side call together, one ceil;
* a free owner's turn (free models, nothing priced above zero) pays the floor, as before.

The only doubles are the models (scripted) and the credits ledger (recording).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends import BackendConfig
from persona.backends.types import ChatResponse, TokenUsage
from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation
from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector, SkillScanner
from persona.tools import Toolbox
from persona_api.background.chat_turn_worker import ChatTurnRegistry
from persona_api.services.llm_usage_collector import UsageCollectingBackend
from persona_runtime.initiative.verbs import ModelInitiativeVerbInterpreter
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.tier import TierConfig, TierRegistry

# Reuse the runtime loop-test fakes (the established cross-suite harness-reuse pattern).
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "runtime" / "tests"))
from _fakes import (  # type: ignore[import-not-found]  # noqa: E402
    FakeStore,
    ScriptedBackend,
    ScriptedRound,
)

if TYPE_CHECKING:
    from persona.backends.protocol import ChatBackend

_DUMMY_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]
_DIAL_MESSAGE = "you can act on your own for small things"
_ORDINARY_MESSAGE = "what is the capital of Norway?"


class _VerbModel:
    """The dial-verb model: answers ``verb`` (JSON) with the given usage."""

    supports_native_tools = False
    supports_vision = False

    def __init__(
        self,
        verb: str | None,
        *,
        prompt: int,
        completion: int,
        provider: str = "anthropic",
        model: str = "claude-haiku-4-5",
        cost_usd: float | None = None,
    ) -> None:
        self.provider_name = provider
        self.model_name = model
        self._verb = verb
        self._usage = TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            cost_usd=cost_usd,
        )
        self.calls = 0

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:  # noqa: ANN401, ARG002
        self.calls += 1
        content = '{"verb": null}' if self._verb is None else f'{{"verb": "{self._verb}"}}'
        return ChatResponse(
            content=content,
            tool_calls=[],
            usage=self._usage,
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=1.0,
        )


def _loop(verbs: _VerbModel, answer: ScriptedBackend) -> ConversationLoop:
    registry = TierRegistry(
        {t: TierConfig(name=t, backend_config=_DUMMY_CFG) for t in ("frontier", "mid", "small")}
    )
    registry._cache = {"frontier": answer, "mid": answer, "small": answer}  # type: ignore[assignment]  # noqa: SLF001
    metered: ChatBackend = UsageCollectingBackend(verbs)  # type: ignore[arg-type]
    return ConversationLoop(
        persona=Persona(
            persona_id="astrid",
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
        initiative_verb_interpreter=ModelInitiativeVerbInterpreter(
            metered, max_output_tokens=64, timeout_seconds=5.0
        ),
    )


def _answer(
    *,
    provider: str = "anthropic",
    model: str = "claude-sonnet-4-6",
    cost_usd: float | None = None,
) -> ScriptedBackend:
    """The answer: 1000 in, 100 out, which is 0.45 cents at ``claude-sonnet-4-6``."""
    usage = TokenUsage(
        prompt_tokens=1000, completion_tokens=100, total_tokens=1100, cost_usd=cost_usd
    )
    return ScriptedBackend(
        [ScriptedRound(text="Oslo.", usage=usage)], provider_name=provider, model_name=model
    )


class _RecordingSink:
    def checkpoint(self, **kwargs: object) -> None:  # noqa: ARG002
        return None

    def finalize(self, **kwargs: object) -> None:  # noqa: ARG002
        return None


class _RecordingCredits:
    def __init__(self) -> None:
        self.deducts: list[tuple[int, str, float | None]] = []

    def deduct(
        self,
        *,
        rls_engine: object,  # noqa: ARG002
        user_id: str,  # noqa: ARG002
        amount: int,
        reason: str,
        cost_cents: float | None = None,
        cost_basis: str | None = None,  # noqa: ARG002
    ) -> int:
        self.deducts.append((amount, reason, cost_cents))
        return 100


async def _charge(loop: ConversationLoop, message: str) -> tuple[int, str, float | None]:
    ledger = _RecordingCredits()
    registry = ChatTurnRegistry(
        sink=_RecordingSink(),  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
        credits_policy=ledger,  # type: ignore[arg-type]
        credits_per_turn=1,
        proportional_credits=True,
    )
    handle = registry.start(
        conversation_id="c1",
        owner_id="u1",
        assistant_message_id="m1",
        loop=loop,
        conversation=Conversation(conversation_id="c1", persona_id="astrid", messages=[]),
        user_message=message,
    )
    assert handle.task is not None
    await handle.task
    [deduct] = ledger.deducts
    return deduct


@pytest.mark.asyncio
async def test_a_gate_answered_turn_whose_call_costs_under_the_floor_pays_the_floor() -> None:
    # 1000 in, 200 out at claude-haiku-4-5 (0.10 / 0.50 per 1k): 0.20 cents.
    verbs = _VerbModel("dial_act", prompt=1000, completion=200)

    amount, reason, cost_cents = await _charge(_loop(verbs, _answer()), _DIAL_MESSAGE)

    assert verbs.calls == 1
    assert amount == 1  # max(1, ceil(0.20)): what this turn paid before R9-317
    assert reason == "chat_turn:estimate_static"
    assert cost_cents == pytest.approx(0.20)


@pytest.mark.asyncio
async def test_a_gate_answered_turn_whose_call_costs_over_the_floor_pays_the_call() -> None:
    # 10000 in, 3000 out at claude-haiku-4-5: 1.00 + 1.50 = 2.50 cents.
    verbs = _VerbModel("dial_act", prompt=10_000, completion=3_000)

    amount, _reason, cost_cents = await _charge(_loop(verbs, _answer()), _DIAL_MESSAGE)

    assert amount == 3  # ceil(2.50)
    assert cost_cents == pytest.approx(2.50)


@pytest.mark.asyncio
async def test_a_turn_that_falls_through_pays_its_answer_and_its_call_together() -> None:
    verbs = _VerbModel(None, prompt=10_000, completion=3_000)  # no verb: ordinary chat

    amount, _reason, cost_cents = await _charge(_loop(verbs, _answer()), _DIAL_MESSAGE)

    assert verbs.calls == 1
    assert cost_cents == pytest.approx(2.95)  # 0.45 answer + 2.50 call
    assert amount == 3  # one ceil over both; before R9-317 this turn paid 1


@pytest.mark.asyncio
async def test_a_turn_with_no_side_call_pays_as_before() -> None:
    verbs = _VerbModel(None, prompt=10_000, completion=3_000)

    amount, _reason, cost_cents = await _charge(_loop(verbs, _answer()), _ORDINARY_MESSAGE)

    assert verbs.calls == 0  # no dial cue, no model call
    assert cost_cents == pytest.approx(0.45)
    assert amount == 1


@pytest.mark.asyncio
async def test_a_free_owners_turn_pays_the_floor_as_before() -> None:
    """A free owner's side calls run on free models (the plan registry serves only
    ``:free`` models to them), which OpenRouter bills at 0: nothing is added."""
    verbs = _VerbModel(
        None,
        prompt=10_000,
        completion=3_000,
        provider="openrouter",
        model="vendor/side:free",
        cost_usd=0.0,
    )
    answer = _answer(provider="openrouter", model="vendor/answer:free", cost_usd=0.0)

    amount, reason, cost_cents = await _charge(_loop(verbs, answer), _DIAL_MESSAGE)

    assert verbs.calls == 1
    assert cost_cents == pytest.approx(0.0)
    assert amount == 1
    assert reason == "chat_turn:actual_openrouter"
