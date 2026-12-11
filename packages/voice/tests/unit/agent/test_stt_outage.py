"""What the call does when speech-to-text is lost (R9-117, D-ORCH-1).

The persona tells the caller once that it cannot hear them (a fixed line, the same
mechanism as the turn-failed line). If the stream does not come back within the
budget it says a short goodbye and ends the call through the normal shutdown path:
the room is deleted, so the room-disconnect handler finalises the call record and
the bill exactly as for a hang-up. If the room cannot be deleted the agent leaves
on its own (``ended.set``), as the credit cutoff does.

Fakes only: no LiveKit, no provider, no real sleeps.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from persona_voice.agent.stt_outage import (
    STT_GOODBYE_SPOKEN_LINE,
    STT_LOST_SPOKEN_LINE,
    STTOutageResponder,
    floor_allows_notice,
)
from persona_voice.stt.errors import STTStreamFailureError
from persona_voice.stt.resilient import ResilientStreamingSTT
from persona_voice.turn_taking.states import ConversationalState

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona_voice.loop.streaming import Transcript
    from persona_voice.stt.types import SpeechEndedEvent, SpeechStartedEvent

pytestmark = [pytest.mark.asyncio]


class _FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class _Call:
    """Records what the responder did to the call, in order."""

    def __init__(self, *, floor_free: bool = True, delete_error: Exception | None = None) -> None:
        self.events: list[str] = []
        self.spoken: list[str] = []
        self.floor_free = floor_free
        self.delete_error = delete_error
        self.delete_hangs = False
        self.speak_error: Exception | None = None
        self.reason_error: Exception | None = None

    async def speak(self, text: str) -> bool:
        self.spoken.append(text)
        self.events.append("speak")
        if self.speak_error is not None:
            raise self.speak_error
        return True

    def floor(self) -> bool:
        return self.floor_free

    async def delete_room(self) -> None:
        self.events.append("delete_room")
        if self.delete_hangs:
            await asyncio.Event().wait()
        if self.delete_error is not None:
            raise self.delete_error

    def fallback(self) -> None:
        self.events.append("ended")

    def triggered(self) -> None:
        self.events.append("reason")
        if self.reason_error is not None:
            raise self.reason_error


def _responder(
    call: _Call, time: _FakeTime | None = None, **overrides: float
) -> STTOutageResponder:
    fake_time = time or _FakeTime()
    return STTOutageResponder(
        speak_line=call.speak,
        floor_is_free=call.floor,
        delete_room=call.delete_room,
        on_fallback=call.fallback,
        on_triggered=call.triggered,
        clock=fake_time.clock,
        sleep=fake_time.sleep,
        **overrides,
    )


# ---------- the floor -----------------------------------------------------


@pytest.mark.parametrize(
    ("state", "free"),
    [
        (ConversationalState.LISTENING, True),
        (ConversationalState.USER_SPEAKING, True),
        (ConversationalState.PROCESSING, False),
        (ConversationalState.PERSONA_SPEAKING, False),
        (ConversationalState.PREPARING, False),
    ],
)
async def test_the_notice_waits_for_any_reply_in_flight(
    state: ConversationalState, *, free: bool
) -> None:
    """Two lines on one TTS seam cut each other off, so a reply finishes first."""
    assert floor_allows_notice(state) is free


# ---------- lost: tell the caller once ---------------------------------------


async def test_a_lost_stream_is_announced_with_the_fixed_line() -> None:
    call = _Call()
    await _responder(call).on_stt_lost()

    assert call.spoken == [STT_LOST_SPOKEN_LINE]
    assert "delete_room" not in call.events
    assert "ended" not in call.events


async def test_the_notice_waits_for_a_busy_floor_then_speaks() -> None:
    call = _Call(floor_free=False)
    time = _FakeTime()
    responder = _responder(call, time)

    async def _free_later() -> None:
        while len(time.sleeps) < 3:
            await asyncio.sleep(0)
        call.floor_free = True

    freer = asyncio.create_task(_free_later())
    await asyncio.wait_for(responder.on_stt_lost(), timeout=2.0)
    await freer

    assert call.spoken == [STT_LOST_SPOKEN_LINE]
    assert len(time.sleeps) >= 3


async def test_a_floor_that_never_frees_is_bounded() -> None:
    call = _Call(floor_free=False)
    time = _FakeTime()

    await asyncio.wait_for(_responder(call, time, floor_wait_s=5.0).on_stt_lost(), timeout=2.0)

    assert time.now <= 5.0 + 1.0
    assert call.spoken == [STT_LOST_SPOKEN_LINE], "the caller must still be told"


# ---------- gave up: goodbye, then the normal end of call ------------------------


async def test_giving_up_says_goodbye_then_ends_the_call_by_deleting_the_room() -> None:
    call = _Call()
    await _responder(call).on_stt_gave_up()

    assert call.spoken == [STT_GOODBYE_SPOKEN_LINE]
    assert call.events == ["reason", "speak", "delete_room"]


async def test_a_failed_room_deletion_falls_back_to_the_agent_leaving() -> None:
    call = _Call(delete_error=RuntimeError("livekit down"))
    await _responder(call).on_stt_gave_up()

    assert call.events == ["reason", "speak", "delete_room", "ended"]


async def test_a_hung_room_deletion_is_bounded_and_falls_back() -> None:
    call = _Call()
    call.delete_hangs = True
    await asyncio.wait_for(
        _responder(call, delete_room_timeout_s=0.0).on_stt_gave_up(), timeout=2.0
    )

    assert call.events[-1] == "ended"


async def test_a_goodbye_that_cannot_be_spoken_still_ends_the_call() -> None:
    """A dead speech output must not keep a deaf call connected."""
    call = _Call()
    call.speak_error = RuntimeError("speech output down")
    await _responder(call).on_stt_gave_up()

    assert call.events == ["reason", "speak", "delete_room"]


async def test_a_notice_that_cannot_be_spoken_is_silence_not_a_crash() -> None:
    call = _Call()
    call.speak_error = RuntimeError("speech output down")
    await _responder(call).on_stt_lost()

    assert call.events == ["speak"]


async def test_an_end_reason_that_cannot_be_recorded_still_ends_the_call() -> None:
    call = _Call()
    call.reason_error = RuntimeError("no call record")
    await _responder(call).on_stt_gave_up()

    assert call.spoken == [STT_GOODBYE_SPOKEN_LINE]
    assert call.events == ["reason", "speak", "delete_room"]


async def test_the_call_is_ended_once() -> None:
    call = _Call()
    responder = _responder(call)
    await responder.on_stt_gave_up()
    await responder.on_stt_gave_up()

    assert call.events.count("delete_room") == 1
    assert call.spoken == [STT_GOODBYE_SPOKEN_LINE]


async def test_the_lines_are_short_and_plain() -> None:
    for line in (STT_LOST_SPOKEN_LINE, STT_GOODBYE_SPOKEN_LINE):
        assert len(line) < 120
        assert chr(0x2014) not in line
        assert chr(0x2013) not in line


# ---------- the whole chain, wrapper to responder ---------------------------------


class _DeadBackend:
    """A provider that is down for good: every push and every connect fails."""

    def __init__(self) -> None:
        self.closed = False

    @property
    def provider_name(self) -> str:
        return "fake"

    @property
    def model_name(self) -> str:
        return "fake-model"

    async def push_audio(self, pcm: bytes, sample_rate: int) -> None:  # noqa: ARG002
        msg = "down"
        raise STTStreamFailureError(msg)

    async def connect(self) -> None:
        msg = "still down"
        raise STTStreamFailureError(msg)

    async def transcripts(self) -> AsyncIterator[Transcript]:
        return
        yield  # pragma: no cover

    async def speech_activity_events(
        self,
    ) -> AsyncIterator[SpeechStartedEvent | SpeechEndedEvent]:
        return
        yield  # pragma: no cover

    async def close(self) -> None:
        self.closed = True


async def test_a_provider_down_for_good_is_told_then_ended_never_hung() -> None:
    call = _Call()
    time = _FakeTime()
    responder = _responder(call, time)
    stt = ResilientStreamingSTT(
        initial=_DeadBackend(),
        factory=_DeadBackend,
        listener=responder,
        clock=time.clock,
        sleep=time.sleep,
    )

    await stt.push_audio(b"\x00\x00" * 320, 16_000)
    task = stt._reconnect_task  # noqa: SLF001
    assert task is not None
    await asyncio.wait_for(task, timeout=2.0)

    assert call.spoken == [STT_LOST_SPOKEN_LINE, STT_GOODBYE_SPOKEN_LINE]
    assert call.events[-1] == "delete_room"
    await stt.close()
