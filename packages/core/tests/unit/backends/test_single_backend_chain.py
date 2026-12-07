"""R9-336: a lone chat backend still retries, through our chain, not the SDK.

The SDK clients carry ``max_retries=0`` (D-20-10), so a backend used on its own
would have no retry at all. :func:`single_backend_chain` puts it behind a
one-member :class:`MultiModelChatBackend`, which retries it (twice, as the SDK
did) and records every try in the call's attempt history, while a
failure still raises the member's own error, exactly as the bare backend did.

The wire tests answer from an in-process ``httpx`` transport: nothing leaves the
process.
"""

# ruff: noqa: SLF001 (the tests swap the member's private SDK transport)

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from persona.backends.config import BackendConfig
from persona.backends.errors import AuthenticationError, ProviderError
from persona.backends.multi_model import MultiModelChatBackend, single_backend_chain
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.schema.conversation import ConversationMessage
from pydantic import SecretStr

_OVERLOADED: tuple[int, dict[str, Any]] = (
    503,
    {"error": {"type": "server_error", "message": "overloaded"}},
)
_UNAUTHORIZED: tuple[int, dict[str, Any]] = (
    401,
    {"error": {"type": "invalid_request_error", "message": "bad key"}},
)
_ANSWER: tuple[int, dict[str, Any]] = (
    200,
    {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello there"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    },
)


class _ScriptedTransport(httpx.AsyncBaseTransport):
    """Answers with the scripted responses in order (the last one repeats); counts tries."""

    def __init__(self, *script: tuple[int, dict[str, Any]]) -> None:
        self._script = list(script)
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        status, body = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        return httpx.Response(status, json=body, request=request)


def _user(text: str) -> ConversationMessage:
    return ConversationMessage(role="user", content=text, created_at=datetime.now(UTC))


def _openai_backend() -> OpenAICompatibleBackend:
    return OpenAICompatibleBackend(
        BackendConfig(
            provider="openai",
            model="gpt-4o",
            api_key=SecretStr("test-key"),
            base_url="https://provider.invalid/v1",
        )
    )


def _wire(chain: object, transport: _ScriptedTransport) -> None:
    """Point the chain's only member at ``transport``."""
    assert isinstance(chain, MultiModelChatBackend)
    (member,) = chain.backends
    assert isinstance(member, OpenAICompatibleBackend)
    assert member._openai is not None
    member._openai._client = httpx.AsyncClient(transport=transport)


class _LocalBackend:
    """A local-provider stand-in (ollama / HF local): not a billed provider call."""

    def __init__(self, provider: str) -> None:
        self.provider_name = provider
        self.model_name = "m"
        self.supports_native_tools = False
        self.supports_vision = False


class TestWrapping:
    def test_a_lone_provider_backend_is_put_behind_a_one_member_chain(self) -> None:
        backend = _openai_backend()
        chain = single_backend_chain(backend, tier_name="mid")
        assert isinstance(chain, MultiModelChatBackend)
        assert chain.backends == [backend]
        assert chain.tier_name == "mid"
        # The chain answers for the member exactly as the member did.
        assert chain.provider_name == backend.provider_name
        assert chain.model_name == backend.model_name
        assert chain.supports_native_tools == backend.supports_native_tools
        assert chain.supports_vision == backend.supports_vision

    def test_a_chain_is_never_wrapped_in_a_second_chain(self) -> None:
        chain = MultiModelChatBackend([_openai_backend(), _openai_backend()])
        assert single_backend_chain(chain) is chain

    @pytest.mark.parametrize("provider", ["ollama", "local"])
    def test_a_local_backend_stays_bare(self, provider: str) -> None:
        local = _LocalBackend(provider)
        assert single_backend_chain(local) is local  # type: ignore[arg-type]


class TestOneRetryThroughTheChain:
    @pytest.mark.asyncio
    async def test_a_transient_503_is_retried_once_and_both_tries_are_recorded(self) -> None:
        chain = single_backend_chain(_openai_backend())
        transport = _ScriptedTransport(_OVERLOADED, _ANSWER)
        _wire(chain, transport)

        response = await chain.chat([_user("hi")])

        assert response.content == "hello there"
        assert transport.calls == 2
        assert response.served is not None
        first, second = response.served.attempts
        assert first.error_class is not None
        assert first.status_code == 503
        assert first.retry is False
        assert second.error_class is None
        assert second.retry is True

    @pytest.mark.asyncio
    async def test_a_persistent_503_on_the_stream_fails_after_three_tries(self) -> None:
        chain = single_backend_chain(_openai_backend())
        transport = _ScriptedTransport(_OVERLOADED, _OVERLOADED)
        _wire(chain, transport)

        with pytest.raises(ProviderError) as caught:
            async for _ in chain.chat_stream([_user("hi")]):
                pass

        assert transport.calls == 3  # a chain of one tries three times
        assert caught.value.context.get("status_code") == "503"

    @pytest.mark.asyncio
    async def test_a_persistent_503_fails_after_the_budget_with_the_members_own_error(
        self,
    ) -> None:
        chain = single_backend_chain(_openai_backend())
        transport = _ScriptedTransport(_OVERLOADED)
        _wire(chain, transport)

        with pytest.raises(ProviderError) as caught:
            await chain.chat([_user("hi")])

        assert transport.calls == 3  # a chain of one tries three times
        # The bare backend's error, not the chain's AllModelsFailedError: callers that
        # handle a provider failure (the CLI, the API's error handlers) see what they saw.
        assert caught.value.context.get("status_code") == "503"

    @pytest.mark.asyncio
    async def test_a_permanent_error_is_not_retried(self) -> None:
        chain = single_backend_chain(_openai_backend())
        transport = _ScriptedTransport(_UNAUTHORIZED, _ANSWER)
        _wire(chain, transport)

        with pytest.raises(AuthenticationError):
            await chain.chat([_user("hi")])

        assert transport.calls == 1


class TestChatCli:
    @pytest.mark.asyncio
    async def test_the_cli_backend_retries_through_the_chain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from persona.cli import chat_cmd

        monkeypatch.setenv("PERSONA_PROVIDER", "openai")
        monkeypatch.setenv("PERSONA_MODEL", "gpt-4o")
        monkeypatch.setenv("PERSONA_API_KEY", "test-key")
        monkeypatch.setenv("PERSONA_BASE_URL", "https://provider.invalid/v1")

        backend = chat_cmd._build_backend()
        transport = _ScriptedTransport(_OVERLOADED, _ANSWER)
        _wire(backend, transport)

        response = await backend.chat([_user("hi")])

        assert response.content == "hello there"
        assert transport.calls == 2
        assert response.served is not None
        assert len(response.served.attempts) == 2
