"""A failed delegated voice turn reaches an open tab and the connector channel (R9-344).

A spoken ask voice confirms runs as a ``delegated_turn`` job. When it fails, the handler says
so through the origination failure notifier. The task-leg tenant hands its notifiers the
process's live-session registry and its bound connector channels, so a failure shows up live
in an open tab and goes out on Telegram (or wherever the conversation lives). The delegated
tenant built its services without either, so its failures were saved and shown on the web
only: no live event, nothing on the channel the user was actually using.

Every assertion goes through the real ``build_worker_registry``. The collaborators are mocks
because the composition is lazy: nothing here touches a database.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from persona.jobs import DELEGATED_TURN_JOB_TYPE
from persona.schema.origination import PersonaIdentityTag
from persona_api.approvals.failure import account_for_budget_pause
from persona_api.background.worker_root import build_worker_registry
from persona_api.config import APIConfig, Edition
from persona_api.services import origination_adapters

_DB = "postgresql+psycopg://super@localhost/persona_shell"
_APP_DB = "postgresql+psycopg://persona_app@localhost/persona_shell"


def _delegated_handler(*, live_sessions: object, channels: object) -> Any:  # noqa: ANN401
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
        live_sessions=live_sessions,  # type: ignore[arg-type]
        channels=channels,  # type: ignore[arg-type]
    )
    return registry.get(DELEGATED_TURN_JOB_TYPE).handler


def test_the_origination_notifier_gets_live_sessions_and_channels() -> None:
    """The create door's failure notifier holds the same registry and channels as the worker."""
    sessions, channels = MagicMock(name="live_sessions"), MagicMock(name="channels")
    handler = _delegated_handler(live_sessions=sessions, channels=channels)
    notifier = handler._origination._notifier  # noqa: SLF001
    assert notifier._sessions is sessions  # noqa: SLF001
    assert notifier._channels is channels  # noqa: SLF001


def test_the_steering_notifier_gets_live_sessions_and_channels() -> None:
    """A delegated pause or cancel that fails is reported on the same reach as a create."""
    sessions, channels = MagicMock(name="live_sessions"), MagicMock(name="channels")
    handler = _delegated_handler(live_sessions=sessions, channels=channels)
    notifier = handler._steering._notifier  # noqa: SLF001
    assert notifier._sessions is sessions  # noqa: SLF001
    assert notifier._channels is channels  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_delegated_failure_is_delivered_to_both(monkeypatch: pytest.MonkeyPatch) -> None:
    """The failure account goes out with the live registry and the channels, not web only."""
    sessions, channels = MagicMock(name="live_sessions"), MagicMock(name="channels")
    handler = _delegated_handler(live_sessions=sessions, channels=channels)
    delivered: list[dict[str, object]] = []

    async def _originate(**kwargs: object) -> None:
        delivered.append(kwargs)

    monkeypatch.setattr(origination_adapters, "_originate_on_conversation", _originate)
    await handler._origination._notifier.notify(  # noqa: SLF001
        account_for_budget_pause("t1", cap_micros=1, spent_micros=1),
        persona=PersonaIdentityTag(persona_id="p1", display_name="Iris", visual_ref="a.png"),
        owner_id="u1",
        conversation_id="c1",
    )
    assert len(delivered) == 1
    assert delivered[0]["sessions"] is sessions
    assert delivered[0]["channels"] is channels
