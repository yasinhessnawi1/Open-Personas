"""Side calls are metered once, where they belong (R9-317, D-OWNER-12-08-b).

The task-origination interpreters, the initiative dial-verb interpreter and the
``text_summarize`` tool each make a paid model call. Their backends are now wrapped in
:class:`UsageCollectingBackend`, which records each call in exactly one place:

* inside a chat turn or an agentic run, the side-call scope the loop opens around the
  interpreter or the tool's dispatch (priced with the turn, or reported to the run's
  meter as a ``tool`` usage);
* otherwise, an op's own ``collect_llm_usage`` sink (a task leg), as before;
* never both: the innermost of the two wins.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from persona.backends.types import ChatResponse, TokenUsage
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolCall
from persona.tasks.reader import IntrospectionStatus, TaskSummary
from persona_api.services.llm_usage_collector import UsageCollectingBackend, collect_llm_usage
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.tasks.handler import _LegCost
from persona_runtime.agentic.run import StepUsage
from persona_runtime.side_calls import side_call_scope

#: The static table prices ``claude-haiku-4-5`` at 0.10 / 0.50 cents per 1k tokens; the
#: summary below (1000 in, 200 out) is 0.10 + 0.10 = 0.20 cents.
_PROVIDER, _MODEL = "anthropic", "claude-haiku-4-5"
_PROMPT, _COMPLETION = 1000, 200


class _SmallModel:
    """A small-tier model that answers with a summary and its usage."""

    provider_name = _PROVIDER
    model_name = _MODEL
    supports_native_tools = False
    supports_vision = False

    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:  # noqa: ANN401, ARG002
        self.calls += 1
        return ChatResponse(
            content="A concise summary.",
            tool_calls=[],
            usage=TokenUsage(
                prompt_tokens=_PROMPT,
                completion_tokens=_COMPLETION,
                total_tokens=_PROMPT + _COMPLETION,
            ),
            model=_MODEL,
            provider=_PROVIDER,
            latency_ms=1.0,
        )


class _Registry:
    def __init__(self, backend: object) -> None:
        self.backend = backend
        self.requested: list[str] = []

    def get(self, tier: str) -> object:
        self.requested.append(tier)
        return self.backend


class _FakeEmbedder:
    model_name = "fake"
    dimension = 384


def _factory(registry: _Registry) -> RuntimeFactory:
    return RuntimeFactory(
        rls_engine=None,  # type: ignore[arg-type]
        embedder=_FakeEmbedder(),  # type: ignore[arg-type]
        tier_registry=registry,  # type: ignore[arg-type]
        turn_log_writer=None,  # type: ignore[arg-type]
        audit_root=Path("/tmp/persona-side-call-audit"),
    )


async def _summarize_tool(model: _SmallModel) -> Any:  # noqa: ANN401
    persona = Persona(
        persona_id="astrid",
        identity=PersonaIdentity(name="Astrid", role="assistant", background="bg"),
        tools=["text_summarize"],
    )
    return await _factory(_Registry(model))._build_toolbox(persona, scanned_skills=[])  # noqa: SLF001


_CALL = ToolCall(name="text_summarize", args={"text": "a long passage"}, call_id="c1")


# ----- the wrapper: one place per call ------------------------------------------------


@pytest.mark.asyncio
async def test_with_no_scope_a_call_goes_to_the_ops_sink_as_before() -> None:
    backend = UsageCollectingBackend(_SmallModel())  # type: ignore[arg-type]
    with collect_llm_usage() as sink:
        await backend.chat([])
    assert (sink.prompt_tokens, sink.completion_tokens) == (_PROMPT, _COMPLETION)


@pytest.mark.asyncio
async def test_a_scope_inside_an_ops_sink_takes_the_call_and_the_sink_does_not() -> None:
    """A task leg's sink is open for the whole leg; the loop's dispatch scope is inside
    it. The call is reported through the run's meter, so the sink must not see it too."""
    backend = UsageCollectingBackend(_SmallModel())  # type: ignore[arg-type]
    with collect_llm_usage() as sink, side_call_scope() as scope:
        await backend.chat([])
    assert len(scope.rounds) == 1
    assert (sink.prompt_tokens, sink.completion_tokens) == (0, 0)


@pytest.mark.asyncio
async def test_an_ops_sink_inside_a_scope_takes_the_call_and_the_scope_does_not() -> None:
    backend = UsageCollectingBackend(_SmallModel())  # type: ignore[arg-type]
    with side_call_scope() as scope, collect_llm_usage() as sink:
        await backend.chat([])
    assert scope.rounds == ()
    assert (sink.prompt_tokens, sink.completion_tokens) == (_PROMPT, _COMPLETION)


@pytest.mark.asyncio
async def test_a_late_call_from_a_task_spawned_in_a_closed_scope_goes_to_the_sink() -> None:
    """A task spawned inside the scope keeps the scope in its copied context. Once the
    scope's block has ended its rounds are already read, so a call the task makes then
    falls back to the op's sink instead of being recorded where nothing prices it."""
    import asyncio
    import contextvars

    backend = UsageCollectingBackend(_SmallModel())  # type: ignore[arg-type]
    with collect_llm_usage() as sink:
        with side_call_scope() as scope:
            copied = contextvars.copy_context()
        await asyncio.create_task(backend.chat([]), context=copied)

    assert scope.rounds == ()
    assert (sink.prompt_tokens, sink.completion_tokens) == (_PROMPT, _COMPLETION)


# ----- text_summarize: wrapped, and reaches each surface's charge once --------------


@pytest.mark.asyncio
async def test_text_summarize_inside_a_chat_turn_is_recorded_for_the_turn() -> None:
    model = _SmallModel()
    toolbox = await _summarize_tool(model)

    with side_call_scope() as scope:  # what the chat loop opens around a dispatch
        result = await toolbox.dispatch(_CALL)

    assert result.is_error is False
    assert model.calls == 1
    [priced] = scope.rounds
    assert (priced.provider, priced.model) == (_PROVIDER, _MODEL)
    assert (priced.prompt_tokens, priced.completion_tokens) == (_PROMPT, _COMPLETION)


@pytest.mark.asyncio
async def test_text_summarize_in_a_task_leg_reaches_the_legs_cost_once() -> None:
    """The leg's sink is open for the whole leg and the agentic loop opens the side-call
    scope around the dispatch (reporting it as a ``tool`` usage). The call is in the
    leg's cost once: through the run's meter, not also through the sink."""
    model = _SmallModel()
    toolbox = await _summarize_tool(model)

    with collect_llm_usage() as distillation:
        cost = _LegCost(None, distillation)
        with side_call_scope() as scope:
            await toolbox.dispatch(_CALL)
        for priced in scope.rounds:
            await cost.on_step_usage(
                StepUsage(
                    step=0,
                    provider=priced.provider,
                    model=priced.model,
                    prompt_tokens=priced.prompt_tokens,
                    completion_tokens=priced.completion_tokens,
                    cost_usd=priced.cost_usd,
                    call="tool",
                )
            )
        cents, basis = cost.result()

    assert model.calls == 1
    assert cents == pytest.approx(0.20)
    assert basis == "estimate_static"


@pytest.mark.asyncio
async def test_text_summarize_run_straight_inside_a_leg_is_billed_through_the_sink() -> None:
    """With no loop scope around it (a direct call inside the leg), the wrapper's sink
    path bills it with the leg: the R9-317 item 3 fix for legs on its own."""
    model = _SmallModel()
    toolbox = await _summarize_tool(model)

    with collect_llm_usage() as distillation:
        cost = _LegCost(None, distillation)
        await toolbox.dispatch(_CALL)
        cents, _basis = cost.result()

    assert cents == pytest.approx(0.20)


# ----- the interpreters share one wrapped recognition backend ---------------------


def test_the_origination_interpreters_hold_one_metered_recognition_backend() -> None:
    registry = _Registry(_SmallModel())
    recognizer, amendment, steering, reschedule = _factory(registry)._build_task_origination()  # noqa: SLF001

    assert recognizer is not None
    assert amendment is not None
    assert steering is not None
    assert reschedule is not None
    backend = recognizer._judge._backend  # noqa: SLF001
    assert isinstance(backend, UsageCollectingBackend)
    assert backend._inner is registry.backend  # noqa: SLF001
    assert amendment._backend is backend  # noqa: SLF001
    assert steering._backend is backend  # noqa: SLF001
    assert reschedule._backend is backend  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_steering_call_inside_a_turn_is_recorded_for_the_turn() -> None:
    model = _SmallModel()
    _recognizer, _amendment, steering, _reschedule = _factory(
        _Registry(model)
    )._build_task_origination()  # noqa: SLF001
    assert steering is not None

    with side_call_scope() as scope:
        await steering.interpret(
            "pause it",
            [
                TaskSummary(
                    task_id="t1", goal="watch the price", status=IntrospectionStatus.SCHEDULED
                )
            ],
        )

    assert model.calls == 1
    assert len(scope.rounds) == 1


def test_the_dial_verb_interpreter_holds_a_metered_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "true")
    registry = _Registry(_SmallModel())
    factory = _factory(registry)

    interpreter = factory._build_initiative_verb_interpreter()  # noqa: SLF001

    assert interpreter is not None
    backend = interpreter._backend  # noqa: SLF001
    assert isinstance(backend, UsageCollectingBackend)
    assert backend._inner is registry.backend  # noqa: SLF001
