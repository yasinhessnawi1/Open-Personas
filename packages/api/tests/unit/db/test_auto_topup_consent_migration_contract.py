"""Migration 071 records the immediate-start request on the subscription row (ruling 7).

Auto top-up charges with nobody present, so the buyer's request for an immediate start is
asked once, when they arm it, and kept on their row: the time and the wording version. A row
armed before this existed has no such record, and an off-session charge for it would be a
purchase nobody asked to start at once, so the migration disarms those rows. The engine refuses
them as well (the consent unit tests), and the user arms again with the box ticked.
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from types import ModuleType

from persona_api.db.models import subscription
from sqlalchemy import DateTime, Text

_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic" / "versions" / "071_auto_topup_consent.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("auto_topup_consent_071", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_071_follows_070() -> None:
    module = _migration()
    assert module.revision == "071_auto_topup_consent"
    assert module.down_revision == "070_inflight_op_boot"


def test_the_model_carries_the_consent_time_and_wording_version() -> None:
    at = subscription.c["auto_topup_consent_at"]
    version = subscription.c["auto_topup_consent_version"]
    assert isinstance(at.type, DateTime)
    assert at.type.timezone is True
    assert isinstance(version.type, Text)
    for column in (at, version):
        assert column.nullable is True  # a row that never armed has no request to record
        assert column.server_default is None
    text = _MIGRATION.read_text(encoding="utf-8")
    assert '"auto_topup_consent_at"' in text
    assert '"auto_topup_consent_version"' in text


def test_071_disarms_rows_armed_without_a_recorded_request() -> None:
    body = inspect.getsource(_migration().upgrade)
    assert "SET auto_topup_enabled = false" in body
    assert "auto_topup_consent_at IS NULL" in body


def test_071_fails_fast_on_a_busy_subscription_table() -> None:
    """As 057, 058, 069 and 070: a 5 s lock_timeout, reset afterwards, in both directions."""
    module = _migration()
    for step in (module.upgrade, module.downgrade):
        body = inspect.getsource(step)
        assert "SET lock_timeout = '5s'" in body
        assert body.rstrip().endswith('op.execute("RESET lock_timeout")')


def test_071_refuses_a_role_that_cannot_see_through_rls(monkeypatch: object) -> None:
    """``subscription`` forces RLS: a role under it would see no armed row and disarm none,
    silently. The upgrade asks first and refuses, before anything is changed (as 063, 064)."""
    from types import SimpleNamespace  # noqa: PLC0415

    import pytest  # noqa: PLC0415

    module = _migration()
    asked: list[str] = []

    def execute(statement: object) -> SimpleNamespace:
        asked.append(str(statement))
        return SimpleNamespace(scalar=lambda: False)

    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), execute=execute)
    ran: list[str] = []
    fake_op = SimpleNamespace(get_bind=lambda: bind, execute=ran.append)
    monkeypatch.setattr(module, "op", fake_op)  # type: ignore[attr-defined]

    with pytest.raises(RuntimeError, match="does not bypass row level security"):
        module.upgrade()

    assert asked == [module.ROLE_SEES_ALL], "checked first"
    assert ran == [], "nothing changed before the refusal"
    assert "rolsuper OR rolbypassrls" in module.ROLE_SEES_ALL
