"""R9-381: an upstream provider's outage that OpenRouter reports as a 400 walks the chain.

Production, a chat turn on a tier of two OpenRouter models::

    Error code: 400 - {'error': {'message': 'Provider returned error', 'code': 400,
    'metadata': {'raw': '{"status":400,"title":"Bad Request","detail":"Function id
    \\'948f...\\': DEGRADED function cannot be invoked"}', 'provider_name': 'Nvidia',
    'is_byok': False}}, 'user_id': '...'}

A 400 is normally a bad request of ours (and is how a content filter refusal arrives),
which no other model would fix, so D-20-9 SURFACES it. This one is the upstream
provider's own outage, wrapped by OpenRouter, and the second model in the tier
(``openrouter/free``) was never tried. The rule now:

* an OpenRouter upstream 400 (``'Provider returned error'`` with ``metadata.provider_name``
  and a raw upstream body) falls back to the next model, with no same-model retry;
* unless the upstream body shows the REQUEST is at fault (a content filter or moderation
  refusal, a context or output length overflow, malformed messages or tools, an invalid
  parameter): that still surfaces, exactly as before;
* a plain 400 of ours (no upstream metadata) still surfaces.

The wire tests answer from an in-process ``httpx`` transport and record the chain's sleeps
instead of waiting: nothing leaves the process and nothing really sleeps. Every id and key
below is a sentinel.
"""

# ruff: noqa: SLF001, ARG002 (the tests swap the members' private SDK transports, and take
#   the ``sleeps`` fixture for its no-real-wait side effect)

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from loguru import logger as _loguru_logger
from persona.backends.config import BackendConfig
from persona.backends.errors import AllModelsFailedError, ProviderError
from persona.backends.multi_model import MultiModelChatBackend, single_backend_chain
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.schema.conversation import ConversationMessage
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import Iterator

_Reply = tuple[int, dict[str, str], dict[str, Any]]

_PRIMARY = "nvidia/nemotron-3-ultra-550b-a55b:free"
_SECOND = "openrouter/free"
#: Words of the user's turn. They must never reach a log line.
_PROMPT_SENTINEL = "prompt-sentinel-words-r9-381"


def _upstream_400(raw: dict[str, Any] | str, *, provider_name: str = "Nvidia") -> _Reply:
    """OpenRouter's shape for an error of the upstream provider, reported as a 400."""
    raw_text = raw if isinstance(raw, str) else json.dumps(raw)
    body = {
        "error": {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {"raw": raw_text, "provider_name": provider_name, "is_byok": False},
        },
        "user_id": "user-sentinel-0000",
    }
    return (400, {}, body)


#: The production error of R9-381, verbatim apart from the shortened ids.
_DEGRADED = _upstream_400(
    {
        "status": 400,
        "title": "Bad Request",
        "detail": "Function id 'fn-sentinel-0000': DEGRADED function cannot be invoked",
    }
)

_ANSWER_BODY: dict[str, Any] = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": "m",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hello there"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
}
_ANSWER: _Reply = (200, {}, _ANSWER_BODY)


class _ScriptedTransport(httpx.AsyncBaseTransport):
    """Answers with the scripted replies in order (the last one repeats); counts tries.

    A request with ``"stream": true`` that is scripted to succeed gets a one-chunk SSE
    stream; a scripted failure is answered as JSON either way (how a provider rejects a
    stream before it opens).
    """

    def __init__(self, *script: _Reply) -> None:
        self._script = list(script)
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        status, headers, body = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        if status == 200 and json.loads(request.content).get("stream"):
            chunk = {
                "id": "chatcmpl-1",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "m",
                "choices": [
                    {"index": 0, "delta": {"content": "hello there"}, "finish_reason": "stop"}
                ],
            }
            sse = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode(),
                request=request,
            )
        return httpx.Response(status, headers=headers, json=body, request=request)


def _user(text: str = _PROMPT_SENTINEL) -> ConversationMessage:
    return ConversationMessage(role="user", content=text, created_at=datetime.now(UTC))


def _member(transport: _ScriptedTransport, *, model: str) -> OpenAICompatibleBackend:
    backend = OpenAICompatibleBackend(
        BackendConfig(
            provider="openrouter",
            model=model,
            api_key=SecretStr("test-key-sentinel"),
            base_url="https://provider.invalid/v1",
        )
    )
    assert backend._openai is not None
    backend._openai._client = httpx.AsyncClient(transport=transport)
    return backend


def _chain(primary: _ScriptedTransport, second: _ScriptedTransport) -> MultiModelChatBackend:
    return MultiModelChatBackend(
        [_member(primary, model=_PRIMARY), _member(second, model=_SECOND)], tier_name="free"
    )


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the chain's retry waits instead of sleeping them; fix the jitter at zero."""
    recorded: list[float] = []

    async def _record(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr("persona.backends.multi_model.asyncio.sleep", _record)
    monkeypatch.setattr("persona.backends.multi_model.random.random", lambda: 0.5)
    return recorded


@pytest.fixture
def logged() -> Iterator[list[str]]:
    """Every log record's text AND its structured fields, at every level."""
    captured: list[str] = []
    sink_id = _loguru_logger.add(
        lambda msg: captured.append(f"{msg} {msg.record['extra']!r}"), level="DEBUG"
    )
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


# --------------------------------------------------------------------------- #
# The production error walks the chain
# --------------------------------------------------------------------------- #


class TestUpstreamOutageFallsBack:
    @pytest.mark.asyncio
    async def test_the_production_error_falls_back_and_the_turn_succeeds(
        self, sleeps: list[float]
    ) -> None:
        primary, second = _ScriptedTransport(_DEGRADED), _ScriptedTransport(_ANSWER)

        response = await _chain(primary, second).chat([_user()])

        assert response.content == "hello there"
        assert response.served is not None
        assert response.served.model == _SECOND
        assert second.calls == 1

    @pytest.mark.asyncio
    async def test_the_production_error_is_not_retried_on_the_same_model(
        self, sleeps: list[float]
    ) -> None:
        primary, second = _ScriptedTransport(_DEGRADED, _ANSWER), _ScriptedTransport(_ANSWER)

        response = await _chain(primary, second).chat([_user()])

        assert primary.calls == 1, "a degraded upstream does not recover in 200 ms"
        assert sleeps == []
        assert response.served is not None
        assert response.served.model == _SECOND

    @pytest.mark.asyncio
    async def test_x_should_retry_true_does_not_buy_a_same_model_retry(
        self, sleeps: list[float]
    ) -> None:
        """D-20-9: the provider's verdict may only make the chain more careful; a 400 is
        never turned into a same-model retry by it."""
        status, _, body = _DEGRADED
        primary = _ScriptedTransport((status, {"x-should-retry": "true"}, body), _ANSWER)
        second = _ScriptedTransport(_ANSWER)

        response = await _chain(primary, second).chat([_user()])

        assert primary.calls == 1
        assert sleeps == []
        assert response.served is not None
        assert response.served.model == _SECOND

    @pytest.mark.asyncio
    async def test_the_stream_path_falls_back_too(self, sleeps: list[float]) -> None:
        primary, second = _ScriptedTransport(_DEGRADED, _ANSWER), _ScriptedTransport(_ANSWER)

        chunks = [c async for c in _chain(primary, second).chat_stream([_user()])]

        assert "".join(c.delta for c in chunks) == "hello there"
        assert primary.calls == 1
        assert second.calls == 1
        assert sleeps == []
        assert all(c.served is not None and c.served.model == _SECOND for c in chunks)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "detail",
        [
            "Service temporarily unavailable",
            "The model is overloaded, please retry",
            "Insufficient capacity for this model",
            "Internal error while processing",
        ],
    )
    async def test_other_outage_wordings_fall_back(self, detail: str, sleeps: list[float]) -> None:
        primary = _ScriptedTransport(_upstream_400({"status": 400, "detail": detail}))
        second = _ScriptedTransport(_ANSWER)

        response = await _chain(primary, second).chat([_user()])

        assert response.content == "hello there"
        assert primary.calls == 1

    @pytest.mark.asyncio
    async def test_an_upstream_400_with_no_recognisable_marker_falls_back(
        self, sleeps: list[float]
    ) -> None:
        """The chosen rule: an upstream 400 that does not show a request fault walks on.

        A wrongly surfaced outage kills the turn; a wrongly walked bad request costs one
        more call and then ends as the chain's all-failed error or the next model's own
        rejection."""
        primary = _ScriptedTransport(_upstream_400("upstream said no, code 7781"))
        second = _ScriptedTransport(_ANSWER)

        response = await _chain(primary, second).chat([_user()])

        assert response.content == "hello there"
        assert primary.calls == 1

    @pytest.mark.asyncio
    async def test_the_upstream_provider_rides_the_error_context(self) -> None:
        backend = _member(_ScriptedTransport(_DEGRADED), model=_PRIMARY)

        with pytest.raises(ProviderError) as caught:
            await backend.chat([_user()])

        assert caught.value.context.get("status_code") == "400"
        assert caught.value.context.get("upstream_provider") == "Nvidia"

    @pytest.mark.asyncio
    async def test_no_log_line_carries_the_prompt(
        self, sleeps: list[float], logged: list[str]
    ) -> None:
        primary, second = _ScriptedTransport(_DEGRADED), _ScriptedTransport(_DEGRADED)

        with pytest.raises(AllModelsFailedError):
            await _chain(primary, second).chat([_user()])

        assert logged, "the fallback is logged"
        assert not any(_PROMPT_SENTINEL in line for line in logged)


# --------------------------------------------------------------------------- #
# Every model fails
# --------------------------------------------------------------------------- #


class TestAllModelsFail:
    @pytest.mark.asyncio
    async def test_upstream_400s_on_every_model_end_in_all_models_failed(
        self, sleeps: list[float]
    ) -> None:
        primary, second = _ScriptedTransport(_DEGRADED), _ScriptedTransport(_DEGRADED)

        with pytest.raises(AllModelsFailedError) as caught:
            await _chain(primary, second).chat([_user()])

        ctx = caught.value.context
        assert ctx["tier"] == "free"
        assert ctx["attempt_count"] == "2"
        assert ctx["final_error_class"] == "ProviderError"
        assert _PRIMARY in ctx["attempts_json"]
        assert _SECOND in ctx["attempts_json"]
        assert "'last_error_status_code': 400" in ctx["attempts_json"]
        assert "'retried_same_model': True" not in ctx["attempts_json"]
        assert (primary.calls, second.calls) == (1, 1)

    @pytest.mark.asyncio
    async def test_upstream_400s_on_every_model_end_in_all_models_failed_streaming(
        self, sleeps: list[float]
    ) -> None:
        primary, second = _ScriptedTransport(_DEGRADED), _ScriptedTransport(_DEGRADED)

        with pytest.raises(AllModelsFailedError) as caught:
            _ = [c async for c in _chain(primary, second).chat_stream([_user()])]

        assert caught.value.context["attempt_count"] == "2"
        assert (primary.calls, second.calls) == (1, 1)

    @pytest.mark.asyncio
    async def test_a_chain_of_one_raises_the_member_error_after_one_try(
        self, sleeps: list[float]
    ) -> None:
        transport = _ScriptedTransport(_DEGRADED, _ANSWER)

        with pytest.raises(ProviderError) as caught:
            await single_backend_chain(_member(transport, model=_PRIMARY)).chat([_user()])

        assert caught.value.context.get("upstream_provider") == "Nvidia"
        assert transport.calls == 1


# --------------------------------------------------------------------------- #
# Scope guards: a request fault still surfaces
# --------------------------------------------------------------------------- #


class TestRequestFaultsStillSurface:
    @pytest.mark.asyncio
    async def test_a_plain_400_of_ours_still_surfaces(self, sleeps: list[float]) -> None:
        """OpenRouter's own 400 (no upstream metadata) is our request, as before."""
        plain: _Reply = (400, {}, {"error": {"message": "Invalid request sentinel", "code": 400}})
        primary, second = _ScriptedTransport(plain), _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError) as caught:
            await _chain(primary, second).chat([_user()])

        assert "upstream_provider" not in caught.value.context
        assert (primary.calls, second.calls) == (1, 0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw",
        [
            # A content filter or moderation refusal: another route must not be tried.
            {"error": {"message": "Request blocked by content filter", "type": "content_filter"}},
            {"error": {"message": "Input was flagged by moderation"}},
            "The response was filtered due to the prompt triggering the content management policy",
            # A context length or max tokens overflow (no class of its own today: a 400).
            {
                "error": {
                    "message": "This model's maximum context length is 131072 tokens. However, "
                    "you requested 140000 tokens.",
                    "code": "context_length_exceeded",
                }
            },
            {"detail": "max_tokens must be less than or equal to 16384"},
            # Malformed messages or tools: the orphaned tool message of the
            # supports_native_tools note in multi_model.py.
            {
                "error": {
                    "message": "Messages with role 'tool' must be a response to a preceding "
                    "message with 'tool_calls'"
                }
            },
            # An invalid parameter.
            {"error": {"message": "Invalid value for 'temperature'", "param": "temperature"}},
            {"detail": "Unsupported parameter: 'top_k'"},
        ],
        ids=[
            "content-filter",
            "moderation",
            "content-management-policy",
            "context-length",
            "max-tokens",
            "orphaned-tool-message",
            "invalid-parameter",
            "unsupported-parameter",
        ],
    )
    async def test_an_upstream_request_fault_still_surfaces(
        self, raw: dict[str, Any] | str, sleeps: list[float]
    ) -> None:
        primary = _ScriptedTransport(_upstream_400(raw))
        second = _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError) as caught:
            await _chain(primary, second).chat([_user()])

        assert caught.value.context.get("upstream_provider") == "Nvidia"
        assert (primary.calls, second.calls) == (1, 0)

    @pytest.mark.asyncio
    async def test_a_request_fault_wins_over_an_outage_word(self, sleeps: list[float]) -> None:
        """When the body says both, the chain takes the careful reading and surfaces."""
        raw = {"detail": "Context length exceeded; the service is temporarily degraded"}
        primary, second = _ScriptedTransport(_upstream_400(raw)), _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            await _chain(primary, second).chat([_user()])

        assert second.calls == 0

    @pytest.mark.asyncio
    async def test_an_upstream_content_filter_still_surfaces_on_the_stream_path(
        self, sleeps: list[float]
    ) -> None:
        raw = {"error": {"message": "Request blocked by content filter"}}
        primary, second = _ScriptedTransport(_upstream_400(raw)), _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            _ = [c async for c in _chain(primary, second).chat_stream([_user()])]

        assert (primary.calls, second.calls) == (1, 0)
