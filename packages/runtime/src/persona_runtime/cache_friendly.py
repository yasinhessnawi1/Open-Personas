"""The cache-friendly chat prompt: its switch, and the opaque name of a conversation.

Switched on, a typed chat keeps the start of its prompt the same from message to message, so the
provider can reuse what it kept of the last one. Four parts work together:

- the layout (:class:`~persona_runtime.prompt.CacheFriendlyLayout`),
- the recall, which no longer shrinks with the chat (:class:`~persona_runtime.retrieval.OwnChat`),
- the summary, which moves in steps, and earlier when the prompt has no room
  (:class:`~persona.history.ConversationHistoryManager`),
- the hints to the backend (:class:`~persona.backends.prompt_cache.PromptCacheHints`).
"""

from __future__ import annotations

import hashlib

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from persona_runtime.prompt import DEFAULT_PROMPT_TOKENS

__all__ = [
    "CacheFriendlyPromptSettings",
    "ChatPromptSettings",
    "opaque_session_id",
    "prompt_budget",
]


class CacheFriendlyPromptSettings(BaseSettings):
    """The switch (``PERSONA_CACHE_FRIENDLY_PROMPT_*``).

    Attributes:
        enabled: Build the prompt of a typed chat for the provider's prompt cache. Default
            ``False``: prompts, budgets and calls are as they always were.
    """

    model_config = SettingsConfigDict(env_prefix="PERSONA_CACHE_FRIENDLY_PROMPT_", extra="ignore")

    enabled: bool = Field(default=False)


class ChatPromptSettings(BaseSettings):
    """The size of a typed chat's prompt (``PERSONA_CHAT_PROMPT_*``), with either layout.

    A turn prepared for somebody else's model (:mod:`~persona_runtime.turn_preparer`) has the same.

    Attributes:
        tokens: How many tokens the whole prompt may take, instructions included. ``None``
            (the default): :data:`~persona_runtime.prompt.DEFAULT_PROMPT_TOKENS`. A window
            that a backend states stays the upper bound.
    """

    model_config = SettingsConfigDict(env_prefix="PERSONA_CHAT_PROMPT_", extra="ignore")

    tokens: int | None = Field(default=None, ge=1024)


def prompt_budget(
    prompt_tokens: int | None, *, section_tokens: int = 0, stated: int | None = None
) -> int:
    """How many tokens a whole prompt may take. One rule for a chat and for a prepared turn.

    Args:
        prompt_tokens: The operator's size (:attr:`ChatPromptSettings.tokens`), or ``None``.
        section_tokens: What comes on top of that size or of the default.
        stated: The window the model's backend states, which stays the upper bound.
    """
    if prompt_tokens is None:
        return stated or DEFAULT_PROMPT_TOKENS + section_tokens
    wanted = prompt_tokens + section_tokens
    return wanted if stated is None else min(stated, wanted)


def opaque_session_id(conversation_id: str) -> str:
    """A name for the conversation that a provider may see.

    Always the same for one conversation. A plain hash is enough: the id holds 122 random
    bits, so nobody can find it by trying ids.
    """
    return hashlib.sha256(f"open-personas chat session\n{conversation_id}".encode()).hexdigest()
