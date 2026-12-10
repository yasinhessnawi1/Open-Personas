"""Migration 072 adds what the model says: the sensitive-data answer on ``users`` (ruling 8)."""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from types import ModuleType

_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic" / "versions" / "072_sensitive_data_consent.py"
)
_COLUMNS = (
    "sensitive_data_consent",
    "sensitive_data_consent_at",
    "sensitive_data_consent_version",
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sensitive_data_consent_072", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_072_follows_071() -> None:
    module = _migration()
    assert module.revision == "072_sensitive_data_consent"
    assert module.down_revision == "071_auto_topup_consent"


def test_072_adds_the_three_nullable_columns_to_users() -> None:
    text = _MIGRATION.read_text(encoding="utf-8")
    assert '_TABLE = "users"' in text
    for name in _COLUMNS:
        assert f'"{name}"' in text
    assert "nullable=True" in text


def test_072_only_allows_the_two_answers() -> None:
    """A stored answer is agreed or declined; anything else is a bug, refused by Postgres."""
    body = inspect.getsource(_migration().upgrade)
    assert "sensitive_data_consent IN ('agreed', 'declined')" in body


def test_072_fails_fast_on_a_busy_users_table() -> None:
    """As 057, 058, 069, 070 and 071: a 5 s lock_timeout, reset afterwards, in both directions."""
    module = _migration()
    for step in (module.upgrade, module.downgrade):
        body = inspect.getsource(step)
        assert "SET lock_timeout = '5s'" in body
        assert body.rstrip().endswith('op.execute("RESET lock_timeout")')


def test_072_builds_the_history_owner_scoped_and_append_only() -> None:
    """Every answer is kept (Article 7(1)); the app may read and add its own, never change one."""
    module = _migration()
    body = inspect.getsource(module.upgrade)
    assert "sensitive_data_consent_history.create(op.get_bind(), checkfirst=True)" in body
    assert "ENABLE ROW LEVEL SECURITY" in body
    assert "FORCE ROW LEVEL SECURITY" in body
    commands = [create for _name, create in module.POLICIES]
    assert [c.split(" FOR ")[1].split(" ")[0] for c in commands] == ["SELECT", "INSERT"]
    for create in commands:
        assert "current_setting('app.current_user_id', true)" in create
    assert not [c for c in commands if "UPDATE" in c or "DELETE" in c]


def test_072_downgrade_drops_the_history_too() -> None:
    body = inspect.getsource(_migration().downgrade)
    assert "sensitive_data_consent_history.drop(op.get_bind(), checkfirst=True)" in body


def test_the_history_goes_with_the_account() -> None:
    """The account erasure deletes the users row; the history cascades from it, on an index."""
    from persona_api.db.models import sensitive_data_consent_history as history  # noqa: PLC0415

    fks = {
        column.name: [(fk.column.table.name, fk.ondelete) for fk in column.foreign_keys]
        for column in history.columns
        if column.foreign_keys
    }
    assert fks == {"owner_id": [("users", "CASCADE")]}
    assert any([c.name for c in index.columns][0] == "owner_id" for index in history.indexes), (
        "the cascade has an index to run on"
    )
    assert {c.name for c in history.columns} == {
        "id",
        "owner_id",
        "choice",
        "wording_version",
        "answered_at",
    }
    assert all(not history.c[name].nullable for name in ("choice", "wording_version"))
