"""R9-336: a tier with one model still retries, through our chain, not the SDK.

With the provider SDKs' own retries off (D-20-10), a tier served by a lone backend
would have no retry at all. Every way the registry can end up with one backend
now puts it behind a one-member :class:`MultiModelChatBackend`:

* ``PERSONA_<TIER>_MODELS`` that resolves to one backend (D-20-17 length one);
* the legacy ``PERSONA_<TIER>_PROVIDER/MODEL/API_KEY`` triplet;
* the default single backend when no tier is configured;
* a free tier (``PERSONA_FREE_<TIER>_MODELS``) of one model.

Everything that reads the registry sees the tier as it did (no candidates for
the intelligent router, the same vision answer, the same primary), apart from
the retries (two, as the SDK gave) and the attempt history it records.

The wire tests answer from an in-process ``httpx`` transport: nothing leaves the
process.
"""

# ruff: noqa: SLF001 (the tests swap the member's private SDK transport)

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from persona.backends import vision_supported
from persona.backends.errors import AuthenticationError, ProviderError
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.schema.conversation import ConversationMessage
from persona_runtime.routing.model_selection import reorder_primary
from persona_runtime.tier import (
    TierRegistry,
    free_tier_registry_from_env,
    tier_registry_from_env,
)

if TYPE_CHECKING:
    from collections.abc import Callable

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
_BASE_URL = "https://provider.invalid/v1"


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


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for prefix in ("PERSONA_", "PERSONA_FREE_"):
        for tier in ("FRONTIER_", "MID_", "SMALL_"):
            for suffix in ("MODELS", "PROVIDER", "MODEL", "API_KEY", "BASE_URL"):
                monkeypatch.delenv(f"{prefix}{tier}{suffix}", raising=False)
    for provider in ("ANTHROPIC", "OPENAI", "DEEPSEEK", "GROQ", "TOGETHER", "NVIDIA"):
        monkeypatch.delenv(f"PERSONA_{provider}_API_KEY", raising=False)
        monkeypatch.delenv(f"PERSONA_{provider}_BASE_URL", raising=False)
    for default in ("PERSONA_PROVIDER", "PERSONA_MODEL", "PERSONA_API_KEY", "PERSONA_BASE_URL"):
        monkeypatch.delenv(default, raising=False)


def _models_of_one(monkeypatch: pytest.MonkeyPatch) -> TierRegistry:
    monkeypatch.setenv("PERSONA_MID_MODELS", "openai/gpt-4o")
    monkeypatch.setenv("PERSONA_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("PERSONA_OPENAI_BASE_URL", _BASE_URL)
    return tier_registry_from_env()


def _legacy_triplet(monkeypatch: pytest.MonkeyPatch) -> TierRegistry:
    monkeypatch.setenv("PERSONA_MID_PROVIDER", "openai")
    monkeypatch.setenv("PERSONA_MID_MODEL", "gpt-4o")
    monkeypatch.setenv("PERSONA_MID_API_KEY", "test-key")
    monkeypatch.setenv("PERSONA_MID_BASE_URL", _BASE_URL)
    return tier_registry_from_env()


def _default_single(monkeypatch: pytest.MonkeyPatch) -> TierRegistry:
    monkeypatch.setenv("PERSONA_PROVIDER", "openai")
    monkeypatch.setenv("PERSONA_MODEL", "gpt-4o")
    monkeypatch.setenv("PERSONA_API_KEY", "test-key")
    monkeypatch.setenv("PERSONA_BASE_URL", _BASE_URL)
    return tier_registry_from_env()


def _free_of_one(monkeypatch: pytest.MonkeyPatch) -> TierRegistry:
    monkeypatch.setenv("PERSONA_FREE_MID_MODELS", "openai/gpt-4o")
    monkeypatch.setenv("PERSONA_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("PERSONA_OPENAI_BASE_URL", _BASE_URL)
    return free_tier_registry_from_env()


_PATHS: dict[str, Callable[[pytest.MonkeyPatch], TierRegistry]] = {
    "models_list_of_one": _models_of_one,
    "legacy_triplet": _legacy_triplet,
    "default_single": _default_single,
    "free_models_list_of_one": _free_of_one,
}


@pytest.fixture(params=sorted(_PATHS))
def registry(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> TierRegistry:
    _clear_env(monkeypatch)
    return _PATHS[request.param](monkeypatch)


def _wired(registry: TierRegistry, transport: _ScriptedTransport) -> MultiModelChatBackend:
    chain = registry.get("mid")
    assert isinstance(chain, MultiModelChatBackend)
    (member,) = chain.backends
    assert isinstance(member, OpenAICompatibleBackend)
    assert member._openai is not None
    member._openai._client = httpx.AsyncClient(transport=transport)
    return chain


class TestTheTierIsAOneMemberChain:
    def test_the_backend_is_a_one_member_chain_named_for_the_tier(
        self, registry: TierRegistry
    ) -> None:
        chain = registry.get("mid")
        assert isinstance(chain, MultiModelChatBackend)
        (member,) = chain.backends
        assert isinstance(member, OpenAICompatibleBackend)
        assert chain.tier_name == "mid"
        assert (chain.provider_name, chain.model_name) == ("openai", "gpt-4o")

    def test_the_same_instance_is_served_on_every_get(self, registry: TierRegistry) -> None:
        assert registry.get("mid") is registry.get("mid")

    def test_the_intelligent_router_still_sees_no_candidates(self, registry: TierRegistry) -> None:
        # One model is nothing to choose between: the router leaves slot 0 alone, as it
        # did for the bare backend.
        registry.get("mid")
        assert registry.candidate_models_for("mid") == ()

    def test_the_vision_answer_is_the_members(self, registry: TierRegistry) -> None:
        registry.get("mid")
        assert registry.supports_vision_for("mid") == vision_supported("openai", "gpt-4o")

    def test_promoting_the_only_model_changes_nothing(self, registry: TierRegistry) -> None:
        chain = registry.get("mid")
        assert reorder_primary(chain, "openai/gpt-4o") is chain


class TestOneRetryThroughTheChain:
    @pytest.mark.asyncio
    async def test_a_transient_503_is_retried_once_and_both_tries_are_recorded(
        self, registry: TierRegistry
    ) -> None:
        transport = _ScriptedTransport(_OVERLOADED, _ANSWER)
        chain = _wired(registry, transport)

        response = await chain.chat([_user("hi")])

        assert response.content == "hello there"
        assert transport.calls == 2
        assert response.served is not None
        assert (response.served.provider, response.served.model) == ("openai", "gpt-4o")
        first, second = response.served.attempts
        assert first.status_code == 503
        assert first.error_class is not None
        assert second.error_class is None
        assert second.retry is True

    @pytest.mark.asyncio
    async def test_a_persistent_503_fails_after_the_budget_with_the_members_own_error(
        self, registry: TierRegistry
    ) -> None:
        transport = _ScriptedTransport(_OVERLOADED)
        chain = _wired(registry, transport)

        with pytest.raises(ProviderError) as caught:
            await chain.chat([_user("hi")])

        assert transport.calls == 3  # a chain of one tries three times
        assert caught.value.context.get("status_code") == "503"

    @pytest.mark.asyncio
    async def test_a_permanent_error_is_not_retried(self, registry: TierRegistry) -> None:
        transport = _ScriptedTransport(_UNAUTHORIZED, _ANSWER)
        chain = _wired(registry, transport)

        with pytest.raises(AuthenticationError):
            await chain.chat([_user("hi")])

        assert transport.calls == 1
