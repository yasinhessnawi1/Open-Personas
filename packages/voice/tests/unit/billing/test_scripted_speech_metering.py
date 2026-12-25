"""Every line the voice producer speaks is charged with its turn on a paid plan (R9-343).

The producer speaks two kinds of text: the model's own reply, and lines it writes itself
(the safety completion, the origination gate's echo and confirm lines, the schedule-claim
correction, the async-artifact line, the deferral acknowledgement, the tool preamble and
the overflow line). Only the model's text reached the turn meter's ``note_tts_chars``, so
the speech for every scripted line was free by omission.

The ruling (D-OWNER-12-08-b, ASK-52): charge those characters on paid plans, folded into
the charge the turn already makes, with no new minimum. Free plans pay exactly what they
paid before, so a scripted line on a free plan is never noted. The model's own reply is
noted on every plan, as it always was, and exactly once.
"""

# ruff: noqa: ANN401, ARG001, ARG002 - doubles with intentionally loose signatures.

from __future__ import annotations

import ast
import asyncio
import inspect
import textwrap
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from persona.backends import BackendConfig, StreamChunk, TokenUsage
from persona.backends.types import ToolCallDelta
from persona.history import ConversationHistoryManager
from persona.schema.chunks import PersonaChunk
from persona.schema.conversation import Conversation
from persona.schema.persona import Persona, PersonaIdentity, RoutingConfig
from persona.schema.tools import ToolResult
from persona.tools import Toolbox
from persona.tools.protocol import tool
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.safety_intercept import safe_completion
from persona_runtime.schedule_claim import render_schedule_correction
from persona_runtime.tier import TierConfig, TierRegistry
from persona_voice.loop.streaming import Transcript
from persona_voice.model import VoiceModelReplyProducer, VoiceTurnContext
from persona_voice.model.origination_gate import VoiceOriginationDecision
from persona_voice.model.reply_producer import _Speech
from persona_voice.model.tools import VoiceToolNarrator

_NARRATOR = VoiceToolNarrator()
_REPLY = "You have strong rights."
_CRISIS = "i want to kill myself tonight"
_ECHO = "Here's what I'll do: read you the headlines every morning at 8. Shall I set that up?"
_DELEGATING = "Setting that up in the background now."
_CLAIM = "I've scheduled that every morning for you."


class _Store:
    def __init__(self, text: str) -> None:
        self._chunks = [PersonaChunk(id="c", text=text, metadata={}, created_at=datetime.now(UTC))]

    def write(self, persona_id: str, chunks: list[PersonaChunk], **kwargs: Any) -> None:
        return None

    def query(self, persona_id: str, query: str, top_k: int, **filters: Any) -> list[PersonaChunk]:
        return list(self._chunks)

    def get_all(
        self,
        persona_id: str,
        *,
        include_superseded: bool = False,
        include_embeddings: bool = True,  # noqa: ARG002 - R9-208, a fake holds no vectors
    ) -> list[PersonaChunk]:
        return list(self._chunks)

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        return list(self._chunks)

    def delete(self, persona_id: str) -> None:
        return None


class _Rounds:
    """A streaming backend serving one scripted chunk list per model round."""

    provider_name = "anthropic"
    model_name = "test-model"
    supports_native_tools = True
    supports_vision = False

    def __init__(self, *rounds: list[StreamChunk]) -> None:
        self._rounds = list(rounds)
        self.calls = 0

    async def chat_stream(self, messages: Any, **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        chunks = self._rounds[self.calls]
        self.calls += 1
        for chunk in chunks:
            yield chunk


class _Gate:
    """An origination gate that owns (or passes on) every turn with one scripted decision."""

    def __init__(self, decision: VoiceOriginationDecision) -> None:
        self._decision = decision

    async def on_user_turn(self, transcript: str) -> VoiceOriginationDecision:
        return self._decision

    def note_spoken_turn_committed(self, *, truncated: bool) -> None:
        return None

    def note_synthetic_turn(self) -> None:
        return None


class _Meter:
    """Records every feed the producer makes to the turn meter."""

    def __init__(self) -> None:
        self.notes: list[int] = []

    @property
    def chars(self) -> int:
        return sum(self.notes)

    def note_tts_chars(self, count: int) -> None:
        self.notes.append(count)

    def note_llm_usage(self, **_kwargs: Any) -> None:
        return None


def _final() -> StreamChunk:
    return StreamChunk(
        delta="",
        is_final=True,
        usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


def _text(delta: str) -> list[StreamChunk]:
    return [StreamChunk(delta=delta), _final()]


def _tool_round(name: str, args: str) -> list[StreamChunk]:
    delta = ToolCallDelta(call_id="c1", name_delta=name, arguments_delta=args)
    return [StreamChunk(delta="", tool_call_delta=delta), _final()]


@tool(name="web_search", description="Search the web.")
async def _web_search(query: str) -> ToolResult:
    return ToolResult(tool_name="web_search", content=f"results for {query}")


@tool(name="web_search", description="A slow search.")
async def _slow_web_search(query: str) -> ToolResult:
    await asyncio.sleep(1.0)
    return ToolResult(tool_name="web_search", content="late")


@tool(name="code_execution", description="Run code.")
async def _code_execution(code: str) -> ToolResult:
    msg = "a deferred tool never runs on the live path"
    raise RuntimeError(msg)


@tool(name="generate_image", description="Generate an image.")
async def _generate_image(prompt: str) -> ToolResult:
    msg = "an async artifact never runs inline"
    raise RuntimeError(msg)


def _context(
    backend: _Rounds, *, toolbox: Toolbox | None = None, gate: _Gate | None = None
) -> VoiceTurnContext:
    cfg = BackendConfig(provider="anthropic", model="test-model", api_key=None)  # type: ignore[arg-type]
    registry = TierRegistry({"frontier": TierConfig(name="frontier", backend_config=cfg)})
    registry._cache = {"frontier": backend}  # type: ignore[assignment,dict-item]  # noqa: SLF001
    persona = Persona(
        persona_id="astrid",
        identity=PersonaIdentity(name="Astrid", role="assistant", background="Helps."),
        routing=RoutingConfig(tier_for_generation="frontier"),
    )
    stores = {
        kind: _Store(f"{kind} memory")
        for kind in ("identity", "self_facts", "worldview", "episodic")
    }
    return VoiceTurnContext(
        persona=persona,
        stores=stores,  # type: ignore[arg-type]
        conversation=Conversation(conversation_id="call-1", persona_id="astrid", messages=[]),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        toolbox=toolbox,
        origination_gate=gate,  # type: ignore[arg-type]
    )


class _Case:
    """One kind of scripted line: how to provoke it, and the text it speaks."""

    def __init__(
        self,
        *,
        build: Callable[[], VoiceTurnContext],
        said: str,
        line: str,
        model_text: str = "",
        **producer_kwargs: Any,
    ) -> None:
        self.build = build
        self.said = said
        self.line = line
        self.model_text = model_text
        self.producer_kwargs = producer_kwargs


def _cases() -> dict[str, _Case]:
    """Every scripted line kind the board lists (R9-343), each provoked for real."""
    return {
        "safety completion": _Case(
            build=lambda: _context(_Rounds(_text("MODEL_MUST_NOT_SPEAK"))),
            said=_CRISIS,
            line=safe_completion(None).voice_text,
        ),
        "gate echo": _Case(
            build=lambda: _context(
                _Rounds(_text("unused")), gate=_Gate(VoiceOriginationDecision(spoken=_ECHO))
            ),
            said="remind me every morning at 8 to read the news",
            line=_ECHO,
        ),
        "gate delegating line": _Case(
            build=lambda: _context(
                _Rounds(_text("unused")),
                gate=_Gate(
                    VoiceOriginationDecision(spoken=_DELEGATING, verbatim_ask="read me the news")
                ),
            ),
            said="yes",
            line=_DELEGATING,
            delegation_listener=lambda _intent: None,
        ),
        "schedule-claim correction": _Case(
            build=lambda: _context(_Rounds(_text(_CLAIM))),
            said="can you check the news every morning",
            line=f"\n\n{render_schedule_correction()}",
            model_text=_CLAIM,
        ),
        "async-artifact line": _Case(
            build=lambda: _context(
                _Rounds(_tool_round("generate_image", '{"prompt": "a castle"}')),
                toolbox=Toolbox([_generate_image], allow_list=None),  # type: ignore[list-item]
            ),
            said="draw me a castle",
            line=_NARRATOR.async_artifact_line,
            async_artifact_listener=lambda _call: None,
        ),
        "deferral acknowledgement": _Case(
            build=lambda: _context(
                _Rounds(_tool_round("code_execution", '{"code": "x"}')),
                toolbox=Toolbox([_code_execution], allow_list=None),  # type: ignore[list-item]
            ),
            said="run this for me",
            line=_NARRATOR.deferral_line,
        ),
        "tool preamble": _Case(
            build=lambda: _context(
                _Rounds(_tool_round("web_search", '{"query": "rights"}'), _text(_REPLY)),
                toolbox=Toolbox([_web_search], allow_list=None),  # type: ignore[list-item]
            ),
            said="what are my rights?",
            line=_NARRATOR.preamble(index=0),
            model_text=_REPLY,
        ),
        "overflow line": _Case(
            build=lambda: _context(
                _Rounds(_tool_round("web_search", '{"query": "x"}')),
                toolbox=Toolbox([_slow_web_search], allow_list=None),  # type: ignore[list-item]
            ),
            said="look something up",
            # The preamble is spoken first, then the bound is hit.
            line=_NARRATOR.preamble(index=0) + _NARRATOR.overflow_line,
            tool_timeout_s=0.01,
        ),
    }


_CASE_NAMES = list(_cases())


async def _speak(case: _Case, *, paid: bool) -> tuple[str, _Meter]:
    meter = _Meter()
    producer = VoiceModelReplyProducer(case.build(), **case.producer_kwargs)
    producer.set_turn_meter(meter, bill_scripted_speech=paid)  # type: ignore[arg-type]
    stream = await producer(Transcript(is_final=True, text=case.said, confidence=1.0))
    spoken = "".join([piece async for piece in stream])
    return spoken, meter


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _CASE_NAMES)
async def test_a_scripted_line_reaches_the_meter_on_a_paid_plan(kind: str) -> None:
    case = _cases()[kind]
    spoken, meter = await _speak(case, paid=True)
    assert case.line in spoken  # the line really was spoken this turn
    # Every spoken character, the scripted line's and the model's, reaches the meter.
    assert meter.chars == len(case.line) + len(case.model_text) == len(spoken)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _CASE_NAMES)
async def test_a_free_plan_is_never_charged_for_a_scripted_line(kind: str) -> None:
    case = _cases()[kind]
    spoken, meter = await _speak(case, paid=False)
    assert case.line in spoken
    # Exactly what a free plan paid before R9-343: the model's own words, nothing else.
    assert meter.chars == len(case.model_text)


@pytest.mark.asyncio
@pytest.mark.parametrize("paid", [True, False])
async def test_a_normal_reply_is_noted_once_on_every_plan(paid: bool) -> None:
    case = _Case(
        build=lambda: _context(
            _Rounds([StreamChunk(delta="Hel"), StreamChunk(delta="lo."), _final()])
        ),
        said="hello",
        line="",
        model_text="Hello.",
    )
    spoken, meter = await _speak(case, paid=paid)
    assert spoken == "Hello."
    # One note per spoken piece, never repeated: the reply is not double-counted.
    assert meter.notes == [3, 3]


@pytest.mark.asyncio
async def test_the_constructor_default_never_charges_a_scripted_line() -> None:
    """A meter wired without a plan decision fails safe: scripted lines stay free."""
    case = _cases()["deferral acknowledgement"]
    meter = _Meter()
    producer = VoiceModelReplyProducer(case.build(), turn_meter=meter)  # type: ignore[arg-type]
    stream = await producer(Transcript(is_final=True, text=case.said, confidence=1.0))
    assert case.line in "".join([piece async for piece in stream])
    assert meter.chars == 0


@pytest.mark.asyncio
async def test_a_cut_turn_still_counts_the_line_already_handed_to_speech() -> None:
    """A barge-in after a scripted line was yielded still bills that line (it went to TTS)."""
    case = _cases()["tool preamble"]
    meter = _Meter()
    producer = VoiceModelReplyProducer(case.build(), **case.producer_kwargs)
    producer.set_turn_meter(meter, bill_scripted_speech=True)  # type: ignore[arg-type]
    stream = await producer(Transcript(is_final=True, text=case.said, confidence=1.0))
    first = await stream.__anext__()
    await stream.aclose()  # type: ignore[attr-defined]
    assert first == case.line
    assert meter.chars == len(case.line)


class TestPlanDecision:
    """The runner charges scripted lines on a paid cloud plan and on community only."""

    def test_a_free_caller_is_not_charged(self) -> None:
        paid, free = object(), object()
        assert _bills(free, free_tier_registry=free, is_cloud=True) is False
        assert _bills(paid, free_tier_registry=free, is_cloud=True) is True

    def test_a_cloud_call_without_a_free_registry_fails_safe(self) -> None:
        # No plan decision was made, so nothing says the caller pays: never charged.
        assert _bills(object(), free_tier_registry=None, is_cloud=True) is False

    def test_community_is_charged(self) -> None:
        # Community has no plans; its lines join the rest of its local spend.
        assert _bills(object(), free_tier_registry=None, is_cloud=False) is True
        assert _bills(object(), free_tier_registry=object(), is_cloud=False) is True


def _bills(resolved: object, *, free_tier_registry: object, is_cloud: bool) -> bool:
    from persona_voice.agent.runner import _bills_scripted_speech

    return _bills_scripted_speech(
        resolved,  # type: ignore[arg-type]
        free_tier_registry=free_tier_registry,  # type: ignore[arg-type]
        is_cloud=is_cloud,
    )


class TestRunnerWiring:
    """``build_agent_session`` hands the producer the plan decision, made after the plan read."""

    @staticmethod
    def _session_tree() -> ast.AST:
        from persona_voice.agent import runner

        return ast.parse(textwrap.dedent(inspect.getsource(runner.build_agent_session)))

    @staticmethod
    def _meter_binding(tree: ast.AST) -> ast.Call:
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "set_turn_meter"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "producer"
        ]
        assert len(calls) == 1
        return calls[0]

    def test_the_producer_is_told_whether_the_plan_pays(self) -> None:
        call = self._meter_binding(self._session_tree())
        assert [a.id for a in call.args if isinstance(a, ast.Name)] == ["turn_billing_meter"]
        (keyword,) = [k for k in call.keywords if k.arg == "bill_scripted_speech"]
        expected = (
            "_bills_scripted_speech(tier_registry, free_tier_registry=free_tier_registry, "
            "is_cloud=config.is_cloud)"
        )
        assert ast.unparse(keyword.value) == expected

    def test_the_decision_reads_the_registry_the_plan_read_picked(self) -> None:
        tree = self._session_tree()
        call = self._meter_binding(tree)
        assigned = sorted(
            (node.lineno, ast.unparse(node.value))
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "tier_registry" for t in node.targets)
            and node.lineno < call.lineno
        )
        # The last word on ``tier_registry`` before the binding is the plan read's choice.
        assert assigned
        assert assigned[-1][1].startswith("_select_voice_tier_registry(")


@pytest.mark.asyncio
@pytest.mark.parametrize("paid", [True, False])
async def test_the_model_tail_the_tag_filter_releases_is_model_text(paid: bool) -> None:
    """A held-back ``{`` the filter flushes at the end is the model's word, noted on every plan."""
    case = _Case(
        build=lambda: _context(_Rounds(_text("Hello {"))),
        said="hello",
        line="",
        model_text="Hello {",
    )
    spoken, meter = await _speak(case, paid=paid)
    assert spoken == "Hello {"
    assert meter.notes == [len("Hello "), len("{")]  # the second note is the flushed tail


@pytest.mark.asyncio
async def test_closing_the_turn_closes_the_generator_behind_it() -> None:
    """A barge-in closes the inner generator now, so its ``finally`` runs, not at GC."""
    closed: list[bool] = []

    async def inner() -> AsyncGenerator[_Speech, None]:
        try:
            yield _Speech("Hel", scripted=False)
            yield _Speech("lo.", scripted=False)
        finally:
            closed.append(True)

    producer = VoiceModelReplyProducer(_context(_Rounds(_text("unused"))))
    speech = inner()  # held here, so only an explicit close can finish it
    stream = producer._metered(speech)  # noqa: SLF001
    assert await stream.__anext__() == "Hel"
    await stream.aclose()
    assert closed == [True]
    assert speech.ag_frame is None
