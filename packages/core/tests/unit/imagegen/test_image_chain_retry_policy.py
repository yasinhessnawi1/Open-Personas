"""R9-336 review: a lone image backend gets the retries the SDK used to give it.

A chain of one (``PERSONA_IMAGEGEN_MODELS`` with one entry, the legacy triplet) has no
other model to fall back to, so it retries the same model twice with a growing wait,
and waits out a Retry-After of up to 10 s instead of failing at once. A chain of two
or more keeps D-20-10's single retry.

The wire tests answer from an in-process ``httpx`` transport and record the chain's
sleeps instead of waiting: nothing leaves the process and nothing really sleeps.
"""

# ruff: noqa: SLF001 (the tests swap the member's private SDK transport)

from __future__ import annotations

from typing import Any

import httpx
import pytest
from persona.imagegen import ImageBackendConfig, ImageProviderError
from persona.imagegen.multi_model_image import MultiModelImageBackend, single_image_chain
from persona.imagegen.openai_image import OpenAIImageBackend
from pydantic import SecretStr

_Reply = tuple[int, dict[str, str], dict[str, Any]]

_ERROR_BODY: dict[str, Any] = {"error": {"message": "overloaded"}}
_IMAGE: _Reply = (
    200,
    {},
    {"created": 0, "data": [{"b64_json": "aGVsbG8=", "revised_prompt": "a lighthouse"}]},
)


def _fail(status: int, **headers: str) -> _Reply:
    return (status, headers, _ERROR_BODY)


class _ScriptedTransport(httpx.AsyncBaseTransport):
    """Answers with the scripted replies in order (the last one repeats); counts tries."""

    def __init__(self, *script: _Reply) -> None:
        self._script = list(script)
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        status, headers, body = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        return httpx.Response(status, headers=headers, json=body, request=request)


def _member(transport: _ScriptedTransport) -> OpenAIImageBackend:
    backend = OpenAIImageBackend(
        ImageBackendConfig(
            provider="openai",
            model="gpt-image-1",
            api_key=SecretStr("test-key"),
            base_url="https://provider.invalid/v1",
        )
    )
    backend._client._client = httpx.AsyncClient(transport=transport)
    return backend


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the chain's retry waits instead of sleeping them; fix the jitter at zero."""
    recorded: list[float] = []

    async def _record(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr("persona.imagegen.multi_model_image.asyncio.sleep", _record)
    monkeypatch.setattr("persona.imagegen.multi_model_image.random.uniform", lambda _a, _b: 0.0)
    return recorded


@pytest.mark.asyncio
async def test_a_503_twice_then_an_image_takes_three_tries(sleeps: list[float]) -> None:
    transport = _ScriptedTransport(_fail(503), _fail(503), _IMAGE)
    chain = single_image_chain(_member(transport))

    result = await chain.generate("a lighthouse at dusk")

    assert len(result.images) == 1
    assert transport.calls == 3
    assert sleeps == [pytest.approx(0.2), pytest.approx(0.4)]  # the wait grows


@pytest.mark.asyncio
async def test_a_429_asking_for_5s_is_waited_out_then_succeeds(sleeps: list[float]) -> None:
    transport = _ScriptedTransport(_fail(429, **{"retry-after": "5"}), _IMAGE)
    chain = single_image_chain(_member(transport))

    result = await chain.generate("a lighthouse at dusk")

    assert len(result.images) == 1
    assert transport.calls == 2
    assert sleeps == [pytest.approx(5.0)]


@pytest.mark.asyncio
async def test_a_429_asking_for_30s_fails_at_once(sleeps: list[float]) -> None:
    transport = _ScriptedTransport(_fail(429, **{"retry-after": "30"}), _IMAGE)
    chain = single_image_chain(_member(transport))

    with pytest.raises(ImageProviderError):
        await chain.generate("a lighthouse at dusk")

    assert transport.calls == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_a_member_of_a_longer_chain_is_retried_once(sleeps: list[float]) -> None:
    primary_wire = _ScriptedTransport(_fail(503))
    second_wire = _ScriptedTransport(_IMAGE)
    chain = MultiModelImageBackend([_member(primary_wire), _member(second_wire)])

    await chain.generate("a lighthouse at dusk")

    assert primary_wire.calls == 2
    assert second_wire.calls == 1
    assert sleeps == [pytest.approx(0.2)]
