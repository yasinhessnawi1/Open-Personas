"""R9-336: the PERSONA_AUTHORING_MODEL override retries through our chain, not the SDK.

The override builds its own backend outside the tier registry. With the provider
SDK's retries off (D-20-10) it would have no retry at all, so it now sits behind a
one-member :class:`MultiModelChatBackend`: up to two retries on a transient failure,
every try in the call's attempt history (so the meter sees a failed try), and a
failure still raises the member's own error, as the bare backend did.

The wire tests answer from an in-process ``httpx`` transport: nothing leaves the
process.
"""

# ruff: noqa: SLF001 (the tests swap the member's private SDK transport)

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from persona.backends.errors import AuthenticationError, ProviderError
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.schema.conversation import ConversationMessage
from persona_api.routes.personas import _build_authoring_override_backend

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
                "message": {"role": "assistant", "content": "a drafted persona"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6},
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


def _override(monkeypatch: pytest.MonkeyPatch, transport: _ScriptedTransport) -> object:
    monkeypatch.setenv("PERSONA_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("PERSONA_OPENAI_BASE_URL", "https://provider.invalid/v1")
    backend = _build_authoring_override_backend("openai/gpt-4o")
    assert isinstance(backend, MultiModelChatBackend)
    (member,) = backend.backends
    assert isinstance(member, OpenAICompatibleBackend)
    assert member._openai is not None
    member._openai._client = httpx.AsyncClient(transport=transport)
    return backend


def test_the_override_is_a_one_member_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _override(monkeypatch, _ScriptedTransport(_ANSWER))
    assert isinstance(backend, MultiModelChatBackend)
    assert (backend.provider_name, backend.model_name) == ("openai", "gpt-4o")


@pytest.mark.asyncio
async def test_a_transient_503_is_retried_once_and_both_tries_are_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _ScriptedTransport(_OVERLOADED, _ANSWER)
    backend = _override(monkeypatch, transport)
    assert isinstance(backend, MultiModelChatBackend)

    response = await backend.chat([_user("draft a persona")])

    assert response.content == "a drafted persona"
    assert transport.calls == 2
    assert response.served is not None
    first, second = response.served.attempts
    assert first.status_code == 503
    assert second.error_class is None


@pytest.mark.asyncio
async def test_a_persistent_503_fails_after_the_budget_with_the_members_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _ScriptedTransport(_OVERLOADED)
    backend = _override(monkeypatch, transport)
    assert isinstance(backend, MultiModelChatBackend)

    with pytest.raises(ProviderError):
        await backend.chat([_user("draft a persona")])

    assert transport.calls == 3  # a chain of one tries three times


@pytest.mark.asyncio
async def test_a_permanent_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _ScriptedTransport(_UNAUTHORIZED, _ANSWER)
    backend = _override(monkeypatch, transport)
    assert isinstance(backend, MultiModelChatBackend)

    # Still the backend's own AuthenticationError, which the API maps to a 401.
    with pytest.raises(AuthenticationError):
        await backend.chat([_user("draft a persona")])

    assert transport.calls == 1
