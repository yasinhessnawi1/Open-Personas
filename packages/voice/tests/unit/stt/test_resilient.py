"""R9-117: a failed speech-to-text stream degrades the call instead of ending it.

e78616b1 retried the handshake three times; a failure that outlived those
retries still propagated out of ``push_audio``, killed the inbound audio task
and left the caller talking to nobody until the call fell apart. The wrapper
under test contains that failure for either provider: it drops audio while the
stream is down, reconnects in the background under a named budget, tells the
caller once, and ends the call through the listener when the budget runs out.

Every double here is a fake: no network, no provider, no real sleeps (the
budget clock and the backoff sleep are injected).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import TYPE_CHECKING

import pytest
from loguru import logger as _loguru_logger
from persona_voice.loop.streaming import Transcript
from persona_voice.stt import resilient as resilient_module
from persona_voice.stt.errors import STTAudioFormatError, STTStreamFailureError
from persona_voice.stt.protocol import AudioAvailability, StreamingSTT
from persona_voice.stt.resilient import ResilientStreamingSTT

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona_voice.stt.types import SpeechEndedEvent, SpeechStartedEvent

pytestmark = [pytest.mark.asyncio]

_FRAME = b"\x00\x00" * 320
_COMPONENT = "stt.resilient"
#: A provider message that must never reach a log line (it can carry speech).
_PROVIDER_TEXT = "provider said: the caller mentioned a private detail"


class _FakeBackend:
    """A scripted provider stream: push, connect, two output streams, close."""

    def __init__(
        self,
        *,
        push_error: Exception | None = None,
        connect_error: Exception | None = None,
        connect_gate: asyncio.Event | None = None,
        close_gate: asyncio.Event | None = None,
    ) -> None:
        self.pushed: list[bytes] = []
        self.push_calls = 0
        self.closed = False
        self.connect_calls = 0
        self.push_error = push_error
        self._connect_error = connect_error
        self._connect_gate = connect_gate
        self._close_gate = close_gate
        self._transcripts: asyncio.Queue[Transcript | None] = asyncio.Queue()
        self._activity: asyncio.Queue[SpeechStartedEvent | SpeechEndedEvent | None] = (
            asyncio.Queue()
        )

    @property
    def provider_name(self) -> str:
        return "fake"

    @property
    def model_name(self) -> str:
        return "fake-model"

    async def push_audio(self, pcm: bytes, sample_rate: int) -> None:  # noqa: ARG002
        self.push_calls += 1
        if self.closed:
            return
        if self.push_error is not None:
            raise self.push_error
        self.pushed.append(pcm)

    async def connect(self) -> None:
        self.connect_calls += 1
        if self._connect_gate is not None:
            await self._connect_gate.wait()
        if self._connect_error is not None:
            raise self._connect_error

    def transcripts(self) -> AsyncIterator[Transcript]:
        return self._drain(self._transcripts)

    def speech_activity_events(self) -> AsyncIterator[SpeechStartedEvent | SpeechEndedEvent]:
        return self._drain(self._activity)

    @staticmethod
    async def _drain(queue: asyncio.Queue[object]) -> AsyncIterator[object]:  # type: ignore[misc]
        while True:
            item = await queue.get()
            if item is None:
                return
            yield item

    def emit(self, text: str) -> None:
        self._transcripts.put_nowait(Transcript(is_final=True, text=text, confidence=0.9))

    def server_close(self) -> None:
        """The provider ends the stream without our ``close`` (a 1011, an error frame)."""
        self._transcripts.put_nowait(None)
        self._activity.put_nowait(None)

    async def close(self) -> None:
        if self.closed:
            return
        if self._close_gate is not None:
            await self._close_gate.wait()
        self.closed = True
        self._transcripts.put_nowait(None)
        self._activity.put_nowait(None)


class _Factory:
    """Hands out prepared backends in order; counts every construction."""

    def __init__(self, backends: list[_FakeBackend]) -> None:
        self._backends = list(backends)
        self.built: list[_FakeBackend] = []

    def __call__(self) -> _FakeBackend:
        backend = self._backends.pop(0) if self._backends else _FakeBackend()
        self.built.append(backend)
        return backend


class _FailingFactory:
    """Every reconnect attempt fails at connect; records what it built."""

    def __init__(self) -> None:
        self.built: list[_FakeBackend] = []

    def __call__(self) -> _FakeBackend:
        backend = _FakeBackend(connect_error=STTStreamFailureError(_PROVIDER_TEXT))
        self.built.append(backend)
        return backend


class _FakeTime:
    """The budget clock and the backoff sleep, advanced only by the code under test."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class _SpyListener:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def on_stt_lost(self) -> None:
        self.events.append("lost")

    async def on_stt_gave_up(self) -> None:
        self.events.append("gave_up")


class _SlowListener(_SpyListener):
    """Its "I can't hear you" line keeps playing until ``finish`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.finish = asyncio.Event()

    async def on_stt_lost(self) -> None:
        self.events.append("lost")
        await self.finish.wait()


class _BrokenListener(_SpyListener):
    """Both hooks raise, with a message that must never reach a log line."""

    async def on_stt_lost(self) -> None:
        raise RuntimeError(_PROVIDER_TEXT)

    async def on_stt_gave_up(self) -> None:
        raise RuntimeError(_PROVIDER_TEXT)


def _wrapper(
    initial: _FakeBackend,
    factory: object,
    *,
    time: _FakeTime | None = None,
    listener: _SpyListener | None = None,
    attempt_timeout_s: float = 5.0,
) -> ResilientStreamingSTT:
    fake_time = time or _FakeTime()
    return ResilientStreamingSTT(
        initial=initial,
        factory=factory,  # type: ignore[arg-type]
        listener=listener,
        clock=fake_time.clock,
        sleep=fake_time.sleep,
        attempt_timeout_s=attempt_timeout_s,
    )


async def _settle(stt: ResilientStreamingSTT) -> None:
    """Wait for the background recovery to finish (it never needs real time)."""
    task = stt._reconnect_task  # noqa: SLF001 - white-box: the background loop
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), timeout=2.0)


async def _ticks(n: int = 20) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


@pytest.fixture
def records() -> Iterator[list[tuple[str, str]]]:
    """Every record the wrapper logs, as ``(level name, message)``."""
    captured: list[tuple[str, str]] = []
    sink_id = _loguru_logger.add(
        lambda message: captured.append((message.record["level"].name, message.record["message"])),
        level=0,
        filter=lambda record: record["extra"].get("component") == _COMPONENT,
    )
    yield captured
    _loguru_logger.remove(sink_id)


# ---------- the healthy path is untouched ----------------------------------


async def test_the_wrapper_is_a_streaming_stt_and_reports_audio_availability() -> None:
    stt = _wrapper(_FakeBackend(), _Factory([]))
    assert isinstance(stt, StreamingSTT)
    assert isinstance(stt, AudioAvailability)
    assert stt.provider_name == "fake"
    assert stt.model_name == "fake-model"


async def test_a_healthy_stream_forwards_every_frame_and_never_reconnects() -> None:
    initial = _FakeBackend()
    factory = _Factory([])
    listener = _SpyListener()
    stt = _wrapper(initial, factory, listener=listener)

    for _ in range(3):
        await stt.push_audio(_FRAME, 16_000)

    assert initial.pushed == [_FRAME] * 3
    assert stt.accepts_audio() is True
    assert factory.built == []
    assert listener.events == []
    assert stt._reconnect_task is None  # noqa: SLF001
    await stt.close()


# ---------- a failure is contained, the caller is told once ------------------


async def test_a_failed_push_does_not_raise_and_the_stream_comes_back() -> None:
    """THE regression: the error used to escape into the inbound audio task."""
    initial = _FakeBackend(push_error=STTStreamFailureError(_PROVIDER_TEXT))
    replacement = _FakeBackend()
    listener = _SpyListener()
    stt = _wrapper(initial, _Factory([replacement]), listener=listener)

    await stt.push_audio(_FRAME, 16_000)  # must not raise
    await _settle(stt)
    await stt.push_audio(_FRAME, 16_000)

    assert listener.events == ["lost"], "the caller must be told exactly once"
    assert initial.closed, "the dead stream must be released"
    assert replacement.connect_calls == 1
    assert replacement.pushed == [_FRAME]
    assert stt.accepts_audio() is True
    await stt.close()


async def test_audio_during_the_outage_is_dropped_never_queued() -> None:
    initial = _FakeBackend(push_error=STTStreamFailureError("down"))
    gate = asyncio.Event()
    replacement = _FakeBackend(connect_gate=gate)
    stt = _wrapper(initial, _Factory([replacement]))

    await stt.push_audio(_FRAME, 16_000)
    await _ticks()
    assert stt.accepts_audio() is False
    for _ in range(50):
        await stt.push_audio(_FRAME, 16_000)
    gate.set()
    await _settle(stt)
    await stt.push_audio(b"\x01\x00" * 320, 16_000)

    assert initial.pushed == []
    assert initial.push_calls == 1, "a frame during the outage must not reach the dead stream"
    assert replacement.pushed == [b"\x01\x00" * 320], "outage audio must not be replayed"
    await stt.close()


async def test_one_failure_seen_twice_is_one_outage() -> None:
    """A dead provider socket shows up twice: the push raises, and the transcript
    stream ends when the dead stream is released. That is one outage, not two."""
    initial = _FakeBackend(push_error=STTStreamFailureError("down"))
    gate = asyncio.Event()
    replacement = _FakeBackend(connect_gate=gate)
    factory = _Factory([replacement])
    listener = _SpyListener()
    stt = _wrapper(initial, factory, listener=listener)

    async def _consume() -> None:
        async for _ in stt.transcripts():
            pass

    consumer = asyncio.create_task(_consume())
    await _ticks()
    await stt.push_audio(_FRAME, 16_000)  # the first sign: the push raises
    await _ticks()  # the second sign: the released stream ends, mid-outage
    assert initial.closed
    assert stt.accepts_audio() is False, "the second sign must not end or restart the outage"
    recovery = stt._reconnect_task  # noqa: SLF001
    gate.set()
    await _settle(stt)
    await _ticks()

    assert stt._reconnect_task is recovery, "a second recovery was started"  # noqa: SLF001
    assert factory.built == [replacement]
    assert listener.events == ["lost"]
    assert stt.accepts_audio() is True
    await stt.close()
    await asyncio.wait_for(consumer, timeout=2.0)


async def test_a_second_outage_does_not_repeat_a_notice_that_is_still_playing() -> None:
    initial = _FakeBackend(push_error=STTStreamFailureError("down"))
    second = _FakeBackend()
    third = _FakeBackend()
    listener = _SlowListener()
    stt = _wrapper(initial, _Factory([second, third]), listener=listener)

    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)  # back on ``second`` while the line is still playing
    second.push_error = STTStreamFailureError("down again")
    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)

    assert listener.events == ["lost"]
    assert third.connect_calls == 1
    assert stt.accepts_audio() is True
    listener.finish.set()
    await _ticks()
    await stt.close()


async def test_transcripts_continue_across_the_reconnect() -> None:
    initial = _FakeBackend()
    replacement = _FakeBackend()
    stt = _wrapper(initial, _Factory([replacement]))
    received: list[str] = []

    async def _consume() -> None:
        async for transcript in stt.transcripts():
            received.append(transcript.text)

    consumer = asyncio.create_task(_consume())
    initial.emit("before")
    await _ticks()
    initial.push_error = STTStreamFailureError("down")
    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)
    replacement.emit("after")
    await _ticks()

    assert received == ["before", "after"]
    assert not consumer.done(), "the transcript stream must outlive the outage"
    await stt.close()
    await asyncio.wait_for(consumer, timeout=2.0)


async def test_a_stream_the_provider_ends_is_an_outage_too() -> None:
    """Deepgram's server-side close ends its iterators and makes every later push a
    silent no-op, so the call went deaf without any error at all."""
    initial = _FakeBackend()
    replacement = _FakeBackend()
    listener = _SpyListener()
    stt = _wrapper(initial, _Factory([replacement]), listener=listener)
    received: list[str] = []

    async def _consume() -> None:
        async for transcript in stt.transcripts():
            received.append(transcript.text)

    consumer = asyncio.create_task(_consume())
    await _ticks()
    initial.server_close()
    await _ticks()
    await _settle(stt)
    replacement.emit("heard again")
    await _ticks()

    assert listener.events == ["lost"]
    assert received == ["heard again"]
    await stt.close()
    await asyncio.wait_for(consumer, timeout=2.0)


async def test_speech_activity_continues_across_the_reconnect() -> None:
    initial = _FakeBackend()
    replacement = _FakeBackend()
    stt = _wrapper(initial, _Factory([replacement]))
    stream = stt.speech_activity_events()
    drained = asyncio.create_task(anext(stream, "ended"))

    initial.push_error = STTStreamFailureError("down")
    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)
    await _ticks()

    assert not drained.done(), "the activity stream must not end on an outage"
    await stt.close()
    assert await asyncio.wait_for(drained, timeout=2.0) == "ended"


async def test_a_format_error_is_a_caller_bug_and_still_raises() -> None:
    initial = _FakeBackend(push_error=STTAudioFormatError("wrong rate"))
    factory = _Factory([])
    stt = _wrapper(initial, factory)

    with pytest.raises(STTAudioFormatError):
        await stt.push_audio(_FRAME, 8_000)
    assert factory.built == []
    await stt.close()


# ---------- the budget bounds the outage --------------------------------------


async def test_the_budget_bounds_the_reconnect_and_then_ends_the_call() -> None:
    time = _FakeTime()
    factory = _FailingFactory()
    listener = _SpyListener()
    initial = _FakeBackend(push_error=STTStreamFailureError(_PROVIDER_TEXT))
    stt = _wrapper(initial, factory, time=time, listener=listener)

    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)

    assert listener.events == ["lost", "gave_up"]
    assert time.now == resilient_module.STT_RECONNECT_BUDGET_S
    # Attempts at t = 0, 0.5, 1.5, 3.5, 7.5, 11.5, 15.5, 19.5, 23.5 and 27.5; the
    # last backoff is clipped to the budget and nothing is tried at t = 30. Pinned
    # exactly, the way e78616b1 pinned its connect attempts: a wider loop is a
    # longer stretch of a caller talking to nobody.
    assert len(factory.built) == 10
    assert all(backend.closed for backend in factory.built), "a failed attempt leaked"
    assert stt.accepts_audio() is False
    await stt.close()


async def test_the_budget_is_about_thirty_seconds() -> None:
    """A named bound, pinned: widening it is a decision, not a drive-by."""
    assert resilient_module.STT_RECONNECT_BUDGET_S == 30.0


async def test_a_connect_that_hangs_is_bounded_per_attempt() -> None:
    time = _FakeTime()
    never = asyncio.Event()
    built: list[_FakeBackend] = []

    def _hanging_factory() -> _FakeBackend:
        backend = _FakeBackend(connect_gate=never)
        built.append(backend)
        return backend

    listener = _SpyListener()
    initial = _FakeBackend(push_error=STTStreamFailureError("down"))
    stt = _wrapper(initial, _hanging_factory, time=time, listener=listener, attempt_timeout_s=0.0)

    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)

    assert listener.events == ["lost", "gave_up"]
    assert built, "no reconnect was attempted"
    assert all(backend.closed for backend in built)
    await stt.close()


# ---------- shutdown during the outage leaves nothing behind -------------------


async def test_close_during_the_outage_cancels_the_reconnect_and_leaves_no_task() -> None:
    never = asyncio.Event()
    candidate = _FakeBackend(connect_gate=never)
    listener = _SpyListener()
    initial = _FakeBackend(push_error=STTStreamFailureError("down"))
    stt = _wrapper(initial, _Factory([candidate]), listener=listener, attempt_timeout_s=60.0)

    await stt.push_audio(_FRAME, 16_000)
    await _ticks()
    task = stt._reconnect_task  # noqa: SLF001
    assert task is not None
    assert not task.done()

    await stt.close()

    assert task.done()
    assert candidate.closed, "the half-open reconnect must be released"
    leftovers = [
        t
        for t in asyncio.all_tasks()
        if t is not asyncio.current_task() and (t.get_name() or "").startswith("stt-")
    ]
    assert leftovers == []
    assert "gave_up" not in listener.events, "a hang-up is not a give-up"


async def test_a_dead_stream_that_will_not_close_does_not_stall_the_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release of the dead stream is bounded: a close that hangs must not leave
    the call deaf with no reconnect and no goodbye."""
    monkeypatch.setattr(resilient_module, "_CLOSE_TIMEOUT_S", 0.01)
    initial = _FakeBackend(push_error=STTStreamFailureError("down"), close_gate=asyncio.Event())
    replacement = _FakeBackend()
    stt = _wrapper(initial, _Factory([replacement]))

    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)

    assert replacement.connect_calls == 1
    assert stt.accepts_audio() is True
    await stt.close()


async def test_push_after_close_is_a_no_op() -> None:
    initial = _FakeBackend()
    stt = _wrapper(initial, _Factory([]))
    await stt.close()
    await stt.push_audio(_FRAME, 16_000)
    assert initial.pushed == []
    assert initial.closed


# ---------- logs carry types and counts, never provider text ---------------------


async def test_one_warning_on_loss_and_one_info_on_return(
    records: list[tuple[str, str]],
) -> None:
    initial = _FakeBackend(push_error=STTStreamFailureError(_PROVIDER_TEXT))
    stt = _wrapper(initial, _Factory([_FakeBackend()]))

    await stt.push_audio(_FRAME, 16_000)
    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)

    levels = [level for level, _ in records]
    assert levels.count("WARNING") == 1
    assert levels.count("INFO") == 1
    assert "ERROR" not in levels
    assert any("STTStreamFailureError" in message for _, message in records)
    assert not any("private detail" in message for _, message in records)
    await stt.close()


async def test_a_listener_that_raises_never_breaks_the_recovery(
    records: list[tuple[str, str]],
) -> None:
    initial = _FakeBackend(push_error=STTStreamFailureError("down"))
    stt = _wrapper(initial, _FailingFactory(), listener=_BrokenListener())

    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)
    await _ticks()

    recovery, notice = stt._reconnect_task, stt._notice_task  # noqa: SLF001
    assert recovery is not None
    assert recovery.done()
    assert recovery.exception() is None
    assert notice is not None
    assert notice.done()
    assert notice.exception() is None
    failed = [m for level, m in records if level == "WARNING" and "listener" in m]
    assert len(failed) == 2, "one line per hook that raised"
    assert all("RuntimeError" in m for m in failed)
    assert not any("private detail" in message for _, message in records)
    await stt.close()


async def test_one_error_when_the_call_is_ended_for_it(
    records: list[tuple[str, str]],
) -> None:
    initial = _FakeBackend(push_error=STTStreamFailureError(_PROVIDER_TEXT))
    stt = _wrapper(initial, _FailingFactory())

    await stt.push_audio(_FRAME, 16_000)
    await _settle(stt)

    levels = [level for level, _ in records]
    assert levels.count("WARNING") == 1
    assert levels.count("ERROR") == 1
    assert "INFO" not in levels
    assert not any("private detail" in message for _, message in records)
    await stt.close()
