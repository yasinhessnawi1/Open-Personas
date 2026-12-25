"""Moving off SQLite leaves the app's own waiting jobs behind (R9-469).

No worker ran on SQLite, so memory and title jobs could only pile up there. Copied to Postgres,
they would all run at the first start, on the person's own model key.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.community_import import CommunityImporter, ImportReport
from persona_api.jobs.queue import JobQueue

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

_OWNER = "user_move"


def test_only_the_work_a_person_asked_for_is_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_community_engine(tmp_path / "old.db")
    create_community_schema(source)
    ensure_owner(source, owner_id=_OWNER, email="move@example.com")
    queue = JobQueue(source)
    for job_type in ("synthesis", "episodic_consolidation", "title_refresh", "task_leg"):
        queue.enqueue(type=job_type, owner_id=_OWNER, payload={}, idempotency_key=job_type)
    importer = CommunityImporter(
        sqlite_path=tmp_path / "old.db",
        chroma_path=tmp_path / "chroma",
        target_engine=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
    )
    written: dict[str, list[dict[str, object]]] = {}

    def _write(name: str, rows: list[dict[str, object]], unit_id: str) -> None:  # noqa: ARG001
        written[name] = rows

    monkeypatch.setattr(importer, "_write_table_unit", _write)
    report = ImportReport()

    importer._import_tables(source, set(), set(), report)  # noqa: SLF001
    source.dispose()

    assert [row["type"] for row in written["jobs"]] == ["task_leg"]
    assert report.table_rows["jobs"] == 1
    assert [row["id"] for row in written["users"]] == [_OWNER]
