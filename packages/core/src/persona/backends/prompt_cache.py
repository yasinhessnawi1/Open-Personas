"""What a prompt tells a backend about the provider's prompt cache.

A provider keeps the start of a prompt it has seen and charges less for it when the next prompt
starts the same way. Two things about one call help with that, and only the caller knows them:
which conversation the call belongs to, and how much of the system message stays the same.

They travel on the metadata of the first system message, as a tool call's id travels on a tool
message. So they belong to one call, never to a backend, which every conversation shares, and
every wrapper that hands the messages on hands them on too. A serialiser sends metadata to no
provider: a backend that does not know these keys sends what it always sent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona.schema.conversation import ConversationMessage

__all__ = ["PromptCacheHints", "read_cache_hints"]

_STABLE_CHARS_KEY = "prompt_cache_stable_chars"
_SESSION_ID_KEY = "prompt_cache_session_id"


@dataclass(frozen=True)
class PromptCacheHints:
    """What one call says about its prompt.

    Attributes:
        stable_chars: How many characters at the start of the first system message stay the
            same from message to message.
        session_id: An opaque name of the conversation. It says nothing about who takes part.
    """

    stable_chars: int
    session_id: str

    def as_metadata(self) -> dict[str, str]:
        """The hints as the metadata of the first system message."""
        return {_STABLE_CHARS_KEY: str(self.stable_chars), _SESSION_ID_KEY: self.session_id}


def read_cache_hints(messages: Sequence[ConversationMessage]) -> PromptCacheHints | None:
    """The hints on the first system message, or ``None`` when the prompt carries none."""
    if not messages or messages[0].role != "system":
        return None
    metadata = messages[0].metadata
    if _STABLE_CHARS_KEY not in metadata or _SESSION_ID_KEY not in metadata:
        return None
    return PromptCacheHints(
        stable_chars=int(metadata[_STABLE_CHARS_KEY]), session_id=metadata[_SESSION_ID_KEY]
    )
