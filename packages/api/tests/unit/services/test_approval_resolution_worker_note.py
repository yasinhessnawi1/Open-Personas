"""The approval service hands its resolver the leg-presence note when the check is on (R9-358).

``ApprovalResolutionService`` is the one place the real resolver is assembled, for the chat
reply and the inbox decision alike. With ``check_worker_presence`` on (the api root turns it
on), the resolver it builds asks the shared presence check for ``task_leg`` after an approved
action ran and its leg was queued; off (the default, every harness that builds its own
service), it asks nothing.

The resolver is recorded rather than run (its behaviour is pinned in
``tests/unit/approvals/test_approval_without_a_live_worker.py``); the presence reading is
faked.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.jobs.worker_presence import WorkerReadiness
from persona_api.config import Edition
from persona_api.services import approval_resolution_service, worker_gate
from persona_api.services.approval_resolution_service import ApprovalResolutionService
from persona_api.services.worker_gate import APPROVAL_DONE_NO_LIVE_WORKER, TASK_LEG_WORK

if TYPE_CHECKING:
    from collections.abc import Sequence


class _Factory:
    def build_action_executor(self, persona_id: str) -> object:  # noqa: ARG002
        return object()


def _built_resolver_kwargs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, check_worker_presence: bool | None = None
) -> dict[str, Any]:
    recorded: dict[str, Any] = {}

    def _record(**kwargs: object) -> object:
        recorded.update(kwargs)
        return object()

    monkeypatch.setattr(approval_resolution_service, "ApprovalResolver", _record)
    service = ApprovalResolutionService(
        engine=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),  # type: ignore[arg-type]
        factory=_Factory(),  # type: ignore[arg-type]
        edition=Edition.community,
        memory_backend=object(),  # type: ignore[arg-type]
        audit_root=tmp_path,
        **(
            {}
            if check_worker_presence is None
            else {"check_worker_presence": check_worker_presence}
        ),
    )
    service.build_resolver("persona_x")
    return recorded


def test_with_the_check_on_the_resolver_asks_about_task_legs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: list[tuple[str, ...]] = []

    def _readiness(engine: object, job_types: Sequence[str]) -> WorkerReadiness:  # noqa: ARG001
        asked.append(tuple(job_types))
        return WorkerReadiness.NOT_SEEN

    monkeypatch.setattr(worker_gate, "worker_readiness", _readiness)
    kwargs = _built_resolver_kwargs(monkeypatch, tmp_path, check_worker_presence=True)

    gate = kwargs["leg_worker_note"]
    assert asked == [], "building the resolver queries nothing"
    assert gate() == APPROVAL_DONE_NO_LIVE_WORKER
    assert asked == [TASK_LEG_WORK]


def test_with_the_check_off_the_resolver_asks_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert _built_resolver_kwargs(monkeypatch, tmp_path)["leg_worker_note"] is None


def test_the_api_root_turns_the_check_on() -> None:
    """The lifespan is too heavy to boot here, so this reads its one service call site (the
    A10-D-9 grep-guard style, as the R9-353 factory test does)."""
    import persona_api

    source = (Path(persona_api.__file__).parent / "app.py").read_text(encoding="utf-8")
    call = source.split("ApprovalResolutionService(\n", 1)[1].split("\n                )", 1)[0]
    assert "check_worker_presence=True" in call
