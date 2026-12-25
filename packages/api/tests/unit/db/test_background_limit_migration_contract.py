"""Migration 074 adds what the limit for background work reads and writes (R9-094).

The rows themselves are in ``tests/integration/test_migration_074_background_limit.py``, which
runs the migration on Postgres.
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from persona_api.db.models import credit_transactions, notifications, subscription
from sqlalchemy import CheckConstraint, DateTime

_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic" / "versions" / "074_background_limit.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("background_limit_074", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_074_follows_073() -> None:
    module = _migration()
    assert module.revision == "074_background_limit"
    assert module.down_revision == "073_worker_job_types"


def test_the_model_and_the_migration_name_the_same_columns_index_and_kinds() -> None:
    module = _migration()
    for name in module._COLUMNS:
        column = subscription.c[name]
        assert isinstance(column.type, DateTime)
        assert column.type.timezone is True
        assert column.nullable is True  # the version before this one inserts rows without it
        assert column.server_default is None
    index = next(ix for ix in credit_transactions.indexes if ix.name == module._INDEX)
    assert [c.name for c in index.columns] == ["user_id", "created_at"]
    check = next(
        c
        for c in notifications.constraints
        if isinstance(c, CheckConstraint) and c.name == "notifications_kind_check"
    )
    assert str(check.sqltext) == f"kind IN {module._NEW_KINDS}"


def test_074_only_adds_a_kind() -> None:
    module = _migration()
    widened = module._OLD_KINDS.replace(")", ", 'background_limit')")
    assert widened == module._NEW_KINDS


def test_074_fails_fast_on_a_busy_table() -> None:
    module = _migration()
    for step in (module.upgrade, module.downgrade):
        body = inspect.getsource(step)
        assert "SET lock_timeout = '5s'" in body
        assert body.rstrip().endswith('op.execute("RESET lock_timeout")')


def test_074_refuses_a_role_that_cannot_see_through_rls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Such a role would see no task and correct none, and nobody would know."""
    module = _migration()
    asked: list[str] = []

    def execute(statement: object) -> SimpleNamespace:
        asked.append(str(statement))
        return SimpleNamespace(scalar=lambda: False)

    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), execute=execute)
    ran: list[str] = []
    monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: bind, execute=ran.append))

    with pytest.raises(RuntimeError, match="does not bypass row level security"):
        module.upgrade()

    assert asked == [module.ROLE_SEES_ALL], "checked first"
    assert ran == [], "nothing changed before the refusal"
