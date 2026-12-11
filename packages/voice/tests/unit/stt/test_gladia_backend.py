"""Unit tests for :class:`GladiaStreamingSTT` — the Spec V14 code-switching backend.

Covers the D-V14-9 concrete behavior against injected transport fakes (zero
live spend, the D-V14-8 no-SDK raw-transport seam):

* Construction fails fast on a missing ``PERSONA_GLADIA_API_KEY`` (D-02-10).
* ``provider_name`` / ``model_name`` reflect the config.
* :meth:`push_audio` is a no-op after close, rejects non-16 kHz frames, and
  lazily opens the session + socket then forwards the frame as binary.
* Scripted Gladia ``transcript`` messages feed the transcript iterator with the
  right ``is_final`` / ``eou_at`` / clamped-confidence shape; empty/malformed/
  non-transcript messages are ignored.
* :meth:`close` sends ``stop_recording``, is idempotent, drains cleanly, and
  works before the socket ever opened.
* The provider-side speech-activity stream is EMPTY at v1 (Protocol-permitted).
* Session-init HTTP status + transport errors map onto the STTError hierarchy.
* Reconnect-on-push (the idle-close mitigation): an UNEXPECTED session end does
  NOT terminate the iterators; the next :meth:`push_audio` opens a fresh session.

The fakes replace the two constructor seams (``open_session`` + ``ws_connect``)
so the full message-handling + lifecycle logic runs without a real Gladia
socket.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest
from persona_voice.stt import (
    StreamingSTTConfig,
    STTAudioFormatError,
    STTAuthenticationError,
    STTError,
    STTRateLimitError,
    STTStreamFailureError,
)
from persona_voice.stt.gladia_backend import (
    GladiaStreamingSTT,
    _raise_for_gladia_status,
    _raise_mapped_gladia_error,
    transcribe_oneshot_batch,
)


def _config(**overrides: object) -> StreamingSTTConfig:
    base: dict[str, object] = {"provider": "gladia", "gladia_api_key": "gl-secret"}
    base.update(overrides)
    return StreamingSTTConfig(**base)  # type: ignore[arg-type]


def _transcript_msg(
    text: str, *, is_final: bool, language: str = "en", confidence: float = 0.9
) -> str:
    return json.dumps(
        {
            "type": "transcript",
            "data": {
                "is_final": is_final,
                "utterance": {"text": text, "language": language, "confidence": confidence},
            },
        }
    )


# ---------- transport fakes ------------------------------------------------


class _FakeGladiaWS:
    """A scripted Gladia WebSocket: delivers pre-loaded server messages, then
    stays open until the client sends ``stop_recording`` (or a forced close)."""

    def __init__(self, messages: list[str] | None = None) -> None:
        self._messages = list(messages or [])
        self.sent: list[bytes | str] = []
        self._close_evt = asyncio.Event()
        self.entered = False
        self.send_should_raise: Exception | None = None

    async def __aenter__(self) -> _FakeGladiaWS:
        self.entered = True
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def send(self, data: bytes | str) -> None:
        if self.send_should_raise is not None:
            raise self.send_should_raise
        self.sent.append(data)
        if isinstance(data, str) and "stop_recording" in data:
            self._close_evt.set()

    def __aiter__(self) -> _FakeGladiaWS:
        return self

    async def __anext__(self) -> str:
        if self._messages:
            await asyncio.sleep(0)
            return self._messages.pop(0)
        await self._close_evt.wait()
        raise StopAsyncIteration

    def force_server_close(self) -> None:
        """Simulate an unexpected server-side drop (e.g. an idle-close)."""
        self._close_evt.set()


class _FakeGladia:
    """Hands out pre-built fake sockets + records session-open calls."""

    def __init__(
        self, sessions: list[_FakeGladiaWS], *, open_error: Exception | None = None
    ) -> None:
        self._sessions = list(sessions)
        self._open_error = open_error
        self.open_calls = 0
        self.handed: list[_FakeGladiaWS] = []

    async def open_session(self) -> tuple[str, str]:
        self.open_calls += 1
        if self._open_error is not None:
            raise self._open_error
        return (f"sid-{self.open_calls}", f"wss://fake/{self.open_calls}")

    def ws_connect(self, url: str) -> _FakeGladiaWS:  # noqa: ARG002 — url unused by the fake
        ws = self._sessions.pop(0)
        self.handed.append(ws)
        return ws


def _backend(fake: _FakeGladia, **cfg_overrides: object) -> GladiaStreamingSTT:
    return GladiaStreamingSTT(
        _config(**cfg_overrides),
        open_session=fake.open_session,
        ws_connect=fake.ws_connect,  # type: ignore[arg-type]
    )


# ---------- construction ----------------------------------------------------


def test_construction_fails_fast_without_gladia_key() -> None:
    with pytest.raises(STTAuthenticationError) as exc_info:
        GladiaStreamingSTT(StreamingSTTConfig(provider="gladia"))
    assert exc_info.value.context["provider"] == "gladia"


def test_construction_fails_fast_with_empty_gladia_key() -> None:
    with pytest.raises(STTAuthenticationError):
        GladiaStreamingSTT(StreamingSTTConfig(provider="gladia", gladia_api_key=""))


def test_gladia_backend_satisfies_streaming_stt_protocol() -> None:
    """The concrete backend structurally satisfies the ``@runtime_checkable``
    :class:`StreamingSTT` Protocol — the only surface V2 callers depend on."""
    from persona_voice.stt import StreamingSTT

    assert isinstance(_backend(_FakeGladia([])), StreamingSTT)


def test_provider_and_model_names() -> None:
    backend = _backend(_FakeGladia([]))
    assert backend.provider_name == "gladia"
    assert backend.model_name == "solaria-1"


def test_model_name_reflects_config() -> None:
    backend = _backend(_FakeGladia([]), gladia_model="solaria-2")
    assert backend.model_name == "solaria-2"


# ---------- push_audio guards ----------------------------------------------


@pytest.mark.asyncio
async def test_push_audio_after_close_is_noop() -> None:
    fake = _FakeGladia([])
    backend = _backend(fake)
    await backend.close()
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    assert fake.open_calls == 0


@pytest.mark.asyncio
async def test_push_audio_rejects_wrong_sample_rate() -> None:
    backend = _backend(_FakeGladia([_FakeGladiaWS()]))
    with pytest.raises(STTAudioFormatError) as exc_info:
        await backend.push_audio(b"\x00\x00" * 160, 8000)
    assert exc_info.value.context["sample_rate"] == "8000"
    assert exc_info.value.context["provider"] == "gladia"


@pytest.mark.asyncio
async def test_push_audio_lazily_opens_session_and_sends_binary_frame() -> None:
    ws = _FakeGladiaWS()
    fake = _FakeGladia([ws])
    backend = _backend(fake)
    frame = b"\x01\x02" * 320
    await backend.push_audio(frame, 16000)
    assert fake.open_calls == 1
    assert ws.entered is True
    assert ws.sent == [frame]
    await backend.close()


# ---------- transcript flow -------------------------------------------------


@pytest.mark.asyncio
async def test_transcripts_partial_then_final() -> None:
    ws = _FakeGladiaWS(
        [
            _transcript_msg("hei", is_final=False, language="no"),
            _transcript_msg("hei der", is_final=True, language="no"),
        ]
    )
    backend = _backend(_FakeGladia([ws]))
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    await backend.close()
    collected = [t async for t in backend.transcripts()]
    assert [t.text for t in collected] == ["hei", "hei der"]
    assert collected[0].is_final is False
    assert collected[0].eou_at is None
    assert collected[1].is_final is True
    assert collected[1].eou_at is not None  # finals stamp end-of-utterance


@pytest.mark.asyncio
async def test_transcripts_skips_empty_malformed_and_non_transcript() -> None:
    ws = _FakeGladiaWS(
        [
            "not json at all",
            json.dumps({"type": "speech_start", "data": {}}),  # non-transcript type
            _transcript_msg("", is_final=True),  # empty text
            json.dumps({"type": "transcript", "data": {}}),  # missing utterance
            _transcript_msg("real words", is_final=True),
        ]
    )
    backend = _backend(_FakeGladia([ws]))
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    await backend.close()
    collected = [t async for t in backend.transcripts()]
    assert [t.text for t in collected] == ["real words"]


@pytest.mark.asyncio
async def test_confidence_defaults_to_one_when_absent_and_clamps() -> None:
    ws = _FakeGladiaWS(
        [
            json.dumps(
                {"type": "transcript", "data": {"is_final": True, "utterance": {"text": "a"}}}
            ),
            json.dumps(
                {
                    "type": "transcript",
                    "data": {"is_final": True, "utterance": {"text": "b", "confidence": 5.0}},
                }
            ),
        ]
    )
    backend = _backend(_FakeGladia([ws]))
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    await backend.close()
    collected = [t async for t in backend.transcripts()]
    assert collected[0].confidence == 1.0  # absent → neutral 1.0
    assert collected[1].confidence == 1.0  # 5.0 clamped into [0,1]


# ---------- close semantics -------------------------------------------------


@pytest.mark.asyncio
async def test_close_sends_stop_recording() -> None:
    ws = _FakeGladiaWS()
    backend = _backend(_FakeGladia([ws]))
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    await backend.close()
    assert any(isinstance(m, str) and "stop_recording" in m for m in ws.sent)


@pytest.mark.asyncio
async def test_close_is_idempotent() -> None:
    ws = _FakeGladiaWS()
    backend = _backend(_FakeGladia([ws]))
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    await backend.close()
    await backend.close()  # second close is a no-op
    stop_count = sum(1 for m in ws.sent if isinstance(m, str) and "stop_recording" in m)
    assert stop_count == 1


@pytest.mark.asyncio
async def test_close_before_open_terminates_iterators() -> None:
    backend = _backend(_FakeGladia([]))
    await backend.close()
    transcripts = [t async for t in backend.transcripts()]
    events = [e async for e in backend.speech_activity_events()]
    assert transcripts == []
    assert events == []


@pytest.mark.asyncio
async def test_speech_activity_events_is_empty_stream() -> None:
    ws = _FakeGladiaWS([_transcript_msg("hi", is_final=True)])
    backend = _backend(_FakeGladia([ws]))
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    await backend.close()
    events = [e async for e in backend.speech_activity_events()]
    assert events == []  # v1 emits no provider-side activity (Silero authoritative)


# ---------- session-init error mapping -------------------------------------


@pytest.mark.asyncio
async def test_session_init_auth_error_surfaces_at_push() -> None:
    fake = _FakeGladia(
        [], open_error=STTAuthenticationError("bad key", context={"provider": "gladia"})
    )
    backend = _backend(fake)
    with pytest.raises(STTAuthenticationError):
        await backend.push_audio(b"\x00\x00" * 320, 16000)


@pytest.mark.asyncio
async def test_session_init_generic_error_maps_to_stream_failure() -> None:
    fake = _FakeGladia([], open_error=RuntimeError("boom"))
    backend = _backend(fake)
    with pytest.raises(STTStreamFailureError):
        await backend.push_audio(b"\x00\x00" * 320, 16000)


@pytest.mark.asyncio
async def test_connect_timeout_maps_to_stream_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("persona_voice.stt.gladia_backend._CONNECT_TIMEOUT_S", 0.05)

    async def _slow_open() -> tuple[str, str]:
        await asyncio.sleep(1.0)
        return ("sid", "wss://fake/1")

    backend = GladiaStreamingSTT(
        _config(),
        open_session=_slow_open,
        ws_connect=_FakeGladia([_FakeGladiaWS()]).ws_connect,  # type: ignore[arg-type]
    )
    with pytest.raises(STTStreamFailureError):
        await backend.push_audio(b"\x00\x00" * 320, 16000)


# ---------- reconnect-on-push (idle-close mitigation) ----------------------


@pytest.mark.asyncio
async def test_reconnect_on_push_after_unexpected_session_end() -> None:
    ws1 = _FakeGladiaWS([_transcript_msg("first", is_final=True)])
    ws2 = _FakeGladiaWS([_transcript_msg("second", is_final=True)])
    fake = _FakeGladia([ws1, ws2])
    backend = _backend(fake)

    # Session 1 opens, delivers "first".
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    task1 = backend._session_task  # noqa: SLF001 — white-box lifecycle assertion
    assert task1 is not None

    # Simulate an unexpected server drop (an idle-close). The receiver ends but
    # the iterators are NOT terminated (reconnect mode).
    ws1.force_server_close()
    await asyncio.wait_for(task1, timeout=1.0)
    assert fake.open_calls == 1

    # The next frame transparently opens a FRESH session (session 2).
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    assert fake.open_calls == 2
    assert ws2.entered is True

    await backend.close()
    collected = [t async for t in backend.transcripts()]
    assert [t.text for t in collected] == ["first", "second"]


@pytest.mark.asyncio
async def test_unexpected_close_does_not_terminate_transcript_iterator() -> None:
    ws1 = _FakeGladiaWS([_transcript_msg("only", is_final=True)])
    fake = _FakeGladia([ws1, _FakeGladiaWS()])
    backend = _backend(fake)
    await backend.push_audio(b"\x00\x00" * 320, 16000)
    task1 = backend._session_task  # noqa: SLF001
    assert task1 is not None
    ws1.force_server_close()
    await asyncio.wait_for(task1, timeout=1.0)

    # The transcript "only" is available, but the iterator has NOT been
    # sentinel-terminated — draining it would block. Read exactly one, then
    # close to unblock.
    it = backend.transcripts()
    first = await asyncio.wait_for(it.__anext__(), timeout=1.0)
    assert first.text == "only"
    await backend.close()


# ---------- status + error-mapping helpers (unit) --------------------------


@pytest.mark.parametrize("status", [401, 403])
def test_raise_for_gladia_status_auth(status: int) -> None:
    with pytest.raises(STTAuthenticationError):
        _raise_for_gladia_status(status, model="solaria-1")


def test_raise_for_gladia_status_rate_limit() -> None:
    with pytest.raises(STTRateLimitError):
        _raise_for_gladia_status(429, model="solaria-1")


@pytest.mark.parametrize("status", [400, 500, 503])
def test_raise_for_gladia_status_other_failure(status: int) -> None:
    with pytest.raises(STTStreamFailureError):
        _raise_for_gladia_status(status, model="solaria-1")


def test_raise_for_gladia_status_ok_is_noop() -> None:
    _raise_for_gladia_status(200, model="solaria-1")  # does not raise
    _raise_for_gladia_status(201, model="solaria-1")


def test_raise_mapped_gladia_error_passes_domain_through() -> None:
    original = STTRateLimitError("rl", context={"provider": "gladia"})
    with pytest.raises(STTRateLimitError) as exc_info:
        _raise_mapped_gladia_error(original, model="solaria-1")
    assert exc_info.value is original


def test_raise_mapped_gladia_error_wraps_generic_as_stream_failure() -> None:
    with pytest.raises(STTStreamFailureError) as exc_info:
        _raise_mapped_gladia_error(ValueError("weird"), model="solaria-1")
    assert exc_info.value.context["provider"] == "gladia"
    assert isinstance(exc_info.value, STTError)


# ---------- transcribe_oneshot_batch (Spec V14 D-V14-14 batch one-shot) -----


def _batch_client(handler: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


def _done_response(transcript: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"status": "done", "result": {"transcription": {"full_transcript": transcript}}},
    )


@pytest.mark.asyncio
async def test_batch_oneshot_happy_path_passes_language_guidance() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v2/upload":
            return httpx.Response(200, json={"audio_url": "https://a/x"})
        if path == "/v2/pre-recorded" and request.method == "POST":
            captured["body"] = json.loads(request.content)
            return httpx.Response(201, json={"id": "job1"})
        return _done_response("hei der")

    client = _batch_client(handler)
    result = await transcribe_oneshot_batch(
        b"webm", config=_config(language_hint="no"), content_type="audio/webm", client=client
    )
    assert result == "hei der"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "solaria-1"
    # D-V14-15: language as GUIDANCE + code_switching on.
    assert body["language_config"] == {"languages": ["no"], "code_switching": True}
    await client.aclose()


@pytest.mark.asyncio
async def test_batch_oneshot_no_language_hint_is_empty_guidance() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/upload":
            return httpx.Response(200, json={"audio_url": "u"})
        if request.url.path == "/v2/pre-recorded":
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"id": "j"})
        return _done_response("x")

    client = _batch_client(handler)
    await transcribe_oneshot_batch(b"a", config=_config(), client=client)  # no hint
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["language_config"]["languages"] == []  # fully hands-off
    await client.aclose()


@pytest.mark.asyncio
async def test_batch_oneshot_fails_fast_without_key() -> None:
    with pytest.raises(STTAuthenticationError):
        await transcribe_oneshot_batch(b"a", config=StreamingSTTConfig(provider="gladia"))


@pytest.mark.asyncio
async def test_batch_oneshot_upload_auth_error_maps() -> None:
    client = _batch_client(lambda _r: httpx.Response(401))
    with pytest.raises(STTAuthenticationError):
        await transcribe_oneshot_batch(b"a", config=_config(), client=client)
    await client.aclose()


@pytest.mark.asyncio
async def test_batch_oneshot_job_error_status_maps_to_stream_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/upload":
            return httpx.Response(200, json={"audio_url": "u"})
        if request.url.path == "/v2/pre-recorded":
            return httpx.Response(200, json={"id": "j"})
        return httpx.Response(200, json={"status": "error"})

    client = _batch_client(handler)
    with pytest.raises(STTStreamFailureError):
        await transcribe_oneshot_batch(b"a", config=_config(), client=client)
    await client.aclose()


@pytest.mark.asyncio
async def test_batch_oneshot_empty_transcription_returns_empty_string() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/upload":
            return httpx.Response(200, json={"audio_url": "u"})
        if request.url.path == "/v2/pre-recorded":
            return httpx.Response(200, json={"id": "j"})
        return httpx.Response(200, json={"status": "done", "result": {"transcription": {}}})

    client = _batch_client(handler)
    assert await transcribe_oneshot_batch(b"a", config=_config(), client=client) == ""
    await client.aclose()


# --------------------------------------------------------------------------- #
# R9-124: the idle keepalive
# --------------------------------------------------------------------------- #
# Gladia closes a live session after 30s without an audio chunk (close code 4408). The
# client sends nothing while the user is silent or while the V8 gate withholds frames
# during persona speech, so real calls hit that close mid-conversation and paid a
# reconnect on the next utterance. One silent frame per idle interval keeps it open.
from persona_voice.stt.gladia_backend import _KEEPALIVE_FRAME  # noqa: E402


def _keepalive_backend(fake: _FakeGladia, interval_s: float) -> GladiaStreamingSTT:
    return GladiaStreamingSTT(
        _config(),
        open_session=fake.open_session,
        ws_connect=fake.ws_connect,  # type: ignore[arg-type]
        keepalive_interval_s=interval_s,
    )


@pytest.mark.asyncio
async def test_an_idle_session_receives_silent_keepalive_frames() -> None:
    ws = _FakeGladiaWS()
    backend = _keepalive_backend(_FakeGladia([ws]), interval_s=0.02)
    await backend.push_audio(b"\x01\x02" * 160, 16_000)
    await asyncio.sleep(0.12)
    try:
        assert _KEEPALIVE_FRAME in ws.sent, "no keepalive reached an idle session"
        assert len(_KEEPALIVE_FRAME) == 640, "20 ms of PCM16 mono at 16 kHz"
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_a_busy_session_is_never_padded_with_silence() -> None:
    """Keepalive must not interleave silence with real speech."""
    ws = _FakeGladiaWS()
    backend = _keepalive_backend(_FakeGladia([ws]), interval_s=0.02)
    for _ in range(16):
        await backend.push_audio(b"\x01\x02" * 160, 16_000)
        await asyncio.sleep(0.005)
    try:
        assert _KEEPALIVE_FRAME not in ws.sent
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_close_stops_the_keepalive() -> None:
    ws = _FakeGladiaWS()
    backend = _keepalive_backend(_FakeGladia([ws]), interval_s=0.02)
    await backend.push_audio(b"\x01\x02" * 160, 16_000)
    await backend.close()
    task = backend._keepalive_task  # noqa: SLF001
    assert task is not None
    await asyncio.sleep(0.05)
    assert task.done()
    sent_after_close = len(ws.sent)
    await asyncio.sleep(0.06)
    assert len(ws.sent) == sent_after_close, "keepalive kept sending after close"


# ---------- R9-117: the background reconnect opens a session without a frame --


@pytest.mark.asyncio
async def test_connect_opens_the_session_once_before_any_frame() -> None:
    from persona_voice.stt.protocol import SupportsConnect

    ws = _FakeGladiaWS()
    fake = _FakeGladia([ws])
    backend = _backend(fake)
    assert isinstance(backend, SupportsConnect)

    await backend.connect()
    await backend.connect()
    frame = b"\x01\x02" * 320
    await backend.push_audio(frame, 16000)

    assert fake.open_calls == 1
    assert ws.sent == [frame]
    await backend.close()


@pytest.mark.asyncio
async def test_connect_surfaces_a_session_failure() -> None:
    backend = _backend(_FakeGladia([], open_error=RuntimeError("boom")))
    with pytest.raises(STTStreamFailureError):
        await backend.connect()


@pytest.mark.asyncio
async def test_connect_after_close_fails_instead_of_reopening() -> None:
    fake = _FakeGladia([_FakeGladiaWS()])
    backend = _backend(fake)
    await backend.close()
    with pytest.raises(STTStreamFailureError):
        await backend.connect()
    assert fake.open_calls == 0


# ---------- a close never leaves the receiver task behind (R9-117) ----------


async def _turns(n: int = 5) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_bounded_close_ends_a_session_that_is_still_connecting() -> None:
    """The resilient wrapper bounds every release. A reconnect attempt that hung in
    the session request used to keep its shielded receiver task running after that,
    free to open a socket nobody would ever close."""
    hang = asyncio.Event()
    ws = _FakeGladiaWS()

    async def _hung_open() -> tuple[str, str]:
        await hang.wait()
        return ("sid", "wss://fake/1")

    backend = GladiaStreamingSTT(
        _config(),
        open_session=_hung_open,
        ws_connect=_FakeGladia([ws]).ws_connect,  # type: ignore[arg-type]
    )
    attempt = asyncio.create_task(backend.connect())
    await _turns()
    session = backend._session_task  # noqa: SLF001 - white-box: the receiver task
    assert session is not None
    assert not session.done()
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt

    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(0.05):
            await backend.close()
    await _turns()

    assert session.done(), "the receiver task outlived the close"
    hang.set()
    await _turns()
    assert ws.entered is False, "a closed backend must never open its socket"
    assert [t async for t in backend.transcripts()] == []


@pytest.mark.asyncio
async def test_close_ends_a_session_the_server_never_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drain wait is bounded; when it runs out the receiver is ended, not left
    pumping a socket that the closed backend no longer owns."""
    monkeypatch.setattr("persona_voice.stt.gladia_backend._CLOSE_DRAIN_TIMEOUT_S", 0.05)
    ws = _FakeGladiaWS()
    backend = _backend(_FakeGladia([ws]))
    await backend.connect()
    session = backend._session_task  # noqa: SLF001
    assert session is not None
    ws.send_should_raise = RuntimeError("socket half dead")  # stop_recording never lands

    await backend.close()
    await _turns()

    assert session.done(), "the receiver task outlived the close"
    assert [t async for t in backend.transcripts()] == []


@pytest.mark.asyncio
async def test_a_cancelled_close_lets_the_cancellation_through_and_ends_the_receiver() -> None:
    """A hang-up cancels whoever is closing the stream. Swallowing that kept the
    reconnect loop building new sessions after the call was over."""
    ws = _FakeGladiaWS()
    backend = _backend(_FakeGladia([ws]))
    await backend.connect()
    session = backend._session_task  # noqa: SLF001
    assert session is not None
    ws.send_should_raise = RuntimeError("socket half dead")  # the drain will not finish

    closing = asyncio.create_task(backend.close())
    await _turns()
    assert not closing.done()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    await _turns()

    assert session.done(), "the receiver task outlived the close"
    assert [t async for t in backend.transcripts()] == []


@pytest.mark.asyncio
async def test_closing_a_session_that_never_connected_does_not_wait() -> None:
    hang = asyncio.Event()

    async def _hung_open() -> tuple[str, str]:
        await hang.wait()
        return ("sid", "wss://fake/1")

    backend = GladiaStreamingSTT(
        _config(),
        open_session=_hung_open,
        ws_connect=_FakeGladia([_FakeGladiaWS()]).ws_connect,  # type: ignore[arg-type]
    )
    attempt = asyncio.create_task(backend.connect())
    await _turns()
    session = backend._session_task  # noqa: SLF001
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt

    await asyncio.wait_for(backend.close(), timeout=0.5)  # the drain wait is 10 s
    await _turns()

    assert session is not None
    assert session.done()
