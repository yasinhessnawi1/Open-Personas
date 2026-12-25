"""A streaming member that never starts its reply is given up on (R9-386).

The HTTP timeout is per read, so a provider that keeps the connection alive while it
queues resets it for ever; one free model held a chat turn for 165 seconds. A chain given
``first_reply_timeout_s`` moves on instead. Real clock, small limits.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.types import StreamChunk
from persona.schema.conversation import ConversationMessage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_LIMIT = 0.1


class _Member:
    """Streams ``steps``: a number is a pause in seconds, a string a delta."""

    supports_native_tools = False
    supports_vision = False
    provider_name = "openrouter"

    def __init__(self, model: str, *steps: float | str) -> None:
        self.model_name = model
        self.steps = steps
        self.calls = 0
        self.cancelled = False

    async def chat_stream(self, messages: Any, **_: Any) -> AsyncIterator[StreamChunk]:  # noqa: ANN401, ARG002
        self.calls += 1
        try:
            for step in self.steps:
                if isinstance(step, str):
                    yield StreamChunk(delta=step)
                else:
                    await asyncio.sleep(step)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def _reply(chain: MultiModelChatBackend) -> tuple[str, list[StreamChunk]]:
    message = ConversationMessage(role="user", content="hi", created_at=datetime.now(UTC))
    chunks = [c async for c in chain.chat_stream([message])]
    return "".join(c.delta for c in chunks), chunks


@pytest.mark.asyncio
async def test_a_silent_member_is_left_once_and_its_read_is_cancelled() -> None:
    slow, fast = _Member("slow", 5.0, "late"), _Member("fast", "hello")
    text, chunks = await _reply(MultiModelChatBackend([slow, fast], first_reply_timeout_s=_LIMIT))
    assert text == "hello"
    assert slow.calls == 1  # no same-model retry
    assert slow.cancelled
    served = chunks[0].served
    assert served is not None
    assert [a.error_class for a in served.attempts] == ["FirstReplyTimeoutError", None]


@pytest.mark.asyncio
async def test_whitespace_keepalives_do_not_reset_the_limit() -> None:
    slow = _Member("slow", *([0.03, " "] * 50), "late")
    text, _ = await _reply(
        MultiModelChatBackend([slow, _Member("fast", "hello")], first_reply_timeout_s=_LIMIT)
    )
    assert text == "hello"


@pytest.mark.asyncio
async def test_a_reply_that_started_may_take_as_long_as_it_likes() -> None:
    steady = _Member("steady", "one ", _LIMIT * 2, "two")
    text, _ = await _reply(
        MultiModelChatBackend([steady, _Member("fast", "no")], first_reply_timeout_s=_LIMIT)
    )
    assert text == "one two"


@pytest.mark.asyncio
async def test_the_last_member_has_no_limit() -> None:
    slow, last = _Member("slow", 5.0), _Member("last", _LIMIT * 2, "late")
    text, _ = await _reply(MultiModelChatBackend([slow, last], first_reply_timeout_s=_LIMIT))
    assert text == "late"


@pytest.mark.asyncio
async def test_no_limit_unless_asked() -> None:
    slow = _Member("slow", _LIMIT * 2, "late")
    text, _ = await _reply(MultiModelChatBackend([slow, _Member("fast", "no")]))
    assert text == "late"


@pytest.mark.asyncio
async def test_a_members_own_timeout_error_is_not_mistaken_for_the_limit() -> None:
    class _Broken(_Member):
        async def chat_stream(self, messages: Any, **_: Any) -> AsyncIterator[StreamChunk]:  # noqa: ANN401, ARG002
            raise TimeoutError("own")
            yield StreamChunk(delta="")

    chain = MultiModelChatBackend(
        [_Broken("broken"), _Member("fast", "no")], first_reply_timeout_s=5.0
    )
    with pytest.raises(TimeoutError, match="own"):
        await _reply(chain)


def test_with_backends_keeps_the_limit_and_the_tier_name() -> None:
    a, b = _Member("a", "x"), _Member("b", "y")
    chain = MultiModelChatBackend([a, b], tier_name="mid", first_reply_timeout_s=7.0)
    other = chain.with_backends([b, a])
    assert (other.tier_name, other.first_reply_timeout_s) == ("mid", 7.0)
    assert other.backends == [b, a]
    assert chain.backends == [a, b]
