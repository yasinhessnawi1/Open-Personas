"""Migration 073 builds the worker presence table the model and core describe (R9-347).

The worker writes ``worker_job_types`` and voice reads it through the statements in
``persona.jobs.worker_presence`` (core, because voice cannot import persona_api). These tests
pin the two copies of the table's shape together: the canonical model here, the SQL there.
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from types import ModuleType

from persona.jobs.worker_presence import (
    PUBLISH_SQL,
    SEEN_RECENTLY_SQL,
    WORKER_JOB_TYPES_TABLE,
)
from persona_api.db import models
from persona_api.db.community import build_community_metadata
from persona_api.db.models import worker_job_types
from sqlalchemy import JSON, DateTime, Text

_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic" / "versions" / "073_worker_job_types.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("worker_job_types_073", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_073_follows_072() -> None:
    module = _migration()
    assert module.revision == "073_worker_job_types"
    assert module.down_revision == "072_sensitive_data_consent"


def test_073_builds_the_table_from_the_model_and_drops_it_on_downgrade() -> None:
    module = _migration()
    assert "worker_job_types.create(op.get_bind(), checkfirst=True)" in inspect.getsource(
        module.upgrade
    )
    assert "worker_job_types.drop(op.get_bind(), checkfirst=True)" in inspect.getsource(
        module.downgrade
    )


def test_073_grants_the_dispatch_role_what_the_upsert_needs_when_it_exists() -> None:
    """The worker publishes on its dispatch engine; ``ON CONFLICT DO UPDATE`` needs all three."""
    body = inspect.getsource(_migration().upgrade)
    assert "rolname = 'job_dispatcher'" in body
    assert "GRANT SELECT, INSERT, UPDATE ON worker_job_types TO job_dispatcher" in body


def test_the_core_statements_name_the_models_table_and_columns() -> None:
    assert worker_job_types.name == WORKER_JOB_TYPES_TABLE
    assert {c.name for c in worker_job_types.columns} == {"job_type", "last_seen_at"}
    for statement in (str(PUBLISH_SQL), str(SEEN_RECENTLY_SQL)):
        assert WORKER_JOB_TYPES_TABLE in statement
        assert "job_type" in statement
        assert "last_seen_at" in statement


def test_one_row_per_job_type_stamped_by_the_database() -> None:
    assert [c.name for c in worker_job_types.primary_key.columns] == ["job_type"]
    assert isinstance(worker_job_types.c.job_type.type, Text)
    last_seen = worker_job_types.c.last_seen_at
    assert isinstance(last_seen.type, DateTime)
    assert last_seen.type.timezone
    assert not last_seen.nullable
    assert last_seen.server_default is not None


def test_the_table_holds_no_user_data_so_it_needs_no_rls_or_erasure_decision() -> None:
    """No owner, user or persona column and no JSON: the RLS discovery (test_migration), the
    persona erasure's schema walk and the account erasure's column scan all pass it by. A
    column added here that names a user must come with those decisions."""
    names = {c.name for c in worker_job_types.columns}
    assert not names & {"owner_id", "user_id", "persona_id", "active_persona_id"}
    assert not [c for c in worker_job_types.columns if isinstance(c.type, JSON)]
    assert "worker_job_types" in models.__all__


def test_the_table_is_cloud_only() -> None:
    """Only the Postgres worker writes it and only cloud voice reads it."""
    assert WORKER_JOB_TYPES_TABLE not in build_community_metadata().tables
