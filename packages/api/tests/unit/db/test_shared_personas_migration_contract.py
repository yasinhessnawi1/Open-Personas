"""Migration 075: what the model says, read-only for the app, and a downgrade that hides nothing."""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from types import ModuleType

import yaml
from persona.schema.persona import Persona
from persona_api.db.community import build_community_metadata
from persona_api.db.models import metadata

_MIGRATION = Path(__file__).resolve().parents[3] / "alembic" / "versions" / "075_shared_personas.py"
_TABLES = ("persona_shares", "persona_share_members", "persona_share_invites")


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("shared_personas_075", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_075_follows_074() -> None:
    module = _migration()
    assert (module.revision, module.down_revision) == (
        "075_shared_personas",
        "074_approval_asked_in",
    )


def test_075_fails_fast_on_a_busy_personas_table() -> None:
    module = _migration()
    for step in (module.upgrade, module.downgrade):
        body = inspect.getsource(step)
        assert "SET lock_timeout = '5s'" in body
        assert body.rstrip().endswith('op.execute("RESET lock_timeout")')


def test_each_table_is_readable_by_its_own_person_and_written_by_nobody() -> None:
    module = _migration()
    assert set(module.READERS) == set(_TABLES)
    body = inspect.getsource(module.upgrade)
    assert "FORCE ROW LEVEL SECURITY" in body
    assert body.count("CREATE POLICY") == 1
    assert "FOR SELECT USING" in body
    for readable in module.READERS.values():
        assert "current_setting('app.current_user_id', true)" in readable


def test_no_table_can_hold_what_the_owner_may_not_know() -> None:
    """The owner sees who joined and when. No last use and no count exists to be shown."""
    assert set(metadata.tables["persona_share_members"].columns.keys()) == {
        *("id", "share_id", "member_id", "copy_id", "member_name", "joined_at", "invite_hash"),
    }


def test_an_invite_is_stored_as_a_hash_only() -> None:
    assert set(metadata.tables["persona_share_invites"].columns.keys()) == {
        *("id", "share_id", "owner_id", "token_hash", "created_at", "expires_at"),
    }


def test_the_community_edition_has_no_sharing_tables() -> None:
    assert not set(_TABLES) & set(build_community_metadata().tables)


def test_the_downgrade_leaves_a_document_older_code_can_load() -> None:
    before = {"identity": {"name": "Astrid", "role": "guide", "background": "Secret."}}
    closed = _migration().closed_document(yaml.safe_dump(before))
    assert "Secret" not in closed
    assert Persona.model_validate(yaml.safe_load(closed)).identity.name == "Astrid"
