"""Command line for the compaction eval: ``python -m tools.compaction_eval``.

Exactly one mode is required:

* ``--fake`` runs everything against deterministic fakes. Free; ``--max-usd`` optional
  (it caps the would-be cost of the fake tokens, which exercises the guard).
* ``--plan`` reads the app's tier configuration, makes no request, and prints the tiers'
  per-token prices, the effective budgets and (with ``--from-results``) what a fake run's
  tokens would cost on the configured tiers.
* ``--real`` is the paid run. It needs ``--max-usd`` (no default; the guard trips at 90% of
  it), and refuses to start when a budget would be clamped by an unknown context window
  (``--allow-clamped-budget``) or a tier is not fully priced (``--allow-unpriced``).

``--arms`` lists what to compare: ``4096,8192,16384,16384:noprune`` runs three production
arms (the configured prune ceiling) and one with the pruner off. The fixed prompt (floor
and tool schemas) is padded to the size measured on a shipped persona unless
``--floor-tokens`` / ``--schema-tokens`` say otherwise.

Results land in ``--out`` (default ``tools/compaction_eval/results/<mode>-<utc time>/``,
which git ignores): ``results.jsonl`` (one run per line, written as each run ends) and
``summary.md``.

Exit codes: 0 done, 2 bad arguments or configuration, 3 stopped by the spend cap, 4 a run
ended in error (only its error class is printed).
"""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final

from persona.backends import BackendConfig
from persona_runtime.agentic.pruner import DEFAULT_COST_CEILING_TOKENS
from persona_runtime.tier import TierConfig, TierRegistry

from tools.compaction_eval.failures import DEFAULT_RETRY_DELAYS_S, RetryPolicy
from tools.compaction_eval.fake_backends import (
    FAKE_FRONTIER_IDENTITY,
    FAKE_SMALL_IDENTITY,
    FakeAgentBackend,
    FakeSummariserBackend,
)
from tools.compaction_eval.floor import measure_production_fixed_prompt
from tools.compaction_eval.harness import (
    Arm,
    EvalConfig,
    RunErroredError,
    parse_arms,
    run_matrix,
)
from tools.compaction_eval.prices import (
    TierPrice,
    estimate_from_records,
    estimate_run_usd,
    tier_prices,
)
from tools.compaction_eval.real import runtime_logs_silenced
from tools.compaction_eval.resume import Prior, ResumeError, load_prior
from tools.compaction_eval.spend import (
    TRIP_FRACTION,
    SpendCapExceededError,
    SpendCapRefusedError,
    SpendGuard,
)
from tools.compaction_eval.summary import (
    RunRecord,
    format_per_task,
    format_summary,
    load_records,
    summarise,
)
from tools.compaction_eval.tasks import EvalTask, UnknownTaskError, all_tasks

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from persona_runtime.cost import CostSource

__all__ = ["fake_registry", "main", "parse_args"]

DEFAULT_ARMS: Final = "4096,8192,16384"
#: Production's agentic loop stops a run at 20 steps.
DEFAULT_MAX_STEPS: Final = 20
EXIT_OK: Final = 0
EXIT_USAGE: Final = 2
EXIT_SPEND_CAP: Final = 3
EXIT_RUN_ERROR: Final = 4
_RESULTS_ROOT: Final = Path(__file__).resolve().parent / "results"


def _arms(text: str) -> tuple[Arm, ...]:
    try:
        return parse_arms(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m tools.compaction_eval", description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fake", action="store_true", help="deterministic fakes, zero cost")
    mode.add_argument("--plan", action="store_true", help="prices and estimate, no request")
    mode.add_argument("--real", action="store_true", help="the paid run (needs --max-usd)")
    parser.add_argument("--max-usd", type=float, default=None, help="hard spend cap in USD")
    parser.add_argument("--arms", type=_arms, default=_arms(DEFAULT_ARMS))
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--tasks", default=None, help="comma-separated task ids (default all)")
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    parser.add_argument(
        "--prune-ceiling",
        type=int,
        default=None,
        help="the pruner's token ceiling (default: the api config's; 0 turns pruning off)",
    )
    parser.add_argument("--floor-tokens", type=int, default=None, help="fixed floor size")
    parser.add_argument("--schema-tokens", type=int, default=None, help="tool schema size")
    parser.add_argument("--env-file", type=Path, default=None, help=".env to load (real/plan)")
    parser.add_argument("--out", type=Path, default=None, help="results directory")
    parser.add_argument("--from-results", type=Path, default=None, help="plan: a results.jsonl")
    parser.add_argument("--allow-clamped-budget", action="store_true")
    parser.add_argument("--allow-unpriced", action="store_true")
    parser.add_argument(
        "--leaf-retries",
        type=int,
        default=len(DEFAULT_RETRY_DELAYS_S),
        help="retries of a transient provider error at the leaf (waits 2s, 8s, 20s)",
    )
    parser.add_argument("--pause-s", type=float, default=0.0, help="wait between two runs")
    parser.add_argument(
        "--resume",
        type=Path,
        nargs="+",
        default=None,
        metavar="DIR",
        help="reuse finished runs from these results directories; run only the rest",
    )
    parser.add_argument("--verbose", action="store_true", help="fake: keep runtime log lines")
    args = parser.parse_args(argv)
    if args.real and args.max_usd is None:
        parser.error("--real requires --max-usd (there is no default spend cap)")
    if args.max_usd is not None and not (math.isfinite(args.max_usd) and args.max_usd > 0):
        parser.error("--max-usd must be a positive, finite number")
    if args.repeats <= 0 or args.max_steps <= 0:
        parser.error("--repeats and --max-steps must be positive")
    if not (math.isfinite(args.pause_s) and args.pause_s >= 0):
        parser.error("--pause-s must be a non-negative number")
    if args.resume is not None and args.plan:
        parser.error("--resume is a --fake / --real option")
    for name in ("prune_ceiling", "floor_tokens", "schema_tokens", "leaf_retries"):
        value = getattr(args, name)
        if value is not None and value < 0:
            parser.error(f"--{name.replace('_', '-')} must not be negative")
    if args.from_results is not None and not args.plan:
        parser.error("--from-results is a --plan option")
    return args


def fake_registry(task: EvalTask) -> TierRegistry:
    """A registry whose frontier and mid tiers are the task's fake agent; small summarises."""
    agent = FakeAgentBackend(task)
    summariser = FakeSummariserBackend()

    def config(name: str, identity: tuple[str, str], backend: object) -> TierConfig:
        provider, model = identity
        return TierConfig(
            name=name,
            backend_config=BackendConfig(provider=provider, model=model, api_key=None),  # type: ignore[arg-type]
            preconstructed_backend=backend,  # type: ignore[arg-type]
        )

    return TierRegistry(
        {
            "frontier": config("frontier", FAKE_FRONTIER_IDENTITY, agent),
            "mid": config("mid", FAKE_FRONTIER_IDENTITY, agent),
            "small": config("small", FAKE_SMALL_IDENTITY, summariser),
        }
    )


@dataclass(frozen=True)
class _Fixed:
    floor_tokens: int
    schema_tokens: int
    note: str


def _fixed_prompt(args: argparse.Namespace) -> _Fixed:
    """The fixed prompt targets: the overrides, or the size measured on a shipped persona."""
    if args.floor_tokens is not None and args.schema_tokens is not None:
        floor, schema, source = args.floor_tokens, args.schema_tokens, "given"
    else:
        measured = asyncio.run(measure_production_fixed_prompt())
        floor = measured.floor_tokens if args.floor_tokens is None else args.floor_tokens
        schema = measured.schema_tokens if args.schema_tokens is None else args.schema_tokens
        source = f"measured on kai_research: floor {measured.floor_tokens}, schemas " + str(
            measured.schema_tokens
        )
    note = f"fixed prompt padded to floor {floor} / tool schemas {schema} tokens ({source})"
    return _Fixed(floor_tokens=floor, schema_tokens=schema, note=note)


def _out_dir(args: argparse.Namespace, mode: str) -> Path:
    if args.out is not None:
        return Path(args.out)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return _RESULTS_ROOT / f"{mode}-{stamp}"


def _describe_prices(frontier: TierPrice, small: TierPrice) -> str:
    lines: list[str] = []
    for tier in (frontier, small):
        state = "priced" if tier.fully_priced else "NOT fully priced: conservative constants"
        lines.append(
            f"tier {tier.tier}: {len(tier.members)} member(s), {state}; counted at "
            f"${tier.input_usd_per_mtok:.2f} in / ${tier.output_usd_per_mtok:.2f} out per Mtok"
        )
        for member in tier.members:
            if member.input_usd_per_mtok is None:
                lines.append(f"  member {member.position}: no price in the metadata chain")
            else:
                lines.append(
                    f"  member {member.position}: ${member.input_usd_per_mtok:.2f} in / "
                    f"${member.output_usd_per_mtok:.2f} out per Mtok, window "
                    f"{member.context_window}"
                )
    return "\n".join(lines)


def _arms_line(config: EvalConfig) -> str:
    parts = [f"{a.label} (budget {a.budget}, prune {config.ceiling_for(a)})" for a in config.arms]
    return "arms: " + "; ".join(parts)


def _write_summary(out_dir: Path, records: Sequence[RunRecord], header: str) -> str:
    text = "\n\n".join(
        [
            header,
            "## Per arm",
            format_summary(summarise(records)),
            "## Per task (successes / mean compactions / mean prunes)",
            format_per_task(records),
        ]
    )
    (out_dir / "summary.md").write_text(text + "\n", encoding="utf-8")
    return text


def _recorder(out_dir: Path, total: int) -> tuple[list[RunRecord], Callable[[RunRecord], None]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "results.jsonl"
    path.write_text("", encoding="utf-8")
    seen: list[RunRecord] = []

    def on_record(record: RunRecord) -> None:
        seen.append(record)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(record.to_json() + "\n")
        spent = sum(r.cost_usd for r in seen)
        print(
            f"[{len(seen)}/{total}] task={record.task_id} arm={record.arm} "
            f"repeat={record.repeat} success={record.success} status={record.status} "
            f"steps={record.steps} compactions={record.compactions} prunes={record.prunes} "
            f"run=${record.cost_usd:.4f} cumulative=${spent:.4f}",
            flush=True,
        )

    return seen, on_record


@dataclass(frozen=True)
class _Plan:
    """Everything a matrix run needs besides the arguments."""

    tasks: tuple[EvalTask, ...]
    config: EvalConfig
    registry_for: Callable[[EvalTask], TierRegistry]
    source: CostSource | None
    prices: tuple[TierPrice, TierPrice]
    header: str


def _prior(args: argparse.Namespace, plan: _Plan) -> Prior:
    if args.resume is None:
        return Prior(records=(), read=0, cost_usd=0.0)
    return load_prior(
        args.resume,
        task_ids=[t.task_id for t in plan.tasks],
        arm_labels=[a.label for a in plan.config.arms],
        repeats=plan.config.repeats,
    )


def _execute(args: argparse.Namespace, plan: _Plan) -> int:
    config = plan.config
    try:
        prior = _prior(args, plan)
    except ResumeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE
    guard = SpendGuard(args.max_usd) if args.max_usd is not None else None
    frontier, small = plan.prices
    out_dir = _out_dir(args, config.mode)
    total = len(plan.tasks) * len(config.arms) * config.repeats - len(prior.records)
    if args.resume is not None:
        print(
            f"resuming: {len(prior.records)} finished run(s) reused from {prior.read} record(s) "
            f"(their spend ${prior.cost_usd:.4f}, not counted against --max-usd); "
            f"{total} to run"
        )
    records, on_record = _recorder(out_dir, total)
    fixed = (config.floor_tokens or 0) + (config.schema_tokens or 0)

    def estimate(task: EvalTask, arm: Arm) -> float:
        return estimate_run_usd(
            task,
            arm.budget,
            prune_ceiling=config.ceiling_for(arm),
            max_steps=config.max_steps,
            frontier=frontier,
            small=small,
            fixed_tokens=fixed,
        )

    code = EXIT_OK
    try:
        asyncio.run(
            run_matrix(
                plan.tasks,
                config,
                registry_for=plan.registry_for,
                metadata_source=plan.source,
                guard=guard,
                estimate_run_usd=estimate,
                on_record=on_record,
                skip=prior.keys,
                pause_s=args.pause_s,
                retry=RetryPolicy.with_retries(args.leaf_retries),
            )
        )
    except (SpendCapRefusedError, SpendCapExceededError) as exc:
        print(f"STOPPED by the spend cap: {exc}", file=sys.stderr)
        code = EXIT_SPEND_CAP
    except RunErroredError as exc:
        print(f"STOPPED: a run ended in error ({exc.error_class})", file=sys.stderr)
        code = EXIT_RUN_ERROR
    combined = [*prior.records, *records]
    header = plan.header
    if args.resume is not None:
        (out_dir / "combined.jsonl").write_text(
            "".join(r.to_json() + "\n" for r in combined), encoding="utf-8"
        )
        resumed = ", ".join(str(d) for d in args.resume)
        header += (
            f"\n\nCombined over this run and {len(prior.records)} finished run(s) resumed "
            f"from: {resumed}. Spend of the reused runs ${prior.cost_usd:.4f}."
        )
    text = _write_summary(out_dir, combined, header)
    print("\n" + text)
    print(f"\nresults: {out_dir}")
    return code


def _config(args: argparse.Namespace, mode: str, prune_ceiling: int, fixed: _Fixed) -> EvalConfig:
    return EvalConfig(
        mode=mode,
        arms=tuple(args.arms),
        repeats=args.repeats,
        max_steps=args.max_steps,
        prune_ceiling=prune_ceiling,
        floor_tokens=fixed.floor_tokens,
        schema_tokens=fixed.schema_tokens,
    )


def _tasks(args: argparse.Namespace) -> tuple[EvalTask, ...]:
    ids = None if args.tasks is None else tuple(t.strip() for t in args.tasks.split(","))
    return all_tasks(ids)


def _main_fake(args: argparse.Namespace) -> int:
    try:
        tasks = _tasks(args)
    except UnknownTaskError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE
    fixed = _fixed_prompt(args)
    ceiling = DEFAULT_COST_CEILING_TOKENS if args.prune_ceiling is None else args.prune_ceiling
    config = _config(args, "fake", ceiling, fixed)
    header = (
        "# Compaction eval, fake mode\n\nDeterministic fake backends (priced as "
        f"{FAKE_FRONTIER_IDENTITY[1]} / {FAKE_SMALL_IDENTITY[1]} from the static tables). "
        f"Default prune ceiling {ceiling}; {_arms_line(config)}. Max steps "
        f"{config.max_steps}. {fixed.note}. Success rates here say nothing about real "
        "models; the token, compaction and prune counts are the point."
    )
    plan = _Plan(
        tasks=tasks,
        config=config,
        registry_for=fake_registry,
        source=None,
        prices=tier_prices(fake_registry(tasks[0]), None),
        header=header,
    )
    return _execute(args, plan)


@dataclass(frozen=True)
class _Composed:
    registry: TierRegistry
    openrouter_mode: str
    source: CostSource
    prune_ceiling: int
    effective: dict[int, int]


def _compose_real(args: argparse.Namespace, *, probe: bool, warm: bool) -> _Composed:
    """Registry, OpenRouter mode, metadata chain, prune ceiling and effective budgets.

    Raises:
        ConfigurationError: anything failed to compose (reported by class name only).
    """
    from tools.compaction_eval.composition import effective_budget
    from tools.compaction_eval.real import (
        ConfigurationError,
        build_metadata_source,
        build_real_registry,
        configured_prune_ceiling,
        load_env_file,
    )

    if load_env_file(args.env_file) is None:
        msg = "no .env found above the working directory; pass --env-file"
        raise ConfigurationError(msg)
    registry, mode = build_real_registry(probe_openrouter=probe)
    source = build_metadata_source(warm_catalog=warm)
    ceiling = configured_prune_ceiling() if args.prune_ceiling is None else args.prune_ceiling
    try:
        budgets = sorted({arm.budget for arm in args.arms})
        effective = {b: effective_budget(registry, b, source) for b in budgets}
    except Exception as exc:  # noqa: BLE001 - class name only, never the message
        msg = f"the step or background tier did not resolve ({type(exc).__name__})"
        raise ConfigurationError(msg) from None
    return _Composed(registry, mode, source, ceiling, effective)


def _describe_budgets(effective: dict[int, int], ceiling: int) -> str:
    parts = [f"{b} -> {e}" + ("" if b == e else " (CLAMPED)") for b, e in effective.items()]
    return f"effective compaction budgets: {', '.join(parts)}; default prune ceiling {ceiling}"


def _prepare_real(
    args: argparse.Namespace, *, probe: bool, warm: bool
) -> tuple[_Composed, tuple[TierPrice, TierPrice], tuple[EvalTask, ...]] | None:
    """Compose and describe; ``None`` (after printing why) when it cannot."""
    from tools.compaction_eval.real import ConfigurationError

    try:
        tasks = _tasks(args)
        composed = _compose_real(args, probe=probe, warm=warm)
        prices = tier_prices(composed.registry, composed.source)
    except (ConfigurationError, UnknownTaskError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return None
    except Exception as exc:  # noqa: BLE001 - class name only, never the message
        print(f"ERROR: the configuration did not compose ({type(exc).__name__})", file=sys.stderr)
        return None
    print(f"openrouter subscription mode: {composed.openrouter_mode}")
    print(_describe_prices(*prices))
    print(_describe_budgets(composed.effective, composed.prune_ceiling))
    return composed, prices, tasks


def _refusal(args: argparse.Namespace, composed: _Composed, prices: tuple[TierPrice, ...]) -> str:
    """Why the paid run must not start, or ``""``."""
    if any(b != e for b, e in composed.effective.items()) and not args.allow_clamped_budget:
        return (
            "a budget is clamped by an unknown or small context window, so the arms would "
            "not differ; fix the metadata or pass --allow-clamped-budget"
        )
    if not all(p.fully_priced for p in prices) and not args.allow_unpriced:
        return (
            "a tier has a model the metadata chain cannot price, so the cap could only count "
            "it conservatively; add its price or pass --allow-unpriced"
        )
    return ""


def _main_real(args: argparse.Namespace) -> int:
    prepared = _prepare_real(args, probe=True, warm=True)
    if prepared is None:
        return EXIT_USAGE
    composed, prices, tasks = prepared
    refusal = _refusal(args, composed, prices)
    if refusal:
        print(f"ERROR: {refusal}", file=sys.stderr)
        return EXIT_USAGE
    fixed = _fixed_prompt(args)
    config = _config(args, "real", composed.prune_ceiling, fixed)
    header = (
        "# Compaction eval, real mode\n\nThe app's configured frontier and small tiers. "
        f"Spend cap ${args.max_usd:.2f} (trips at {TRIP_FRACTION:.0%}). "
        f"{_describe_budgets(composed.effective, composed.prune_ceiling)}; "
        f"{_arms_line(config)}. Max steps {config.max_steps}. {fixed.note}."
    )
    registry = composed.registry
    plan = _Plan(
        tasks=tasks,
        config=config,
        registry_for=lambda _task: registry,
        source=composed.source,
        prices=prices,
        header=header,
    )
    return _execute(args, plan)


def _describe_estimate(path: Path, repeats: int, frontier: TierPrice, small: TierPrice) -> str:
    records = load_records(path)
    if not records:
        return f"{path} holds no runs; nothing to estimate"
    scale = repeats / (max(r.repeat for r in records) + 1)
    totals = estimate_from_records(records, frontier, small)
    lines = [f"estimate for {repeats} repeat(s) from the token counts in {path}:"]
    lines.extend(f"  arm {arm}: ${usd * scale:.2f}" for arm, usd in totals.items())
    lines.append(f"  total: ${sum(totals.values()) * scale:.2f}")
    return "\n".join(lines)


def _main_plan(args: argparse.Namespace) -> int:
    prepared = _prepare_real(args, probe=False, warm=False)
    if prepared is None:
        return EXIT_USAGE
    composed, (frontier, small), tasks = prepared
    refusal = _refusal(args, composed, (frontier, small))
    if refusal:
        print(f"NOTE: --real would refuse: {refusal}")
    fixed = _fixed_prompt(args)
    config = _config(args, "plan", composed.prune_ceiling, fixed)
    dearest = max(
        estimate_run_usd(
            t,
            a.budget,
            prune_ceiling=config.ceiling_for(a),
            max_steps=config.max_steps,
            frontier=frontier,
            small=small,
            fixed_tokens=fixed.floor_tokens + fixed.schema_tokens,
        )
        for t in tasks
        for a in config.arms
    )
    print(f"{fixed.note}; {_arms_line(config)}")
    print(f"before-run reserve for the dearest run: ${dearest:.2f}")
    if args.from_results is not None:
        print(_describe_estimate(args.from_results, args.repeats, frontier, small))
    return EXIT_OK


def main(argv: Sequence[str] | None = None, *, silence_logs: bool = False) -> int:
    """Run the command line. ``silence_logs`` (``__main__`` sets it) scopes the log switch.

    Called from tests it leaves logging alone: loguru's switch is process-wide.
    """
    args = parse_args(argv)
    quiet = silence_logs and not (args.fake and args.verbose)
    with runtime_logs_silenced(enabled=quiet):
        if args.fake:
            return _main_fake(args)
        if args.plan:
            return _main_plan(args)
        return _main_real(args)
