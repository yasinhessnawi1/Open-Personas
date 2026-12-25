"""The api says at boot when it cannot run voice's delegated tasks (R9-344).

Voice enqueues ``delegated_turn`` jobs from its own process and cannot read this process's
worker registry, so it cannot check before it enqueues (R9-347 tracks that). The reachable
failure is a voice deployment whose api started no worker that carries the handler: the
worker is off, the boot is keyless, or the engine is not Postgres. Those jobs stay queued
and are never run while the voice hand-back poller waits. The api knows, so it says so.

The app-level tests boot the real ``create_app`` on the community legacy SQLite path, which
starts no worker, so they pin the branch production actually reaches.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona_api.app import create_app
from persona_api.background import delegation_readiness
from persona_api.background.delegation_readiness import (
    alert_if_delegated_turns_cannot_run,
    delegated_turn_worker_available,
)
from persona_api.config import APIConfig, Edition

if TYPE_CHECKING:
    from pathlib import Path

_VOICE_URL = "http://voice.internal:8001"


class _Worker:
    def __init__(self, *types: str) -> None:
        self._types = frozenset(types)

    @property
    def job_types(self) -> frozenset[str]:
        return self._types


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(
        delegation_readiness._log,  # noqa: SLF001
        "error",
        lambda msg, **_k: said.append(msg) if msg.startswith("OPERATOR ALERT") else None,
    )
    return said


# --- the predicate and the alert, directly ---------------------------------------------------


def test_a_worker_is_available_only_if_it_carries_the_handler() -> None:
    assert delegated_turn_worker_available(_Worker(DELEGATED_TURN_JOB_TYPE, "synthesis"))
    assert not delegated_turn_worker_available(_Worker("synthesis"))
    assert not delegated_turn_worker_available(None)
    assert not delegated_turn_worker_available(object())


@pytest.mark.parametrize("worker", [None, _Worker("synthesis")])
def test_alerts_when_voice_is_configured_and_nothing_runs_the_job(
    alerts: list[str], worker: object
) -> None:
    assert alert_if_delegated_turns_cannot_run(
        voice_service_url=_VOICE_URL, in_process_worker=worker
    )
    assert len(alerts) == 1
    assert "stays queued and is never run" in alerts[0]
    assert "PERSONA_VOICE_DELEGATION_ENABLED" in alerts[0]


def test_quiet_when_the_worker_carries_the_handler(alerts: list[str]) -> None:
    worker = _Worker(DELEGATED_TURN_JOB_TYPE)
    assert not alert_if_delegated_turns_cannot_run(
        voice_service_url=_VOICE_URL, in_process_worker=worker
    )
    assert alerts == []


def test_quiet_without_a_voice_service(alerts: list[str]) -> None:
    assert not alert_if_delegated_turns_cannot_run(voice_service_url="", in_process_worker=None)
    assert alerts == []


# --- the reachable branch, through the real app boot -----------------------------------------


def _config(tmp_path: Path, *, voice_service_url: str) -> APIConfig:
    return APIConfig(
        edition=Edition.community,
        voice_service_url=voice_service_url,
        community_db_path=tmp_path / "community.db",
        community_memory_path=tmp_path / "memory",
        audit_root=str(tmp_path / "audit"),
        workspace_root=tmp_path / "workspace",
    )


def test_a_voice_deployment_without_a_worker_alerts_at_boot(
    tmp_path: Path, alerts: list[str]
) -> None:
    """No worker starts on this boot, and a voice service is set: the operator is told."""
    app = create_app(_config(tmp_path, voice_service_url=_VOICE_URL))
    with TestClient(app):
        assert app.state.in_process_worker is None
    assert len(alerts) == 1
    assert "delegated_turn" in alerts[0]


def test_the_community_default_voice_url_does_not_alert(
    tmp_path: Path, alerts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an explicit PERSONA_VOICE_SERVICE_URL counts, never the community default.

    The default is forced on here so the test means the same on every platform (it is empty on
    Windows, where voice does not run).
    """
    monkeypatch.setattr(
        APIConfig, "effective_voice_service_url", lambda _self: "http://localhost:8001"
    )
    app = create_app(_config(tmp_path, voice_service_url=""))
    with TestClient(app):
        assert app.state.in_process_worker is None
    assert alerts == []


class _StartedWorker(_Worker):
    """Stands in for the started in-process worker: its job types and its drain."""

    last_beat_at = None

    async def aclose(self) -> None:
        return None


def test_a_started_worker_that_carries_the_handler_does_not_alert(
    tmp_path: Path, alerts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The started worker is what the check reads, so a healthy voice boot stays quiet.

    Without this, passing anything but the started worker (``None``, say) would raise a false
    OPERATOR ALERT on every production start that runs a worker, and the no-worker boots above
    would not notice.
    """
    from persona_api.background import worker_root  # noqa: PLC0415

    started = _StartedWorker(DELEGATED_TURN_JOB_TYPE, "synthesis")
    monkeypatch.setattr(worker_root, "start_in_process_worker", lambda **_k: started)
    config = _config(tmp_path, voice_service_url=_VOICE_URL).model_copy(
        update={"in_process_worker": True}
    )
    app = create_app(config)
    with TestClient(app):
        assert app.state.in_process_worker is started, (
            "the fake worker was not started; this test would pass for the wrong reason"
        )
    assert alerts == []
