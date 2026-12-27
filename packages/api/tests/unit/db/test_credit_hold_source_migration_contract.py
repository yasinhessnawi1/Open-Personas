"""Migration 081 adds what a hold needs to go back where it came from (R9-487).

``tests/integration/test_migration_081_credit_hold_source.py`` runs it on Postgres.
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from typing import TYPE_CHECKING

from persona.credits import service
from persona_api.db.models import credit_transactions

if TYPE_CHECKING:
    from types import ModuleType

_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic" / "versions" / "081_credit_hold_source.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("credit_hold_source_081", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_version_before_can_still_write_rows() -> None:
    """During a deploy its inserts name neither column."""
    taken_from, given_back = (credit_transactions.c[n] for n in ("taken_from", "given_back"))
    assert taken_from.nullable is True
    assert given_back.nullable is False
    assert str(given_back.server_default.arg) == "0"  # type: ignore[union-attr]


def test_the_ledger_and_the_model_name_the_same_columns() -> None:
    mirror = service._credit_tx_t  # noqa: SLF001
    assert set(mirror.c.keys()) == set(credit_transactions.c.keys())


def test_081_fails_fast_on_a_busy_table() -> None:
    module = _migration()
    assert module.revision == "081_credit_hold_source"
    for step in (module.upgrade, module.downgrade):
        body = inspect.getsource(step)
        assert "SET lock_timeout = '5s'" in body
        assert body.rstrip().endswith('op.execute("RESET lock_timeout")')
