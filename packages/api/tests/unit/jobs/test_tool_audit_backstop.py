"""The erase sweep removes the tool audit an erased persona was given late (R9-383).

A tool still running when a persona's row went audits its outcome when it ends. If that is
after the erasure's late_writes step, ``{persona}.tools.jsonl`` comes back in the audit root (or
rows in ``tool_audit_events``), and nothing else removes it. The periodic erase sweep does: for
a persona with no row whose persona erasure is complete and none open. It never touches a live
persona, an erasure still running, ``_cli.tools.jsonl``, a store log or a foreign name, and it
concludes nothing on an engine that cannot see every row.
"""

from __future__ import annotations

from collections.abc import Iterator  # noqa: TC003 - a fixture annotation
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 - a fixture annotation
from typing import Any
from uuid import uuid4

import pytest
from _erase_seed import row
from persona_api.db.community import create_community_schema, make_community_engine
from persona_api.db.models import tool_audit_events
from persona_api.jobs.handlers import persona_erase
from persona_api.jobs.handlers.persona_erase import PersonaEraseSweep, build_persona_erase_sweep
from persona_api.services import legacy_audit_sweep
from persona_api.services.erasure_ledger import ErasureLedger, SubjectKind
from persona_api.services.legacy_audit_sweep import remove_erased_tool_audit
from sqlalchemy import func, select
from sqlalchemy.engine import Engine  # noqa: TC002 - a fixture annotation

_OWNER = "user_alice"
_ERASED = "persona_" + "a" * 32
_LIVE = "persona_" + "b" * 32
_RUNNING = "persona_" + "c" * 32
_LINE = '{"tool_name":"avatar_generation","resource":"fake"}\n'


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "community.db")
    create_community_schema(eng)
    with eng.begin() as conn:
        row(conn, "users", id=_OWNER, email="alice@x.test")
        row(conn, "personas", id=_LIVE, owner_id=_OWNER, yaml="x: 1")
    ledger = ErasureLedger(eng)
    done = ledger.claim(
        owner_id=_OWNER, subject_kind=SubjectKind.PERSONA, subject_id=_ERASED, captured={}
    )
    ledger.complete(done.id)
    ledger.claim(
        owner_id=_OWNER, subject_kind=SubjectKind.PERSONA, subject_id=_RUNNING, captured={}
    )
    yield eng
    eng.dispose()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "audit"
    path.mkdir()
    return path


def _tool_log(root: Path, persona_id: str) -> Path:
    path = root / f"{persona_id}.tools.jsonl"
    path.write_text(_LINE, encoding="utf-8")
    return path


def _audit_rows(engine: Engine, persona_id: str, n: int = 1) -> None:
    with engine.begin() as conn:
        for _ in range(n):
            row(
                conn,
                "tool_audit_events",
                id=uuid4().hex,
                timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                persona_id=persona_id,
                tool_name="avatar_generation",
                action="execute",
                resource="fake",
            )


def _rows_of(engine: Engine, persona_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                select(func.count()).where(tool_audit_events.c.persona_id == persona_id)
            ).scalar_one()
        )


def _sweep(engine: Engine, root: Path | None) -> PersonaEraseSweep:
    return PersonaEraseSweep(
        engine=engine, run=lambda _e, _t: None, find_leftovers=lambda *_a, **_k: [], audit_root=root
    )


def test_the_sweep_removes_a_tool_log_that_came_back_after_the_erasure(
    engine: Engine, root: Path
) -> None:
    """Also what a file left before this fix looks like: the same state, found the same way."""
    late = _tool_log(root, _ERASED)

    _sweep(engine, root)()

    assert not late.exists()


def test_the_sweep_removes_tool_audit_rows_given_after_the_erasure(
    engine: Engine, root: Path
) -> None:
    """The Postgres backend's late write: rows in ``tool_audit_events``."""
    _audit_rows(engine, _ERASED, 2)
    _audit_rows(engine, _LIVE)
    _audit_rows(engine, _RUNNING)

    _sweep(engine, root)()

    assert _rows_of(engine, _ERASED) == 0
    assert _rows_of(engine, _LIVE) == 1
    assert _rows_of(engine, _RUNNING) == 1


def test_more_logs_than_one_query_holds_are_all_swept(
    engine: Engine, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ids go to the database in chunks: every chunk is swept, in both backends."""
    monkeypatch.setattr(legacy_audit_sweep, "_CHUNK", 2)
    ledger = ErasureLedger(engine)
    gone = [f"persona_{i:032x}" for i in range(5)]
    for pid in gone:
        done = ledger.claim(
            owner_id=_OWNER, subject_kind=SubjectKind.PERSONA, subject_id=pid, captured={}
        )
        ledger.complete(done.id)
        _audit_rows(engine, pid)
    logs = [_tool_log(root, pid) for pid in gone]
    live = _tool_log(root, _LIVE)

    counts = remove_erased_tool_audit(engine, root)

    assert counts == {"tool_logs": 5, "tool_audit_events": 5, "refused": 0}
    assert [log for log in logs if log.exists()] == []
    assert live.exists()


def test_a_live_persona_and_an_erasure_still_running_are_never_touched(
    engine: Engine, root: Path
) -> None:
    live = _tool_log(root, _LIVE)
    running = _tool_log(root, _RUNNING)
    unknown = _tool_log(root, "persona_" + "d" * 32)  # no row, no ledger: the legacy sweep's

    counts = remove_erased_tool_audit(engine, root)

    assert counts == {"tool_logs": 0, "tool_audit_events": 0, "refused": 0}
    assert live.read_text(encoding="utf-8") == _LINE
    assert running.read_text(encoding="utf-8") == _LINE
    assert unknown.read_text(encoding="utf-8") == _LINE


def test_a_persona_with_a_row_is_live_even_with_a_complete_erasure(
    engine: Engine, root: Path
) -> None:
    """A ledger row alone never makes a persona gone: its row says it is here."""
    with engine.begin() as conn:
        row(conn, "personas", id=_ERASED, owner_id=_OWNER, yaml="x: 1")
    kept = _tool_log(root, _ERASED)
    _audit_rows(engine, _ERASED)

    _sweep(engine, root)()

    assert kept.exists()
    assert _rows_of(engine, _ERASED) == 1


@pytest.mark.parametrize(
    "name",
    [
        "_cli.tools.jsonl",
        f"{_ERASED}.jsonl",  # its store log: the ruling keeps it
        f"{_ERASED.upper()}.tools.jsonl",
        f"{_ERASED}x.tools.jsonl",
        "notes.tools.jsonl",
        f"{_ERASED}.tools.jsonl.bak",
    ],
)
def test_only_an_erased_personas_tool_log_is_removed(engine: Engine, root: Path, name: str) -> None:
    foreign = root / name
    foreign.write_text(_LINE, encoding="utf-8")

    _sweep(engine, root)()

    assert foreign.read_text(encoding="utf-8") == _LINE


@pytest.mark.parametrize("stem", ["_cli", "notes", _ERASED.upper()])
def test_a_name_that_is_not_a_persona_id_is_kept_whatever_the_ledger_says(
    engine: Engine, root: Path, stem: str
) -> None:
    """Even a complete erasure recorded under it: only a minted persona id names a tool log."""
    ledger = ErasureLedger(engine)
    done = ledger.claim(
        owner_id=_OWNER, subject_kind=SubjectKind.PERSONA, subject_id=stem, captured={}
    )
    ledger.complete(done.id)
    foreign = _tool_log(root, stem)

    _sweep(engine, root)()

    assert foreign.read_text(encoding="utf-8") == _LINE


def test_an_engine_that_cannot_see_every_row_concludes_nothing(
    engine: Engine,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under row level security a live persona looks gone; the backstop refuses and alerts once."""
    monkeypatch.setattr(legacy_audit_sweep, "sees_every_row", lambda _engine: False)
    late = _tool_log(root, _ERASED)
    _audit_rows(engine, _ERASED)
    errors: list[str] = []
    monkeypatch.setattr(
        persona_erase._log,  # noqa: SLF001 - the alert is the contract
        "error",
        lambda msg, *_a, **_k: errors.append(msg),
    )
    sweep = _sweep(engine, root)

    sweep()
    sweep()

    assert late.exists()
    assert _rows_of(engine, _ERASED) == 1
    assert remove_erased_tool_audit(engine, root)["refused"] == 1
    assert [m for m in errors if "tool audit backstop refused" in m] == [errors[0]]
    assert errors[0].startswith("OPERATOR ALERT")


def test_a_failing_backstop_does_not_stop_the_stall_alerts(
    engine: Engine, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
        msg = "the disk went away"
        raise OSError(msg)

    monkeypatch.setattr(persona_erase, "remove_erased_tool_audit", _broken)
    resumed: list[str] = []
    sweep = PersonaEraseSweep(
        engine=engine,
        run=lambda e, _t: resumed.append(e.subject_id),
        find_leftovers=lambda *_a, **_k: [],
        audit_root=root,
        grace=persona_erase.timedelta(0),
    )

    assert sweep() == 1
    assert resumed == [_RUNNING]


def test_without_an_audit_root_the_sweep_leaves_the_tool_audit_alone(engine: Engine) -> None:
    """Every sweep in production is given one; one built without it changes nothing here."""
    _audit_rows(engine, _ERASED)

    _sweep(engine, None)()

    assert _rows_of(engine, _ERASED) == 1


def test_the_workers_sweep_is_given_the_audit_root(engine: Engine, root: Path) -> None:
    late = _tool_log(root, _ERASED)

    build_persona_erase_sweep(engine, audit_root=root)()

    assert not late.exists()


def test_a_tool_log_removed_meanwhile_is_not_counted_and_does_not_raise(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 5: two sweeps (or a sweep and a job) race for the same log."""
    from persona_api.services.erasure_service import _remove_tool_log  # noqa: PLC0415

    monkeypatch.setattr(type(root), "exists", lambda _self: True)

    assert _remove_tool_log(root, _ERASED) == 0


def test_the_in_process_worker_gives_its_sweep_the_audit_root(tmp_path: Path) -> None:
    """Review finding 4 (M11): without it the backstop never runs in the worker."""
    from unittest.mock import MagicMock, patch  # noqa: PLC0415

    from persona.jobs import JobRegistry  # noqa: PLC0415
    from persona_api.background import worker_root  # noqa: PLC0415
    from persona_api.config import APIConfig, Edition  # noqa: PLC0415

    engine = MagicMock()
    engine.dialect.name = "postgresql"
    given: dict[str, Any] = {}

    def _build(_engine: object, **kwargs: Any) -> MagicMock:  # noqa: ANN401
        given.update(kwargs)
        return MagicMock()

    with (
        patch.object(worker_root, "build_worker_registry", return_value=JobRegistry()),
        patch.object(worker_root, "build_worker", return_value=MagicMock()),
        patch.object(worker_root, "build_persona_erase_sweep", side_effect=_build),
        patch.object(worker_root.InProcessWorker, "start", lambda _self: None),
    ):
        worker_root.start_in_process_worker(
            config=APIConfig(edition=Edition.community, audit_root=str(tmp_path / "audit")),
            rls_engine=engine,
            embedder=MagicMock(),
            tier_registry=MagicMock(),
            free_tier_registry=None,
            platform_engine=engine,
        )

    assert given.get("audit_root") == tmp_path / "audit"
