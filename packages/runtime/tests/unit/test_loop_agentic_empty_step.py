"""R9-336 review: an agentic step that comes back empty does not fail a run that is under way.

A lone tier backend is now a chain of one, and the chain raises
:class:`EmptyCompletionError` when its model returns nothing (after its retries), where
the bare backend returned an empty response. On main the loop took that response as a
reasoning step, nudged the model to continue, and went on (bounded by ``max_steps``);
at the step cap it salvaged an empty best-effort summary. Ending the run as ERROR
instead would make a task leg retry it and rerun the tool calls already made. So:

* once a step has run, an empty step is a reasoning step plus the continue nudge;
* an empty first step, with nothing done yet, still fails the run;
* an empty best-effort summary at the step cap ends the run MAX_STEPS_REACHED with the
  output it has (none), not ERROR;
* two empty steps in a row end the run there (MAX_STEPS_REACHED, through the same
  best-effort salvage), instead of paying three calls a step until the cap;
* the request after an empty step never carries an empty assistant message, which
  Anthropic rejects: the model is shown a short placeholder instead.
"""

# ruff: noqa: SLF001 (the tests pin the tier backends in the registry cache)

from __future__ import annotations

import pytest
from persona.backends import ChatResponse
from persona.backends.multi_model import single_backend_chain
from persona.backends.types import TokenUsage
from persona.schema.tools import ToolCall
from persona_runtime.agentic.loop import (
    _EMPTY_STEP_PLACEHOLDER,
    _REASONING_CONTINUE_NUDGE,
    AgenticLoop,
)
from persona_runtime.agentic.run import RunStatus
from persona_runtime.agentic.step import StepType
from test_loop_agentic import _make_loop, _resp  # type: ignore[import-not-found]

pytestmark = pytest.mark.asyncio

#: A chain of one tries its model three times (two retries) before it gives up.
_EMPTY_TRIES = 3


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("persona.backends.multi_model._RETRY_BASE_SLEEP_S", 0.0)


def _empty() -> ChatResponse:
    return ChatResponse(
        content="",
        tool_calls=[],
        usage=TokenUsage(prompt_tokens=10, completion_tokens=0, total_tokens=10),
        model="claude-sonnet-4-6",
        provider="anthropic",
        latency_ms=1.0,
    )


def _chained(script: list[ChatResponse], *, max_steps: int = 20) -> AgenticLoop:
    """The agentic loop with every tier served by one scripted model behind a chain of one."""
    loop, _stores, backend = _make_loop(script, max_steps=max_steps)
    chain = single_backend_chain(backend, tier_name="frontier")
    loop._tiers._cache = {"frontier": chain, "mid": chain, "small": chain}
    return loop


async def test_an_empty_step_after_a_tool_call_continues_the_run() -> None:
    loop = _chained(
        [
            _resp(tool_calls=[ToolCall(name="echo", args={"message": "search"}, call_id="c1")]),
            *[_empty() for _ in range(_EMPTY_TRIES)],
            _resp("[FINAL] the answer"),
        ]
    )

    run = await loop.run("find it")

    assert run.status is RunStatus.COMPLETED
    assert run.output == "the answer"
    assert [s.type for s in run.steps] == [StepType.TOOL_CALL, StepType.REASONING, StepType.FINAL]
    assert run.steps[1].content == ""


async def test_the_empty_step_is_followed_by_the_continue_nudge() -> None:
    loop, _stores, backend = _make_loop(
        [
            _resp(tool_calls=[ToolCall(name="echo", args={"message": "search"}, call_id="c1")]),
            *[_empty() for _ in range(_EMPTY_TRIES)],
            _resp("[FINAL] the answer"),
        ]
    )
    chain = single_backend_chain(backend, tier_name="frontier")
    loop._tiers._cache = {"frontier": chain, "mid": chain, "small": chain}

    await loop.run("find it")

    final_context = backend.chat_contexts[-1]
    assert final_context[-1].role == "user"
    assert final_context[-1].content == _REASONING_CONTINUE_NUDGE


async def test_empty_steps_stay_bounded_by_max_steps() -> None:
    # A model that never answers again: each empty step is a reasoning step, and the run
    # ends at the cap (the summary is empty too), never in an endless loop or an ERROR.
    loop = _chained(
        [_resp(tool_calls=[ToolCall(name="echo", args={"message": "x"}, call_id="c1")])],
        max_steps=3,
    )

    run = await loop.run("find it")

    assert run.status is RunStatus.MAX_STEPS_REACHED
    assert [s.type for s in run.steps] == [
        StepType.TOOL_CALL,
        StepType.REASONING,
        StepType.REASONING,
    ]


async def test_an_empty_first_step_still_fails_the_run() -> None:
    loop = _chained([_empty() for _ in range(_EMPTY_TRIES)])

    run = await loop.run("find it")

    assert run.status is RunStatus.ERROR
    assert run.error_class == "EmptyCompletionError"


async def test_an_empty_summary_at_the_step_cap_ends_max_steps_not_error() -> None:
    loop = _chained(
        [_resp("thinking A"), _resp("thinking B"), *[_empty() for _ in range(_EMPTY_TRIES)]],
        max_steps=2,
    )

    run = await loop.run("do it")

    assert run.status is RunStatus.MAX_STEPS_REACHED
    assert not run.output


async def test_a_model_that_stops_answering_ends_the_run_after_two_empty_steps() -> None:
    # After one tool step the model never answers again. Main nudged it to the cap; a
    # chain of one would pay three calls for each nudge. Two empty steps end the run.
    loop, _stores, backend = _make_loop(
        [_resp(tool_calls=[ToolCall(name="echo", args={"message": "x"}, call_id="c1")])],
        max_steps=20,
    )
    chain = single_backend_chain(backend, tier_name="frontier")
    loop._tiers._cache = {"frontier": chain, "mid": chain, "small": chain}

    run = await loop.run("find it")

    assert run.status is RunStatus.MAX_STEPS_REACHED
    assert [s.type for s in run.steps] == [
        StepType.TOOL_CALL,
        StepType.REASONING,
        StepType.REASONING,
    ]
    # One tool step, two empty steps of three tries each, one empty summary of three.
    assert backend.chat_calls == 1 + 2 * _EMPTY_TRIES + _EMPTY_TRIES


async def test_the_request_after_an_empty_step_has_no_empty_assistant_message() -> None:
    loop, _stores, backend = _make_loop(
        [
            _resp(tool_calls=[ToolCall(name="echo", args={"message": "search"}, call_id="c1")]),
            *[_empty() for _ in range(_EMPTY_TRIES)],
            _resp("[FINAL] the answer"),
        ]
    )
    chain = single_backend_chain(backend, tier_name="frontier")
    loop._tiers._cache = {"frontier": chain, "mid": chain, "small": chain}

    run = await loop.run("find it")

    request = backend.chat_contexts[-1]
    assert not [m for m in request if m.role == "assistant" and not str(m.content).strip()], (
        "an empty assistant message reached the model (Anthropic answers 400)"
    )
    assert request[-2].role == "assistant"
    assert request[-2].content == _EMPTY_STEP_PLACEHOLDER
    assert request[-1].content == _REASONING_CONTINUE_NUDGE
    # The placeholder is for the model only: the run's own record stays empty.
    assert run.steps[1].content == ""
