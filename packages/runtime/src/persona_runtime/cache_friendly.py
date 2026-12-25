"""The cache-friendly chat prompt: its switch, and the opaque name of a conversation.

Switched on, a typed chat keeps the start of its prompt the same from message to message, so the
provider can reuse what it kept of the last one. Four parts work together:

- the layout (:class:`~persona_runtime.prompt.CacheFriendlyLayout`),
- the recall, which no longer shrinks with the chat (:class:`~persona_runtime.retrieval.OwnChat`),
- the summary, which moves in steps (:class:`~persona.history.ConversationHistoryManager`),
- the hints to the backend (:class:`~persona.backends.prompt_cache.PromptCacheHints`).
"""

from __future__ import annotations

import hashlib

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["CacheFriendlyPromptSettings", "opaque_session_id"]


class CacheFriendlyPromptSettings(BaseSettings):
    """The switch (``PERSONA_CACHE_FRIENDLY_PROMPT_*``).

    Attributes:
        enabled: Build the prompt of a typed chat for the provider's prompt cache. Default
            ``False``: prompts, budgets and calls are as they always were.
    """

    model_config = SettingsConfigDict(env_prefix="PERSONA_CACHE_FRIENDLY_PROMPT_", extra="ignore")

    enabled: bool = Field(default=False)


def opaque_session_id(conversation_id: str) -> str:
    """A name for the conversation that a provider may see.

    Always the same for one conversation. A plain hash is enough: the id holds 122 random
    bits, so nobody can find it by trying ids.
    """
    return hashlib.sha256(f"open-personas chat session\n{conversation_id}".encode()).hexdigest()
