"""The durable hologram job: keys, failure states and what is told about it (Spec HG0)."""

# ruff: noqa: ANN401, ARG002 - the fakes mirror real signatures
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger as loguru_logger
from persona.errors import PermanentJobError
from persona.jobs import JobRegistry, JobState
from persona_api.background.worker_root import build_worker_registry
from persona_api.config import APIConfig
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
    attempt = 1

    def __init__(self, owner_id: str = _OWNER, job_id: str = "job-7") -> None:
        self.owner_id = owner_id
        self.job_id = job_id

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
    handler = job.HologramDesignHandler(backend=object(), queue=_Queue())  # type: ignore[arg-type]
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
    job.register_hologram_handler(registry, backend=object(), queue=_Queue())  # type: ignore[arg-type]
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


# -- how many at once -------------------------------------------------------


def test_one_design_per_user_and_two_in_the_worker_and_the_rest_wait_without_a_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _scenario() -> None:
        running: list[str] = []
        finish = asyncio.Event()

        async def _make(*, owner_id: str, **_: Any) -> bool:
            running.append(owner_id)
            await finish.wait()
            return True

        monkeypatch.setattr(job.hologram_design_service, "make_hologram", _make)
        queue = _Queue()
        handler = job.HologramDesignHandler(backend=object(), queue=queue)  # type: ignore[arg-type]

        def start(owner: str, job_id: str) -> asyncio.Task[None]:
            payload = job.HologramDesignPayload(persona_id=f"p-{job_id}", replaces="abc")
            return asyncio.create_task(handler.handle(payload, _Context(owner, job_id)))

        first = start("ann", "1")
        await asyncio.sleep(0)
        same_user = start("ann", "2")
        await asyncio.wait_for(same_user, 1)  # ended at once: its slot is free
        second = start("ben", "3")
        await asyncio.sleep(0)
        third_user = start("cat", "4")
        await asyncio.wait_for(third_user, 1)
        assert running == ["ann", "ben"]

        assert list(queue.rows) == ["hologram:p-2:create:after:2", "hologram:p-4:create:after:4"]
        again = queue.rows["hologram:p-2:create:after:2"]
        assert (again["owner_id"], again["type"]) == ("ann", "hologram_design")
        assert again["payload"] == {"persona_id": "p-2", "replaces": "abc"}
        wait = again["scheduled_at"] - datetime.now(UTC)
        assert timedelta(seconds=20) < wait <= timedelta(seconds=30)

        finish.set()
        await asyncio.gather(first, second)
        await asyncio.wait_for(start("ann", "5"), 1)
        assert running == ["ann", "ben", "ann"]

    asyncio.run(_scenario())


def test_a_failed_design_gives_its_place_back(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(**_: Any) -> bool:
        raise RuntimeError

    monkeypatch.setattr(job.hologram_design_service, "make_hologram", _down)
    queue = _Queue()
    handler = job.HologramDesignHandler(backend=object(), queue=queue)  # type: ignore[arg-type]
    for _ in range(3):
        with pytest.raises(job.HologramJobError):
            asyncio.run(handler.handle(job.HologramDesignPayload(persona_id="p"), _Context()))
    assert queue.rows == {}


# -- the real worker --------------------------------------------------------


def test_waiting_does_not_give_a_design_more_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(**_: Any) -> None:
        raise TimeoutError

    monkeypatch.setattr(job.hologram_design_service, "make_hologram", fails)
    queue = _Queue()
    handler = job.HologramDesignHandler(backend=object(), queue=queue)
    payload = job.HologramDesignPayload(persona_id=_PERSONA)
    first = _Context()
    with pytest.raises(job.HologramJobError):  # run 1 of 2: may be tried again
        asyncio.run(handler.handle(payload, first))

    first.attempt = 2
    handler._owners.add(_OWNER)  # noqa: SLF001 - another design of this user is being made
    asyncio.run(handler.handle(payload, first))
    second = _Context(job_id="job-8")
    waiting = job.HologramDesignPayload.model_validate(queue.rows.popitem()[1]["payload"])
    asyncio.run(handler.handle(waiting, second))  # it waits again: still one run used
    waiting = job.HologramDesignPayload.model_validate(queue.rows.popitem()[1]["payload"])
    assert waiting.runs == 1

    handler._owners.clear()  # noqa: SLF001
    with pytest.raises(PermanentJobError):  # run 2 of 2, though the first of its own job
        asyncio.run(handler.handle(waiting, _Context(job_id="job-9")))


@pytest.mark.parametrize("enabled", [True, False])
def test_the_real_worker_has_the_handler_and_the_switch_reaches_it(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """Switched off, a job that was already queued ends well and asks no model."""
    asked: list[str] = []

    async def _make(**kwargs: Any) -> bool:
        asked.append(kwargs["persona_id"])
        return True

    monkeypatch.setattr(job.hologram_design_service, "make_hologram", _make)
    monkeypatch.setenv("PERSONA_API_HOLOGRAM_GENERATION_ENABLED", str(enabled).lower())
    registry = build_worker_registry(
        rls_engine=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        tier_registry=None,  # type: ignore[arg-type]
        free_tier_registry=None,
        config=APIConfig(),
        synthesis_tier="small",
    )
    assert "hologram_design" in registry.types()
    handler = registry.get("hologram_design").handler
    asyncio.run(handler.handle(job.HologramDesignPayload(persona_id=_PERSONA), _Context()))
    assert asked == ([_PERSONA] if enabled else [])
