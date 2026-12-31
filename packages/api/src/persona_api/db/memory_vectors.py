"""``python -m persona_api.db.memory_vectors``: compute stored memories again (R9-504).

After ``PERSONA_MEMORY_EMBEDDER_MODEL`` changed, new memories use the new model and the old
rows wait for this. A dry run by default: it prints how many rows each model has made. With
``--apply`` it computes the rest, in small steps. It may be stopped and started again, and
running it twice does nothing the second time. Searches work all along.

It prints counts, never a memory. It needs the superuser connection, because a role under row
level security would see no rows and report that all is done.
"""

from __future__ import annotations

import argparse
import sys

from persona.stores.memory_vectors import (
    BASE_MODEL,
    MANY_LANGUAGES_MODEL,
    MemoryModelSettings,
    MemoryVectors,
)
from persona.stores.orphans import role_sees_every_tenant
from persona.stores.revector import DEFAULT_BATCH, MemoryRevector

from persona_api.config import APIConfig
from persona_api.db.engine import create_db_engine
from persona_api.services.persona_service import default_embedder

__all__ = ["main"]


def _say(line: str) -> None:
    sys.stdout.write(f"{line}\n")
    sys.stdout.flush()


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def main(argv: list[str] | None = None) -> int:
    """0: every row has the model. 1: some do not yet. 2: this cannot tell."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Compute them. Otherwise a dry run.")
    parser.add_argument(
        "--model",
        choices=(BASE_MODEL, MANY_LANGUAGES_MODEL),
        help="The model to bring every row to. Default: the one that is set.",
    )
    parser.add_argument("--batch", type=_positive, default=DEFAULT_BATCH, help="Rows at a time.")
    args = parser.parse_args(argv)

    config = APIConfig()
    if not config.database_url:
        _say("No database is set (DATABASE_URL).")
        return 2
    model = args.model or MemoryModelSettings().embedder_model
    engine = create_db_engine(config.database_url)
    try:
        if not role_sees_every_tenant(engine):
            _say("This role cannot see every memory. Use the superuser connection.")
            return 2
        vectors = MemoryVectors(default_embedder(config.embedder_model), model=model)
        work = MemoryRevector(engine, vectors)
        if args.apply:
            work.run(batch=args.batch, on_batch=lambda n: _say(f"computed {n}"))
        counts = work.counts()
    finally:
        engine.dispose()
    for name, rows in counts.items():
        _say(f"{name}: {rows} memories")
    waiting = sum(rows for name, rows in counts.items() if name != model)
    _say(f"Every memory uses {model}." if not waiting else f"{waiting} do not use {model} yet.")
    return 1 if waiting else 0


if __name__ == "__main__":  # pragma: no cover - manual CLI entry
    raise SystemExit(main())
