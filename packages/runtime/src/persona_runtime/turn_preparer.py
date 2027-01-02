"""The instructions for one chat turn, without answering it.

For a caller that asks its own model: it gets the system text
:class:`~persona_runtime.loop.ConversationLoop` would send, from the same functions, and
answers outside this process. No model backend is held here, so nothing in this module can
make a paid call.

What the chat turn does and this does not:

- Tools, skills and files. They do not exist outside our own loop, so the persona is rendered
  without its tools and the sections that teach them are not there.
- The summary of a long chat. It is a paid call. The earlier turns are cut the way the loop
  cuts them, with nothing in their place.
- Writes. Recalled memories are not reinforced, and the user's own graph node is not synced.

And what this does and the chat turn does not:

- It says whether the finished instructions hold a memory (:attr:`PreparedTurn.memory`), and the
  instructions themselves do not ask the persona to remember when they hold none.
- When not all fits, the memories go one by one, the least relevant first.
- A failed recall does not end the turn (:mod:`~persona_runtime.prepared_recall`).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation, ConversationMessage
from pydantic import BaseModel, ConfigDict

from persona_runtime.cache_friendly import prompt_budget
from persona_runtime.graph_window import set_recent_window_from_messages
from persona_runtime.prepared_recall import recall_for_prepared_turn
from persona_runtime.prompt import (
    MemoryState,
    PromptBuilder,
    RetrievedContext,
    memory_statement,
)
from persona_runtime.safety_intercept import InterceptAction, classify_user_message

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import Literal

    from persona.schema.persona import Persona
    from persona.stores.protocol import MemoryStore

    from persona_runtime.crisis_encoder import CrisisScorer
    from persona_runtime.prompt import GraphContext, GraphRecency
    from persona_runtime.unified_recall import UnifiedProjection

__all__ = ["PreparedTurn", "TurnPreparer"]


class PreparedTurn(BaseModel):
    """What to do with one message. Exactly one of ``instructions`` and ``fixed_reply`` is set.

    Attributes:
        instructions: The system text to answer with.
        fixed_reply: The crisis gate's care text. Show it as it is and ask no model.
        memory: What ``instructions`` hold of the persona's memory. ``None`` with a
            ``fixed_reply``. ``"found"``: at least one earlier conversation or piece of
            knowledge. ``"none"``: nothing was found for this message. ``"unavailable"``: they
            hold nothing although there may be something, because recall raised an error or
            because nothing of what was found had room. The summary of the person is in the
            instructions in all three cases when there is one, and does not count: it is always
            there, and holds no conversation.
        recall_failed: A search of the memory raised an error, also when another one still
            found something. For our own count, not for the caller.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    instructions: str | None = None
    fixed_reply: str | None = None
    memory: MemoryState | None = None
    recall_failed: bool = False


class TurnPreparer:
    """Prepares turns for one persona. The arguments are the loop's own, same names.

    ``prompt_tokens`` is the operator's size of a chat prompt, so a turn has the same room here.
    """

    def __init__(
        self,
        *,
        persona: Persona,
        stores: Mapping[str, MemoryStore],
        graph_retrieval: Callable[[str], GraphContext] | None = None,
        graph_surfacing_guidance: Callable[[str, GraphRecency], str | None] | None = None,
        crisis_encoder: CrisisScorer | None = None,
        user_name_provider: Callable[[], str | None] | None = None,
        unified_recall: Callable[[str], UnifiedProjection] | None = None,
        core_block_provider: Callable[[], str | None] | None = None,
        prompt_tokens: int | None = None,
    ) -> None:
        self._persona = persona
        self._stores = stores
        self._graph_retrieval = graph_retrieval
        self._graph_surfacing_guidance = graph_surfacing_guidance
        self._crisis_encoder = crisis_encoder
        self._user_name_provider = user_name_provider
        self._unified_recall = unified_recall
        self._core_block_provider = core_block_provider
        self._prompt_tokens = prompt_tokens

    def prepare(
        self,
        user_message: str,
        earlier: Sequence[tuple[Literal["user", "assistant"], str]] = (),
    ) -> PreparedTurn:
        """Prepare one turn. ``earlier`` is this chat so far, oldest first, without the message."""
        verdict = classify_user_message(
            user_message,
            locale=self._persona.identity.language_default,
            encoder=self._crisis_encoder,
        )
        if verdict.action is InterceptAction.HARD and verdict.completion is not None:
            return PreparedTurn(fixed_reply=verdict.completion.chat_text)

        now = datetime.now(UTC)
        persona_id = self._persona.persona_id or ""
        conversation = Conversation(
            conversation_id="prepared-turn",
            persona_id=persona_id,
            messages=[
                ConversationMessage(role=role, content=content, created_at=now)
                for role, content in earlier
            ],
        )
        set_recent_window_from_messages(conversation.messages)
        recalled = recall_for_prepared_turn(
            self._stores,
            persona_id,
            user_message,
            history_turns=conversation.turn_count,
            graph_retrieval=self._graph_retrieval,
            core_block_provider=self._core_block_provider,
            unified_recall=self._unified_recall,
        )
        # The summariser is where the loop pays for a summary. Here it says nothing.
        history = ConversationHistoryManager().manage(conversation, summariser=lambda _: "")
        found = _holds_memory(recalled.context)

        def state(held: RetrievedContext) -> MemoryState:
            if _holds_memory(held):
                return "found"
            return "unavailable" if found or recalled.failed else "none"

        instructions, held = PromptBuilder().system_for_prepared_turn(
            self._persona.model_copy(update={"tools": []}),
            recalled.context,
            [*history, ConversationMessage(role="user", content=user_message, created_at=now)],
            max_tokens=prompt_budget(self._prompt_tokens),
            memory_statement=lambda c: memory_statement(state(c), summary=bool(c.core_block)),
            graph_surfacing_guidance=self._graph_surfacing_guidance,
            safety_directive=verdict.soft_directive,
            user_name=self._user_name_provider() if self._user_name_provider else None,
        )
        return PreparedTurn(
            instructions=instructions, memory=state(held), recall_failed=recalled.failed
        )


def _holds_memory(context: RetrievedContext) -> bool:
    return bool(context.episodic or context.graph.items)
