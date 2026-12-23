"""GPT Image models go to OpenRouter's Image API, always at medium quality.

The real ``openai`` client runs against an in-process transport, so the request on the wire
and the parsing of the reply are both real. The reply has the shape OpenRouter sent on
2026-12-23 for ``openai/gpt-image-2`` (its ``usage`` is OpenRouter's, not OpenAI's).
"""

# ruff: noqa: ANN401, SLF001 (JSON bodies are Any; the client's transport is private)

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import openai
import pytest
from persona.imagegen import (
    ContentRejectedError,
    ImageBackendConfig,
    ImageGenOptions,
    ImageProviderError,
)
from persona.imagegen.multi_model_image import MultiModelImageBackend
from persona.imagegen.openrouter_image import OpenRouterImageBackend
from pydantic import SecretStr

_REPLY: dict[str, Any] = {
    "created": 1798063200,
    "data": [{"b64_json": base64.b64encode(b"picture").decode(), "media_type": "image/png"}],
    "usage": {
        "prompt_tokens": 21,
        "completion_tokens": 1756,
        "total_tokens": 1777,
        "cost": 0.052785,
    },
}


class _Wire:
    """Answers every request with one reply and keeps what was sent."""

    def __init__(self, reply: dict[str, Any], status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self._reply = reply
        self._status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self._status, json=self._reply)

    @property
    def body(self) -> dict[str, Any]:
        return dict(json.loads(self.requests[-1].content))


def _backend(wire: _Wire, *, model: str = "openai/gpt-image-2") -> OpenRouterImageBackend:
    backend = OpenRouterImageBackend(
        ImageBackendConfig(provider="openrouter", model=model, api_key=SecretStr("test"))
    )
    backend._client = openai.AsyncOpenAI(
        api_key="test",
        base_url=backend._base_url,
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(wire)),
    )
    return backend


@pytest.mark.asyncio
async def test_the_picture_and_its_real_cost_come_back() -> None:
    wire = _Wire(_REPLY)

    result = await _backend(wire).generate("a boat")

    assert wire.requests[-1].url.path == "/api/v1/images/generations"
    assert result.images[0].image_bytes == b"picture"
    assert result.images[0].media_type == "image/png"
    assert result.cost_usd == pytest.approx(0.052785)
    assert (result.prompt_tokens, result.completion_tokens) == (21, 1756)


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["standard", "high"])
async def test_the_quality_is_medium_whatever_the_model_asked_for(asked: Any) -> None:
    """High costs about four times as much, and the chat model fills in the option."""
    wire = _Wire(_REPLY)

    await _backend(wire).generate("a boat", options=ImageGenOptions(quality=asked))

    assert wire.body["quality"] == "medium"
    assert wire.body["n"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "ratio"), [("1024x1024", "1:1"), ("1024x1792", "9:16"), ("1792x1024", "16:9")]
)
async def test_the_shape_is_sent_as_an_aspect_ratio(size: Any, ratio: str) -> None:
    wire = _Wire(_REPLY)

    await _backend(wire).generate("a boat", options=ImageGenOptions(size=size))

    assert wire.body["aspect_ratio"] == ratio


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "sent"), [("true", {"data_collection": "deny"}), ("false", None)]
)
async def test_the_paid_data_policy_reaches_this_route(
    monkeypatch: pytest.MonkeyPatch, policy: str, sent: dict[str, str] | None
) -> None:
    monkeypatch.setenv("PERSONA_OPENROUTER_PAID_DENY_DATA_COLLECTION", policy)
    wire = _Wire(_REPLY)

    await _backend(wire).generate("a boat")

    assert wire.body.get("provider") == sent


@pytest.mark.asyncio
async def test_another_model_stays_on_the_chat_route() -> None:
    wire = _Wire(
        {"id": "x", "object": "chat.completion", "created": 1, "model": "m", "choices": []}
    )

    with pytest.raises(ImageProviderError):
        await _backend(wire, model="google/gemini-2.5-flash-image").generate("a boat")

    assert wire.requests[-1].url.path == "/api/v1/chat/completions"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        {"code": 400, "message": "Your request was rejected by the safety system."},
        {"code": "moderation_blocked", "message": "Refused."},
    ],
)
async def test_a_refusal_is_a_refusal_and_not_a_failure(error: dict[str, Any]) -> None:
    """A failure would move the same prompt on to the backup model."""
    with pytest.raises(ContentRejectedError):
        await _backend(_Wire({"error": error}, status=400)).generate("a boat")


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [[], [{"media_type": "image/png"}]])
async def test_a_reply_without_a_picture_can_be_tried_again(data: list[Any]) -> None:
    with pytest.raises(ImageProviderError) as caught:
        await _backend(_Wire({**_REPLY, "data": data})).generate("a boat")

    assert caught.value.context["reason"] == "transient"


_NEUTRAL = "Provider returned error"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openai/gpt-image-2", "google/gemini-2.5-flash-image"])
@pytest.mark.parametrize("status", [403, 200])
@pytest.mark.parametrize(
    "extra",
    [
        {"metadata": {"error_type": "content_policy_violation"}},
        {"metadata": {"error_type": "refusal"}},
        {"error_type": "refusal"},
        {"metadata": {"reasons": ["violence"], "flagged_input": "a boat"}},
    ],
)
async def test_openrouters_own_refusal_type_is_read_and_the_backup_is_not_asked(
    model: str, status: int, extra: dict[str, Any]
) -> None:
    """The message says nothing here; only the documented fields do. OpenRouter also sends
    an error inside a 200."""
    wire = _Wire({"error": {"code": 403, "message": _NEUTRAL, **extra}}, status=status)
    backup = _Wire(_REPLY)
    chain = MultiModelImageBackend(backends=[_backend(wire, model=model), _backend(backup)])

    with pytest.raises(ContentRejectedError):
        await chain.generate("a boat")

    assert len(wire.requests) == 1
    assert backup.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [402, 403, 503])
async def test_an_ordinary_error_does_ask_the_backup(status: int) -> None:
    """Out of credit, a key limit or an outage is not a refusal."""
    wire = _Wire({"error": {"code": status, "message": _NEUTRAL}}, status=status)
    chain = MultiModelImageBackend(
        backends=[_backend(wire), _backend(_Wire(_REPLY))], max_retries_per_backend=0
    )

    result = await chain.generate("a boat")

    assert result.images[0].image_bytes == b"picture"


@pytest.mark.asyncio
async def test_the_media_type_is_the_one_that_came_back() -> None:
    entry = {**_REPLY["data"][0], "media_type": "image/webp"}
    wire = _Wire({**_REPLY, "data": [entry]})

    result = await _backend(wire).generate("a boat")

    assert result.images[0].media_type == "image/webp"
    assert wire.body["output_format"] == "png"
