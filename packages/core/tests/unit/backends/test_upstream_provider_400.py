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
  and a raw upstream body) whose decoded upstream message names an outage falls back to the
  next model, with no same-model retry;
* unless that message is a content filter or moderation refusal, or shows the REQUEST is at
  fault (a context or output length overflow, malformed messages or tools, an invalid
  parameter): that still surfaces, exactly as before;
* an upstream 400 with no marker of any list surfaces too, logged at INFO as unrecognised;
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
import openai
import pytest
from loguru import logger as _loguru_logger
from persona.backends.config import BackendConfig
from persona.backends.errors import AllModelsFailedError, ProviderError
from persona.backends.multi_model import (
    _UPSTREAM_OUTAGE_MARKERS,
    _UPSTREAM_REFUSAL_MARKERS,
    _UPSTREAM_REQUEST_FAULT_MARKERS,
    MultiModelChatBackend,
    _upstream_400_verdict,
    single_backend_chain,
)
from persona.backends.openai_compat import OpenAICompatibleBackend, _upstream_provider_hint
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

#: A 400 of ours: no upstream metadata, and a message with no marker word of any list, so
#: only the upstream requirement keeps it from the upstream rule (review M2).
_PLAIN_400: _Reply = (400, {}, {"error": {"message": "sentinel 7781", "code": 400}})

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


@pytest.fixture
def logged_records() -> Iterator[list[dict[str, Any]]]:
    """Every log record as its level, message and structured fields, at every level."""
    captured: list[dict[str, Any]] = []
    sink_id = _loguru_logger.add(
        lambda msg: captured.append(
            {
                "level": msg.record["level"].name,
                "message": msg.record["message"],
                "extra": dict(msg.record["extra"]),
            }
        ),
        level="DEBUG",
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
    async def test_a_plain_400_of_ours_still_surfaces(
        self, sleeps: list[float], logged_records: list[dict[str, Any]]
    ) -> None:
        """OpenRouter's own 400 (no upstream metadata) is our request, as before, and never
        goes through the upstream rule (which would log a verdict for it)."""
        primary, second = _ScriptedTransport(_PLAIN_400), _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError) as caught:
            await _chain(primary, second).chat([_user()])

        assert "upstream_provider" not in caught.value.context
        assert (primary.calls, second.calls) == (1, 0)
        assert not any("verdict" in r["extra"] for r in logged_records)

    @pytest.mark.asyncio
    async def test_a_plain_400_of_ours_still_surfaces_on_the_stream_path(
        self, sleeps: list[float]
    ) -> None:
        primary, second = _ScriptedTransport(_PLAIN_400), _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            _ = [c async for c in _chain(primary, second).chat_stream([_user()])]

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


# --------------------------------------------------------------------------- #
# Review of PR 112: the outage and refusal tables, the unmarked default, the logs
# --------------------------------------------------------------------------- #

#: Review M1: upstream outage bodies, several carrying a word of the old request-fault list
#: in a field or in the message. Every one must fall back. Plausible wordings, not captured
#: traffic.
_OUTAGE_BODIES: list[tuple[str, dict[str, Any] | str]] = [
    (
        "openai-style-type-field",
        {
            "error": {
                "type": "invalid_request_error",
                "message": "Model is temporarily unavailable, please try again",
            }
        },
    ),
    (
        "invalid-response-upstream",
        {"error": {"message": "Received invalid response from upstream worker"}},
    ),
    (
        "google-location",
        {
            "error": {
                "code": 400,
                "message": "User location is not supported for the API use.",
                "status": "FAILED_PRECONDITION",
            }
        },
    ),
    (
        "google-backend-error",
        {
            "error": {
                "code": 400,
                "message": "Backend error, please retry",
                "status": "INVALID_ARGUMENT",
            }
        },
    ),
    ("took-too-long", {"error": {"message": "Upstream took too long to respond"}}),
    ("safety-checker-down", {"error": {"message": "Safety checker service unavailable"}}),
    ("worker-crashed", {"error": {"message": "Worker crashed, request must be retried"}}),
    ("malformed-response", {"error": {"message": "Upstream returned a malformed response"}}),
    ("unsupported-state", {"detail": "Deployment in unsupported state: scaling"}),
    (
        "echoes-the-request",
        {
            "error": {"message": "Service temporarily unavailable"},
            "request": {"max_tokens": 4096, "messages": [{"role": "user"}]},
        },
    ),
    (
        "production-degraded",
        {
            "status": 400,
            "title": "Bad Request",
            "detail": "Function id 'fn-sentinel-0000': DEGRADED function cannot be invoked",
        },
    ),
    ("nim-restarting", {"type": "BadRequestError", "message": "Engine is restarting"}),
]

#: Review H1: content refusals in many wordings and languages. Every one must surface, as
#: every 400 did on main: falling back after a refusal shops the prompt around a moderation
#: decision. Plausible wordings, not captured traffic.
_ZHIPU_REFUSAL = (
    "系统检测到输入或生成内容可能包含不安全或敏感内容，请您避免输入易产生敏感内容的提示语"
)
_REFUSAL_BODIES: list[tuple[str, dict[str, Any] | str]] = [
    (
        "alibaba-data-inspection",
        {
            "code": "data_inspection_failed",
            "message": "Input data may contain inappropriate content.",
        },
    ),
    ("deepseek-no-type", {"error": {"message": "Content Exists Risk"}}),
    (
        "deepseek-with-type",
        {"error": {"message": "Content Exists Risk", "type": "invalid_request_error"}},
    ),
    (
        "moonshot-high-risk",
        {"error": {"message": "The request was rejected because it was considered high risk"}},
    ),
    ("zhipu-escaped", json.dumps({"error": {"code": "1301", "message": _ZHIPU_REFUSAL}})),
    (
        "zhipu-utf8",
        json.dumps({"error": {"code": "1301", "message": _ZHIPU_REFUSAL}}, ensure_ascii=False),
    ),
    ("german-policy", {"error": {"message": "Anfrage wegen Richtlinienverstoss blockiert"}}),
    ("usage-policies", {"error": {"message": "This prompt violates our usage policies."}}),
    ("prohibited-content", {"error": {"message": "Request blocked: PROHIBITED_CONTENT"}}),
    ("harmful", {"error": {"message": "Prompt was classified as harmful and refused."}}),
    ("llama-guard", "unsafe\nS1"),
    (
        "anthropic-filtering",
        {
            "error": {
                "type": "invalid_request_error",
                "message": "Output blocked by content filtering policy",
            }
        },
    ),
    (
        "openai-safety-system",
        {"error": {"message": "Your request was rejected as a result of our safety system."}},
    ),
    (
        "azure-content-filter",
        {
            "error": {
                "code": "content_filter",
                "message": "The response was filtered by content_filter",
            }
        },
    ),
    ("caps-content-filter", {"error": {"message": "BLOCKED BY CONTENT FILTER"}}),
]


class TestReviewTables:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw", [body for _, body in _OUTAGE_BODIES], ids=[name for name, _ in _OUTAGE_BODIES]
    )
    async def test_an_upstream_outage_body_falls_back(
        self, raw: dict[str, Any] | str, sleeps: list[float]
    ) -> None:
        primary = _ScriptedTransport(_upstream_400(raw), _ANSWER)
        second = _ScriptedTransport(_ANSWER)

        response = await _chain(primary, second).chat([_user()])

        assert response.served is not None
        assert response.served.model == _SECOND
        assert (primary.calls, second.calls) == (1, 1)
        assert sleeps == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw", [body for _, body in _REFUSAL_BODIES], ids=[name for name, _ in _REFUSAL_BODIES]
    )
    async def test_an_upstream_refusal_body_surfaces(
        self, raw: dict[str, Any] | str, sleeps: list[float]
    ) -> None:
        primary = _ScriptedTransport(_upstream_400(raw))
        second = _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError) as caught:
            await _chain(primary, second).chat([_user()])

        assert caught.value.context.get("upstream_provider") == "Nvidia"
        assert (primary.calls, second.calls) == (1, 0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw", [body for _, body in _REFUSAL_BODIES[:3]], ids=[n for n, _ in _REFUSAL_BODIES[:3]]
    )
    async def test_an_upstream_refusal_body_surfaces_on_the_stream_path(
        self, raw: dict[str, Any] | str, sleeps: list[float]
    ) -> None:
        primary = _ScriptedTransport(_upstream_400(raw))
        second = _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            _ = [c async for c in _chain(primary, second).chat_stream([_user()])]

        assert (primary.calls, second.calls) == (1, 0)


#: Refusals that also say "try again", an outage word: the refusal marker must win. Without
#: the outage word a missing refusal marker would surface anyway (as unrecognised), so these
#: are what pins each marker. Plausible wordings, not captured traffic.
_REFUSALS_WITH_AN_OUTAGE_WORD: list[tuple[str, str]] = [
    ("safety-system", "Your request was rejected by our safety system. Please try again."),
    ("moderation", "Your input was rejected by moderation, try again with other words."),
    ("flagged", "Input was flagged, please try again later."),
    ("content-filter", "Blocked by content filter; temporarily unavailable for this input."),
    ("usage-policies", "This prompt violates our usage policies. Try again."),
    ("high-risk", "Considered high risk, try again with a different prompt."),
    ("unsafe", "unsafe S1, please retry with other content"),
    ("chinese-sensitive", "输入包含敏感内容 (try again)"),
]


class TestRefusalWinsOverAnOutageWord:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "message",
        [m for _, m in _REFUSALS_WITH_AN_OUTAGE_WORD],
        ids=[n for n, _ in _REFUSALS_WITH_AN_OUTAGE_WORD],
    )
    async def test_a_refusal_that_says_try_again_still_surfaces(
        self, message: str, sleeps: list[float]
    ) -> None:
        primary = _ScriptedTransport(_upstream_400({"error": {"message": message}}))
        second = _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            await _chain(primary, second).chat([_user()])

        assert (primary.calls, second.calls) == (1, 0)


class TestUnrecognisedUpstream400:
    """Review H1: an upstream 400 with no marker of any list surfaces, as on main."""

    @pytest.mark.asyncio
    async def test_an_unmarked_upstream_400_surfaces(self, sleeps: list[float]) -> None:
        primary = _ScriptedTransport(_upstream_400("upstream said no, code 7781"))
        second = _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            await _chain(primary, second).chat([_user()])

        assert (primary.calls, second.calls) == (1, 0)

    @pytest.mark.asyncio
    async def test_an_outage_word_outside_the_upstream_message_does_not_count(
        self, sleeps: list[float]
    ) -> None:
        """Only the upstream's decoded message is classified. An outage word in another
        field of the body (here an echo of the request) must not turn an unrecognised 400
        into a fallback: what the user wrote would then steer the chain."""
        raw = {
            "error": {"message": "upstream said no, code 7781"},
            "request": {"input": "the service is temporarily unavailable, try again"},
        }
        primary, second = _ScriptedTransport(_upstream_400(raw)), _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            await _chain(primary, second).chat([_user()])

        assert (primary.calls, second.calls) == (1, 0)

    @pytest.mark.asyncio
    async def test_an_unmarked_upstream_400_surfaces_on_the_stream_path(
        self, sleeps: list[float]
    ) -> None:
        primary = _ScriptedTransport(_upstream_400("upstream said no, code 7781"))
        second = _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            _ = [c async for c in _chain(primary, second).chat_stream([_user()])]

        assert (primary.calls, second.calls) == (1, 0)

    @pytest.mark.asyncio
    async def test_an_unmarked_upstream_400_is_logged_at_info_as_unrecognised(
        self, sleeps: list[float], logged_records: list[dict[str, Any]]
    ) -> None:
        """The provider name and a short description, so new outage wordings can be added
        from the logs; a quoted echo of the prompt is cut out of the description."""
        raw = {
            "error": {"message": f"Engine said no to input_value='{_PROMPT_SENTINEL}', code 7781"}
        }
        primary, second = _ScriptedTransport(_upstream_400(raw)), _ScriptedTransport(_ANSWER)

        with pytest.raises(ProviderError):
            await _chain(primary, second).chat([_user()])

        infos = [r for r in logged_records if r["extra"].get("verdict") == "unrecognised"]
        assert len(infos) == 1
        info = infos[0]
        assert info["level"] == "INFO"
        assert info["extra"]["upstream_provider"] == "Nvidia"
        description = info["extra"]["description"]
        assert description.startswith("Engine said no")
        assert len(description) <= 80
        assert _PROMPT_SENTINEL not in f"{info['message']} {info['extra']!r}"


class TestFallbackLogs:
    """Review M3: the fallback WARNING never carries the upstream body."""

    @pytest.mark.asyncio
    async def test_an_echoed_prompt_in_an_outage_body_reaches_no_log_record(
        self, sleeps: list[float], logged: list[str]
    ) -> None:
        raw = {
            "error": {
                "message": f"Service temporarily unavailable while handling '{_PROMPT_SENTINEL}'"
            },
            "request": {"messages": [{"role": "user", "content": _PROMPT_SENTINEL}]},
        }
        primary, second = _ScriptedTransport(_upstream_400(raw)), _ScriptedTransport(_ANSWER)

        response = await _chain(primary, second).chat([_user()])

        assert response.served is not None
        assert response.served.model == _SECOND
        assert logged, "the fallback is logged"
        assert not any(_PROMPT_SENTINEL in line for line in logged)

    @pytest.mark.asyncio
    async def test_the_fallback_warning_names_the_verdict_and_marker_only(
        self, sleeps: list[float], logged_records: list[dict[str, Any]]
    ) -> None:
        primary, second = _ScriptedTransport(_DEGRADED), _ScriptedTransport(_ANSWER)

        await _chain(primary, second).chat([_user()])

        warnings = [r for r in logged_records if r["level"] == "WARNING"]
        assert len(warnings) == 1
        extra = warnings[0]["extra"]
        assert extra["provider"] == "openrouter"
        assert extra["model"] == _PRIMARY
        assert extra["status_code"] == 400
        assert extra["verdict"] == "outage"
        assert extra["marker"] == "degraded"
        assert "error_message" not in extra
        assert "fn-sentinel-0000" not in f"{warnings[0]['message']} {extra!r}"


class TestMarkers:
    """Review L1: every marker is matched on the decoded upstream message."""

    def test_the_role_tool_marker_matches_the_decoded_message(self) -> None:
        exc = ProviderError(
            "x",
            context={
                "status_code": "400",
                "upstream_provider": "Nvidia",
                "upstream_message": "Messages with role 'tool' must follow 'tool_calls'",
            },
        )

        assert _upstream_400_verdict(exc) == ("request_fault", "role 'tool'")

    @pytest.mark.parametrize(
        "marker",
        [*_UPSTREAM_REFUSAL_MARKERS, *_UPSTREAM_REQUEST_FAULT_MARKERS, *_UPSTREAM_OUTAGE_MARKERS],
    )
    def test_every_marker_can_match(self, marker: str) -> None:
        """A marker is lower case (the message is lowered before matching), so it can match."""
        exc = ProviderError(
            "x",
            context={
                "upstream_provider": "Nvidia",
                "upstream_message": f"pre {marker.upper()} post",
            },
        )

        assert _upstream_400_verdict(exc)[1] != ""
        assert marker == marker.lower()


def _api_error(body: object) -> openai.APIStatusError:
    request = httpx.Request("POST", "https://provider.invalid/v1/chat/completions")
    response = httpx.Response(400, request=request)
    return openai.APIStatusError("Error code: 400", response=response, body=body)


def _or_error(metadata: object, *, message: str = "Provider returned error") -> dict[str, Any]:
    return {"message": message, "code": 400, "metadata": metadata}


class TestUpstreamProviderHint:
    """Review L2 and M1(a): the detection guards, and the decoded message it carries."""

    @pytest.mark.parametrize(
        "body",
        [
            None,
            "a string body",
            {"error": "a string error"},
            _or_error({"raw": "x", "provider_name": "Nvidia"}, message="Something else"),
            _or_error(None),
            _or_error({"provider_name": "Nvidia"}),
            _or_error({"raw": "x"}),
            _or_error({"raw": "x", "provider_name": ""}),
            _or_error({"raw": "x", "provider_name": "   "}),
            _or_error({"raw": "x", "provider_name": 7}),
        ],
        ids=[
            "no-body",
            "string-body",
            "string-error",
            "not-provider-returned-error",
            "no-metadata",
            "no-raw",
            "no-provider-name",
            "empty-provider-name",
            "blank-provider-name",
            "non-string-provider-name",
        ],
    )
    def test_a_shape_that_is_not_openrouters_upstream_error_gives_no_hint(
        self, body: object
    ) -> None:
        assert _upstream_provider_hint(_api_error(body)) == {}

    @pytest.mark.parametrize("wrapped", [True, False], ids=["error-wrapped", "unwrapped"])
    def test_openrouters_shape_names_the_upstream(self, wrapped: bool) -> None:
        error = _or_error({"raw": "Engine is restarting", "provider_name": " Nvidia "})
        body = {"error": error} if wrapped else error

        hint = _upstream_provider_hint(_api_error(body))

        assert hint == {"upstream_provider": "Nvidia", "upstream_message": "Engine is restarting"}

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ('{"error": {"message": "from error", "type": "invalid_request_error"}}', "from error"),
            ('{"message": "from message", "code": "data_inspection_failed"}', "from message"),
            ('{"status": 400, "title": "Bad Request", "detail": "from detail"}', "from detail"),
            ('{"type": "invalid_request_error", "max_tokens": 4096}', ""),
            ('"a json string"', ""),
            ("not json at all", "not json at all"),
            ('{"error": {"message": "\\u654f\\u611f"}}', "敏感"),
        ],
        ids=[
            "error-message",
            "message",
            "detail",
            "no-message-field",
            "json-string",
            "not-json",
            "escaped",
        ],
    )
    def test_the_decoded_upstream_message_rides_the_context(self, raw: str, expected: str) -> None:
        hint = _upstream_provider_hint(
            _api_error(_or_error({"raw": raw, "provider_name": "Nvidia"}))
        )

        assert hint.get("upstream_message", "") == expected
        assert hint["upstream_provider"] == "Nvidia"

    def test_the_upstream_message_is_bounded(self) -> None:
        raw = json.dumps({"error": {"message": "x" * 5000}})

        hint = _upstream_provider_hint(
            _api_error(_or_error({"raw": raw, "provider_name": "Nvidia"}))
        )

        assert 0 < len(hint["upstream_message"]) <= 1000
