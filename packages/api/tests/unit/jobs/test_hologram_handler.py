"""The durable hologram job: keys, failure states and what is told about it (Spec HG0)."""

# ruff: noqa: ANN401, ARG002 - the fakes mirror real signatures
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger as loguru_logger
from persona.errors import PermanentJobError
from persona.jobs import JobRegistry, JobState
from persona_api.jobs.handlers import hologram as job
from persona_api.jobs.queue import JobRecord
from persona_api.services.hologram_design_service import HologramDesignError

if TYPE_CHECKING:
    from collections.abc import Iterator

_OWNER = "u_holo"
_PERSONA = "persona_holo"
_SECRET = "text from the persona"


def _record(state: JobState, *, payload: dict[str, Any] | None = None) -> JobRecord:
    now = datetime.now(UTC)
    return JobRecord(
        id="job-7",
        type=job.HOLOGRAM_JOB_TYPE,
        owner_id=_OWNER,
        payload=payload or {"persona_id": _PERSONA},
        idempotency_key="k",
        state=state,
        priority=0,
        attempt=1,
        max_attempts=2,
        scheduled_at=now,
        created_at=now,
        lease_expires_at=None,
        locked_by=None,
        last_error=None,
    )


class _Queue:
    def __init__(self, latest: JobRecord | None = None) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self._latest = latest

    def enqueue(self, **kwargs: Any) -> None:
        self.rows.setdefault(kwargs["idempotency_key"], kwargs)  # ON CONFLICT DO NOTHING

    def latest(self, *, owner_id: str, job_type: str, idempotency_key_prefix: str) -> Any:
        assert (job_type, idempotency_key_prefix) == ("hologram_design", f"hologram:{_PERSONA}:")
        return self._latest


class _Context:
    owner_id = _OWNER
    job_id = "job-7"
    attempt = 1

    @contextmanager
    def connection(self) -> Iterator[None]:
        yield None

    def meter(self, **_: Any) -> None:
        raise AssertionError("a hologram is never metered or charged")


def _handle(monkeypatch: pytest.MonkeyPatch, outcome: Exception | bool) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    async def _make(**kwargs: Any) -> bool:
        seen.update(kwargs)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(job.hologram_design_service, "make_hologram", _make)
    payload = job.HologramDesignPayload(persona_id=_PERSONA, replaces="abc", request="first")
    handler = job.HologramDesignHandler(backend=object())  # type: ignore[arg-type]
    asyncio.run(handler.handle(payload, _Context()))
    return seen


def test_the_handler_works_for_the_jobs_owner_and_the_asked_hologram(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _handle(monkeypatch, True)
    assert (seen["owner_id"], seen["persona_id"], seen["replaces"]) == (_OWNER, _PERSONA, "abc")


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (HologramDesignError(_SECRET), PermanentJobError),
        (RuntimeError(_SECRET), job.HologramJobError),
        (TimeoutError(_SECRET), job.HologramJobError),
    ],
)
def test_a_failure_is_logged_and_stored_by_its_type_only(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, expected: type[Exception]
) -> None:
    lines: list[str] = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        with pytest.raises(expected) as caught:
            _handle(monkeypatch, raised)
    finally:
        loguru_logger.remove(sink)
    assert _SECRET not in str(caught.value)
    assert any(type(raised).__name__ in line for line in lines)
    assert not any(_SECRET in line for line in lines)


def test_registration_allows_two_runs() -> None:
    registry = JobRegistry()
    job.register_hologram_handler(registry, backend=object())  # type: ignore[arg-type]
    spec = registry.get("hologram_design")
    assert spec.retry.max_attempts == 2
    payload = job.HologramDesignPayload(persona_id=_PERSONA)
    assert spec.idempotency_key(payload) == f"hologram:{_PERSONA}:create"


def test_the_create_job_is_queued_once() -> None:
    queue = _Queue()
    for _ in range(2):
        job.enqueue_hologram_create(queue, owner_id=_OWNER, persona_id=_PERSONA)  # type: ignore[arg-type]
    assert list(queue.rows) == [f"hologram:{_PERSONA}:create"]
    assert queue.rows[f"hologram:{_PERSONA}:create"]["payload"] == {"persona_id": _PERSONA}


def _remake(queue: _Queue) -> bool:
    return job.enqueue_hologram_remake(
        queue,  # type: ignore[arg-type]
        owner_id=_OWNER,
        persona_id=_PERSONA,
        replaces="abc",
    )


@pytest.mark.parametrize("state", [JobState.QUEUED, JobState.CLAIMED, JobState.RUNNING])
def test_nothing_is_queued_while_one_is_being_made(state: JobState) -> None:
    queue = _Queue(_record(state))
    assert _remake(queue) is False
    assert queue.rows == {}


def test_two_requests_at_the_same_moment_leave_one_job() -> None:
    queue = _Queue(_record(JobState.SUCCEEDED))
    assert _remake(queue) is True
    assert _remake(queue) is True  # both read the same finished job before either was queued
    (key,) = queue.rows
    assert key == f"hologram:{_PERSONA}:make:job-7"
    assert queue.rows[key]["payload"] == {
        "persona_id": _PERSONA,
        "replaces": "abc",
        "request": "job-7",
    }


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (JobState.QUEUED, "pending"),
        (JobState.CLAIMED, "pending"),
        (JobState.RUNNING, "pending"),
        (JobState.DEAD, "failed"),
        (JobState.FAILED, "failed"),
        (JobState.SUCCEEDED, None),
    ],
)
def test_the_status_follows_the_newest_job(state: JobState, expected: str | None) -> None:
    queue: Any = _Queue(_record(state))
    status = job.hologram_status(queue, owner_id=_OWNER, persona_id=_PERSONA, stored="none")
    assert status == expected


def test_a_failure_is_not_told_once_another_hologram_was_chosen() -> None:
    failed: Any = _Queue(_record(JobState.DEAD, payload={"persona_id": "p", "replaces": "old"}))
    ask = {"owner_id": _OWNER, "persona_id": _PERSONA}
    assert job.hologram_status(failed, **ask, stored="old") == "failed"
    assert job.hologram_status(failed, **ask, stored="new") is None
    nothing: Any = _Queue(None)
    assert job.hologram_status(nothing, **ask, stored="none") is None
