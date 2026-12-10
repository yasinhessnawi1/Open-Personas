"""A retried event-suggestion job charges the owner once, on the real ledger (R9-317 item 5).

The unit half (``tests/unit/events/test_a7_candidate_billing.py``) proves every attempt of
one fire presents the same ``evtcand:{event_id}:{trigger_id}`` key. This half proves what
the key buys: the cloud credits policy's ``capture_up_to_idempotent`` turns the retry's
charge into nothing, so the balance moves once and the ledger holds one row. Credits live
in Postgres behind RLS, so this needs a real database and is marked ``integration`` (it
runs in CI, not locally, by owner rule).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.types import ChatResponse, TokenUsage
from persona.initiative import InitiativeSettings
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.editions.credits_policy import MeteredCreditsPolicy
from persona_api.events import (
    EventCandidateHandler,
    EventCandidatePayload,
    SmallTierEventCandidateProducer,
)
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from persona_api.services.llm_usage_collector import UsageCollectingBackend
from sqlalchemy import select, text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.initiative import InitiativeCandidate
    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_OWNER = "user_evtcand_billing"
_KEY = "evtcand:evt-1:trg-1"

_PAYLOAD = EventCandidatePayload(
    persona_id="pers-1",
    event_kind="connector.message_received",
    event_id="evt-1",
    trigger_id="trg-1",
    human="a message from the landlord arrived",
    causal_chain=("trg-1",),
    grounding_kind="conversation",
    grounding_ref="conv-9",
)


class _PricedBackend:
    """One priced model call per fire (2.1 cents actual), so the charge is 3 credits."""

    provider_name = "openrouter"
    model_name = "mid"
    supports_native_tools = False
    supports_vision = False

    async def chat(self, messages: object, **_kw: object) -> ChatResponse:  # noqa: ARG002
        return ChatResponse(
            content='{"candidate": null}',
            usage=TokenUsage(
                prompt_tokens=400, completion_tokens=500, total_tokens=900, cost_usd=0.021
            ),
            model="mid",
            provider="openrouter",
            latency_ms=1.0,
        )


class _Source:
    def conversation_content(self, owner_id: str, conversation_id: str) -> str | None:  # noqa: ARG002
        return "Landlord: please send the signed lease back."

    def task_content(self, owner_id: str, task_id: str) -> str | None:  # noqa: ARG002
        return None


class _NoSink:
    async def submit(self, candidates: tuple[InitiativeCandidate, ...]) -> None:  # noqa: ARG002
        return None


class _Wellbeing:
    def is_gated_subject(self, owner_id: str, grounding_kind: str, grounding_ref: str) -> bool:  # noqa: ARG002
        return False


@pytest.fixture
def seeded(migrated_engine: Engine, database_url: str) -> Iterator[tuple[Engine, Engine]]:
    """A PAID owner (free owners are not charged for this surface); yields
    ``(rls_engine, superuser_engine)``."""
    with migrated_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:u, :e)"),
            {"u": _OWNER, "e": f"{_OWNER}@example.com"},
        )
        conn.execute(
            text(
                "INSERT INTO subscription (user_id, plan_code, status) VALUES (:u, 'pro', 'active')"
            ),
            {"u": _OWNER},
        )
    rls_engine = make_rls_engine(database_url)
    token = current_user_id.set(_OWNER)
    try:
        yield rls_engine, migrated_engine
    finally:
        current_user_id.reset(token)
        rls_engine.dispose()


def _handler(rls_engine: Engine) -> EventCandidateHandler:
    return EventCandidateHandler(
        producer=SmallTierEventCandidateProducer(
            backend=UsageCollectingBackend(_PricedBackend()),  # type: ignore[arg-type]
            grounding=_Source(),
            settings=InitiativeSettings(),
        ),
        sink=_NoSink(),  # type: ignore[arg-type]
        wellbeing=_Wellbeing(),
        audit=lambda *_a: None,
        credits_policy=MeteredCreditsPolicy(),
        rls_engine=rls_engine,
    )


def _rows(superuser: Engine) -> list[tuple[int, str, Any]]:
    with superuser.begin() as conn:
        rows = conn.execute(
            select(
                credit_transactions_t.c.delta,
                credit_transactions_t.c.reason,
                credit_transactions_t.c.billing_key,
            ).where(
                credit_transactions_t.c.user_id == _OWNER,
                credit_transactions_t.c.billing_key == _KEY,
            )
        ).all()
    return [(int(r[0]), str(r[1]), r[2]) for r in rows]


def _balance(superuser: Engine) -> int:
    with superuser.begin() as conn:
        return int(
            conn.execute(
                text("SELECT balance FROM credits WHERE user_id = :u"), {"u": _OWNER}
            ).scalar_one()
        )


@pytest.mark.asyncio
async def test_a_retried_event_candidate_job_charges_the_owner_once(
    seeded: tuple[Engine, Engine],
) -> None:
    rls_engine, superuser = seeded
    context = SimpleNamespace(owner_id=_OWNER, job_id="j1", meter=lambda **_k: None)

    await _handler(rls_engine).handle(_PAYLOAD, context)  # type: ignore[arg-type]
    after_first = _balance(superuser)
    assert _rows(superuser) == [(-3, "initiative_event_candidate:actual_openrouter", _KEY)]

    await _handler(rls_engine).handle(_PAYLOAD, context)  # type: ignore[arg-type]  # the retry
    assert _balance(superuser) == after_first, "the retried job must not charge again"
    assert len(_rows(superuser)) == 1, "the retry writes no second ledger row"
