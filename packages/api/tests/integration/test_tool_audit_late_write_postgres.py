"""The Postgres tool audit backend keeps nothing of an erased persona (R9-383).

``tool_audit_events`` has no foreign key to the persona and no row level security, so a tool
that audits its outcome after the persona's erasure leaves rows behind exactly like the JSONL
backend leaves a file. The request role may only insert into that table, so the avatar job
removes no rows (the logger has no ``forget``); the erase sweep's backstop does, on the platform
engine, and refuses on a role that cannot see every row. Here, on a real migrated database.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.tools.audit import ToolAuditEvent
from persona_api.db.audit_loggers import PostgresToolAuditLogger
from persona_api.db.models import tool_audit_events
from persona_api.imagegen.service import ImagegenAvatarGenerator
from persona_api.services.erasure_ledger import ErasureLedger, SubjectKind
from persona_api.services.legacy_audit_sweep import remove_erased_tool_audit
from persona_api.storage import LocalFileStorage
from sqlalchemy import create_engine, func, select, text

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_OWNER = "user_r9_383"
_ERASED = "persona_" + "a" * 32
_LIVE = "persona_" + "b" * 32
_RUNNING = "persona_" + "c" * 32


def _event(persona_id: str | None) -> ToolAuditEvent:
    return ToolAuditEvent(
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        persona_id=persona_id,
        tool_name="avatar_generation",
        action="execute",
        resource="fake",
    )


def _counts(engine: Engine) -> dict[str | None, int]:
    with engine.connect() as conn:
        return {
            pid: int(n)
            for pid, n in conn.execute(
                select(tool_audit_events.c.persona_id, func.count()).group_by(
                    tool_audit_events.c.persona_id
                )
            ).all()
        }


def _seed(engine: Engine) -> PostgresToolAuditLogger:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, 'r9-383@example.com')"), {"u": _OWNER}
        )
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :u, 'name: live')"),
            {"p": _LIVE, "u": _OWNER},
        )
    ledger = ErasureLedger(engine)
    done = ledger.claim(
        owner_id=_OWNER, subject_kind=SubjectKind.PERSONA, subject_id=_ERASED, captured={}
    )
    ledger.complete(done.id)
    ledger.claim(
        owner_id=_OWNER, subject_kind=SubjectKind.PERSONA, subject_id=_RUNNING, captured={}
    )
    logger = PostgresToolAuditLogger(engine)
    for pid in (_ERASED, _ERASED, _LIVE, _RUNNING, None):
        logger.emit(_event(pid))
    return logger


def test_the_avatar_generators_discard_leaves_the_rows_to_the_sweep(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """The job deletes no rows (review finding 2); the platform engine's sweep does."""
    logger = _seed(migrated_engine)
    generator = ImagegenAvatarGenerator(
        backend=object(),  # type: ignore[arg-type]
        file_storage=LocalFileStorage(tmp_path),
        audit_logger=logger,
    )

    generator.discard(persona_id=_ERASED, owner_id=_OWNER)

    assert _counts(migrated_engine)[_ERASED] == 2
    assert remove_erased_tool_audit(migrated_engine, tmp_path)["tool_audit_events"] == 2
    assert _counts(migrated_engine) == {_LIVE: 1, _RUNNING: 1, None: 1}


def test_the_backstop_removes_an_erased_personas_rows_only(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    _seed(migrated_engine)

    counts = remove_erased_tool_audit(migrated_engine, tmp_path)

    assert counts == {"tool_logs": 0, "tool_audit_events": 2, "refused": 0}
    assert _counts(migrated_engine) == {_LIVE: 1, _RUNNING: 1, None: 1}


def test_the_backstop_refuses_a_role_that_cannot_see_every_row(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL (non-superuser role) not set")
    _seed(migrated_engine)
    (tmp_path / f"{_ERASED}.tools.jsonl").write_text("{}\n", encoding="utf-8")
    app_engine = create_engine(app_url.replace("+asyncpg", "+psycopg"))
    try:
        counts = remove_erased_tool_audit(app_engine, tmp_path)
    finally:
        app_engine.dispose()

    assert counts == {"tool_logs": 0, "tool_audit_events": 0, "refused": 1}
    assert (tmp_path / f"{_ERASED}.tools.jsonl").exists()
    assert _counts(migrated_engine)[_ERASED] == 2
