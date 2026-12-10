"""Migration 071 adds what the model says: the sensitive-data answer on ``users`` (ruling 8)."""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from types import ModuleType

_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic" / "versions" / "071_sensitive_data_consent.py"
)
_COLUMNS = (
    "sensitive_data_consent",
    "sensitive_data_consent_at",
    "sensitive_data_consent_version",
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sensitive_data_consent_071", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_071_follows_070() -> None:
    module = _migration()
    assert module.revision == "071_sensitive_data_consent"
    assert module.down_revision == "070_inflight_op_boot"


def test_071_adds_the_three_nullable_columns_to_users() -> None:
    text = _MIGRATION.read_text(encoding="utf-8")
    assert '_TABLE = "users"' in text
    for name in _COLUMNS:
        assert f'"{name}"' in text
    assert "nullable=True" in text


def test_071_only_allows_the_two_answers() -> None:
    """A stored answer is agreed or declined; anything else is a bug, refused by Postgres."""
    body = inspect.getsource(_migration().upgrade)
    assert "sensitive_data_consent IN ('agreed', 'declined')" in body


def test_071_fails_fast_on_a_busy_users_table() -> None:
    """As 057, 058, 069 and 070: a 5 s lock_timeout, reset afterwards, in both directions."""
    module = _migration()
    for step in (module.upgrade, module.downgrade):
        body = inspect.getsource(step)
        assert "SET lock_timeout = '5s'" in body
        assert body.rstrip().endswith('op.execute("RESET lock_timeout")')
