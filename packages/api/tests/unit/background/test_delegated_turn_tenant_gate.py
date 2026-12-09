"""PRODUCTION registers the ``delegated_turn`` tenant whatever the initiative flag says (R9-340).

A spoken ask that voice confirms is enqueued as a ``delegated_turn`` job, and the worker runs
it. The registration used to sit inside the ``initiative_settings.enabled`` branch, a different
feature's flag that defaults OFF. With initiative off and voice delegation on, the worker had
no handler for the type, so the executor dead-lettered every delegated turn as an unknown job
type: the user heard "preparing that in the background" and nothing ran or was charged. The
auto-top-up tenant had the same mistake (see ``test_m5_autotopup_tenant_gate``).

Every assertion goes through the real ``build_worker_registry``. The collaborators are mocks
because the composition is lazy: nothing here touches a database.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona_api.background import worker_root
from persona_api.background.worker_root import build_worker_registry
from persona_api.config import APIConfig, Edition
from persona_api.initiative.deferred_flush import INITIATIVE_DEFERRED_FLUSH_JOB_TYPE
from persona_api.initiative.handler import INITIATIVE_SCAN_JOB_TYPE

_DB = "postgresql+psycopg://super@localhost/persona_shell"
_APP_DB = "postgresql+psycopg://persona_app@localhost/persona_shell"


def _production_types(
    *, runtime_factory: object | None = None, memory_backend: object | None = None
) -> list[str]:
    registry = build_worker_registry(
        rls_engine=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        tier_registry=None,  # type: ignore[arg-type]
        free_tier_registry=None,
        config=APIConfig(database_url=_DB, app_database_url=_APP_DB),
        synthesis_tier="small",
        runtime_factory=runtime_factory,  # type: ignore[arg-type]
        memory_backend=memory_backend,  # type: ignore[arg-type]
        edition=Edition.cloud,
    )
    return registry.types()


def _with_delegation_deps() -> list[str]:
    return _production_types(runtime_factory=MagicMock(), memory_backend=MagicMock())


def test_registered_when_initiative_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bug: initiative off left voice delegation with no handler, so every job dead-lettered."""
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "false")
    assert DELEGATED_TURN_JOB_TYPE in _with_delegation_deps()


def test_registered_when_initiative_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Initiative on keeps the tenant it always had."""
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "true")
    assert DELEGATED_TURN_JOB_TYPE in _with_delegation_deps()


def test_initiative_adds_only_its_own_tenants(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turning initiative on changes the registry by exactly its two tenants, nothing else.

    The same blast-radius check ``test_a5_default_off`` makes, here with the runtime factory
    and memory backend present, which is where the delegated turn tenant used to ride along.
    """
    # Event triggers add their own initiative-gated tenant; pin them off so the diff is A5's.
    monkeypatch.setenv("PERSONA_EVENT_TRIGGERS_ENABLED", "false")
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "false")
    off = set(_with_delegation_deps())
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "true")
    on = set(_with_delegation_deps())
    assert on - off == {INITIATIVE_SCAN_JOB_TYPE, INITIATIVE_DEFERRED_FLUSH_JOB_TYPE}
    assert off - on == set()


@pytest.mark.parametrize("initiative", ["false", "true"])
def test_not_registered_without_its_dependencies(
    monkeypatch: pytest.MonkeyPatch, initiative: str
) -> None:
    """No runtime factory or no memory backend: there is nothing to run the turn on."""
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", initiative)
    assert DELEGATED_TURN_JOB_TYPE not in _production_types(memory_backend=MagicMock())
    assert DELEGATED_TURN_JOB_TYPE not in _production_types(runtime_factory=MagicMock())


@pytest.mark.parametrize("billing", [True, False])
@pytest.mark.parametrize("initiative", ["false", "true"])
def test_the_top_up_trigger_follows_billing(
    monkeypatch: pytest.MonkeyPatch, billing: bool, initiative: str
) -> None:
    """The moved registration still hands the tenant a top-up trigger exactly when billing is on."""
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", initiative)
    monkeypatch.setattr(
        worker_root, "build_stripe_gateway", lambda _c: MagicMock() if billing else None
    )
    registry = build_worker_registry(
        rls_engine=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        tier_registry=None,  # type: ignore[arg-type]
        free_tier_registry=None,
        config=APIConfig(database_url=_DB, app_database_url=_APP_DB),
        synthesis_tier="small",
        runtime_factory=MagicMock(),
        memory_backend=MagicMock(),
        edition=Edition.cloud,
    )
    handler = registry.get(DELEGATED_TURN_JOB_TYPE).handler
    assert (handler._topup_trigger is not None) is billing  # noqa: SLF001
