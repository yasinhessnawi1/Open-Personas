"""A failed compaction summary never ends a run (R9-335 review MEDIUM-1).

With the budget at half the model window, a compaction hands the background tier one call
carrying the whole middle of the context: about 45k tokens on a 128k chain, up to about
400k on an all-1M chain. That call can fail (a rate limit, a request too large, a provider
error) where the old 4,096 budget's small summaries did not, so a failure must cost the
run one step's compaction, never the run:

- the failure is logged by error class only (no model ids, no content);
- a summary that came back paid but empty is metered like any compaction call, then
  treated as failed; a call that raised returned no usage, so there is nothing to meter;
- that step skips compaction and the pruner trims at the compaction TRIGGER (80% of the
  budget) instead of the budget, so the context still shrinks;
- the next step that crosses the trigger tries compaction again, at most once a step;
- after two CONSECUTIVE failed summaries the run stops attempting compaction (logged once,
  step and count only) and relies on the trigger prune for the rest of it; a successful
  summary in between resets the count (review delta LOW-2).

Also here (review LOW-2): a fixed pruner ceiling below the compaction trigger means pruning
pre-empts compaction, the failure mode the R9-335 eval measured, so it is logged once.

Nothing reaches a provider: every backend is scripted.
"""

# ruff: noqa: SLF001 - tests pin the scripted backends in the registry cache.

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest
from _fakes import FakeStore, ScriptedBackend  # type: ignore[import-not-found]
from loguru import logger as _loguru_logger
from persona.backends import BackendConfig, ChatResponse
from persona.backends.types import TokenUsage
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolCall, ToolResult
from persona.skills import SkillInjector
from persona.tools import Toolbox
from persona.tools.protocol import tool
from persona_runtime.agentic import pruner as pruner_module
from persona_runtime.agentic.loop import AgenticLoop
from persona_runtime.agentic.pruner import PRUNED_MARKER, ToolResultPruner
from persona_runtime.agentic.run import RunStatus, StepUsage
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.tier import TierConfig, TierRegistry

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.schema.conversation import ConversationMessage
    from persona_runtime.agentic.events import RunEvent
    from persona_runtime.agentic.run import Run

_DUMMY_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]
#: The step backend states this window, so it IS the compaction budget.
_BUDGET = 6_000
_TRIGGER = int(_BUDGET * 0.8)
_SUMMARISER_MODEL = "summariser-secret-model"


class _FlakySummariser(ScriptedBackend):
    """The background tier, scripted call by call.

    ``outcomes`` lists each call's outcome in order (``"raise"``, ``"empty"`` for a paid
    empty summary, ``"ok"``) and calls past its end succeed. Without it, the first
    ``failures`` calls fail (``None``: every call), as a raise or, with ``empty``, as a
    paid empty summary. Each call records the step it was made in: how many step calls
    the run's step backend had served by then.
    """

    def __init__(
        self,
        *,
        failures: int | None = None,
        empty: bool = False,
        outcomes: list[str] | None = None,
    ) -> None:
        super().__init__([], provider_name="openai", model_name=_SUMMARISER_MODEL)
        self._failures = failures
        self._empty = empty
        self._outcomes = outcomes
        self.step_backend: ScriptedBackend | None = None
        self.call_steps: list[int] = []

    def _outcome(self) -> str:
        if self._outcomes is not None:
            index = self.chat_calls - 1
            return self._outcomes[index] if index < len(self._outcomes) else "ok"
        if self._failures is not None and self.chat_calls > self._failures:
            return "ok"
        return "empty" if self._empty else "raise"

    async def chat(  # type: ignore[override]
        self, messages: list[ConversationMessage], **_kwargs: object
    ) -> ChatResponse:
        self.chat_calls += 1
        self.chat_contexts.append(list(messages))
        if self.step_backend is not None:
            self.call_steps.append(len(self.step_backend.chat_contexts))
        outcome = self._outcome()
        if outcome == "raise":
            raise RuntimeError("request too large: secret middle of the context")
        return ChatResponse(
            content="" if outcome == "empty" else "earlier searches covered the deposit rules",
            tool_calls=[],
            usage=TokenUsage(prompt_tokens=900, completion_tokens=40, total_tokens=940),
            model=_SUMMARISER_MODEL,
            provider="openai",
            latency_ms=1.0,
        )


def _search_tool() -> object:
    counter = {"n": 0}

    @tool(name="web_search", description="Search the web.")
    async def web_search(query: str) -> ToolResult:
        counter["n"] += 1
        body = " ".join(f"finding{n}for{counter['n']}" for n in range(150))
        return ToolResult(
            tool_name="web_search", content=f"result {counter['n']} for {query}: {body}"
        )

    return web_search


def _resp(content: str = "", *, tool_calls: list[ToolCall] | None = None) -> ChatResponse:
    return ChatResponse(
        content=content,
        tool_calls=tool_calls or [],
        usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        model="claude-sonnet-4-6",
        provider="anthropic",
        latency_ms=1.0,
    )


def _searches(count: int) -> list[ChatResponse]:
    return [
        *(
            _resp(
                tool_calls=[ToolCall(name="web_search", args={"query": f"q{n}"}, call_id=f"c{n}")]
            )
            for n in range(count)
        ),
        _resp("[FINAL] done"),
    ]


def _make_loop(
    script: list[ChatResponse],
    summariser: ScriptedBackend,
    *,
    pruner: ToolResultPruner | None,
    max_steps: int = 20,
) -> tuple[AgenticLoop, ScriptedBackend]:
    step = ScriptedBackend([], chat_script=script)
    step.max_tokens = _BUDGET  # type: ignore[attr-defined]
    if isinstance(summariser, _FlakySummariser):
        summariser.step_backend = step
    registry = TierRegistry(
        {
            "frontier": TierConfig(name="frontier", backend_config=_DUMMY_CFG),
            "mid": TierConfig(name="mid", backend_config=_DUMMY_CFG),
            "small": TierConfig(name="small", backend_config=_DUMMY_CFG),
        }
    )
    registry._cache = {"frontier": step, "mid": step, "small": summariser}  # type: ignore[assignment]
    stores: dict[str, FakeStore] = {
        kind: FakeStore() for kind in ("identity", "self_facts", "worldview", "episodic")
    }
    loop = AgenticLoop(
        persona=Persona(
            persona_id="astrid",
            identity=PersonaIdentity(name="Astrid", role="researcher", background="bg"),
        ),
        stores=stores,  # type: ignore[arg-type]
        toolbox=Toolbox([_search_tool()], allow_list=None),  # type: ignore[list-item]
        skill_injector=SkillInjector(),
        scanned_skills=[],
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        pruner=pruner,
        max_steps=max_steps,
    )
    return loop, step


async def _run(loop: AgenticLoop) -> tuple[Run, list[RunEvent], list[StepUsage]]:
    events: list[RunEvent] = []
    usages: list[StepUsage] = []

    async def on_event(event: RunEvent) -> None:
        events.append(event)

    async def on_usage(usage: StepUsage) -> None:
        usages.append(usage)

    run = await loop.run("research the deposit rules", on_event, on_step_usage=on_usage)
    return run, events, usages


def _compacted(step: ScriptedBackend) -> bool:
    return any(
        message.metadata.get("kind") == "step_compaction"
        for context in step.chat_contexts
        for message in context
    )


def _pruned(events: list[RunEvent]) -> list[RunEvent]:
    return [event for event in events if event.type == "context_pruned"]


def _failed_steps(seen: list[str]) -> list[int]:
    """The step of each logged summary failure, in order."""
    return [
        int(match.group(1))
        for line in seen
        if "compaction summary failed" in line
        and (match := re.search(r"step=(\d+) error=", line)) is not None
    ]


def _stopped_lines(seen: list[str]) -> list[str]:
    return [line for line in seen if "compaction stopped for the rest of this run" in line]


@pytest.fixture(autouse=True)
def _fresh_log_memory() -> Iterator[None]:
    pruner_module._reset_warnings()
    yield
    pruner_module._reset_warnings()


@pytest.fixture
def warnings_seen() -> Iterator[list[str]]:
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


@pytest.mark.asyncio
async def test_a_failed_summary_never_fails_the_run(warnings_seen: list[str]) -> None:
    summariser = _FlakySummariser(failures=None)
    loop, step = _make_loop(_searches(8), summariser, pruner=None)

    run, _events, _usages = await _run(loop)

    assert run.status is RunStatus.COMPLETED, run.error
    assert summariser.chat_calls >= 1, "compaction was never attempted; this measures nothing"
    assert not _compacted(step)
    lines = [line for line in warnings_seen if "compaction summary failed" in line]
    assert lines
    assert all("RuntimeError" in line for line in lines)
    assert not [line for line in lines if _SUMMARISER_MODEL in line or "secret" in line]


@pytest.mark.asyncio
async def test_a_failed_summary_prunes_at_the_trigger_instead() -> None:
    """The context still shrinks on the step whose compaction failed: the pruner trims at
    80% of the budget there, which a following pruner never does on its own (it waits for
    the budget itself)."""
    summariser = _FlakySummariser(failures=None)
    loop, step = _make_loop(_searches(8), summariser, pruner=None)

    _run_result, events, _usages = await _run(loop)

    pruned = _pruned(events)
    assert pruned, "nothing was trimmed after the failed compaction"
    early = [e for e in pruned if _TRIGGER < e.data["before_tokens"] <= _BUDGET]
    assert early, [e.data for e in pruned]  # trimmed below the budget: the trigger did it
    assert any(PRUNED_MARKER in str(m.content) for m in step.chat_contexts[-1])
    assert max(ToolResultPruner.size(c) for c in step.chat_contexts[1:]) <= _BUDGET + 1_500


@pytest.mark.asyncio
async def test_without_a_failure_the_following_pruner_waits_for_compaction() -> None:
    """The control: a healthy summariser compacts, and the pruner never trims first."""
    summariser = _FlakySummariser(failures=0)
    loop, step = _make_loop(_searches(8), summariser, pruner=None)

    _run_result, events, _usages = await _run(loop)

    assert _compacted(step)
    assert not [e for e in _pruned(events) if e.data["before_tokens"] <= _BUDGET]


@pytest.mark.asyncio
async def test_a_later_step_compacts_again_after_a_failure() -> None:
    summariser = _FlakySummariser(failures=1)
    loop, step = _make_loop(_searches(18), summariser, pruner=None)

    run, _events, usages = await _run(loop)

    assert run.status is RunStatus.COMPLETED, run.error
    assert summariser.chat_calls >= 2
    assert _compacted(step)
    compaction_usages = [u for u in usages if u.call == "compaction"]
    # The raised call returned no usage, so only the successful one is metered.
    assert len(compaction_usages) == summariser.chat_calls - 1
    assert {u.model for u in compaction_usages} == {_SUMMARISER_MODEL}


@pytest.mark.asyncio
async def test_the_summariser_is_tried_at_most_once_a_step(warnings_seen: list[str]) -> None:
    """Exact, not a bound: every summariser call lands in a different step, and every failed
    one is exactly one logged failure. Failures alternate with successes so the run never
    stops attempting, and many attempts are made."""
    outcomes = ["raise", "ok"] * 10
    summariser = _FlakySummariser(outcomes=outcomes)
    loop, step = _make_loop(_searches(38), summariser, pruner=None, max_steps=40)

    run, _events, usages = await _run(loop)

    assert run.status is RunStatus.COMPLETED, run.error
    assert summariser.chat_calls >= 4, "too few attempts to measure anything"
    assert len(set(summariser.call_steps)) == len(summariser.call_steps), summariser.call_steps
    failed = _failed_steps(warnings_seen)
    expected_failures = outcomes[: summariser.chat_calls].count("raise")
    assert len(failed) == expected_failures
    assert len(set(failed)) == len(failed), failed
    assert not _stopped_lines(warnings_seen)
    compaction_usages = [u for u in usages if u.call == "compaction"]
    assert len(compaction_usages) == summariser.chat_calls - expected_failures
    assert len([u for u in usages if u.call == "step"]) == len(step.chat_contexts)


@pytest.mark.asyncio
async def test_compaction_stops_after_two_consecutive_failures(warnings_seen: list[str]) -> None:
    summariser = _FlakySummariser(failures=None)
    loop, step = _make_loop(_searches(24), summariser, pruner=None, max_steps=30)

    run, events, usages = await _run(loop)

    assert run.status is RunStatus.COMPLETED, run.error
    assert summariser.chat_calls == 2  # no third attempt
    assert len(set(summariser.call_steps)) == 2
    (stopped,) = _stopped_lines(warnings_seen)  # once for the run
    assert "consecutive_failures=2" in stopped
    assert _SUMMARISER_MODEL not in stopped
    assert "secret" not in stopped
    stop_step = _failed_steps(warnings_seen)[-1]
    assert f"step={stop_step}" in stopped
    assert not [u for u in usages if u.call == "compaction"]
    # The trigger prune keeps working on the steps after the stop.
    later = [e for e in _pruned(events) if e.step > stop_step]
    assert later, [(e.step, e.data) for e in _pruned(events)]
    assert any(e.data["before_tokens"] <= _BUDGET for e in later)
    assert max(ToolResultPruner.size(c) for c in step.chat_contexts[1:]) <= _BUDGET + 1_500


@pytest.mark.asyncio
async def test_compaction_stopping_is_per_run(warnings_seen: list[str]) -> None:
    """A loop instance runs again from a clean count: the stop never outlives its run."""
    summariser = _FlakySummariser(failures=None)
    loop, _step = _make_loop(_searches(24), summariser, pruner=None, max_steps=30)
    await _run(loop)
    calls_first = summariser.chat_calls
    second, _second_step = _make_loop(_searches(24), summariser, pruner=None, max_steps=30)
    await _run(second)

    assert calls_first == 2
    assert summariser.chat_calls == 4
    assert len(_stopped_lines(warnings_seen)) == 2


@pytest.mark.asyncio
async def test_a_success_between_failures_resets_the_count(warnings_seen: list[str]) -> None:
    """raise, ok, raise, raise: the success resets the count, so the run stops only after
    the fourth call. Counting failures instead of consecutive ones would stop after three."""
    summariser = _FlakySummariser(outcomes=["raise", "ok", "raise", "raise"])
    loop, step = _make_loop(_searches(38), summariser, pruner=None, max_steps=40)

    run, _events, _usages = await _run(loop)

    assert run.status is RunStatus.COMPLETED, run.error
    assert summariser.chat_calls == 4, summariser.call_steps
    assert _compacted(step)
    (stopped,) = _stopped_lines(warnings_seen)
    assert "consecutive_failures=2" in stopped


@pytest.mark.asyncio
async def test_a_paid_empty_summary_is_metered_and_treated_as_failed() -> None:
    """The call was paid for, so its usage is reported; an empty summary would replace the
    middle of the run with nothing, so the step falls back to the trigger prune instead."""
    summariser = _FlakySummariser(failures=None, empty=True)
    loop, step = _make_loop(_searches(8), summariser, pruner=None)

    run, events, usages = await _run(loop)

    assert run.status is RunStatus.COMPLETED, run.error
    assert not _compacted(step)
    compaction_usages = [u for u in usages if u.call == "compaction"]
    assert len(compaction_usages) == summariser.chat_calls >= 1
    assert _pruned(events)


@pytest.mark.asyncio
async def test_a_disabled_pruner_stays_off_after_a_failed_summary() -> None:
    """0 is the rollback; a failed compaction does not switch pruning back on."""
    summariser = _FlakySummariser(failures=None)
    loop, step = _make_loop(_searches(8), summariser, pruner=ToolResultPruner(ceiling_tokens=0))

    run, events, _usages = await _run(loop)

    assert run.status is RunStatus.COMPLETED, run.error
    assert not _pruned(events)


@pytest.mark.asyncio
async def test_a_fixed_ceiling_below_the_trigger_is_logged_once(
    warnings_seen: list[str],
) -> None:
    """A fixed ceiling under 80% of the budget trims before compaction ever fires."""
    for _ in range(2):
        loop, _step = _make_loop(
            _searches(4),
            _FlakySummariser(failures=0),
            pruner=ToolResultPruner(ceiling_tokens=2_000),
        )
        await _run(loop)

    lines = [line for line in warnings_seen if "pre-empts compaction" in line]
    assert len(lines) == 1, warnings_seen
    assert "2000" in lines[0]
    assert str(_TRIGGER) in lines[0]


@pytest.mark.asyncio
async def test_a_fixed_ceiling_at_or_above_the_trigger_is_not_logged(
    warnings_seen: list[str],
) -> None:
    loop, _step = _make_loop(
        _searches(4), _FlakySummariser(failures=0), pruner=ToolResultPruner(ceiling_tokens=_TRIGGER)
    )
    await _run(loop)
    loop, _step = _make_loop(_searches(4), _FlakySummariser(failures=0), pruner=None)
    await _run(loop)

    assert not [line for line in warnings_seen if "pre-empts compaction" in line]
