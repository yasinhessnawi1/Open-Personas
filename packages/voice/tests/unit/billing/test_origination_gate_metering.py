"""The voice origination gate's model calls are priced with their turn (R9-317, D-OWNER-12-08-b).

On a call with delegation on, a turn whose words fire the gate's cue net runs a small-tier
model call: the standing-intent recognizer's judge on a fresh turn, or the amendment
interpreter on the turn after a spoken proposal. Before R9-317 their usage reached nobody,
so a paid caller was never charged for them.

The gate's backend now reports each call's usage to the session's turn meter, the path the
voice compaction already uses (R9-299). The call is priced at the model that served it and
folded into the charge of the turn it ran in, with no minimum of its own. A free plan's gate
runs on the free registry, whose calls report a zero actual, so it pays nothing extra.
"""

# ruff: noqa: ANN401, ARG002 - doubles with intentionally loose signatures.

from __future__ import annotations

import ast
import inspect
import json
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from persona.backends import BackendConfig, StreamChunk
from persona.backends.types import BackendAttempt, ChatResponse, ServedCall, TokenUsage
from persona.billing import BillingConfig
from persona.history import ConversationHistoryManager
from persona.schema.chunks import PersonaChunk
from persona.schema.conversation import Conversation
from persona.schema.persona import Persona, PersonaIdentity, RoutingConfig
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.side_calls import side_call_scope
from persona_runtime.tier import TierConfig, TierRegistry
from persona_voice.agent import runner as runner_module
from persona_voice.billing import VoiceTurnBillingMeter
from persona_voice.config import VoiceConfig
from persona_voice.loop.streaming import Transcript
from persona_voice.model import (
    VoiceModelReplyProducer,
    VoiceTurnContext,
    make_small_tier_summariser,
)
from persona_voice.model.origination_gate import VoiceOriginationGate
from persona_voice.model.side_call_usage import UsageReportingBackend

#: One gate call's OpenRouter actual: 0.002 USD is 0.2 cents.
_GATE_COST_USD = 0.002
#: The reply round a fall-through turn generates: 0.003 USD is 0.3 cents.
_REPLY_COST_USD = 0.003

_STANDING = json.dumps(
    {
        "verdict": "standing",
        "goal": "read me the top news headlines",
        "scope": "the top five headlines from major outlets",
        "acceptance_criteria": ["five headlines read out"],
        "schedule": {"kind": "recurring", "human_terms": "every morning at 8", "cron": "0 8 * * *"},
    }
)
_AMBIGUOUS = json.dumps({"verdict": "ambiguous"})
_NO_AMENDMENT = json.dumps({"amends": False})

#: A turn the cue net admits (a clock cue), so the recognizer's judge runs.
_CUED = "remind me every morning at 8 to read the news"
#: A turn no cue fires on: the recognizer returns ordinary with no model call.
_UNCUED = "how was your weekend"


class _Small:
    """The small tier's backend: each call answers the next scripted reply, with usage."""

    provider_name = "openrouter"
    supports_native_tools = False
    supports_vision = False

    def __init__(
        self,
        replies: list[str],
        *,
        model: str = "vendor/small",
        cost_usd: float | None = _GATE_COST_USD,
        served: ServedCall | None = None,
    ) -> None:
        self.model_name = model
        self._replies = list(replies)
        self._cost_usd = cost_usd
        self._served = served
        self.calls = 0

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:
        self.calls += 1
        content = self._replies.pop(0) if self._replies else "a summary"
        return ChatResponse(
            content=content,
            tool_calls=[],
            usage=TokenUsage(
                prompt_tokens=300, completion_tokens=40, total_tokens=340, cost_usd=self._cost_usd
            ),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=1.0,
            served=self._served,
        )


class _Registry:
    def __init__(self, backend: _Small) -> None:
        self._backend = backend

    def get(self, tier: str) -> _Small:
        assert tier == "small"
        return self._backend


class _FakeEngine:
    def dispose(self) -> None:
        return None


class _RecordingLedger:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def capture_up_to_idempotent(self, **kw: object) -> tuple[int, int]:
        self.calls.append(kw)
        amount = kw["amount"]
        assert isinstance(amount, int)
        return amount, 100

    @property
    def charges(self) -> list[tuple[object, object, object]]:
        """What each charge billed: its key, its priced cents and its credits."""
        return [(c["billing_key"], c["cost_cents"], c["amount"]) for c in self.calls]


class _Listener:
    def __init__(self) -> None:
        self.rounds: list[dict[str, Any]] = []

    def note_llm_usage(self, **kw: Any) -> None:
        self.rounds.append(kw)


def _meter(ledger: _RecordingLedger) -> VoiceTurnBillingMeter:
    return VoiceTurnBillingMeter(
        ledger=ledger,  # type: ignore[arg-type]
        billing_config=BillingConfig(),
        engine_factory=_FakeEngine,  # type: ignore[arg-type]
        user_id="owner-1",
        call_id="call1",
        stt_provider="gladia",
        stt_model="solaria-1",
        tts_provider="elevenlabs",
        tts_model="eleven_flash_v2_5",
        streamed_seconds_reader=lambda: 0.0,
        floor=1,
    )


def _persona() -> Persona:
    return Persona(
        persona_id="astrid",
        identity=PersonaIdentity(name="Astrid", role="assistant", background="x", constraints=[]),
    )


def _config(*, delegation: bool = True) -> VoiceConfig:
    return VoiceConfig().model_copy(update={"delegation_enabled": delegation})


#: The runner's two composition helpers, under test as the runner calls them.
_gate_backend_for = runner_module._origination_gate_backend  # noqa: SLF001
_build_gate = runner_module._build_origination_gate  # noqa: SLF001


def _registry(small: _Small) -> TierRegistry:
    return cast("TierRegistry", _Registry(small))


def _gate_and_backend(small: _Small) -> tuple[VoiceOriginationGate, UsageReportingBackend]:
    """The gate exactly as the runner composes it, over ``small`` as the small tier."""
    backend = _gate_backend_for(_config(), _registry(small))
    assert backend is not None
    gate = _build_gate(_config(), _persona(), backend, timezone="Europe/Oslo")
    assert gate is not None
    return gate, backend


def _note_reply_round(meter: VoiceTurnBillingMeter) -> None:
    """The fall-through turn's own reply round, as the producer reports it."""
    meter.note_llm_usage(
        prompt_tokens=900,
        completion_tokens=60,
        cost_usd=_REPLY_COST_USD,
        provider="openrouter",
        model="vendor/mid",
    )


# ------------------------------------------------------------------ the recognizer


@pytest.mark.asyncio
async def test_a_recognizer_call_is_priced_with_its_turn() -> None:
    small = _Small([_AMBIGUOUS])
    gate, backend = _gate_and_backend(small)
    ledger = _RecordingLedger()
    meter = _meter(ledger)
    backend.set_usage_listener(meter)

    decision = await gate.on_user_turn(_CUED)
    await meter.bill_turn(1)

    assert small.calls == 1
    assert decision.owns_turn  # the one clarifying question, spoken
    (charge,) = ledger.calls
    assert charge["billing_key"] == "voice:call1:1"
    assert charge["cost_cents"] == pytest.approx(0.2)  # the judge's own actual
    assert charge["amount"] == 1  # the turn's existing floor, nothing of the call's own


@pytest.mark.asyncio
async def test_a_recognizer_call_on_a_fall_through_turn_adds_to_the_reply() -> None:
    """NOW_WORK falls through to an ordinary reply: the turn pays the reply plus the judge."""
    small = _Small([json.dumps({"verdict": "now_work"})])
    gate, backend = _gate_and_backend(small)
    ledger = _RecordingLedger()
    meter = _meter(ledger)
    backend.set_usage_listener(meter)

    decision = await gate.on_user_turn(_CUED)
    _note_reply_round(meter)
    await meter.bill_turn(1)

    assert not decision.owns_turn
    (charge,) = ledger.calls
    assert charge["cost_cents"] == pytest.approx(0.5)  # 0.3 reply + 0.2 judge


# ------------------------------------------------------------------ the amendment interpreter


@pytest.mark.asyncio
async def test_an_amendment_call_is_priced_with_its_turn() -> None:
    small = _Small([_STANDING, _NO_AMENDMENT])
    gate, backend = _gate_and_backend(small)
    ledger = _RecordingLedger()
    meter = _meter(ledger)
    backend.set_usage_listener(meter)

    proposal = await gate.on_user_turn(_CUED)
    assert proposal.owns_turn  # the spoken echo
    gate.note_spoken_turn_committed(truncated=False)  # heard in full: armed
    await meter.bill_turn(1)

    lapsed = await gate.on_user_turn("actually the weather is lovely today")
    _note_reply_round(meter)
    await meter.bill_turn(2)

    assert small.calls == 2  # the judge on turn 1, the interpreter on turn 2
    assert not lapsed.owns_turn
    first, second = ledger.calls
    assert first["cost_cents"] == pytest.approx(0.2)  # the judge alone
    assert second["billing_key"] == "voice:call1:2"
    assert second["cost_cents"] == pytest.approx(0.5)  # 0.3 reply + 0.2 interpreter


# ------------------------------------------------------------------ unchanged turns


@pytest.mark.asyncio
async def test_a_turn_no_cue_fires_on_is_priced_as_before() -> None:
    small = _Small([_STANDING])
    gate, backend = _gate_and_backend(small)
    with_gate = _RecordingLedger()
    meter = _meter(with_gate)
    backend.set_usage_listener(meter)
    without_gate = _RecordingLedger()
    baseline = _meter(without_gate)

    decision = await gate.on_user_turn(_UNCUED)
    _note_reply_round(meter)
    await meter.bill_turn(1)
    _note_reply_round(baseline)
    await baseline.bill_turn(1)

    assert small.calls == 0
    assert not decision.owns_turn
    assert with_gate.charges == without_gate.charges


@pytest.mark.asyncio
async def test_a_free_plan_gate_call_adds_nothing() -> None:
    """The free registry's routes report a zero actual, so the call adds zero cents."""
    small = _Small(
        [_AMBIGUOUS, json.dumps({"verdict": "now_work"})],
        model="vendor/small:free",
        cost_usd=0.0,
    )
    gate, backend = _gate_and_backend(small)
    ledger = _RecordingLedger()
    meter = _meter(ledger)
    backend.set_usage_listener(meter)
    baseline_ledger = _RecordingLedger()
    baseline = _meter(baseline_ledger)

    # A gate-owned turn with nothing else priced: no charge at all.
    await gate.on_user_turn(_CUED)
    await meter.bill_turn(1)
    assert ledger.calls == []

    # A fall-through turn: exactly what the reply alone costs.
    await gate.on_user_turn(_CUED)
    _note_reply_round(meter)
    await meter.bill_turn(2)
    _note_reply_round(baseline)
    await baseline.bill_turn(2)
    assert small.calls == 2
    assert ledger.charges == baseline_ledger.charges


# ------------------------------------------------------------------ no double count


@pytest.mark.asyncio
async def test_the_shared_small_backend_is_not_counted_twice() -> None:
    """The compaction summary and the gate share the small tier's backend object.

    Only calls made through the gate's wrapper are reported by it; the summary reports
    its own. One of each is two rounds on the meter, never three or four.
    """
    small = _Small([_AMBIGUOUS])
    gate, backend = _gate_and_backend(small)
    listener = _Listener()
    backend.set_usage_listener(listener)
    summariser = make_small_tier_summariser(_Registry(small))  # type: ignore[arg-type]
    summariser.set_usage_listener(listener)

    await gate.on_user_turn(_CUED)
    await summariser([])

    assert small.calls == 2
    assert len(listener.rounds) == 2


@pytest.mark.asyncio
async def test_a_gate_call_inside_a_side_call_scope_is_reported_once() -> None:
    """The chat side-call scope (PR #72) never sees the voice gate's calls.

    The wrapper reports to the voice meter only, so a scope that happened to be open
    around the call (none is on the voice path) records nothing to price a second time.
    """
    small = _Small([_AMBIGUOUS])
    gate, backend = _gate_and_backend(small)
    listener = _Listener()
    backend.set_usage_listener(listener)

    with side_call_scope() as scope:
        await gate.on_user_turn(_CUED)

    assert scope.rounds == ()
    assert len(listener.rounds) == 1


# ------------------------------------------------------------------ the wrapper itself


@pytest.mark.asyncio
async def test_the_wrapper_reports_at_the_model_that_served_the_call() -> None:
    attempt = BackendAttempt(
        index=0,
        provider="openrouter",
        model="vendor/primary",
        error_class="ProviderError",
        elapsed_ms=5.0,
        usage=TokenUsage(prompt_tokens=10, completion_tokens=2, total_tokens=12),
    )
    served = ServedCall(provider="openrouter", model="vendor/fallback", attempts=(attempt,))
    small = _Small(["ok"], served=served)
    backend = UsageReportingBackend(small)  # type: ignore[arg-type]
    listener = _Listener()
    backend.set_usage_listener(listener)

    response = await backend.chat([])

    assert response.content == "ok"
    (round_,) = listener.rounds
    assert round_["provider"] == "openrouter"
    assert round_["model"] == "vendor/fallback"
    assert round_["prompt_tokens"] == 300
    assert round_["completion_tokens"] == 40
    assert round_["cost_usd"] == pytest.approx(_GATE_COST_USD)
    assert round_["failed_tries"] == (attempt,)


@pytest.mark.asyncio
async def test_the_wrapper_without_a_listener_still_answers() -> None:
    small = _Small(["ok"])
    backend = UsageReportingBackend(small)  # type: ignore[arg-type]

    assert (await backend.chat([])).content == "ok"
    assert backend.provider_name == "openrouter"
    assert backend.model_name == "vendor/small"
    assert backend.supports_native_tools is False
    assert backend.supports_vision is False


@pytest.mark.asyncio
async def test_the_wrapper_reports_a_streamed_call_once() -> None:
    class _Streaming(_Small):
        async def chat_stream(self, messages: Any, **_kwargs: Any) -> Any:
            yield StreamChunk(delta="hi")
            yield StreamChunk(
                delta="",
                is_final=True,
                usage=TokenUsage(
                    prompt_tokens=5, completion_tokens=1, total_tokens=6, cost_usd=0.001
                ),
            )

    backend = UsageReportingBackend(_Streaming([]))
    listener = _Listener()
    backend.set_usage_listener(listener)

    deltas = [chunk.delta async for chunk in backend.chat_stream([])]

    assert deltas == ["hi", ""]
    (round_,) = listener.rounds
    assert round_["prompt_tokens"] == 5


# ------------------------------------------------------------------ the composition root


def test_a_call_without_delegation_has_no_gate_backend() -> None:
    small = _Small([])
    off = _config(delegation=False)

    assert _gate_backend_for(off, _registry(small)) is None
    assert _build_gate(off, _persona(), None, timezone="Europe/Oslo") is None
    assert small.calls == 0


def test_the_runner_binds_the_gate_backend_to_the_turn_meter() -> None:
    """The session's gate backend reports to the same meter the producer and recorder use."""
    tree = ast.parse(inspect.getsource(runner_module.build_agent_session))
    bound = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "set_usage_listener"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "gate_backend"
        and [a.id for a in node.args if isinstance(a, ast.Name)] == ["turn_billing_meter"]
    ]
    assert len(bound) == 1


# ------------------------------------------------------------------ through the reply producer


class _Store:
    def write(self, persona_id: str, chunks: list[PersonaChunk], **kwargs: Any) -> None:
        return None

    def query(self, persona_id: str, query: str, top_k: int, **filters: Any) -> list[PersonaChunk]:
        return []

    def get_all(
        self,
        persona_id: str,
        *,
        include_superseded: bool = False,
        include_embeddings: bool = True,  # noqa: ARG002 - R9-208, a fake holds no vectors
    ) -> list[PersonaChunk]:
        return []

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        return []


#: What the persona says on a synthetic turn: the delegation hand-back's own narration.
_HANDBACK_REPLY = "Your daily check-in now runs at 9 tomorrow."
#: A synthetic hand-back prompt whose words fire the standing cue ("daily", "at 9").
_HANDBACK_PROMPT = (
    "A task the user asked for by voice just finished in the background. Here is what was "
    'actually done: "Done: I moved your daily check-in to 9 tomorrow." In one short, natural '
    "sentence, let them know."
)


class _Narrator:
    """The generation tier: speaks the narration and reports no model usage of its own."""

    provider_name = "anthropic"
    model_name = "m"
    supports_native_tools = False
    supports_vision = False

    def __init__(self) -> None:
        self.calls = 0

    async def chat_stream(self, messages: Any, **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        self.calls += 1
        yield StreamChunk(delta=_HANDBACK_REPLY)
        yield StreamChunk(delta="", is_final=True)


def _producer(
    gate: VoiceOriginationGate | None,
    meter: VoiceTurnBillingMeter,
    narrator: _Narrator | None = None,
) -> VoiceModelReplyProducer:
    cfg = BackendConfig(provider="anthropic", model="m", api_key=None)
    registry = TierRegistry({"frontier": TierConfig(name="frontier", backend_config=cfg)})
    if narrator is not None:
        registry._cache = {"frontier": narrator}  # type: ignore[dict-item]  # noqa: SLF001
    persona = _persona().model_copy(
        update={"routing": RoutingConfig(tier_for_generation="frontier")}
    )
    ctx = VoiceTurnContext(
        persona=persona,
        stores={k: _Store() for k in ("identity", "self_facts", "worldview", "episodic")},  # type: ignore[misc]
        conversation=Conversation(conversation_id="c1", persona_id="astrid", messages=[]),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        origination_gate=gate,
    )
    producer = VoiceModelReplyProducer(ctx)
    producer.set_turn_meter(meter)
    return producer


async def _speak(producer: VoiceModelReplyProducer, text: str, *, synthetic: bool = False) -> str:
    stream = await producer(
        Transcript(is_final=True, text=text, confidence=1.0, synthetic=synthetic)
    )
    return "".join([token async for token in stream])


@pytest.mark.asyncio
async def test_a_gate_owned_turn_through_the_producer_is_charged_for_the_call() -> None:
    small = _Small([_STANDING])
    gate, backend = _gate_and_backend(small)
    ledger = _RecordingLedger()
    meter = _meter(ledger)
    backend.set_usage_listener(meter)
    producer = _producer(gate, meter)

    spoken = await _speak(producer, _CUED)
    await meter.bill_turn(1)

    assert spoken  # the gate's echo
    assert small.calls == 1
    (charge,) = ledger.calls
    assert charge["cost_cents"] == pytest.approx(0.2)


# ------------------------------------------------------------------ synthetic turns (review M-1)


@pytest.mark.asyncio
async def test_a_synthetic_cued_turn_makes_no_gate_call_and_speaks_its_narration() -> None:
    """The hand-back narration fires the standing cue, but it is not the caller speaking.

    The gate is not consulted: no paid call, nothing added to the turn's charge (it is
    exactly the charge of the same turn with no gate, the narration's own speech), and
    the persona speaks the hand-back instead of echoing a new task proposal built from
    its own narration.
    """
    small = _Small([_STANDING])
    gate, backend = _gate_and_backend(small)
    ledger = _RecordingLedger()
    meter = _meter(ledger)
    backend.set_usage_listener(meter)
    narrator = _Narrator()
    producer = _producer(gate, meter, narrator)

    spoken = await _speak(producer, _HANDBACK_PROMPT, synthetic=True)
    gate.note_spoken_turn_committed(truncated=False)
    await meter.bill_turn(1)

    baseline_ledger = _RecordingLedger()
    baseline = _meter(baseline_ledger)
    await _speak(_producer(None, baseline, _Narrator()), _HANDBACK_PROMPT, synthetic=True)
    await baseline.bill_turn(1)

    assert small.calls == 0
    assert narrator.calls == 1
    assert spoken == _HANDBACK_REPLY
    assert ledger.charges == baseline_ledger.charges


@pytest.mark.asyncio
async def test_a_real_turn_after_a_synthetic_one_still_runs_the_gate() -> None:
    small = _Small([_AMBIGUOUS])
    gate, backend = _gate_and_backend(small)
    ledger = _RecordingLedger()
    meter = _meter(ledger)
    backend.set_usage_listener(meter)
    producer = _producer(gate, meter, _Narrator())

    await _speak(producer, _HANDBACK_PROMPT, synthetic=True)
    await meter.bill_turn(1)
    asked = await _speak(producer, _CUED)
    await meter.bill_turn(2)

    baseline_ledger = _RecordingLedger()
    baseline = _meter(baseline_ledger)
    await _speak(_producer(None, baseline, _Narrator()), _HANDBACK_PROMPT, synthetic=True)
    await baseline.bill_turn(1)

    assert small.calls == 1
    assert asked  # the one clarifying question
    narration, question = ledger.charges
    assert [narration] == baseline_ledger.charges  # the narration turn: nothing added
    assert question[0] == "voice:call1:2"
    assert question[1] == pytest.approx(0.2)  # the judge's call, on the caller's turn


@pytest.mark.asyncio
async def test_a_synthetic_turn_lapses_an_armed_proposal_without_a_model_call() -> None:
    """A narration spoken after the echo means the caller's next words answer it, not the echo.

    Before the skip, the narration went through the gate's pending branch (an amendment
    call that lapsed the proposal). The skip keeps the lapse and drops the call, so a later
    "yes" never confirms a proposal the narration came between.
    """
    small = _Small([_STANDING])
    gate, backend = _gate_and_backend(small)
    meter = _meter(_RecordingLedger())
    backend.set_usage_listener(meter)
    delegated: list[object] = []
    producer = _producer(gate, meter, _Narrator())
    producer._delegation_listener = delegated.append  # noqa: SLF001

    await _speak(producer, _CUED)  # the spoken echo
    gate.note_spoken_turn_committed(truncated=False)  # heard in full: armed
    await _speak(producer, _HANDBACK_PROMPT, synthetic=True)
    gate.note_spoken_turn_committed(truncated=False)
    reply = await _speak(producer, "yes")

    assert small.calls == 1  # the judge only: no amendment call on the narration
    assert delegated == []
    assert reply == _HANDBACK_REPLY  # an ordinary reply, not the delegating line


# ------------------------------------------------------------------ one listener per wrapper


@pytest.mark.asyncio
async def test_two_wrappers_over_one_backend_report_to_their_own_listeners() -> None:
    """Two calls share the small tier's backend object; each call's meter hears only its own."""
    small = _Small([_AMBIGUOUS, _AMBIGUOUS])
    registry = _registry(small)
    first = _gate_backend_for(_config(), registry)
    second = _gate_backend_for(_config(), registry)
    assert first is not None
    assert second is not None
    first_gate = _build_gate(_config(), _persona(), first, timezone="Europe/Oslo")
    second_gate = _build_gate(_config(), _persona(), second, timezone="Europe/Oslo")
    assert first_gate is not None
    assert second_gate is not None
    first_listener, second_listener = _Listener(), _Listener()
    first.set_usage_listener(first_listener)
    second.set_usage_listener(second_listener)

    await first_gate.on_user_turn(_CUED)

    assert small.calls == 1
    assert len(first_listener.rounds) == 1
    assert second_listener.rounds == []

    await second_gate.on_user_turn(_CUED)

    assert len(first_listener.rounds) == 1
    assert len(second_listener.rounds) == 1
