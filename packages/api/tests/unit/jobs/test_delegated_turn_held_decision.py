"""A delegated turn confirms only the question it asked itself.

A turn of a person in distress takes an older open question over without asking it. The handler
reads an open question as one the caller has said yes to, so it must leave that one alone.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from persona.schema.conversation import Conversation, ConversationMessage
from persona_api.jobs.handlers.delegated_turn import DelegatedTurnHandler, DelegatedTurnOutcome
from persona_api.services.origination_service import OriginationStatus
from persona_api.services.turn_charge import TurnCharger
from persona_runtime.held_decision import hold_decision
from persona_runtime.task_origination import ContractDraft

_CAREFUL = "I'm glad you told me."


class _Origination:
    def __init__(self) -> None:
        self.created = 0

    async def originate(self, _data: dict[str, object]) -> object:
        self.created += 1
        return SimpleNamespace(status=OriginationStatus.CREATED, task=None)


async def _resolve(waiting: dict[str, str], *, held: bool) -> tuple[DelegatedTurnOutcome, str, int]:
    conversation = Conversation(
        conversation_id="c1",
        persona_id="astrid",
        messages=[
            ConversationMessage(
                role="assistant",
                content="Shall I go ahead?",
                created_at=datetime.now(UTC),
                metadata=waiting,
            )
        ],
    )
    if held:
        conversation.messages.append(
            ConversationMessage(
                role="assistant",
                content=_CAREFUL,
                created_at=datetime.now(UTC),
                metadata=hold_decision(conversation),
            )
        )
    origination = _Origination()
    handler = DelegatedTurnHandler(
        runtime_factory=None,  # type: ignore[arg-type]
        origination_service=origination,  # type: ignore[arg-type]
        steering_service=None,  # type: ignore[arg-type]
        rls_engine=None,  # type: ignore[arg-type]
        turn_charger=TurnCharger(credits_policy=None, rls_engine=None),
    )
    handler._persona_name = lambda _persona_id: "Astrid"  # type: ignore[method-assign]
    outcome, words = await handler._resolve_outcome(
        conversation=conversation,
        events=[],
        reply_text=_CAREFUL,
        owner_id="user-1",
        conversation_id="c1",
        persona_id="astrid",
        delegation_key="d1",
    )
    return outcome, words, origination.created


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False])
async def test_a_held_new_task_is_not_created(held: bool) -> None:
    draft = ContractDraft(goal="check the inbox").model_dump_json()
    outcome, words, created = await _resolve({"contract_proposal": draft}, held=held)
    assert outcome is DelegatedTurnOutcome.SUCCEEDED
    assert (words == _CAREFUL, created) == ((True, 0) if held else (False, 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False])
async def test_a_held_cancel_is_not_announced(held: bool) -> None:
    _, words, _ = await _resolve({"cancel_proposal": "t1"}, held=held)
    assert (words == _CAREFUL) is held
