"""The worker root wires the event-suggestion handler's billing and gates (R9-317).

Built-but-inert is the failure class: a handler that bills correctly in its own tests but
is composed without its policy, engine or gates charges nothing (or charges a paused
owner) in production. This builds the REAL registry with initiative and event triggers on
(no database is opened) and reads what the ``event_candidate`` handler was given, against
what the scan handler was given, since the two must share the policy, the engine, the
pricing chain and both gates.
"""

from __future__ import annotations

import ast
import inspect

import pytest
from persona_api.background import worker_root
from persona_api.config import APIConfig
from persona_api.events import EVENT_CANDIDATE_JOB_TYPE, EventCandidateHandler
from persona_api.initiative.handler import INITIATIVE_SCAN_JOB_TYPE, InitiativeScanHandler
from sqlalchemy import create_engine


class _Tiers:
    configured_tier_names = ("small", "mid")

    def get(self, _tier: str) -> object:
        return object()


def test_the_event_candidate_handler_gets_the_scans_billing_and_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "true")
    monkeypatch.setenv("PERSONA_EVENT_TRIGGERS_ENABLED", "true")
    engine = create_engine("postgresql+psycopg://nobody@localhost/none")
    try:
        registry = worker_root.build_worker_registry(
            rls_engine=engine,
            embedder=None,  # type: ignore[arg-type]
            tier_registry=_Tiers(),  # type: ignore[arg-type]
            free_tier_registry=None,
            config=APIConfig(
                database_url="postgresql+psycopg://super@localhost/p",
                app_database_url="postgresql+psycopg://persona_app@localhost/p",
            ),
            synthesis_tier="small",
        )
    finally:
        engine.dispose()
    event = registry.get(EVENT_CANDIDATE_JOB_TYPE).handler
    scan = registry.get(INITIATIVE_SCAN_JOB_TYPE).handler
    assert isinstance(event, EventCandidateHandler)
    assert isinstance(scan, InitiativeScanHandler)
    # Billing: the scan's policy and engine, and no minimum (D-ORCH-12-08-b).
    assert event._credits_policy is not None  # noqa: SLF001
    assert type(event._credits_policy) is type(scan._credits_policy)  # noqa: SLF001
    assert event._rls_engine is engine  # noqa: SLF001
    assert scan._rls_engine is engine  # noqa: SLF001
    assert event._floor == 0  # noqa: SLF001
    # The gates: the very objects the scan consults.
    assert event._pause_check == scan._pause_check  # noqa: SLF001
    assert event._dial_reader is scan._dial_reader  # noqa: SLF001


def test_the_event_candidate_handler_prices_on_the_scans_resolver() -> None:
    """The pricing chain needs a runtime factory the registry test cannot build, so the
    keyword is read off the source: the same expression the scan's registration passes."""
    tree = ast.parse(inspect.getsource(worker_root.build_worker_registry))

    def _keywords(func_name: str) -> dict[str, str]:
        calls = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == func_name
        ]
        assert len(calls) == 1, func_name
        return {kw.arg: ast.unparse(kw.value) for kw in calls[0].keywords if kw.arg}

    event = _keywords("register_event_candidate_handler")
    scan = _keywords("InitiativeScanHandler")
    for knob in ("credits_policy", "rls_engine", "cost_source", "pause_check"):
        assert event[knob] == scan[knob], knob
    assert "metadata_resolver" in event["cost_source"]
    assert event["dial_reader"] == scan["dial_reader"] == "_dial_reader"
    assert event["floor"] == "0"
