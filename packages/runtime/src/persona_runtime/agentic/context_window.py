"""The budget the agentic loop compacts against (R9-314, R9-335).

The :class:`~persona_runtime.agentic.compactor.StepHistoryCompactor` fires at 80% of a
token budget. That budget used to be ``getattr(backend, "max_tokens", 4096)``, and no
production backend exposes ``max_tokens``, so every run compacted against 4,096 tokens.
R9-314 made it ``min(cost budget, window bound)`` with the cost budget still defaulting to
4,096. A paid eval (R9-335) then found that compacting on almost every step costs the task
itself (1/6 tasks at 4,096, 3/6 at 8,192, 4/6 at 16,384), so the owner raised it, following
Anthropic's practice of compacting at about 40% of the window (400k on a 1M window).

The rule::

    window bound = usable(smallest known window)   or the fallback when any is unknown
    budget       = override if set, else DEFAULT_WINDOW_SHARE x smallest known window
                   (the fallback when any window is unknown)
    result       = min(budget, window bound)

(A backend that states its own ``max_tokens`` is the one exception: that number is the
budget, exactly as before. No production backend states one; test fakes and local
backends may.)

- **The default** is :data:`DEFAULT_WINDOW_SHARE` (half) of the smallest known window, so
  the compactor, firing at 80% of the budget, starts at 40% of the window: 51,200 tokens on
  a 128k window, 80,000 on 200k, 400,000 on 1M. This costs more per run than the old 4,096
  (every frontier step carries the larger context; the eval measured about 40% more at
  16k), and it is what buys the task success back.
- **The override** is the owner's knob (``PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS`` in
  the api), an absolute token count. Unset means window-relative; set means
  ``min(knob, window bound)``, so an env file that still says 4096 keeps meaning 4,096.
- **The window bound** is a hard upper limit, so neither can exceed what every model that
  may read the context accepts:

  1. Every member of the step tier's chain (the next step can land on any of
     them) and of the background tier (a compaction hands the middle of the context to
     it) is looked up in the metadata the runtime prices with
     (:func:`persona_runtime.cost.served_model_metadata`: static tables first, the
     OpenRouter catalog for coverage, never a network fetch on the run path). The bound
     is the smallest window, minus :data:`REPLY_RESERVE_TOKENS` for the reply, the tool
     schemas and tokenizer drift (never below half the window).
  2. If ANY member's window is unknown, or the background tier cannot be read, both the
     bound and the default are the conservative :data:`FALLBACK_CONTEXT_WINDOW`: an
     unknown fallback may be the small one. One WARNING per model set per process,
     naming whether the catalog is still cold (wait), its fetch failed (check the
     catalog), or the model is in no table (add it).

Small windows compact as they did under R9-314: the reserve was never allowed below half
the window, so a window up to 8,192 already compacted against half of it (a 6,000 window
against 3,000, an 8,192 window against 4,096). Only windows above 8,192 move.

The pruner (Spec W1, D-W1-13) trims old tool results on cost. Since R9-335 its default
ceiling IS this budget, so it never trims before compaction would fire. The per-step cost
bound is then this budget itself; the pruner is a backstop for the steps where compaction
does not run, chiefly a step whose compaction summary failed, where the loop has it trim
at the compaction trigger instead so the context still shrinks. With its ceiling at 0
(pruning off) the context is still bounded here, by the window bound.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal

from persona.logging import get_logger

from persona_runtime.cost import served_model_metadata

if TYPE_CHECKING:
    from persona.backends import ChatBackend

    from persona_runtime.cost import CostSource

__all__ = [
    "DEFAULT_WINDOW_SHARE",
    "FALLBACK_CONTEXT_WINDOW",
    "REPLY_RESERVE_TOKENS",
    "compaction_budget",
    "warn_summariser_unavailable",
]

_logger = get_logger("agentic.context_window")

#: The conservative budget and window bound when any model's window is unknown. Kept at
#: the pre-R9-335 4,096 on purpose: an unknown model may have a small window, and a guess
#: that is too large overflows it, which fails the step rather than costing a compaction.
FALLBACK_CONTEXT_WINDOW: Final[int] = 4096
#: The default budget as a share of the smallest known window (R9-335). The compactor
#: fires at 80% of the budget, so half the window starts compaction at 40% of it.
DEFAULT_WINDOW_SHARE: Final[float] = 0.5
#: Held back from a known window for the reply, the tool schemas and tokenizer drift.
REPLY_RESERVE_TOKENS: Final[int] = 4096

#: Stands in for a background tier that could not be read: an unknown window.
_UNRESOLVED_SUMMARISER: Final[tuple[str, str]] = ("background-tier", "unresolved")

_MissReason = Literal["catalog not warm yet", "catalog unavailable", "not in any metadata table"]

#: What has been logged, so each condition is reported once per process.
_warned_unknown: set[tuple[tuple[tuple[str, str], ...], _MissReason]] = set()
_warned_failed: set[tuple[str, str]] = set()
_warned_summariser: set[str] = set()


def _reset_warnings() -> None:
    """Forget what has been logged (tests)."""
    _warned_unknown.clear()
    _warned_failed.clear()
    _warned_summariser.clear()


def warn_summariser_unavailable(exc: BaseException) -> None:
    """Log, once per process, that the background tier could not be read for the budget."""
    name = type(exc).__name__
    if name in _warned_summariser:
        return
    _warned_summariser.add(name)
    _logger.warning(
        "background tier unavailable for the compaction budget; treating its context "
        "window as unknown error={error}",
        error=name,
    )


def _members(backend: ChatBackend | None) -> tuple[tuple[str, str], ...]:
    """The ``(provider, model)`` pairs that may serve a call through ``backend``.

    A multi-model chain lists its members; a bare backend is its own only member; a
    backend that could not be resolved is one unknown member.
    """
    if backend is None:
        return (_UNRESOLVED_SUMMARISER,)
    subs = getattr(backend, "backends", None)
    if isinstance(subs, list | tuple) and subs:
        return tuple((sub.provider_name, sub.model_name) for sub in subs)
    return ((backend.provider_name, backend.model_name),)


def _window_of(pair: tuple[str, str], source: CostSource | None) -> int | None:
    """The model's known context window, or ``None`` when it is not known."""
    if pair == _UNRESOLVED_SUMMARISER:
        return None
    provider, model = pair
    try:
        metadata = served_model_metadata(provider, model, source=source)
    except Exception as exc:  # noqa: BLE001 - a broken lookup must not end the run
        if pair not in _warned_failed:
            _warned_failed.add(pair)
            _logger.warning(
                "context window lookup failed provider={provider} model={model} error={error}",
                provider=provider,
                model=model,
                error=type(exc).__name__,
            )
        return None
    return None if metadata is None else metadata.context_length


def _miss_reason(source: CostSource | None) -> _MissReason:
    """Why a lookup missed: a failed or cold catalog, or a model no table carries."""
    if getattr(source, "catalog_fetch_failed", None) is True:
        return "catalog unavailable"
    if getattr(source, "catalog_warm", None) is False:
        return "catalog not warm yet"
    return "not in any metadata table"


def _warn_unknown(unknown: tuple[tuple[str, str], ...], reason: _MissReason) -> None:
    key = (unknown, reason)
    if key in _warned_unknown:
        return
    _warned_unknown.add(key)
    _logger.warning(
        "context window unknown for {models} ({reason}); agentic compaction is bounded "
        "by the {fallback} token fallback",
        models=", ".join(f"{provider}/{model}" for provider, model in unknown),
        reason=reason,
        fallback=FALLBACK_CONTEXT_WINDOW,
    )


def _usable(window: int) -> int:
    """The part of a known window the context may fill: the reserve held back.

    Never below half the window, so a small window still leaves room to work in.
    """
    return max(window - REPLY_RESERVE_TOKENS, window // 2)


def _smallest_window(
    step_backend: ChatBackend, summariser: ChatBackend | None, source: CostSource | None
) -> int | None:
    """The smallest window of every model that may read the context, or ``None`` if any is
    unknown (then logged once per model set and reason)."""
    members = tuple(dict.fromkeys((*_members(step_backend), *_members(summariser))))
    windows = {pair: _window_of(pair, source) for pair in members}
    unknown = tuple(pair for pair, window in windows.items() if window is None)
    if unknown:
        _warn_unknown(unknown, _miss_reason(source))
        return None
    return min(window for window in windows.values() if window is not None)


def compaction_budget(
    step_backend: ChatBackend,
    summariser: ChatBackend | None,
    *,
    source: CostSource | None = None,
    cost_budget: int | None = None,
) -> int:
    """The token budget the step-history compactor sizes its threshold from.

    Args:
        step_backend: The backend the run's next step goes through.
        summariser: The background-tier backend a compaction is summarised on, or
            ``None`` when it could not be read (an unknown window).
        source: The metadata chain, or ``None`` for the zero-network static tables.
        cost_budget: The owner's absolute override, in tokens, or ``None`` (the default)
            for the window-relative budget.

    Returns:
        The backend's own stated ``max_tokens`` when it has one (the behaviour before
        R9-314). Otherwise ``min(cost_budget, usable window)`` when an override is set,
        else ``DEFAULT_WINDOW_SHARE`` of the smallest window (bounded by the usable
        window); :data:`FALLBACK_CONTEXT_WINDOW` stands in for both when any window is
        unknown. The compactor fires at 80% of it.

    Raises:
        ValueError: ``cost_budget`` is set and not positive.
    """
    if cost_budget is not None and cost_budget <= 0:
        msg = f"the compaction budget must be positive, got {cost_budget}"
        raise ValueError(msg)
    explicit = getattr(step_backend, "max_tokens", None)
    if isinstance(explicit, int) and not isinstance(explicit, bool) and explicit > 0:
        return explicit
    window = _smallest_window(step_backend, summariser, source)
    if window is None:
        bound = FALLBACK_CONTEXT_WINDOW
        default = FALLBACK_CONTEXT_WINDOW
    else:
        bound = _usable(window)
        default = max(1, int(window * DEFAULT_WINDOW_SHARE))
    budget = default if cost_budget is None else cost_budget
    return min(budget, bound)
