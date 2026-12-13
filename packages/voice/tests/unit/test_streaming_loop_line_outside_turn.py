"""The loop speaks a fixed line outside any turn (R9-204's closing line).

The time limit's closing line goes through the same mechanism as the
turn-failed line: straight to V3, bounded, best effort, never through the model
and never through the turn meter, so it adds no charge. It is not part of a
turn, so V4's floor is left alone.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from persona_voice.loop.streaming import AudioChunk, StreamingLoop
from persona_voice.session.state_machine import SessionStateMachine

pytestmark = pytest.mark.asyncio

_LINE = "A closing line for the test."


def _voice_room() -> Any:  # noqa: ANN401
    vr = MagicMock()
    vr.set_inbound_handler = MagicMock()
    vr.publish_outbound = AsyncMock(return_value=MagicMock())
    vr.capture_outbound_frame = AsyncMock(return_value=None)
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
    def __init__(self, *, fails: bool = False) -> None:
        self.text: list[str] = []
        self._fails = fails

    async def synthesize(self, text_stream: Any) -> Any:  # noqa: ANN401
        async for tok in text_stream:
            if self._fails:
                msg = "tts down"
                raise RuntimeError(msg)
            self.text.append(tok)
            yield AudioChunk(
                data=b"\x00\x00", sample_rate=24_000, num_channels=1, samples_per_channel=1
            )

    async def cancel(self) -> None: ...


async def test_the_line_reaches_the_rail_through_tts_and_leaves_the_floor_alone() -> None:
    room, tts, orchestrator = _voice_room(), _TTS(), MagicMock()
    orchestrator.notify_model_first_audio = AsyncMock()
    loop = StreamingLoop(voice_room=room, session=_session(), tts=tts)  # type: ignore[arg-type]
    loop.orchestrator = orchestrator

    spoke = await loop.speak_fixed_line(_LINE)

    assert spoke is True
    assert tts.text == [_LINE]
    room.publish_outbound.assert_awaited()
    room.capture_outbound_frame.assert_awaited()
    orchestrator.notify_model_first_audio.assert_not_awaited()


async def test_a_failing_tts_is_silence_not_a_crash() -> None:
    room = _voice_room()
    loop = StreamingLoop(voice_room=room, session=_session(), tts=_TTS(fails=True))  # type: ignore[arg-type]

    assert await loop.speak_fixed_line(_LINE) is False


async def test_no_tts_says_nothing() -> None:
    loop = StreamingLoop(voice_room=_voice_room(), session=_session())  # type: ignore[arg-type]

    assert await loop.speak_fixed_line(_LINE) is False
