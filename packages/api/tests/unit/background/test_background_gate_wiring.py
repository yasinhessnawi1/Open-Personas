"""The worker hands the gate for background work to everything that has to ask it (R9-094).

A gate nobody asks limits nothing, and nobody would see it. This builds the REAL registry with
initiative and event triggers on (no database is opened) and asks each handler's own check.
"""

from __future__ import annotations

import ast
import inspect
from typing import TYPE_CHECKING

import pytest
from persona.jobs import JobRegistry
from persona.jobs.title import TITLE_REFRESH_JOB_TYPE
from persona_api.approvals.kill_switch import KillSwitchStore
from persona_api.background import worker_root
from persona_api.config import APIConfig, Edition
from persona_api.editions import build_held_release
from persona_api.editions.credits_policy import ReportingCreditsPolicy
from persona_api.events import EVENT_CANDIDATE_JOB_TYPE, build_event_dispatcher
from persona_api.initiative.deferred_flush import INITIATIVE_DEFERRED_FLUSH_JOB_TYPE
from persona_api.initiative.handler import INITIATIVE_SCAN_JOB_TYPE
from persona_api.jobs.handlers.episodic_consolidation import EPISODIC_CONSOLIDATION_JOB_TYPE
from persona_api.jobs.handlers.synthesis import SYNTHESIS_JOB_TYPE
from persona_api.jobs.worker import build_worker
from persona_api.services.background_limit import BackgroundGate, always_open
from sqlalchemy import create_engine

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine


class _Tiers:
    configured_tier_names = ("small", "mid")

    def get(self, _tier: str) -> object:
        return object()


def _config(**values: object) -> APIConfig:
    return APIConfig(
        database_url="postgresql+psycopg://super@localhost/p",
        app_database_url="postgresql+psycopg://persona_app@localhost/p",
        edition=Edition.cloud,
        **values,  # type: ignore[arg-type]
    )


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "true")
    monkeypatch.setenv("PERSONA_EVENT_TRIGGERS_ENABLED", "true")
    monkeypatch.setattr(KillSwitchStore, "is_owner_autonomy_paused", lambda _self, _owner: False)
    unreachable = create_engine("postgresql+psycopg://nobody@localhost/none")
    yield unreachable
    unreachable.dispose()


def _registry(
    engine: Engine, config: APIConfig, *, memory_backend: object | None = None
) -> JobRegistry:
    return worker_root.build_worker_registry(
        rls_engine=engine,
        embedder=None,  # type: ignore[arg-type]
        tier_registry=_Tiers(),  # type: ignore[arg-type]
        free_tier_registry=None,
        config=config,
        synthesis_tier="small",
        memory_backend=memory_backend,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    "job_type",
    [INITIATIVE_SCAN_JOB_TYPE, INITIATIVE_DEFERRED_FLUSH_JOB_TYPE, EVENT_CANDIDATE_JOB_TYPE],
)
def test_a_persona_that_speaks_first_asks_the_gate(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, job_type: str
) -> None:
    monkeypatch.setattr(
        worker_root, "build_background_gate", lambda *_a, **_k: lambda owner: owner != "at_limit"
    )
    handler = _registry(engine, _config()).get(job_type).handler
    assert handler._pause_check("at_limit") is True  # type: ignore[attr-defined]  # noqa: SLF001
    assert handler._pause_check("below") is False  # type: ignore[attr-defined]  # noqa: SLF001


def test_titles_and_event_watches_ask_the_gate_only_with_the_flag_on(engine: Engine) -> None:
    for enabled in (True, False):
        config = _config(background_limit_enabled=enabled)
        titles = _registry(engine, config).get(TITLE_REFRESH_JOB_TYPE).handler
        watches = build_event_dispatcher(rls_engine=engine, config=config)
        for asked in (titles._may_start, watches._background_may_start):  # type: ignore[attr-defined]  # noqa: SLF001
            if enabled:
                assert isinstance(getattr(asked, "__self__", None), BackgroundGate)
            else:
                assert asked is always_open


def test_memory_waits_only_with_the_flag_on(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERSONA_EPISODIC_ENGINE_ENABLED", "true")
    for enabled in (True, False):
        registry = _registry(
            engine, _config(background_limit_enabled=enabled), memory_backend=object()
        )
        for job_type in (SYNTHESIS_JOB_TYPE, EPISODIC_CONSOLIDATION_JOB_TYPE):
            handler = registry.get(job_type).handler
            assert handler._queue is not None  # type: ignore[attr-defined]  # noqa: SLF001
            hold = handler._held_until  # type: ignore[attr-defined]  # noqa: SLF001
            assert (hold is not None) is enabled


def test_the_steps_of_tasks_get_the_limit() -> None:
    """Their handler needs a whole runtime to build, so its call is read."""
    tree = ast.parse(inspect.getsource(worker_root))
    (call,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "register_task_leg_handler"
    ]
    passed = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
    assert passed["held_until"].startswith("build_background_hold(config")


def test_the_scheduler_gets_a_gate_on_its_own_engine() -> None:
    """The tick is built inside a closure the test cannot reach, so its call is read."""
    tree = ast.parse(inspect.getsource(worker_root.start_in_process_worker))
    (call,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "build_scheduler_tick"
    ]
    passed = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
    assert passed["background_may_start"].startswith("build_background_gate(config")
    assert "rls_engine=tick_rls_engine" in passed["background_may_start"]


def test_the_worker_looks_again_after_it_held_a_step(engine: Engine) -> None:
    """The step is back in the queue only when the worker put it there, so the worker asks."""
    tree = ast.parse(inspect.getsource(worker_root.start_in_process_worker))
    (call,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "build_worker"
    ]
    passed = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
    assert passed["on_held"] == "build_held_release(config, rls_engine=rls_engine)"

    assert build_held_release(_config(), rls_engine=engine) is None
    release = build_held_release(_config(background_limit_enabled=True), rls_engine=engine)
    assert release is not None
    # Community here: the cloud's worker first asks the database who it is.
    local = APIConfig(database_url="postgresql+psycopg://nobody@localhost/none")
    worker = build_worker(
        local.model_copy(update={"edition": Edition.community}), JobRegistry(), on_held=release
    )
    assert worker._executor._on_held is release  # noqa: SLF001


def test_every_background_charge_can_start_the_top_up(engine: Engine) -> None:
    """A tenant built with the plain policy would cross the line in silence (R9-418)."""
    tree = ast.parse(inspect.getsource(worker_root.build_worker_registry))
    policies = [
        ast.unparse(kw.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for kw in node.keywords
        if kw.arg == "credits_policy"
    ]
    # The one exception draws the person's picture, which is not background work.
    assert sorted(policies) == ["background_credits"] * 8 + ["build_credits_policy(config)"]

    config = _config(
        background_limit_enabled=True, billing_stripe_enabled=True, stripe_secret_key="not-a-key"
    )
    titles = _registry(engine, config).get(TITLE_REFRESH_JOB_TYPE).handler
    assert isinstance(titles._credits_policy, ReportingCreditsPolicy)  # type: ignore[attr-defined]  # noqa: SLF001
