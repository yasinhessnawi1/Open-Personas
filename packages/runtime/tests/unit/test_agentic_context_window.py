"""The agentic compaction budget: window-relative by default, an optional override (R9-335).

R9-314 made the budget ``min(cost budget, window bound)`` with a fixed 4,096 default, and a
paid eval (R9-335) found that compacting on almost every step costs task success: 1/6 at
4,096 against 4/6 at 16,384. So the owner raised it, following Anthropic's practice of
compacting at about 40% of the window:

- by default the budget is half the smallest known window of the step and summariser
  chains, so the compactor (which fires at 80% of the budget) starts at 40% of it;
- the setting is now an optional absolute override: ``min(override, window bound)``, so an
  explicit 4,096 still means 4,096;
- the window, read from the metadata the runtime prices with, is still a hard upper bound;
- a model whose window is unknown pins the budget to the conservative 4,096, with one
  WARNING per model set that says whether the catalog is cold or the model is missing.

Nothing here reaches a provider: the backends are scripted and the metadata source is
an in-memory fake.
"""

# ruff: noqa: SLF001 - tests reset the once-only log memory.

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import pytest
from _fakes import FakeStore, ScriptedBackend  # type: ignore[import-not-found]
from loguru import logger as _loguru_logger
from persona.backends import BackendConfig, ChatResponse
from persona.backends.model_metadata import ModelMetadata
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.types import TokenUsage
from persona.schema.persona import Persona, PersonaIdentity
from persona.skills import SkillInjector, count_tokens
from persona.tools import Toolbox
from persona_runtime.agentic import compactor as compactor_module
from persona_runtime.agentic import context_window
from persona_runtime.agentic.compactor import StepHistoryCompactor
from persona_runtime.agentic.context_window import (
    DEFAULT_WINDOW_SHARE,
    FALLBACK_CONTEXT_WINDOW,
    REPLY_RESERVE_TOKENS,
    compaction_budget,
)
from persona_runtime.agentic.loop import AgenticLoop
from persona_runtime.agentic.pruner import ToolResultPruner
from persona_runtime.agentic.run import RunStatus
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.tier import TierConfig, TierRegistry

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from persona.schema.conversation import ConversationMessage

_DUMMY_CFG = BackendConfig(provider="anthropic", model="m", api_key=None)  # type: ignore[arg-type]
_WIDE = 128_000
_NARROW = 20_000
_RAISED = 200_000  # a budget far above any window here: the window must bound it


class _FakeWindows:
    """An in-memory metadata source: model id to context window, nothing else.

    ``catalog_warm`` and ``catalog_fetch_failed`` mirror the shared chain's report of its
    OpenRouter index; ``None`` means a source with no catalog at all.
    """

    def __init__(
        self,
        windows: dict[str, int],
        *,
        catalog_warm: bool | None = None,
        catalog_fetch_failed: bool | None = None,
    ) -> None:
        self._windows = windows
        self.catalog_warm = catalog_warm
        self.catalog_fetch_failed = catalog_fetch_failed
        self.lookups: list[tuple[str, bool]] = []

    def resolve_with_source(
        self, model_id: str, *, allow_fetch: bool = True
    ) -> tuple[ModelMetadata, Literal["static", "catalog"]] | None:
        self.lookups.append((model_id, allow_fetch))
        window = self._windows.get(model_id)
        if window is None:
            return None
        metadata = ModelMetadata(
            cost_input_per_1k_tokens=0.1,
            cost_output_per_1k_tokens=0.2,
            latency_p50_ms=100.0,
            quality_benchmark=0.5,
            tools_supported=True,
            vision_supported=False,
            context_length=window,
        )
        return metadata, "static"


class _BrokenSource:
    """A metadata source that fails: the loop must not fail with it."""

    def resolve_with_source(
        self, model_id: str, *, allow_fetch: bool = True
    ) -> tuple[ModelMetadata, Literal["static", "catalog"]] | None:
        raise RuntimeError(f"catalog index unavailable for {model_id} ({allow_fetch})")


@pytest.fixture(autouse=True)
def _fresh_log_memory() -> Iterator[None]:
    """The warnings log once per process; each test starts from a clean memory."""
    context_window._reset_warnings()
    yield
    context_window._reset_warnings()


@pytest.fixture
def warnings_seen() -> Iterator[list[str]]:
    """Loguru sink for WARNING and up (persona.logging wraps loguru; caplog is blind)."""
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


def _backend(
    provider: str, model: str, script: list[ChatResponse] | None = None
) -> ScriptedBackend:
    return ScriptedBackend([], provider_name=provider, model_name=model, chat_script=script)


def _chain(*models: str) -> MultiModelChatBackend:
    return MultiModelChatBackend(
        [_backend("acme", m) for m in models],  # type: ignore[list-item]
        max_retries_per_backend=0,
    )


def _threshold(budget: int) -> int:
    """The token count above which the compactor fires for ``budget`` (spec section 6)."""
    return int(budget * 0.8)


def _words(tokens: int) -> str:
    """Text of about ``tokens`` cl100k tokens (" alpha" is one token)."""
    return " ".join(["alpha"] * tokens)


def _context_of(tokens: int, *, messages: int = 8) -> list[ConversationMessage]:
    """A context of ``messages`` messages totalling about ``tokens`` tokens."""
    from datetime import UTC, datetime

    from persona.schema.conversation import ConversationMessage

    share = max(1, tokens // messages)
    return [
        ConversationMessage(
            role="system" if i == 0 else "user", content=_words(share), created_at=datetime.now(UTC)
        )
        for i in range(messages)
    ]


def _rendered_tokens(context: list[ConversationMessage]) -> int:
    return count_tokens("\n".join(f"{m.role}: {m.content}" for m in context))


def _fallback_lines(seen: list[str]) -> list[str]:
    return [line for line in seen if "context window" in line]


# ----- the budget itself ----------------------------------------------------


def test_the_default_starts_compaction_at_40_percent_of_the_window() -> None:
    """The owner's rule, as two numbers: the budget is half the window and the compactor
    fires at 80% of the budget. If either moves, this says the rule moved with it."""
    assert DEFAULT_WINDOW_SHARE == 0.5
    assert pytest.approx(0.4) == DEFAULT_WINDOW_SHARE * compactor_module._COMPACT_THRESHOLD


def test_the_unknown_window_fallback_is_still_4096() -> None:
    assert FALLBACK_CONTEXT_WINDOW == 4096


@pytest.mark.parametrize(
    ("window", "budget"),
    [
        (128_000, 64_000),
        (131_072, 65_536),
        (200_000, 100_000),
        (1_000_000, 500_000),
        (8_192, 4_096),
    ],
)
def test_by_default_the_budget_is_half_the_window(window: int, budget: int) -> None:
    """Compaction starts at 40% of the window: 400k on a 1M model, as Anthropic does."""
    source = _FakeWindows({"acme/the-model": window})
    step = _backend("acme", "the-model")

    assert compaction_budget(step, step, source=source) == budget
    assert _threshold(budget) == int(window * 0.4)


def test_by_default_a_known_wide_window_no_longer_compacts_at_4096() -> None:
    """The R9-335 change itself: a context past the old 4,096 trigger is left whole."""
    source = _FakeWindows({"acme/wide-model": _WIDE})
    step = _backend("acme", "wide-model")
    context = _context_of(20_000)

    budget = compaction_budget(step, step, source=source)

    assert _rendered_tokens(context) > _threshold(FALLBACK_CONTEXT_WINDOW)
    assert StepHistoryCompactor().should_compact(context, budget) is False


def test_by_default_a_chain_is_sized_from_its_smallest_member() -> None:
    source = _FakeWindows({"acme/huge-model": 1_000_000, "acme/wide-model": _WIDE})
    chain = _chain("huge-model", "wide-model")

    assert compaction_budget(chain, chain, source=source) == _WIDE // 2


def test_by_default_a_smaller_summariser_sizes_the_budget() -> None:
    """A compaction hands the middle to the background tier, so its window counts too."""
    source = _FakeWindows({"acme/huge-model": 1_000_000, "acme/small-model": _WIDE})

    budget = compaction_budget(
        _backend("acme", "huge-model"), _backend("acme", "small-model"), source=source
    )

    assert budget == _WIDE // 2


def test_by_default_an_unknown_window_falls_back_to_4096(warnings_seen: list[str]) -> None:
    source = _FakeWindows({"acme/wide-model": _WIDE})
    chain = _chain("wide-model", "mystery-model")

    assert compaction_budget(chain, chain, source=source) == FALLBACK_CONTEXT_WINDOW
    assert any("acme/mystery-model" in line for line in _fallback_lines(warnings_seen))


def test_an_explicit_4096_override_still_means_4096() -> None:
    """A deploy that set the old default explicitly keeps exactly what it had."""
    source = _FakeWindows({"acme/huge-model": 1_000_000})
    step = _backend("acme", "huge-model")

    assert compaction_budget(step, step, source=source, cost_budget=4096) == 4096


def test_an_override_above_the_default_is_honoured_below_the_window() -> None:
    source = _FakeWindows({"acme/wide-model": _WIDE})
    step = _backend("acme", "wide-model")

    budget = compaction_budget(step, step, source=source, cost_budget=100_000)

    assert budget == 100_000  # above the 64,000 default, under the usable window


def test_a_raised_budget_sizes_the_threshold_below_the_window() -> None:
    source = _FakeWindows({"acme/wide-model": _WIDE})
    step = _backend("acme", "wide-model")

    budget = compaction_budget(step, step, source=source, cost_budget=50_000)

    assert budget == 50_000
    compactor = StepHistoryCompactor()
    context = _context_of(3_400)
    assert _rendered_tokens(context) > _threshold(FALLBACK_CONTEXT_WINDOW)  # the old trigger
    assert compactor.should_compact(context, budget) is False
    # The lookup is the pricer's: the canonical id, and never a network fetch.
    assert source.lookups == [("acme/wide-model", False)]


def test_the_window_bounds_a_raised_budget() -> None:
    source = _FakeWindows({"acme/wide-model": _WIDE})
    step = _backend("acme", "wide-model")

    budget = compaction_budget(step, step, source=source, cost_budget=_RAISED)

    assert budget == _WIDE - REPLY_RESERVE_TOKENS


def test_a_chain_is_bounded_by_its_smallest_member() -> None:
    """The next step can land on any member of the chain, so the context must fit them all."""
    source = _FakeWindows({"acme/wide-model": _WIDE, "acme/narrow-model": _NARROW})
    chain = _chain("wide-model", "narrow-model")

    budget = compaction_budget(chain, chain, source=source, cost_budget=_RAISED)

    assert budget == _NARROW - REPLY_RESERVE_TOKENS


def test_the_summariser_window_bounds_the_budget() -> None:
    """A compaction hands the middle of the context to the background tier, so a context
    that outgrew the summariser's window could not be compacted at all."""
    source = _FakeWindows({"acme/wide-model": _WIDE, "acme/small-model": _NARROW})

    budget = compaction_budget(
        _backend("acme", "wide-model"),
        _backend("acme", "small-model"),
        source=source,
        cost_budget=_RAISED,
    )

    assert budget == _NARROW - REPLY_RESERVE_TOKENS


def test_an_unknown_member_pins_the_window_bound_to_the_fallback(
    warnings_seen: list[str],
) -> None:
    """An unknown fallback could be the small one, so a raised budget cannot be trusted."""
    source = _FakeWindows({"acme/wide-model": _WIDE})
    chain = _chain("wide-model", "mystery-model")

    first = compaction_budget(chain, chain, source=source, cost_budget=_RAISED)
    second = compaction_budget(chain, chain, source=source, cost_budget=_RAISED)

    assert first == second == FALLBACK_CONTEXT_WINDOW
    (line,) = _fallback_lines(warnings_seen)  # once per model set
    assert "acme/mystery-model" in line
    assert "not in any metadata table" in line


def test_an_unknown_summariser_pins_the_window_bound_too(warnings_seen: list[str]) -> None:
    source = _FakeWindows({"acme/wide-model": _WIDE})

    budget = compaction_budget(
        _backend("acme", "wide-model"),
        _backend("acme", "mystery-small"),
        source=source,
        cost_budget=_RAISED,
    )

    assert budget == FALLBACK_CONTEXT_WINDOW
    assert any("acme/mystery-small" in line for line in _fallback_lines(warnings_seen))


def test_an_unresolvable_summariser_is_an_unknown_window() -> None:
    source = _FakeWindows({"acme/wide-model": _WIDE})

    budget = compaction_budget(
        _backend("acme", "wide-model"), None, source=source, cost_budget=_RAISED
    )

    assert budget == FALLBACK_CONTEXT_WINDOW


def test_by_default_an_unresolvable_summariser_falls_back_to_4096() -> None:
    """The default path too: a background tier that cannot be read is an unknown window."""
    source = _FakeWindows({"acme/huge-model": 1_000_000})

    budget = compaction_budget(_backend("acme", "huge-model"), None, source=source)

    assert budget == FALLBACK_CONTEXT_WINDOW


def test_by_default_an_unknown_summariser_falls_back_to_4096(warnings_seen: list[str]) -> None:
    source = _FakeWindows({"acme/huge-model": 1_000_000})

    budget = compaction_budget(
        _backend("acme", "huge-model"), _backend("acme", "mystery-small"), source=source
    )

    assert budget == FALLBACK_CONTEXT_WINDOW
    assert any("acme/mystery-small" in line for line in _fallback_lines(warnings_seen))


def test_a_cold_catalog_is_named_as_the_reason(warnings_seen: list[str]) -> None:
    """While the OpenRouter index is cold, a miss says so: the operator waits, not edits."""
    source = _FakeWindows({}, catalog_warm=False)
    step = _backend("openrouter", "moonshotai/kimi-k3")

    assert compaction_budget(step, step, source=source, cost_budget=_RAISED) == 4096

    (line,) = _fallback_lines(warnings_seen)
    assert "catalog not warm yet" in line
    assert "moonshotai/kimi-k3" in line


def test_the_same_miss_logs_again_once_the_catalog_is_warm(warnings_seen: list[str]) -> None:
    source = _FakeWindows({}, catalog_warm=False)
    step = _backend("openrouter", "moonshotai/kimi-k3")
    compaction_budget(step, step, source=source)
    source.catalog_warm = True
    compaction_budget(step, step, source=source)
    compaction_budget(step, step, source=source)

    lines = _fallback_lines(warnings_seen)
    assert len(lines) == 2, lines
    assert "catalog not warm yet" in lines[0]
    assert "not in any metadata table" in lines[1]


def test_a_failed_catalog_fetch_is_named_as_the_reason(warnings_seen: list[str]) -> None:
    """A failed fetch leaves an empty, "warm" index: the miss is the catalog's, not the
    tables', so the operator looks at the catalog instead of adding a table row."""
    source = _FakeWindows({}, catalog_warm=True, catalog_fetch_failed=True)
    step = _backend("openrouter", "moonshotai/kimi-k3")

    assert compaction_budget(step, step, source=source, cost_budget=_RAISED) == 4096

    (line,) = _fallback_lines(warnings_seen)
    assert "catalog unavailable" in line
    assert "not in any metadata table" not in line


def test_small_windows_keep_their_r9_314_budgets() -> None:
    """Half the window is what R9-314 already gave a window up to 8,192 (the reserve was
    never allowed below half of it), so small windows compact exactly as before."""
    for window, expected in ((6_000, 3_000), (4_096, 2_048), (8_192, 4_096), (8_193, 4_096)):
        source = _FakeWindows({"acme/small-window": window})
        step = _backend("acme", "small-window")
        assert compaction_budget(step, step, source=source) == expected, window


def test_a_failing_source_falls_back_instead_of_failing_the_run(
    warnings_seen: list[str],
) -> None:
    step = _backend("acme", "wide-model")

    budget = compaction_budget(step, step, source=_BrokenSource(), cost_budget=_RAISED)
    compaction_budget(step, step, source=_BrokenSource(), cost_budget=_RAISED)

    assert budget == FALLBACK_CONTEXT_WINDOW
    lookup_lines = [line for line in warnings_seen if "lookup failed" in line]
    assert len(lookup_lines) == 1, warnings_seen


def test_an_explicit_backend_max_tokens_is_the_budget_as_before() -> None:
    """A backend that states its own window is believed over the tables and the knob,
    exactly as before R9-314 (budget = ``max_tokens``), with or without an override."""
    source = _FakeWindows({"acme/wide-model": _WIDE})
    step = _backend("acme", "wide-model")
    step.max_tokens = 30  # type: ignore[attr-defined]

    assert compaction_budget(step, step, source=source) == 30
    assert compaction_budget(step, step, source=source, cost_budget=50_000) == 30
    step.max_tokens = 60_000  # type: ignore[attr-defined]
    assert compaction_budget(step, step, source=source) == 60_000


def test_a_budget_that_is_not_positive_is_refused() -> None:
    step = _backend("acme", "wide-model")
    with pytest.raises(ValueError, match="compaction budget"):
        compaction_budget(step, step, cost_budget=0)


def test_without_a_source_the_static_tables_answer() -> None:
    """Bare loops (CLI, tests) get the zero-network static tables, like the pricer."""
    from persona.backends.metadata import STATIC_MODEL_METADATA

    expected = STATIC_MODEL_METADATA["anthropic/claude-sonnet-4-6"].context_length
    step = _backend("anthropic", "claude-sonnet-4-6")

    budget = compaction_budget(step, step, cost_budget=10_000_000)

    assert budget == expected - REPLY_RESERVE_TOKENS
    assert compaction_budget(step, step) == expected // 2


# ----- the loop -------------------------------------------------------------


def _resp(content: str) -> ChatResponse:
    return ChatResponse(
        content=content,
        tool_calls=[],
        usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        model="m",
        provider="acme",
        latency_ms=1.0,
    )


def _reasoning_then_final(steps: int, tokens_per_step: int) -> list[ChatResponse]:
    return [*(_resp(_words(tokens_per_step)) for _ in range(steps)), _resp("[FINAL] done")]


def _loop(
    step: ScriptedBackend,
    summariser: object,
    *,
    source: _FakeWindows | None,
    budget: int | None = None,
) -> AgenticLoop:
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
    extra = {} if budget is None else {"compaction_budget_tokens": budget}
    return AgenticLoop(
        persona=Persona(
            persona_id="astrid",
            identity=PersonaIdentity(name="Astrid", role="researcher", background="b"),
        ),
        stores=stores,  # type: ignore[arg-type]
        toolbox=Toolbox([], allow_list=None),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        metadata_source=source,
        **extra,  # type: ignore[arg-type]
    )


async def _sizes_and_compactions(
    model: str, source: _FakeWindows, *, budget: int | None = None, steps: int = 6
) -> tuple[list[int], int]:
    script = _reasoning_then_final(steps=steps, tokens_per_step=1_500)
    step = _backend("acme", model, script)
    summariser = _backend("acme", "small-model")
    run = await _loop(step, summariser, source=source, budget=budget).run("research it")
    assert run.status is RunStatus.COMPLETED
    return [_rendered_tokens(c) for c in step.chat_contexts], summariser.chat_calls


@pytest.mark.asyncio
async def test_by_default_a_128k_run_no_longer_compacts_at_4096() -> None:
    """The R9-335 regression guard: the run that compacted under the old 4,096 default
    (and still does with 4,096 set explicitly, or with an unknown model) is left whole
    against a known 128k window, because its context never reaches 40% of it."""
    wide = _FakeWindows({"acme/wide-model": _WIDE, "acme/small-model": _WIDE})

    sizes, compactions = await _sizes_and_compactions("wide-model", wide)
    old = await _sizes_and_compactions("wide-model", wide, budget=4096)
    unknown = await _sizes_and_compactions("mystery-model", _FakeWindows({}))

    assert compactions == 0
    assert old == unknown
    assert old[1] >= 1, "never compacted at 4,096; this guard measures nothing"
    assert max(sizes) > max(old[0])  # the context it keeps is the fidelity it buys


@pytest.mark.asyncio
async def test_by_default_a_run_compacts_near_40_percent_of_its_window() -> None:
    window = 20_000
    source = _FakeWindows({"acme/twenty-k": window, "acme/small-model": _WIDE})

    sizes, compactions = await _sizes_and_compactions("twenty-k", source, steps=10)

    assert compactions >= 1, "never compacted; the 40% trigger was not reached"
    assert max(sizes) > _threshold(FALLBACK_CONTEXT_WINDOW) + 1_000  # past the old trigger
    assert max(sizes) <= int(window * 0.4) + 1_600, sizes  # caught within one step


@pytest.mark.asyncio
async def test_a_raised_budget_compacts_near_the_budget() -> None:
    source = _FakeWindows({"acme/wide-model": _WIDE, "acme/small-model": _WIDE})
    budget = 9_000

    sizes, compactions = await _sizes_and_compactions("wide-model", source, budget=budget, steps=10)
    _old_sizes, old_compactions = await _sizes_and_compactions(
        "wide-model", source, budget=4096, steps=10
    )

    assert compactions >= 1, "never compacted; the budget was not reached"
    assert compactions < old_compactions  # the knob is what the owner trades cost for
    assert max(sizes) > _threshold(FALLBACK_CONTEXT_WINDOW) + 2_000  # grew past 4,096's
    assert max(sizes) <= _threshold(budget) + 1_600, sizes  # caught within one step


@pytest.mark.asyncio
async def test_a_raised_budget_is_bounded_by_the_window_in_a_run() -> None:
    source = _FakeWindows({"acme/narrow-model": 8_000, "acme/small-model": _WIDE})
    bound = _threshold(8_000 - REPLY_RESERVE_TOKENS)

    sizes, compactions = await _sizes_and_compactions(
        "narrow-model", source, budget=_RAISED, steps=8
    )

    assert compactions >= 1
    assert max(sizes) <= bound + 1_600, (bound, sizes)


@pytest.mark.asyncio
async def test_a_raised_budget_with_an_unknown_model_keeps_the_4096_fallback() -> None:
    source = _FakeWindows({"acme/small-model": _WIDE})

    raised = await _sizes_and_compactions("mystery-model", source, budget=_RAISED)
    default = await _sizes_and_compactions("mystery-model", source)

    assert raised == default


class _BudgetSpyPruner(ToolResultPruner):
    """A default (following) pruner that records the budget the loop hands it."""

    def __init__(self) -> None:
        super().__init__()
        self.budgets: list[int | None] = []

    def should_prune(
        self,
        context: Sequence[ConversationMessage],
        *,
        budget: int | None = None,
        at_most: int | None = None,
    ) -> bool:
        self.budgets.append(budget)
        return super().should_prune(context, budget=budget, at_most=at_most)


@pytest.mark.asyncio
async def test_the_pruner_follows_a_metadata_sized_budget_in_a_run() -> None:
    """No backend states ``max_tokens`` here: the budget the pruner follows is the one the
    metadata sizes, half the smallest window of the step and summariser chains."""
    source = _FakeWindows({"acme/wide-model": _WIDE, "acme/small-model": 40_000})
    step = _backend("acme", "wide-model", _reasoning_then_final(steps=3, tokens_per_step=200))
    loop = _loop(step, _backend("acme", "small-model"), source=source)
    spy = _BudgetSpyPruner()
    loop._pruner = spy

    run = await loop.run("research it")

    assert run.status is RunStatus.COMPLETED
    assert spy.budgets
    assert set(spy.budgets) == {20_000}


class _RaisingRegistryCache(dict[str, object]):
    """A tier cache whose background tier blows up when read."""

    def __getitem__(self, key: str) -> object:
        if key == "small":
            raise RuntimeError("background tier exploded")
        return super().__getitem__(key)


@pytest.mark.asyncio
async def test_a_failing_background_tier_never_fails_the_run(warnings_seen: list[str]) -> None:
    """The budget's read of the background tier is best-effort. The run stays small, so
    no compaction (which needs that tier for real) is ever attempted."""
    for _ in range(2):
        script = _reasoning_then_final(steps=4, tokens_per_step=300)
        step = _backend("acme", "wide-model", script)
        loop = _loop(
            step,
            _backend("acme", "small-model"),
            source=_FakeWindows({"acme/wide-model": _WIDE}),
            budget=_RAISED,
        )
        loop._tiers._cache = _RaisingRegistryCache(loop._tiers._cache)  # type: ignore[assignment]
        # The step tier is cached under "frontier"; only the summariser lookup fails.
        run = await loop.run("research it")
        assert run.status is RunStatus.COMPLETED, run.error

    lines = [line for line in warnings_seen if "background tier" in line]
    assert len(lines) == 1, warnings_seen


@pytest.mark.asyncio
async def test_the_fallback_logs_once_across_runs(warnings_seen: list[str]) -> None:
    for _ in range(2):
        await _sizes_and_compactions("mystery-model", _FakeWindows({}), steps=4)

    assert len(_fallback_lines(warnings_seen)) == 1, warnings_seen
