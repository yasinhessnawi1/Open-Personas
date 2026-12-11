"""The loop speaks one fixed line outside any turn (R9-117).

When speech-to-text is lost the persona tells the caller it cannot hear them, and
when it does not come back it says goodbye. Both lines go through the SAME
mechanism as the turn-failed line: straight to V3, bounded, best effort, never
through the model and never through the turn meter. Unlike the turn-failed line
they are not part of a turn, so the floor (V4) is left alone.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from persona_voice.loop import streaming as streaming_mod
from persona_voice.loop.streaming import AudioChunk, StreamingLoop, Transcript
from persona_voice.session.state_machine import SessionStateMachine

pytestmark = pytest.mark.asyncio

_LINE = "A fixed line for the test."


def _voice_room_fake() -> Any:  # noqa: ANN401
    vr = MagicMock()
    vr.set_inbound_handler = MagicMock()
    vr.publish_outbound = AsyncMock(return_value=MagicMock())
    vr.capture_outbound_frame = AsyncMock(return_value=None)
    vr.clear_outbound = MagicMock(return_value=None)
    return vr


def _session() -> SessionStateMachine:
    return SessionStateMachine(
        session_id="s1",
        user_id="u1",
        persona_id="p1",
        conversation_id="c1",
        rls_engine=MagicMock(),
    )


class _TTS:
    def __init__(self) -> None:
        self.text: list[str] = []

    async def synthesize(self, text_stream: Any) -> Any:  # noqa: ANN401
        async for tok in text_stream:
            self.text.append(tok)
            yield AudioChunk(
                data=b"\x00\x00", sample_rate=24_000, num_channels=1, samples_per_channel=1
            )

    async def cancel(self) -> None: ...


class _FloorRecorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def on_transcript(self, transcript: Transcript) -> None:  # noqa: ARG002
        self.calls.append("transcript")

    async def notify_model_first_audio(self) -> None:
        self.calls.append("first_audio")

    async def notify_persona_finished(self) -> None:
        self.calls.append("finished")

    async def notify_processing_yielded_no_audio(self) -> None:
        self.calls.append("no_audio")


async def _no_model(_t: Transcript) -> Any:  # noqa: ANN401
    msg = "a fixed line must never reach the model"
    raise AssertionError(msg)


async def test_a_fixed_line_is_spoken_through_tts_without_touching_the_floor() -> None:
    vr, tts, orch = _voice_room_fake(), _TTS(), _FloorRecorder()
    loop = StreamingLoop(
        voice_room=vr, session=_session(), model=_no_model, tts=tts, orchestrator=orch
    )

    spoke = await asyncio.wait_for(loop.speak_fixed_line(_LINE), timeout=2.0)

    assert spoke is True
    assert tts.text == [_LINE]
    assert vr.capture_outbound_frame.await_count == 1
    assert orch.calls == [], "an out-of-turn line must not move the conversational state"


async def test_a_fixed_line_with_a_dead_tts_is_silent_not_raised() -> None:
    class _DeadTTS:
        async def synthesize(self, text_stream: Any) -> Any:  # noqa: ANN401
            async for _ in text_stream:
                raise RuntimeError("tts down")
            yield  # pragma: no cover - makes this an async generator

        async def cancel(self) -> None: ...

    vr = _voice_room_fake()
    loop = StreamingLoop(voice_room=vr, session=_session(), tts=_DeadTTS())

    assert await asyncio.wait_for(loop.speak_fixed_line(_LINE), timeout=2.0) is False
    assert vr.capture_outbound_frame.await_count == 0


async def test_a_fixed_line_without_tts_is_a_no_op() -> None:
    loop = StreamingLoop(voice_room=_voice_room_fake(), session=_session())
    assert await loop.speak_fixed_line(_LINE) is False


async def test_a_fixed_line_is_bounded_like_the_turn_failed_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TTS that never yields must not hang the caller of the line."""

    class _HangingTTS:
        async def synthesize(self, text_stream: Any) -> Any:  # noqa: ANN401
            async for _ in text_stream:
                await asyncio.Event().wait()
            yield  # pragma: no cover - makes this an async generator

        async def cancel(self) -> None: ...

    monkeypatch.setattr(streaming_mod, "_FALLBACK_SPEECH_TIMEOUT_S", 0.0)
    loop = StreamingLoop(voice_room=_voice_room_fake(), session=_session(), tts=_HangingTTS())

    assert await asyncio.wait_for(loop.speak_fixed_line(_LINE), timeout=2.0) is False
