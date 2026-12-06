"""Command line for the compaction eval: ``python -m tools.compaction_eval``.

Exactly one mode is required:

* ``--fake`` runs everything against deterministic fakes. Free; ``--max-usd`` optional
  (it caps the would-be cost of the fake tokens, which exercises the guard).
* ``--plan`` reads the app's tier configuration, makes no request, and prints the tiers'
  per-token prices, the effective budgets and (with ``--from-results``) what a fake run's
  tokens would cost on the configured tiers.
* ``--real`` is the paid run. It needs ``--max-usd`` (no default) and refuses to start
  when a requested budget would be clamped by an unknown context window.

Results land in ``--out`` (default ``tools/compaction_eval/results/<mode>-<utc time>/``,
which git ignores): ``results.jsonl`` (one run per line, written as each run ends) and
``summary.md``.

Exit codes: 0 done, 2 bad arguments or configuration, 3 stopped by the spend cap.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final

from persona.backends import BackendConfig
from persona_runtime.agentic.pruner import DEFAULT_COST_CEILING_TOKENS
from persona_runtime.tier import TierConfig, TierRegistry

from tools.compaction_eval.fake_backends import (
    FAKE_FRONTIER_IDENTITY,
    FAKE_SMALL_IDENTITY,
    FakeAgentBackend,
    FakeSummariserBackend,
)
from tools.compaction_eval.harness import EvalConfig, effective_budget, run_matrix
from tools.compaction_eval.prices import (
    TierPrice,
    estimate_from_records,
    estimate_run_usd,
    tier_prices,
)
from tools.compaction_eval.spend import (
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
from tools.compaction_eval.tasks import EvalTask, all_tasks

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from persona_runtime.cost import CostSource

__all__ = ["fake_registry", "main", "parse_args"]

DEFAULT_BUDGETS: Final = (4096, 8192, 16384)
DEFAULT_MAX_STEPS: Final = 30
EXIT_OK: Final = 0
EXIT_USAGE: Final = 2
EXIT_SPEND_CAP: Final = 3
_RESULTS_ROOT: Final = Path(__file__).resolve().parent / "results"


def _budgets(text: str) -> tuple[int, ...]:
    try:
        values = tuple(int(part) for part in text.split(",") if part.strip())
    except ValueError:
        msg = f"budgets are comma-separated integers, got {text!r}"
        raise argparse.ArgumentTypeError(msg) from None
    if not values or any(v <= 0 for v in values):
        msg = "every budget must be a positive integer"
        raise argparse.ArgumentTypeError(msg)
    return values


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m tools.compaction_eval", description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fake", action="store_true", help="deterministic fakes, zero cost")
    mode.add_argument("--plan", action="store_true", help="prices and estimate, no request")
    mode.add_argument("--real", action="store_true", help="the paid run (needs --max-usd)")
    parser.add_argument("--max-usd", type=float, default=None, help="hard spend cap in USD")
    parser.add_argument("--budgets", type=_budgets, default=DEFAULT_BUDGETS)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--tasks", default=None, help="comma-separated task ids (default all)")
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    parser.add_argument(
        "--prune-ceiling",
        type=int,
        default=None,
        help="the pruner's token ceiling (default: the api config's, 0 turns pruning off)",
    )
    parser.add_argument("--env-file", type=Path, default=None, help=".env to load (real/plan)")
    parser.add_argument("--out", type=Path, default=None, help="results directory")
    parser.add_argument("--from-results", type=Path, default=None, help="plan: a results.jsonl")
    parser.add_argument(
        "--allow-clamped-budget",
        action="store_true",
        help="real: run even when a budget is clamped by an unknown context window",
    )
    parser.add_argument("--verbose", action="store_true", help="fake: keep runtime log lines")
    args = parser.parse_args(argv)
    if args.real and args.max_usd is None:
        parser.error("--real requires --max-usd (there is no default spend cap)")
    if args.max_usd is not None and not (math.isfinite(args.max_usd) and args.max_usd > 0):
        parser.error("--max-usd must be a positive, finite number")
    if args.repeats <= 0 or args.max_steps <= 0:
        parser.error("--repeats and --max-steps must be positive")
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


def _write_summary(out_dir: Path, records: Sequence[RunRecord], header: str) -> str:
    text = "\n\n".join(
        [
            header,
            "## Per budget",
            format_summary(summarise(records)),
            "## Per task (successes / mean compactions)",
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
            f"[{len(seen)}/{total}] task={record.task_id} budget={record.budget} "
            f"repeat={record.repeat} success={record.success} status={record.status} "
            f"steps={record.steps} compactions={record.compactions} "
            f"run=${record.cost_usd:.4f} cumulative=${spent:.4f}",
            flush=True,
        )

    return seen, on_record


def _execute(
    args: argparse.Namespace,
    tasks: Sequence[EvalTask],
    config: EvalConfig,
    *,
    registry_for: Callable[[EvalTask], TierRegistry],
    source: CostSource | None,
    prices: tuple[TierPrice, TierPrice],
    header: str,
) -> int:
    guard = SpendGuard(args.max_usd) if args.max_usd is not None else None
    frontier, small = prices
    out_dir = _out_dir(args, config.mode)
    total = len(tasks) * len(config.budgets) * config.repeats
    records, on_record = _recorder(out_dir, total)

    def estimate(task: EvalTask, budget: int) -> float:
        return estimate_run_usd(
            task, budget, prune_ceiling=config.prune_ceiling, frontier=frontier, small=small
        )

    code = EXIT_OK
    try:
        asyncio.run(
            run_matrix(
                tasks,
                config,
                registry_for=registry_for,
                metadata_source=source,
                guard=guard,
                estimate_run_usd=estimate,
                on_record=on_record,
            )
        )
    except (SpendCapRefusedError, SpendCapExceededError) as exc:
        print(f"STOPPED by the spend cap: {exc}", file=sys.stderr)
        code = EXIT_SPEND_CAP
    text = _write_summary(out_dir, records, header)
    print("\n" + text)
    print(f"\nresults: {out_dir}")
    return code


def _config(args: argparse.Namespace, mode: str, prune_ceiling: int) -> EvalConfig:
    return EvalConfig(
        mode=mode,
        budgets=tuple(args.budgets),
        repeats=args.repeats,
        max_steps=args.max_steps,
        prune_ceiling=prune_ceiling,
    )


def _tasks(args: argparse.Namespace) -> tuple[EvalTask, ...]:
    ids = None if args.tasks is None else tuple(t.strip() for t in args.tasks.split(","))
    return all_tasks(ids)


def _main_fake(args: argparse.Namespace) -> int:
    if not args.verbose:
        from tools.compaction_eval.real import silence_runtime_logs

        silence_runtime_logs()
    ceiling = DEFAULT_COST_CEILING_TOKENS if args.prune_ceiling is None else args.prune_ceiling
    config = _config(args, "fake", ceiling)
    tasks = _tasks(args)
    prices = tier_prices(fake_registry(tasks[0]), None)
    header = (
        "# Compaction eval, fake mode\n\nDeterministic fake backends (priced as "
        f"{FAKE_FRONTIER_IDENTITY[1]} / {FAKE_SMALL_IDENTITY[1]} from the static tables). "
        f"Prune ceiling {ceiling}, max steps {config.max_steps}. Success rates here say "
        "nothing about real models; the token counts and compaction counts are the point."
    )
    return _execute(
        args, tasks, config, registry_for=fake_registry, source=None, prices=prices, header=header
    )


def _compose_real(
    args: argparse.Namespace, *, probe: bool, warm: bool
) -> tuple[TierRegistry, CostSource, int, dict[int, int]]:
    """Registry, metadata chain, prune ceiling and effective budgets from the app config.

    Raises:
        ConfigurationError: anything failed to compose (reported by class name only).
    """
    from tools.compaction_eval.real import (
        ConfigurationError,
        build_metadata_source,
        build_real_registry,
        configured_prune_ceiling,
        load_env_file,
        silence_runtime_logs,
    )

    silence_runtime_logs()
    if load_env_file(args.env_file) is None:
        msg = "no .env found above the working directory; pass --env-file"
        raise ConfigurationError(msg)
    registry = build_real_registry(probe_openrouter=probe)
    source = build_metadata_source(warm_catalog=warm)
    ceiling = configured_prune_ceiling() if args.prune_ceiling is None else args.prune_ceiling
    try:
        effective = {b: effective_budget(registry, b, source) for b in args.budgets}
    except Exception as exc:  # noqa: BLE001 - class name only, never the message
        msg = f"the step or background tier did not resolve ({type(exc).__name__})"
        raise ConfigurationError(msg) from None
    return registry, source, ceiling, effective


def _describe_budgets(effective: dict[int, int], ceiling: int) -> str:
    parts = [f"{b} -> {e}" + ("" if b == e else " (CLAMPED)") for b, e in effective.items()]
    return f"effective compaction budgets: {', '.join(parts)}; prune ceiling {ceiling}"


def _main_real(args: argparse.Namespace) -> int:
    from tools.compaction_eval.real import ConfigurationError

    try:
        registry, source, ceiling, effective = _compose_real(args, probe=True, warm=True)
        prices = tier_prices(registry, source)
        tasks = _tasks(args)
    except (ConfigurationError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(_describe_prices(*prices))
    print(_describe_budgets(effective, ceiling))
    if any(b != e for b, e in effective.items()) and not args.allow_clamped_budget:
        print(
            "ERROR: a budget is clamped by an unknown or small context window, so the "
            "budgets would not differ; fix the metadata or pass --allow-clamped-budget",
            file=sys.stderr,
        )
        return EXIT_USAGE
    config = _config(args, "real", ceiling)
    header = (
        "# Compaction eval, real mode\n\nThe app's configured frontier and small tiers. "
        f"Spend cap ${args.max_usd:.2f}. {_describe_budgets(effective, ceiling)}, "
        f"max steps {config.max_steps}."
    )
    return _execute(
        args,
        tasks,
        config,
        registry_for=lambda _task: registry,
        source=source,
        prices=prices,
        header=header,
    )


def _describe_estimate(path: Path, repeats: int, frontier: TierPrice, small: TierPrice) -> str:
    records = load_records(path)
    if not records:
        return f"{path} holds no runs; nothing to estimate"
    scale = repeats / (max(r.repeat for r in records) + 1)
    totals = estimate_from_records(records, frontier, small)
    lines = [f"estimate for {repeats} repeat(s) from the token counts in {path}:"]
    lines.extend(f"  budget {b}: ${usd * scale:.2f}" for b, usd in totals.items())
    lines.append(f"  total: ${sum(totals.values()) * scale:.2f}")
    return "\n".join(lines)


def _main_plan(args: argparse.Namespace) -> int:
    from tools.compaction_eval.real import ConfigurationError

    try:
        registry, source, ceiling, effective = _compose_real(args, probe=False, warm=False)
        frontier, small = tier_prices(registry, source)
        tasks = _tasks(args)
    except (ConfigurationError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(_describe_prices(frontier, small))
    print(_describe_budgets(effective, ceiling))
    dearest = max(
        estimate_run_usd(t, b, prune_ceiling=ceiling, frontier=frontier, small=small)
        for t in tasks
        for b in args.budgets
    )
    print(f"before-run reserve for the dearest run: ${dearest:.2f}")
    if args.from_results is not None:
        print(_describe_estimate(args.from_results, args.repeats, frontier, small))
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.fake:
        return _main_fake(args)
    if args.plan:
        return _main_plan(args)
    return _main_real(args)
