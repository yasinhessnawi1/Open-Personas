"""R9-336: the chat backend's provider SDK clients never retry on their own.

D-20-10 makes :class:`persona.backends.multi_model.MultiModelChatBackend` the
SOLE retry decider, so every ``openai`` / ``anthropic`` SDK client a chat
backend builds must carry ``max_retries=0``. The SDK default (2) would turn one
member call into up to three HTTP attempts: the chain's budget is no longer
enforced verbatim, a billed attempt that then fails is never seen by the chain
or the meter, and latency on a failing provider grows.

Two pins:

* the constructed client's ``max_retries`` is exactly 0, for the Anthropic path
  and for every provider served by the ``openai`` SDK;
* on the wire, a retryable 503 reaches the transport exactly once (an
  in-process ``httpx`` transport stands in for the network, so nothing leaves the
  process).
"""

# ruff: noqa: SLF001 (the tests read the backend's private SDK client)

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from persona.backends.config import BackendConfig
from persona.backends.errors import ProviderError
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.schema.conversation import ConversationMessage
from pydantic import SecretStr

# Every provider OpenAICompatibleBackend serves through the ``openai`` SDK.
_OPENAI_SDK_PROVIDERS = (
    "openai",
    "deepseek",
    "groq",
    "together",
    "nvidia",
    "openrouter",
    "cloudflare",
)


def _config(provider: str) -> BackendConfig:
    return BackendConfig(
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
        api_key=SecretStr("test-key"),
        base_url="https://provider.invalid/v1",
    )


def _user(text: str) -> ConversationMessage:
    return ConversationMessage(role="user", content=text, created_at=datetime.now(UTC))


class _CountingTransport(httpx.AsyncBaseTransport):
    """Answers every request with a retryable 503 and counts the attempts.

    ``retry-after-ms: 1`` keeps a regression (SDK retries back on) fast: the
    SDK honours it instead of its default half-second backoff, so the test
    fails on the attempt count rather than timing out.
    """

    def __init__(self) -> None:
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(
            503,
            headers={"retry-after-ms": "1", "content-type": "application/json"},
            json={"error": {"type": "overloaded_error", "message": "overloaded"}},
            request=request,
        )


class TestClientConstruction:
    def test_anthropic_client_has_sdk_retries_off(self) -> None:
        backend = OpenAICompatibleBackend(_config("anthropic"))
        assert backend._anthropic is not None
        assert backend._anthropic.max_retries == 0

    @pytest.mark.parametrize("provider", _OPENAI_SDK_PROVIDERS)
    def test_openai_sdk_client_has_sdk_retries_off(self, provider: str) -> None:
        backend = OpenAICompatibleBackend(_config(provider))
        assert backend._openai is not None
        assert backend._openai.max_retries == 0


class TestOneHttpAttemptPerCall:
    @pytest.mark.asyncio
    async def test_openai_path_makes_one_attempt_on_a_retryable_503(self) -> None:
        backend = OpenAICompatibleBackend(_config("openai"))
        assert backend._openai is not None
        transport = _CountingTransport()
        backend._openai._client = httpx.AsyncClient(transport=transport)

        with pytest.raises(ProviderError):
            await backend.chat([_user("hi")])

        assert transport.calls == 1

    @pytest.mark.asyncio
    async def test_anthropic_path_makes_one_attempt_on_a_retryable_503(self) -> None:
        backend = OpenAICompatibleBackend(_config("anthropic"))
        assert backend._anthropic is not None
        transport = _CountingTransport()
        backend._anthropic._client = httpx.AsyncClient(transport=transport)

        with pytest.raises(ProviderError):
            await backend.chat([_user("hi")])

        assert transport.calls == 1
