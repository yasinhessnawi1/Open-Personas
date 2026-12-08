"""A tool's own model call is reported to the run's meter (R9-317, D-M3-1).

``text_summarize`` makes a model call when the agentic loop dispatches it. Before
R9-317 that call's usage reached neither ``on_step_usage`` nor any sink an interactive
run opens, so an interactive run never charged it. The loop now opens the side-call
scope around each dispatch and reports what the tool's metered backend recorded there
as a ``tool`` usage, through the same door as a step: the api's run watcher holds it
for the next charge (no floor of its own, like a compaction), and a task leg's cost
sums it with the leg's steps.
"""

from __future__ import annotations

import pytest
from persona.backends.types import TokenUsage
from persona.schema.tools import ToolCall, ToolResult
from persona.tools.protocol import tool
from persona_runtime.agentic.run import RunStatus, StepUsage
from persona_runtime.side_calls import record_side_call
from test_loop_agentic import _make_loop, _resp  # type: ignore[import-not-found]

pytestmark = pytest.mark.asyncio


class _SmallModel:
    provider_name = "openai"
    model_name = "summariser"


def _summarise_tool(calls: list[int]) -> object:
    @tool(name="text_summarize", description="Summarise a text.")
    async def _text_summarize(text: str) -> ToolResult:  # noqa: ARG001
        calls.append(1)
        # What the api's ``UsageCollectingBackend`` does after the model answers.
        record_side_call(
            _SmallModel(),  # type: ignore[arg-type]
            TokenUsage(prompt_tokens=300, completion_tokens=40, total_tokens=340),
            None,
        )
        return ToolResult(tool_name="text_summarize", content="short", is_error=False)

    return _text_summarize


async def test_a_tools_model_call_is_reported_once_as_a_tool_usage() -> None:
    calls: list[int] = []
    summarise = ToolCall(name="text_summarize", args={"text": "long"}, call_id="c1")
    loop, _stores, _backend = _make_loop(
        [_resp("", tool_calls=[summarise]), _resp("[FINAL] done")],
        tools=[_summarise_tool(calls)],
    )
    usages: list[StepUsage] = []

    async def meter(usage: StepUsage) -> None:
        usages.append(usage)

    run = await loop.run("summarise it", on_step_usage=meter)

    assert run.status is RunStatus.COMPLETED
    assert calls == [1]
    assert [u.call for u in usages] == ["step", "tool", "step"]
    reported = usages[1]
    assert (reported.provider, reported.model) == ("openai", "summariser")
    assert (reported.prompt_tokens, reported.completion_tokens) == (300, 40)
    assert reported.step == 0  # the step whose tool call made it


async def test_a_tool_with_no_model_call_reports_nothing_extra() -> None:
    echo = ToolCall(name="echo", args={"message": "x"}, call_id="c1")
    loop, _stores, _backend = _make_loop([_resp("", tool_calls=[echo]), _resp("[FINAL] done")])
    usages: list[StepUsage] = []

    async def meter(usage: StepUsage) -> None:
        usages.append(usage)

    await loop.run("echo it", on_step_usage=meter)

    assert [u.call for u in usages] == ["step", "step"]


async def test_a_run_without_a_meter_still_runs_the_tool() -> None:
    calls: list[int] = []
    summarise = ToolCall(name="text_summarize", args={"text": "long"}, call_id="c1")
    loop, _stores, _backend = _make_loop(
        [_resp("", tool_calls=[summarise]), _resp("[FINAL] done")],
        tools=[_summarise_tool(calls)],
    )

    run = await loop.run("summarise it")

    assert run.status is RunStatus.COMPLETED
    assert calls == [1]


async def test_a_toolbox_that_raises_after_the_model_call_still_reports_it() -> None:
    """The tool's model answered (and was billed), then the toolbox raised something the
    dispatcher does not translate. The run ends as an error, and the call is still
    reported to the meter: a ``finally`` reports what the scope recorded."""
    summarise = ToolCall(name="text_summarize", args={"text": "long"}, call_id="c1")
    loop, _stores, _backend = _make_loop([_resp("", tool_calls=[summarise]), _resp("[FINAL] done")])

    async def _broken_dispatch(call: ToolCall, **_kwargs: object) -> ToolResult:  # noqa: ARG001
        record_side_call(
            _SmallModel(),  # type: ignore[arg-type]
            TokenUsage(prompt_tokens=300, completion_tokens=40, total_tokens=340),
            None,
        )
        msg = "the toolbox broke after the model answered"
        raise RuntimeError(msg)

    loop._dispatch_now = _broken_dispatch  # type: ignore[method-assign]  # noqa: SLF001
    usages: list[StepUsage] = []

    async def meter(usage: StepUsage) -> None:
        usages.append(usage)

    run = await loop.run("summarise it", on_step_usage=meter)

    assert run.status is RunStatus.ERROR
    assert [u.call for u in usages] == ["step", "tool"]
    assert (usages[1].prompt_tokens, usages[1].completion_tokens) == (300, 40)
