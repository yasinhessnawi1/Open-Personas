"""R9-336: the image backends' ``openai`` SDK clients never retry on their own.

:mod:`persona.imagegen.multi_model_image` documents the same D-20-10 contract
as the chat chain: the wrapper is the sole retry decider and every concrete
backend builds its SDK client with ``max_retries=0``. The SDK default (2) would
turn one image request into up to three HTTP attempts, each of which a provider
may bill.

Pins every image backend that builds an ``openai.AsyncOpenAI`` client, plus a
wire-level check that a retryable 503 reaches the transport exactly once (an
in-process ``httpx`` transport stands in for the network, so nothing leaves the
process).
"""

# ruff: noqa: SLF001 (the tests read the backend's private SDK client)

from __future__ import annotations

import httpx
import pytest
from persona.imagegen import ImageBackendConfig, ImageGenError
from persona.imagegen.nvidia_image import NvidiaImageBackend
from persona.imagegen.openai_image import OpenAIImageBackend
from persona.imagegen.openrouter_image import OpenRouterImageBackend
from pydantic import SecretStr


def _config(provider: str, model: str) -> ImageBackendConfig:
    return ImageBackendConfig(
        provider=provider,  # type: ignore[arg-type]
        model=model,
        api_key=SecretStr("test-key"),
        base_url="https://provider.invalid/v1",
    )


class _CountingTransport(httpx.AsyncBaseTransport):
    """Answers every request with a retryable 503 and counts the attempts.

    ``retry-after-ms: 1`` keeps a regression fast: the SDK honours it instead
    of its default backoff, so the test fails on the count, not on a timeout.
    """

    def __init__(self) -> None:
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(
            503,
            headers={"retry-after-ms": "1", "content-type": "application/json"},
            json={"error": {"message": "overloaded"}},
            request=request,
        )


class TestClientConstruction:
    def test_openai_image_client_has_sdk_retries_off(self) -> None:
        backend = OpenAIImageBackend(_config("openai", "gpt-image-1"))
        assert backend._client.max_retries == 0

    def test_openrouter_image_client_has_sdk_retries_off(self) -> None:
        backend = OpenRouterImageBackend(
            _config("openrouter", "google/gemini-2.5-flash-image-preview")
        )
        assert backend._client.max_retries == 0

    def test_nvidia_branch_b_client_has_sdk_retries_off(self) -> None:
        backend = NvidiaImageBackend(_config("nvidia", "nvidia/flux.2-klein-4b"))
        assert backend._openai_client is not None
        assert backend._openai_client.max_retries == 0


class TestOneHttpAttemptPerCall:
    @pytest.mark.asyncio
    async def test_openai_image_makes_one_attempt_on_a_retryable_503(self) -> None:
        backend = OpenAIImageBackend(_config("openai", "gpt-image-1"))
        transport = _CountingTransport()
        backend._client._client = httpx.AsyncClient(transport=transport)

        with pytest.raises(ImageGenError):
            await backend.generate("a lighthouse at dusk")

        assert transport.calls == 1
