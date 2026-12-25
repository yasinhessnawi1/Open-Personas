"""Health endpoints (spec 08, T12, §8.3).

``GET /healthz`` → 200 ``{"status":"ok","db":"connected","worker":…}`` when
Postgres is reachable AND the background worker is beating; 503 when either
fails. No auth (uptime monitors + load balancers hit it).

``GET /livez`` → always 200 ``{"status":"ok"}``. Liveness only — no dependency
checks. Fly.io's machine health check points here so a DB blip can't kill the
process; the deep ``/healthz`` readiness check stays for monitoring.

**Why worker liveness is on /healthz and NOT /livez (R9-093).** On 2026-08-01
the background loop died silently and every scheduled job stopped for an hour
while ``/livez`` returned 200 throughout — a false green that hid the outage
until a user noticed their schedule had never run. The fix is to make it
OBSERVABLE, not to make it fatal: ``/livez`` is Fly's machine gate, so failing
it would kill a perfectly healthy HTTP surface over a background fault, and
R9-093's supervision already restarts a crashed loop by itself. ``/healthz`` is
the monitoring surface, so a stale beat degrades THERE, where it is visible
without taking the API down.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import text

from persona_api.config import Edition
from persona_api.services.erasure_ledger import ErasureLedger

router = APIRouter(tags=["health"])

__all__ = ["router"]

#: How stale the worker's beat may get before ``/healthz`` reports it degraded.
#: The loop turns on a sub-second cadence when idle, so anything approaching a
#: minute means it is wedged or gone. Generous enough that a slow sweep (the
#: catalog sync clones a repo) never trips a false alarm.
_WORKER_BEAT_STALE_AFTER_SECONDS = 120.0


def _worker_health(request: Request) -> tuple[str, float | None]:
    """Classify the background worker: ``absent`` / ``starting`` / ``ok`` / ``stale``.

    ``absent`` is NOT a failure: most deployments (and every community/self-host
    boot) run no in-process worker at all, and an API serving without one is
    working as configured. Only a worker that EXISTS and has stopped beating is
    a fault.
    """
    worker = getattr(request.app.state, "in_process_worker", None)
    if worker is None:
        return "absent", None
    beat = worker.last_beat_at
    if beat is None:
        # Started but the loop has not completed its first iteration yet.
        return "starting", None
    age = (datetime.now(UTC) - beat).total_seconds()
    return ("stale" if age > _WORKER_BEAT_STALE_AFTER_SECONDS else "ok"), age


def _document_index_health(request: Request) -> dict[str, object] | None:
    """The document indexer's state: ``ok``, or ``exhausted`` when its threads are stuck.

    ``exhausted`` (D-FV0-31, fifth review F1): too many indexer threads are stuck in calls
    that never returned, so indexing is paused. A background fault, like a stale worker:
    it degrades ``/healthz`` and leaves ``/livez`` alone. ``None`` without an indexer.
    """
    indexer = getattr(request.app.state, "document_indexer", None)
    if indexer is None:
        return None
    return {
        "state": "exhausted" if indexer.exhausted else "ok",
        "abandoned_threads": indexer.abandoned_threads,
    }


#: How often readiness probes the erasure ledger again while the last probe did not pass.
_LEDGER_REPROBE_SECONDS = 30.0


def _ledger_writable(state: object) -> bool | None:
    """The last probe's answer, probed again (rate limited) until it passes (review L3)."""
    writable = getattr(state, "erasure_ledger_writable", None)
    engine = getattr(state, "platform_engine", None)
    if writable is True or engine is None:
        return writable
    last = getattr(state, "erasure_ledger_probed_at", None)
    if last is not None and time.monotonic() - last < _LEDGER_REPROBE_SECONDS:
        return writable
    writable = ErasureLedger(engine).can_write()
    state.erasure_ledger_writable = writable  # type: ignore[attr-defined]
    state.erasure_ledger_probed_at = time.monotonic()  # type: ignore[attr-defined]
    return writable


def _erasures_blocked(request: Request) -> bool:
    """Hosted, and the erasure ledger is unwritable for good (not merely unreachable once)."""
    config = getattr(request.app.state, "config", None)
    if config is None or config.edition is not Edition.cloud:
        return False
    return _ledger_writable(request.app.state) is False


@router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    """Readiness: DB connectivity, background-worker liveness, the document indexer."""
    engine = getattr(request.app.state, "rls_engine", None)
    if engine is None:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "degraded", "db": "not_configured"},
        )
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 — any connectivity failure → 503
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "unavailable", "db": "disconnected"},
        )
    worker_state, beat_age = _worker_health(request)
    body: dict[str, object] = {"status": "ok", "db": "connected", "worker": worker_state}
    if _erasures_blocked(request):
        # R9-284 review L7: deletes would be accepted and never erased.
        body["status"] = "degraded"
        body["erasure_ledger"] = "unwritable"
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body)
    if beat_age is not None:
        body["worker_beat_age_seconds"] = round(beat_age, 1)
    index = _document_index_health(request)
    if index is not None:
        body["document_index"] = index
    if worker_state == "stale" or (index is not None and index["state"] == "exhausted"):
        body["status"] = "degraded"
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body)
    return JSONResponse(status_code=status.HTTP_200_OK, content=body)


@router.get("/livez")
async def livez() -> JSONResponse:
    """Liveness probe — process is up; no dependency checks."""
    return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "ok"})
