"""Migration 082 builds what the model says: a withdrawal is stored once and never changed."""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

from persona_api.db.models import purchase_withdrawals, retained_billing_records
from sqlalchemy import CheckConstraint

_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic" / "versions" / "082_purchase_withdrawals.py"
)
_SPEC = importlib.util.spec_from_file_location("purchase_withdrawals_082", _MIGRATION)
assert _SPEC is not None
assert _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


def test_a_person_may_read_and_add_their_own_rows_and_nothing_else() -> None:
    commands = [create for _name, create in _MODULE.POLICIES]
    assert [c.split(" FOR ")[1].split(" ")[0] for c in commands] == ["SELECT", "INSERT"]
    for create in commands:
        assert "user_id = current_setting('app.current_user_id', true)" in create
    body = inspect.getsource(_MODULE.upgrade)
    assert "ENABLE ROW LEVEL SECURITY" in body
    assert "FORCE ROW LEVEL SECURITY" in body


def test_it_fails_fast_on_a_busy_table_both_ways() -> None:
    for step in (_MODULE.upgrade, _MODULE.downgrade):
        body = inspect.getsource(step)
        assert "SET lock_timeout = '5s'" in body
        assert body.rstrip().endswith('op.execute("RESET lock_timeout")')


def test_the_kept_billing_records_accept_the_same_tables_as_the_model() -> None:
    (check,) = [
        str(c.sqltext)
        for c in retained_billing_records.constraints
        if isinstance(c, CheckConstraint)
    ]
    assert check == f"source_table IN {_MODULE._NEW_SOURCES}"  # noqa: SLF001


def test_the_purchase_is_the_key_and_the_row_goes_with_the_account() -> None:
    assert [c.name for c in purchase_withdrawals.primary_key.columns] == ["purchase_id"]
    (key,) = purchase_withdrawals.c.user_id.foreign_keys
    assert (key.column.table.name, key.ondelete) == ("users", "CASCADE")
