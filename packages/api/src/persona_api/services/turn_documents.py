"""What a chat turn reads of its conversation's documents (Spec 14, Spec FV0 T11).

An edit is saved before its document is brought to the new version, and that second part
can fail (a full disk, an index fence held too long). Such a document would answer from the
old text while the user sees the new version, so a turn brings it up to date first. That is
bounded and best effort: past :data:`REPAIR_WAIT_SECONDS` the turn goes on with what is
there and the repair with its own work, for the next turn.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from persona.logging import get_logger

from persona_api.services import chat_service, document_service
from persona_api.services.file_edit_service import file_edit_service_for

if TYPE_CHECKING:
    from persona_runtime.prompt import DocumentContext

__all__ = ["REPAIR_WAIT_SECONDS", "turn_document_context"]

_log = get_logger("api.turn_documents")

#: How long a turn waits for documents an edit left behind.
REPAIR_WAIT_SECONDS: float = 5.0


async def turn_document_context(
    state: Any,  # noqa: ANN401 - an app's ``state`` has no type
    *,
    owner_id: str,
    conversation_id: str,
    user_message: str,
) -> DocumentContext | None:
    """The turn's document context, or ``None`` when it could not be built: the persona then
    does not see the documents this turn, and the chat goes on."""
    document_store_builder = getattr(state, "build_document_store", None)
    try:
        conversation = chat_service.get_conversation(
            rls_engine=state.rls_engine, conversation_id=conversation_id
        )
        persona_id = str(conversation["persona_id"])
        await _repair(state, owner_id, persona_id, conversation_id)
        return await document_service.build_document_context(
            parser=state.document_parser,
            file_storage=state.file_storage,
            owner_id=owner_id,
            persona_id=persona_id,
            conversation_id=conversation_id,
            user_message=user_message,
            document_store=(document_store_builder() if document_store_builder else None),
            # D-FV0-31: a document whose index never started is picked up here.
            index_scheduler=getattr(state, "document_index_scheduler", None),
        )
    except Exception:  # noqa: BLE001 - document path is best-effort
        _log.warning("a turn goes on without its documents; conversation={}", conversation_id)
        return None


async def _repair(
    state: Any,  # noqa: ANN401 - an app's ``state`` has no type
    owner_id: str,
    persona_id: str,
    conversation_id: str,
) -> None:
    """Bring the conversation's documents to their files' heads, for as long as a turn waits."""
    service = file_edit_service_for(state)
    if service is None:
        return
    repair = asyncio.ensure_future(
        service.repair_documents(
            owner_id=owner_id, persona_id=persona_id, conversation_id=conversation_id
        )
    )
    # ``wait`` does not cancel what it waits for: a slow repair ends on its own.
    done, _ = await asyncio.wait({repair}, timeout=REPAIR_WAIT_SECONDS)
    if not done:
        _log.info("documents are still being brought up to date; the turn goes on")
    elif repair.cancelled() or repair.exception() is not None:
        _log.warning("could not look for documents an edit left behind")
