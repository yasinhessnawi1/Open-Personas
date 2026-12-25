"""Waiting as long as a platform asks (R9-413)."""

from __future__ import annotations

import asyncio

import pytest
from persona_connectors.domain.patience import MAX_TRIES, MAX_WAIT_SECONDS, Patience
from persona_connectors.errors import (
    DiscordRateLimitError,
    PlatformRateLimitError,
    PostmarkRateLimitError,
    SlackRateLimitError,
    TelegramApiError,
    TelegramRateLimitError,
    TwilioRateLimitError,
)


class _Platform:
    """A send call that refuses with the given errors, one for each call, and then accepts."""

    def __init__(self, *errors: Exception) -> None:
        self._errors = list(errors)
        self.calls: list[str] = []

    async def send(self, *, text: str) -> str:
        self.calls.append(text)
        if self._errors:
            raise self._errors.pop(0)
        return f"took {text}"


class _Clock:
    """Stands in for ``asyncio.sleep``."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)


def _slow_down(seconds: int) -> TelegramRateLimitError:
    return TelegramRateLimitError("slow down", retry_after=seconds)


@pytest.mark.asyncio
async def test_a_refused_part_is_sent_again_after_the_asked_wait() -> None:
    clock, platform = _Clock(), _Platform(_slow_down(7))
    assert await Patience(sleep=clock.sleep).call(platform.send, text="part 2") == "took part 2"
    assert clock.waits == [7]
    assert platform.calls == ["part 2", "part 2"]


@pytest.mark.asyncio
async def test_one_part_is_given_up_after_the_last_try() -> None:
    clock, platform = _Clock(), _Platform(*[_slow_down(1)] * 50)
    with pytest.raises(TelegramRateLimitError):
        await Patience(sleep=clock.sleep).call(platform.send, text="x")
    assert len(platform.calls) == MAX_TRIES
    assert len(clock.waits) == MAX_TRIES - 1


@pytest.mark.asyncio
async def test_a_wait_above_the_limit_is_not_begun() -> None:
    clock, platform = _Clock(), _Platform(_slow_down(int(MAX_WAIT_SECONDS) + 1))
    with pytest.raises(TelegramRateLimitError):
        await Patience(sleep=clock.sleep).call(platform.send, text="x")
    assert clock.waits == []
    assert len(platform.calls) == 1


@pytest.mark.asyncio
async def test_the_parts_of_one_message_share_the_limit() -> None:
    """A long answer has many parts; together they wait no longer than one part may."""
    most = int(MAX_WAIT_SECONDS)
    clock = _Clock()
    patience = Patience(sleep=clock.sleep)
    await patience.call(_Platform(_slow_down(most - 10)).send, text="part 1")
    with pytest.raises(TelegramRateLimitError):
        await patience.call(_Platform(_slow_down(11)).send, text="part 2")
    await patience.call(_Platform(_slow_down(10)).send, text="part 3")
    assert clock.waits == [most - 10, 10]


@pytest.mark.parametrize("error", [TwilioRateLimitError, PostmarkRateLimitError])
@pytest.mark.asyncio
async def test_a_platform_that_does_not_say_how_long_gets_growing_waits(
    error: type[PlatformRateLimitError],
) -> None:
    clock, platform = _Clock(), _Platform(*[error("slow down")] * 4)
    assert await Patience(sleep=clock.sleep).call(platform.send, text="x") == "took x"
    assert clock.waits == [1, 2, 4, 8]


@pytest.mark.asyncio
async def test_any_other_refusal_is_never_repeated() -> None:
    """After a timeout or a server error the part may have arrived."""
    clock, platform = _Clock(), _Platform(TelegramApiError("telegram request failed"))
    with pytest.raises(TelegramApiError):
        await Patience(sleep=clock.sleep).call(platform.send, text="x")
    assert len(platform.calls) == 1
    assert clock.waits == []


@pytest.mark.asyncio
async def test_a_cancel_during_the_wait_ends_it() -> None:
    async def cancelled(_seconds: float) -> None:
        raise asyncio.CancelledError

    platform = _Platform(_slow_down(1))
    with pytest.raises(asyncio.CancelledError):
        await Patience(sleep=cancelled).call(platform.send, text="x")
    assert len(platform.calls) == 1


def test_every_platforms_rate_limit_is_one_kind_of_error() -> None:
    """One piece of code waits for all of them, for as long as each of them asks."""
    told = [
        TelegramRateLimitError("x", retry_after=3),
        DiscordRateLimitError("x", retry_after=0.5),
        SlackRateLimitError("x", retry_after=30),
    ]
    assert [exc.retry_after for exc in told] == [3, 0.5, 30]
    for exc in [*told, TwilioRateLimitError("x"), PostmarkRateLimitError("x")]:
        assert isinstance(exc, PlatformRateLimitError)
    assert TwilioRateLimitError("x").retry_after is None
