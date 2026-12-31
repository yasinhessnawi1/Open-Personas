"""``python -m persona_api.db.memory_vectors``: fill in the vectors for many languages (R9-504).

After ``PERSONA_MEMORY_MANY_LANGUAGES=write``, new memories get both vectors, and the ones that
were stored before wait for this. A dry run by default: it prints how many wait. With ``--apply``
it gets the model if it is missing and fills them, in small steps, beside the running app. It
may be stopped and started again, and running it twice does nothing the second time.

It prints counts, never a memory. It needs the superuser connection, because a role under row
level security would see no rows and report that all is done.
"""

from __future__ import annotations

import argparse
import sys

from persona.stores.many_languages import fetch, shared_model
from persona.stores.memory_vectors import ManyLanguages, ManyLanguagesSettings
from persona.stores.memory_vectors_fill import DEFAULT_BATCH, WideVectorFill
from persona.stores.orphans import role_sees_every_tenant

from persona_api.config import APIConfig
from persona_api.db.engine import create_db_engine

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
    """0: every memory has its vector. 1: some wait. 2: this cannot tell."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Fill them in. Otherwise a dry run.")
    parser.add_argument("--batch", type=_positive, default=DEFAULT_BATCH, help="Rows at a time.")
    args = parser.parse_args(argv)

    url = APIConfig().database_url
    if not url:
        _say("No database is set (DATABASE_URL).")
        return 2
    engine = create_db_engine(url)
    try:
        if not role_sees_every_tenant(engine):
            _say("This role cannot see every memory. Use the superuser connection.")
            return 2
        work = WideVectorFill(engine, shared_model())
        if args.apply:
            fetch()
            work.run(batch=args.batch, on_batch=lambda n: _say(f"filled {n}"))
        ready, waiting = work.counts()
    finally:
        engine.dispose()
    _say(f"{ready} memories have their vector for many languages, {waiting} wait.")
    if ManyLanguagesSettings().many_languages is ManyLanguages.OFF:
        _say("PERSONA_MEMORY_MANY_LANGUAGES is off here, so new memories do not get one.")
    return 1 if waiting else 0


if __name__ == "__main__":  # pragma: no cover - manual CLI entry
    raise SystemExit(main())
