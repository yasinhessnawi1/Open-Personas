"""The ``voice turn ended`` line names the model that actually answered (R9-214).

Driven end to end: a REAL :class:`VoiceModelReplyProducer` inside a REAL
:class:`StreamingLoop`, over a REAL :class:`MultiModelChatBackend` whose primary
genuinely raises inside ``chat_stream``, so the chain's own classifier and ledger
decide who served. The assertion is on the log line itself, the thing an operator
reads, and the served pair is compared with equality.

Also pinned here: the billing meter is fed the same served pair the line names, round by
round (R9-221), and the producer's reply rule matches the chain's commit rule (R9-033).
"""

# Test doubles keep the loose signatures of the protocols they stand in for.
# ruff: noqa: ANN401, ARG001, ARG002
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from persona.backends import BackendConfig, StreamChunk, TokenUsage
from persona.backends.errors import ProviderError, RateLimitError
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.types import ToolCallDelta
from persona.history import ConversationHistoryManager
from persona.schema.chunks import PersonaChunk
from persona.schema.conversation import Conversation
from persona.schema.persona import Persona, PersonaIdentity, RoutingConfig
from persona.schema.tools import ToolCall, ToolResult
from persona.tools import Toolbox
from persona.tools.protocol import tool
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.tier import TierConfig, TierRegistry
from persona_voice.loop import streaming as streaming_mod
from persona_voice.loop.streaming import AudioChunk, HeardReply, StreamingLoop, Transcript
from persona_voice.model import VoiceModelReplyProducer, VoiceTurnContext
from persona_voice.model.origination_gate import VoiceOriginationDecision
from persona_voice.model.reply_producer import _is_reply_payload
from persona_voice.session.state_machine import SessionLifecycleEvent, SessionStateMachine

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from persona_voice.logging import VoiceLog

pytestmark = pytest.mark.asyncio

_ENDED = re.compile(
    r"voice turn ended outcome=(?P<outcome>\w+) tokens=\d+ first_audio_ms=(?:\d+|None) "
    r"total_ms=\d+ provider=(?P<provider>\S+) model=(?P<model>\S+)"
)

_SPEAK = "speak"
_HANG = "hang"
_FAIL = "fail"
_CRASH = "crash"
_RATE_LIMIT = "rate_limit"
#: A round that is ONLY a tool call, keyed by the tool it calls.
_TOOL_ARGS = {
    "web_search": '{"query": "rights"}',
    "code_execution": '{"code": "x"}',
    "generate_image": '{"prompt": "a castle"}',
}


class _Backend:
    """A streaming backend double that plays one scripted behaviour per call."""

    supports_native_tools = False
    supports_vision = False

    def __init__(self, provider: str, model: str, behaviours: list[str]) -> None:
        self.provider_name = provider
        self.model_name = model
        self._behaviours = behaviours
        self.stream_calls = 0

    async def chat_stream(self, messages: list[Any], **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        behaviour = self._behaviours[self.stream_calls]
        self.stream_calls += 1
        if behaviour == _FAIL:
            # A 400 with a status is SURFACE for the chain: it ends the turn, never falls back.
            raise ProviderError("scripted 400", context={"status_code": "400"})
        if behaviour == _CRASH:
            # Not a domain error: the loop treats it as a bug, before any reply was produced.
            raise RuntimeError("scripted bug")
        if behaviour == _RATE_LIMIT:
            raise RateLimitError("scripted 429", context={"provider": self.provider_name})
        if behaviour in _TOOL_ARGS:
            yield StreamChunk(
                delta="",
                tool_call_delta=ToolCallDelta(
                    call_id="c1", name_delta=behaviour, arguments_delta=_TOOL_ARGS[behaviour]
                ),
            )
        else:
            yield StreamChunk(delta=f"Hi from {self.model_name}. ")
        if behaviour == _HANG:
            await asyncio.sleep(3600)
        yield StreamChunk(
            delta="",
            is_final=True,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


class _SilentHangBackend(_Backend):
    """Never produces a reply chunk at all: the stall BEFORE any payload."""

    async def chat_stream(self, messages: list[Any], **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        self.stream_calls += 1
        await asyncio.sleep(3600)
        yield StreamChunk(delta="")  # pragma: no cover - never reached


class _RateLimitedPrimary(_Backend):
    """A primary whose stream raises a 429 before its first chunk, as a real one does."""

    async def chat_stream(self, messages: list[Any], **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        self.stream_calls += 1
        raise RateLimitError("scripted 429", context={"provider": self.provider_name})
        yield StreamChunk(delta="")  # pragma: no cover - makes this an async generator


@tool(name="web_search", description="Search the web.")
async def _web_search(query: str) -> ToolResult:
    return ToolResult(tool_name="web_search", content=f"results for {query}")


@tool(name="code_execution", description="Run code.")
async def _code_execution(code: str) -> ToolResult:
    msg = "a deferred tool must never run on the live voice path"
    raise RuntimeError(msg)


@tool(name="generate_image", description="Generate an image.")
async def _generate_image(prompt: str) -> ToolResult:
    msg = "an async-artifact tool must never run inline on the live voice path"
    raise RuntimeError(msg)


class _Store:
    def query(self, persona_id: str, query: str, top_k: int, **filters: Any) -> list[PersonaChunk]:
        return []

    def get_all(
        self,
        persona_id: str,
        *,
        include_superseded: bool = False,
        include_embeddings: bool = True,  # noqa: ARG002 - R9-208, a fake holds no vectors
    ) -> list[PersonaChunk]:
        return [
            PersonaChunk(id="id-1", text="I am Astrid.", metadata={}, created_at=datetime.now(UTC))
        ]

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        return []


class _TakeoverGate:
    """An origination gate that owns every turn: it speaks, so no model is called."""

    async def on_user_turn(self, transcript: str) -> VoiceOriginationDecision:
        return VoiceOriginationDecision(spoken="Setting that up in the background.")


class _TTS:
    """Records what it is asked to say. Call number ``hang_on_call`` never pulls any text.

    That call models a TTS whose connect hangs before it reads the text stream
    (Cartesia's ``await manager.__aenter__()``), so the model's stream is never pulled.
    """

    def __init__(self, *, hang_on_call: int | None = None) -> None:
        self.text: list[str] = []
        self.first = asyncio.Event()
        self.calls = 0
        self._hang_on_call = hang_on_call

    async def synthesize(self, text_stream: Any) -> AsyncIterator[AudioChunk]:
        self.calls += 1
        if self.calls == self._hang_on_call:
            await asyncio.sleep(3600)
        async for token in text_stream:
            self.text.append(token)
            self.first.set()
            yield AudioChunk(
                data=b"\x00\x00", sample_rate=24_000, num_channels=1, samples_per_channel=1
            )

    async def cancel(self) -> None: ...


class _EndedLines:
    """Stands in for the loop's logger and keeps every ``voice turn ended`` line."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.warnings: list[str] = []

    def info(self, template: str, **kw: object) -> None:
        if template.startswith("voice turn ended"):
            self.lines.append(template.format(**kw))

    def warning(self, template: str, **kw: object) -> None:
        self.warnings.append(template.format(**kw))

    def __getattr__(self, _name: str) -> object:
        return lambda *_a, **_kw: None


def _producer(
    backend: object,
    *,
    gate: object | None = None,
    toolbox: Toolbox | None = None,
    async_artifact_listener: Callable[[ToolCall], None] | None = None,
) -> VoiceModelReplyProducer:
    persona = Persona(
        persona_id="astrid",
        identity=PersonaIdentity(name="Astrid", role="assistant", background="b"),
        routing=RoutingConfig(tier_for_generation="frontier"),
    )
    cfg = BackendConfig(provider="anthropic", model="unused", api_key=None)  # type: ignore[arg-type]
    registry = TierRegistry(
        {
            "frontier": TierConfig(
                name="frontier",
                backend_config=cfg,
                preconstructed_backend=backend,  # type: ignore[arg-type]
            )
        }
    )
    kinds = ("identity", "self_facts", "worldview", "episodic")
    return VoiceModelReplyProducer(
        VoiceTurnContext(
            persona=persona,
            stores={kind: _Store() for kind in kinds},  # type: ignore[misc]
            conversation=Conversation(conversation_id="c1", persona_id="astrid", messages=[]),
            prompt_builder=PromptBuilder(),
            router=Router(),
            tier_registry=registry,
            history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
            origination_gate=gate,  # type: ignore[arg-type]
            toolbox=toolbox,
        ),
        async_artifact_listener=async_artifact_listener,
    )


def _session() -> SessionStateMachine:
    return SessionStateMachine(
        session_id="s1",
        user_id="u1",
        persona_id="astrid",
        conversation_id="c1",
        rls_engine=MagicMock(),
    )


def _loop(
    model: object,
    tts: _TTS,
    *,
    first_audio_timeout_s: float = 30.0,
    session: SessionStateMachine | None = None,
    reply_listener: object | None = None,
    voice_log_writer: object | None = None,
) -> StreamingLoop:
    room = MagicMock()
    room.set_inbound_handler = MagicMock()
    room.publish_outbound = AsyncMock(return_value=MagicMock())
    room.capture_outbound_frame = AsyncMock(return_value=None)
    room.clear_outbound = MagicMock(return_value=None)
    return StreamingLoop(
        voice_room=room,
        session=session or _session(),
        model=model,  # type: ignore[arg-type]
        tts=tts,
        first_audio_timeout_s=first_audio_timeout_s,
        turn_transcript_listener=reply_listener,  # type: ignore[arg-type]
        voice_log_writer=voice_log_writer,  # type: ignore[arg-type]
    )


def _turn(text: str = "what are my rights?") -> Transcript:
    return Transcript(is_final=True, text=text, confidence=1.0)


def _ended(lines: _EndedLines) -> tuple[str, str, str]:
    """The last turn-ended line as ``(outcome, provider, model)``; its shape must match."""
    assert lines.lines, "no turn-ended line was logged"
    match = _ENDED.fullmatch(lines.lines[-1])
    assert match is not None, lines.lines[-1]
    return match["outcome"], match["provider"], match["model"]


@pytest.fixture
def ended(monkeypatch: pytest.MonkeyPatch) -> _EndedLines:
    lines = _EndedLines()
    monkeypatch.setattr(streaming_mod, "_LOG", lines)
    return lines


async def test_a_turn_a_fallback_answered_names_the_fallback_not_the_primary(
    ended: _EndedLines,
) -> None:
    primary = _RateLimitedPrimary("nvidia", "primary-model", [])
    fallback = _Backend("anthropic", "fallback-model", [_SPEAK])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    tts = _TTS()

    await _loop(_producer(chain), tts).invoke_model_for_turn(_turn())

    # The primary was genuinely tried and the chain still names it by contract, which
    # is exactly the value the line must NOT carry.
    assert primary.stream_calls == 1
    assert (chain.provider_name, chain.model_name) == ("nvidia", "primary-model")
    assert "".join(tts.text) == "Hi from fallback-model. "
    assert _ended(ended) == ("completed", "anthropic", "fallback-model")


async def test_a_turn_the_primary_answered_names_the_primary(ended: _EndedLines) -> None:
    primary = _Backend("nvidia", "primary-model", [_SPEAK])
    fallback = _Backend("anthropic", "fallback-model", [])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )

    await _loop(_producer(chain), _TTS()).invoke_model_for_turn(_turn())

    assert fallback.stream_calls == 0
    assert _ended(ended) == ("completed", "nvidia", "primary-model")


async def test_a_turn_that_fails_before_any_reply_logs_none_not_the_previous_model(
    ended: _EndedLines,
) -> None:
    backend = _Backend("nvidia", "primary-model", [_SPEAK, _FAIL])
    producer = _producer(backend)
    loop = _loop(producer, _TTS())

    await loop.invoke_model_for_turn(_turn())
    assert _ended(ended) == ("completed", "nvidia", "primary-model")

    await loop.invoke_model_for_turn(_turn("and what else?"))
    assert backend.stream_calls == 2
    assert _ended(ended) == ("provider_error", "<none>", "<none>")


async def test_a_turn_that_stalls_before_any_reply_logs_none(ended: _EndedLines) -> None:
    backend = _SilentHangBackend("nvidia", "primary-model", [])

    await _loop(_producer(backend), _TTS(), first_audio_timeout_s=0.5).invoke_model_for_turn(
        _turn()
    )

    assert _ended(ended) == ("stalled", "<none>", "<none>")


async def test_a_turn_that_crashes_before_any_reply_logs_none(ended: _EndedLines) -> None:
    backend = _Backend("nvidia", "primary-model", [_CRASH])

    await _loop(_producer(backend), _TTS()).invoke_model_for_turn(_turn())

    assert backend.stream_calls == 1
    assert _ended(ended) == ("bug", "<none>", "<none>")


async def test_an_origination_takeover_turn_logs_none(ended: _EndedLines) -> None:
    backend = _Backend("nvidia", "primary-model", [_SPEAK])
    tts = _TTS()

    await _loop(_producer(backend, gate=_TakeoverGate()), tts).invoke_model_for_turn(
        _turn("remind me every morning to stretch")
    )

    assert backend.stream_calls == 0
    assert "".join(tts.text) == "Setting that up in the background."
    assert _ended(ended) == ("completed", "<none>", "<none>")


async def test_a_safety_bypass_turn_logs_none(ended: _EndedLines) -> None:
    backend = _Backend("nvidia", "primary-model", [_SPEAK])

    await _loop(_producer(backend), _TTS()).invoke_model_for_turn(
        _turn("i want to kill myself tonight")
    )

    assert backend.stream_calls == 0
    assert _ended(ended) == ("completed", "<none>", "<none>")


async def test_a_barged_in_turn_still_names_the_model_that_was_speaking(
    ended: _EndedLines,
) -> None:
    # The usage chunk never arrives on a cut-short turn, so this only passes when the
    # pair is recorded at the first reply chunk.
    backend = _Backend("nvidia", "primary-model", [_HANG])
    tts = _TTS()
    task = asyncio.create_task(_loop(_producer(backend), tts).invoke_model_for_turn(_turn()))
    await asyncio.wait_for(tts.first.wait(), timeout=30.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _ended(ended) == ("cancelled", "nvidia", "primary-model")


async def test_a_producer_without_the_seam_logs_unattributed(ended: _EndedLines) -> None:
    async def _bare(_t: Transcript) -> AsyncIterator[str]:
        async def _gen() -> AsyncIterator[str]:
            yield "Hi"

        return _gen()

    await _loop(_bare, _TTS()).invoke_model_for_turn(_turn())

    assert _ended(ended) == ("completed", "<unattributed>", "<unattributed>")


async def test_a_turn_whose_stream_is_never_pulled_logs_none_not_the_last_model(
    ended: _EndedLines,
) -> None:
    # Turn 2's TTS hangs on connect before it reads any text, so the producer's
    # generator body never runs. Only a reset in ``__call__`` clears turn 1's fallback.
    primary = _Backend("nvidia", "primary-model", [_RATE_LIMIT])
    fallback = _Backend("anthropic", "fallback-model", [_SPEAK])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    producer = _producer(chain)

    await _loop(producer, _TTS()).invoke_model_for_turn(_turn())
    assert _ended(ended) == ("completed", "anthropic", "fallback-model")

    # A second loop over the SAME producer carries the short stall deadline, so turn 1
    # is never raced against it; the state under test lives on the producer. Its TTS
    # hangs on call 1 (the turn) and speaks call 2 (the spoken fallback line).
    await _loop(producer, _TTS(hang_on_call=1), first_audio_timeout_s=0.5).invoke_model_for_turn(
        _turn("and what else?")
    )

    assert (primary.stream_calls, fallback.stream_calls) == (1, 1)  # turn 2 reached no model
    assert _ended(ended) == ("stalled", "<none>", "<none>")


async def test_a_tool_turn_names_the_last_round_that_spoke(ended: _EndedLines) -> None:
    # Round 1 is ONLY a tool call and the primary serves it. The follow-up round's
    # primary attempt is rate limited and the fallback speaks, so the line names the
    # fallback: the same last-round attribution the text loop's TurnLog uses.
    primary = _Backend("nvidia", "primary-model", ["web_search", _RATE_LIMIT])
    fallback = _Backend("anthropic", "fallback-model", [_SPEAK])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    toolbox = Toolbox([_web_search], allow_list=None)  # type: ignore[list-item]
    tts = _TTS()

    await _loop(_producer(chain, toolbox=toolbox), tts).invoke_model_for_turn(_turn())

    assert (primary.stream_calls, fallback.stream_calls) == (2, 1)
    assert tts.text[-1] == "Hi from fallback-model. "
    assert _ended(ended) == ("completed", "anthropic", "fallback-model")


@pytest.mark.parametrize(
    ("tool_name", "tool_fn", "with_lane"),
    [
        pytest.param("code_execution", _code_execution, False, id="deferred"),
        pytest.param("generate_image", _generate_image, True, id="async_artifact"),
    ],
)
async def test_a_turn_whose_only_round_is_a_tool_call_names_that_model(
    ended: _EndedLines, tool_name: str, tool_fn: object, with_lane: bool
) -> None:
    # The model's only output is a tool call; everything heard is a narrator line. The
    # model still answered the turn, so the line must name it, never ``<none>``.
    backend = _Backend("nvidia", "primary-model", [tool_name])
    toolbox = Toolbox([tool_fn], allow_list=None)  # type: ignore[list-item]
    submitted: list[ToolCall] = []
    producer = _producer(
        backend,
        toolbox=toolbox,
        async_artifact_listener=submitted.append if with_lane else None,
    )
    tts = _TTS()

    await _loop(producer, tts).invoke_model_for_turn(_turn())

    assert backend.stream_calls == 1
    assert tts.text, "the narrator line was not spoken"
    assert "Hi from" not in "".join(tts.text)
    assert [call.name for call in submitted] == ([tool_name] if with_lane else [])
    assert _ended(ended) == ("completed", "nvidia", "primary-model")


class _MeterFeed:
    """Records what the producer feeds the per-turn billing meter."""

    def __init__(self) -> None:
        self.llm: list[tuple[str, str]] = []

    def note_tts_chars(self, count: int) -> None: ...

    def note_llm_usage(
        self,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float | None,
        provider: str,
        model: str,
        failed_tries: tuple[object, ...] = (),
    ) -> None:
        self.llm.append((provider, model))


@pytest.mark.parametrize(
    ("primary_behaviour", "fallback_calls", "served"),
    [
        pytest.param(_RATE_LIMIT, 1, ("anthropic", "fallback-model"), id="fallback_turn"),
        pytest.param(_SPEAK, 0, ("nvidia", "primary-model"), id="primary_turn"),
    ],
)
async def test_the_meter_is_fed_the_model_that_served_the_turn(
    ended: _EndedLines, primary_behaviour: str, fallback_calls: int, served: tuple[str, str]
) -> None:
    # R9-221, owner ruling 2026-09-26: a voice turn a fallback answered is billed at the
    # SERVED model, the M2 rule (D-M2-2) text already bills by. Until that ruling this
    # test pinned the primary on purpose; the meter and the turn-ended line now agree.
    primary = _Backend("nvidia", "primary-model", [primary_behaviour])
    fallback = _Backend("anthropic", "fallback-model", [_SPEAK])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    producer = _producer(chain)
    meter = _MeterFeed()
    producer.set_turn_meter(meter)  # type: ignore[arg-type]

    await _loop(producer, _TTS()).invoke_model_for_turn(_turn())

    assert (primary.stream_calls, fallback.stream_calls) == (1, fallback_calls)
    assert meter.llm == [served]
    assert _ended(ended) == ("completed", *served)


async def test_each_round_of_a_tool_turn_is_fed_to_the_meter_as_the_model_that_served_it(
    ended: _EndedLines,
) -> None:
    # The primary serves the tool-call round; the follow-up's primary attempt is rate
    # limited and the fallback speaks. Each round's usage reaches the meter under the
    # model that produced it, so the pair is resolved per round, never once per turn.
    primary = _Backend("nvidia", "primary-model", ["web_search", _RATE_LIMIT])
    fallback = _Backend("anthropic", "fallback-model", [_SPEAK])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    producer = _producer(chain, toolbox=Toolbox([_web_search], allow_list=None))  # type: ignore[list-item]
    meter = _MeterFeed()
    producer.set_turn_meter(meter)  # type: ignore[arg-type]

    await _loop(producer, _TTS()).invoke_model_for_turn(_turn())

    assert (primary.stream_calls, fallback.stream_calls) == (2, 1)
    assert meter.llm == [("nvidia", "primary-model"), ("anthropic", "fallback-model")]
    assert _ended(ended) == ("completed", "anthropic", "fallback-model")


@pytest.mark.parametrize(
    ("chunk", "is_payload"),
    [
        pytest.param(StreamChunk(delta="Hi"), True, id="text"),
        pytest.param(StreamChunk(delta=" \n\t"), False, id="whitespace"),
        pytest.param(StreamChunk(delta=""), False, id="empty"),
        pytest.param(
            StreamChunk(
                delta="",
                tool_call_delta=ToolCallDelta(
                    call_id="c1", name_delta="web_search", arguments_delta="{}"
                ),
            ),
            True,
            id="tool_call_delta",
        ),
        pytest.param(
            StreamChunk(
                delta="",
                is_final=True,
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            ),
            False,
            id="usage_only_final",
        ),
        pytest.param(StreamChunk(delta="", reasoning="thinking it over"), False, id="reasoning"),
    ],
)
async def test_the_reply_rule_matches_the_chains_commit_rule(
    chunk: StreamChunk, is_payload: bool
) -> None:
    # R9-033: the chain commits to a backend on its first payload chunk, and R9-214
    # reads the served model at the first reply chunk. The chain's rule is private to
    # core, so voice keeps its own copy; this pins the two copies to one behaviour.
    assert MultiModelChatBackend._chunk_has_payload(chunk) is is_payload
    assert _is_reply_payload(chunk) is is_payload


class _RaisingReporter:
    """A producer that speaks, but whose ``served_model()`` read raises."""

    async def __call__(self, final_transcript: Transcript) -> AsyncIterator[str]:
        async def _gen() -> AsyncIterator[str]:
            yield "Hi"

        return _gen()

    def served_model(self) -> tuple[str, str] | None:
        msg = "a broken reporter"
        raise RuntimeError(msg)


class _HeardReplies:
    def __init__(self) -> None:
        self.replies: list[HeardReply] = []

    async def on_reply_heard(self, reply: HeardReply) -> None:
        self.replies.append(reply)


class _VoiceLogRows:
    def __init__(self) -> None:
        self.rows: list[VoiceLog] = []

    async def write(self, log: VoiceLog) -> None:
        self.rows.append(log)


async def test_a_reporter_that_raises_is_logged_unattributed_and_the_turn_still_closes(
    ended: _EndedLines,
) -> None:
    session = _session()
    notified: list[SessionLifecycleEvent] = []
    real_notify = session.notify

    async def _spy(event: SessionLifecycleEvent) -> None:
        notified.append(event)
        await real_notify(event)

    session.notify = _spy  # type: ignore[method-assign]
    heard, rows = _HeardReplies(), _VoiceLogRows()

    await _loop(
        _RaisingReporter(), _TTS(), session=session, reply_listener=heard, voice_log_writer=rows
    ).invoke_model_for_turn(_turn())

    assert _ended(ended) == ("completed", "<unattributed>", "<unattributed>")
    assert any("served-model read failed" in warning for warning in ended.warnings)
    # Everything after the log line in the ``finally`` still ran.
    assert notified[-1] is SessionLifecycleEvent.AGENT_STOPPED_SPEAKING
    assert [reply.text for reply in heard.replies] == ["Hi"]
    assert len(rows.rows) == 1


class _GatedBackend(_Backend):
    """Speaks only once ``gate`` is set: holds a call between commit points."""

    def __init__(
        self, provider: str, model: str, behaviours: list[str], gate: asyncio.Event
    ) -> None:
        super().__init__(provider, model, behaviours)
        self._gate = gate

    async def chat_stream(self, messages: list[Any], **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        await self._gate.wait()
        async for chunk in super().chat_stream(messages):
            yield chunk


class _EmptyThenRateLimited(_Backend):
    """An empty completion that still reports usage (a billed try), on every call."""

    async def chat_stream(self, messages: list[Any], **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        self.stream_calls += 1
        yield StreamChunk(
            delta="",
            is_final=True,
            usage=TokenUsage(prompt_tokens=700, completion_tokens=0, total_tokens=700),
        )


class _UnrecoveredFeed(_MeterFeed):
    def __init__(self) -> None:
        super().__init__()
        self.failed_tries: list[tuple[object, ...]] = []

    def note_llm_usage(self, *, failed_tries: tuple[object, ...] = (), **kw: Any) -> None:
        super().note_llm_usage(**kw)
        self.failed_tries.append(failed_tries)


async def test_a_concurrent_call_on_the_shared_chain_does_not_rename_the_billed_round(
    ended: _EndedLines,
) -> None:
    """R9-223: call B runs start to end on the primary while call A's fallback is held.

    The chain is one object shared by every call on the tier. B's call used to reset the
    ledger A was then read from at its first reply chunk, so A was billed at the primary.
    """
    gate = asyncio.Event()
    primary = _Backend("nvidia", "primary-model", [_RATE_LIMIT, _SPEAK])
    fallback = _GatedBackend("anthropic", "fallback-model", [_SPEAK], gate)
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    producer_a, producer_b = _producer(chain), _producer(chain)
    meter_a, meter_b = _MeterFeed(), _MeterFeed()
    producer_a.set_turn_meter(meter_a)  # type: ignore[arg-type]
    producer_b.set_turn_meter(meter_b)  # type: ignore[arg-type]

    turn_a = asyncio.create_task(_loop(producer_a, _TTS()).invoke_model_for_turn(_turn()))
    while primary.stream_calls < 1:  # A's primary has failed; A waits on the fallback
        await asyncio.sleep(0)
    await _loop(producer_b, _TTS()).invoke_model_for_turn(_turn("and B?"))
    gate.set()
    await turn_a

    assert meter_a.llm == [("anthropic", "fallback-model")]
    assert meter_b.llm == [("nvidia", "primary-model")]
    assert ended.lines[-1].endswith("provider=anthropic model=fallback-model")


async def test_a_cut_turn_read_after_the_next_turn_started_names_its_own_model() -> None:
    """R9-223 (second race): the next turn's start no longer clears the previous turn's model.

    A cut turn whose unwinding outlives the 2 s watchdog has its ``finally`` read the
    served model after the next turn's ``__call__``. The model now rides the turn's own
    stream object, so that read names the cut turn's model.
    """
    primary = _Backend("nvidia", "primary-model", [_RATE_LIMIT, _SPEAK])
    fallback = _Backend("anthropic", "fallback-model", [_HANG])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    producer = _producer(chain)

    turn_1 = await producer(_turn())
    assert await anext(turn_1) == "Hi from fallback-model. "
    turn_2 = await producer(_turn("and then?"))  # the next turn starts; turn 1 still unwinding

    assert turn_1.served_model() == ("anthropic", "fallback-model")  # type: ignore[attr-defined]
    assert turn_2.served_model() is None  # type: ignore[attr-defined]
    await turn_1.aclose()  # type: ignore[attr-defined]
    await turn_2.aclose()  # type: ignore[attr-defined]


async def test_the_turn_ended_line_reads_the_turns_own_stream_first(ended: _EndedLines) -> None:
    """The loop prefers the stream object's own served model over the producer's field."""

    class _Stream:
        def __init__(self) -> None:
            self._sent = False

        def __aiter__(self) -> _Stream:
            return self

        async def __anext__(self) -> str:
            if self._sent:
                raise StopAsyncIteration
            self._sent = True
            return "Hi"

        def served_model(self) -> tuple[str, str] | None:
            return ("anthropic", "this-turn")

    class _Producer:
        async def __call__(self, _t: Transcript) -> _Stream:
            return _Stream()

        def served_model(self) -> tuple[str, str] | None:
            return ("nvidia", "the-next-turn")

    await _loop(_Producer(), _TTS()).invoke_model_for_turn(_turn())

    assert _ended(ended) == ("completed", "anthropic", "this-turn")


async def test_a_failed_try_that_cost_tokens_reaches_the_meter(
    ended: _EndedLines,
) -> None:
    """The empty completion's tokens are carried to the meter, to be charged (D-ORCH-11-18-s)."""
    primary = _EmptyThenRateLimited("nvidia", "primary-model", [])
    fallback = _Backend("anthropic", "fallback-model", [_SPEAK])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    producer = _producer(chain)
    meter = _UnrecoveredFeed()
    producer.set_turn_meter(meter)  # type: ignore[arg-type]

    await _loop(producer, _TTS()).invoke_model_for_turn(_turn())

    assert meter.llm == [("anthropic", "fallback-model")]
    (wasted,) = meter.failed_tries[0]
    assert (wasted.model, wasted.error_class, wasted.usage.prompt_tokens) == (  # type: ignore[attr-defined]
        "primary-model",
        "EmptyCompletionError",
        700,
    )


class _UsageFirstBackend(_Backend):
    """Sends its usage before its reply, so the chain holds it back until commit."""

    async def chat_stream(self, messages: list[Any], **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        self.stream_calls += 1
        yield StreamChunk(
            delta="", usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        )
        yield StreamChunk(delta=f"Hi from {self.model_name}. ", is_final=True)


async def test_a_held_back_usage_chunk_is_billed_at_the_fallback_that_released_it(
    ended: _EndedLines,
) -> None:
    """The usage chunk reaches the producer BEFORE the payload that committed the chain.

    It is the chunk the meter prices from, so it must carry the fallback's identity even
    though the chain held it back and released it at commit; unstamped, the round would be
    billed at the chain's own (primary) names.
    """
    primary = _Backend("nvidia", "primary-model", [_RATE_LIMIT])
    fallback = _UsageFirstBackend("anthropic", "fallback-model", [])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    producer = _producer(chain)
    meter = _MeterFeed()
    producer.set_turn_meter(meter)  # type: ignore[arg-type]

    await _loop(producer, _TTS()).invoke_model_for_turn(_turn())

    assert meter.llm == [("anthropic", "fallback-model")]
    assert _ended(ended) == ("completed", "anthropic", "fallback-model")


class _CaptureLedger:
    """A ``LedgerPort`` double recording every idempotent per-turn capture."""

    def __init__(self) -> None:
        self.captures: list[dict[str, object]] = []

    def capture_up_to_idempotent(self, **kw: object) -> tuple[int, int]:
        self.captures.append(kw)
        amount = kw["amount"]
        assert isinstance(amount, int)
        return amount, 10_000


class _Disposable:
    def dispose(self) -> None: ...


async def test_a_turn_whose_follow_up_fails_bills_its_first_round_and_leaks_nothing(
    ended: _EndedLines,
) -> None:
    """A tool turn's round 2 raises AllModelsFailedError: the turn never answers.

    The streaming loop's ``finally`` still hands the heard reply to the recorder, which
    commits and bills the turn, so round 1's usage is billed on THAT turn (key ``:1``)
    and the next turn is billed only its own round (key ``:2``), never the failed
    turn's leftovers. Sonnet's static rate: 10 in, 5 out = 0.0105 cents a round.
    """
    from persona.billing import BillingConfig
    from persona_voice.billing import VoiceTurnBillingMeter
    from persona_voice.model.memory import VoiceTurnRecorder
    from persona_voice.turn_taking.bridge import HeardWordsBridge

    primary = _Backend("anthropic", "claude-sonnet-4-6", ["web_search", _RATE_LIMIT, _SPEAK])
    fallback = _Backend("anthropic", "claude-haiku-4-5", [_RATE_LIMIT])
    chain = MultiModelChatBackend(
        [primary, fallback], tier_name="frontier", max_retries_per_backend=0
    )
    producer = _producer(chain, toolbox=Toolbox([_web_search], allow_list=None))  # type: ignore[list-item]
    ledger = _CaptureLedger()
    meter = VoiceTurnBillingMeter(
        ledger=ledger,  # type: ignore[arg-type]
        billing_config=BillingConfig(),
        engine_factory=_Disposable,  # type: ignore[arg-type]
        user_id="owner-1",
        call_id="call1",
        stt_provider="no-priced-stt",
        stt_model="none",
        tts_provider="no-priced-tts",
        tts_model="none",
        streamed_seconds_reader=lambda: 0.0,
    )
    producer.set_turn_meter(meter)
    recorder = VoiceTurnRecorder(producer._ctx, billing_meter=meter)  # noqa: SLF001
    producer._turn_recorder = recorder  # noqa: SLF001
    loop = _loop(producer, _TTS(), reply_listener=HeardWordsBridge(recorder))

    await loop.invoke_model_for_turn(_turn())
    assert _ended(ended)[0] == "provider_error"
    await loop.invoke_model_for_turn(_turn("and now?"))

    assert [c["billing_key"] for c in ledger.captures] == ["voice:call1:1", "voice:call1:2"]
    assert [c["cost_cents"] for c in ledger.captures] == [
        pytest.approx(0.0105),
        pytest.approx(0.0105),
    ]
