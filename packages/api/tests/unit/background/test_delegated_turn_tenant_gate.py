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


# --- R9-344: enqueue implies handler, said out loud at startup ---------------------------------
#
# Voice is a separate process and cannot read this worker's registry (it does not import
# persona_api), so it cannot ask ``avatar_queue_available``-style before it enqueues. The worker
# is the side that knows, so it is the side that speaks: when it cannot run a delegated turn on a
# deployment that talks to a voice service, it raises an operator alert at startup instead of
# letting every spoken ask dead-letter as an unknown job type later.

_VOICE_URL = "http://voice.internal:8001"


def test_queue_ready_needs_a_runtime_factory_and_a_memory_backend() -> None:
    """The one predicate the registration and the startup alert both read."""
    from persona_api.jobs.handlers.delegated_turn import delegated_turn_queue_ready

    assert delegated_turn_queue_ready(runtime_factory=MagicMock(), memory_backend=MagicMock())
    assert not delegated_turn_queue_ready(runtime_factory=None, memory_backend=MagicMock())
    assert not delegated_turn_queue_ready(runtime_factory=MagicMock(), memory_backend=None)
    assert not delegated_turn_queue_ready(runtime_factory=None, memory_backend=None)


def _alerts_for(
    monkeypatch: pytest.MonkeyPatch,
    *,
    voice_service_url: str,
    runtime_factory: object | None,
    memory_backend: object | None,
) -> list[str]:
    alerts: list[str] = []
    monkeypatch.setattr(
        worker_root._log,  # noqa: SLF001
        "error",
        lambda msg, **_k: alerts.append(msg) if msg.startswith("OPERATOR ALERT") else None,
    )
    build_worker_registry(
        rls_engine=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        tier_registry=None,  # type: ignore[arg-type]
        free_tier_registry=None,
        config=APIConfig(
            database_url=_DB, app_database_url=_APP_DB, voice_service_url=voice_service_url
        ),
        synthesis_tier="small",
        runtime_factory=runtime_factory,  # type: ignore[arg-type]
        memory_backend=memory_backend,  # type: ignore[arg-type]
        edition=Edition.cloud,
    )
    return alerts


@pytest.mark.parametrize(
    ("runtime_factory", "memory_backend"),
    [(None, MagicMock()), (MagicMock(), None), (None, None)],
)
def test_startup_alerts_when_voice_is_on_and_no_handler(
    monkeypatch: pytest.MonkeyPatch, runtime_factory: object, memory_backend: object
) -> None:
    """A voice deployment whose worker cannot run delegated turns says so loudly at boot."""
    alerts = _alerts_for(
        monkeypatch,
        voice_service_url=_VOICE_URL,
        runtime_factory=runtime_factory,
        memory_backend=memory_backend,
    )
    assert len(alerts) == 1
    assert "delegated_turn" in alerts[0]
    assert "PERSONA_VOICE_DELEGATION_ENABLED" in alerts[0]


def test_no_alert_when_the_worker_can_run_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler is registered, so there is nothing to warn about."""
    alerts = _alerts_for(
        monkeypatch,
        voice_service_url=_VOICE_URL,
        runtime_factory=MagicMock(),
        memory_backend=MagicMock(),
    )
    assert alerts == []


def test_no_alert_without_a_voice_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """No voice service, no spoken asks to dead-letter: a voice-less boot stays quiet."""
    alerts = _alerts_for(
        monkeypatch, voice_service_url="", runtime_factory=None, memory_backend=None
    )
    assert alerts == []
