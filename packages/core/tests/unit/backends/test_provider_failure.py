"""What a failed model call says about asking the same thing again later (R9-094)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from persona.backends.errors import (
    AllModelsFailedError,
    AuthenticationError,
    BackendTimeoutError,
    DegenerateCompletionError,
    EmptyCompletionError,
    ModelNotFoundError,
    ProviderError,
    RateLimitError,
)
from persona.backends.multi_model import MultiModelChatBackend, ProviderFailure, provider_failure
from persona.schema.conversation import ConversationMessage


def _error(status: int | None, message: str = "", upstream: str = "") -> ProviderError:
    context = {} if status is None else {"status_code": str(status)}
    if upstream:
        context |= {"upstream_provider": "Novita", "upstream_message": upstream}
    return ProviderError(message, context=context)


@pytest.mark.parametrize(
    "error",
    [
        BackendTimeoutError("no connection"),
        RateLimitError("429"),
        AuthenticationError("the key was revoked"),
        ModelNotFoundError("gone"),
        _error(402),
        _error(500),
        _error(503),
        _error(520),
        _error(400, upstream="DEGRADED function cannot be invoked"),
        _error(400, "model_decommissioned"),
        _error(None, "Service temporarily overloaded"),
    ],
    ids=repr,
)
def test_no_provider_was_there(error: Exception) -> None:
    assert provider_failure(error) is ProviderFailure.OUTAGE


@pytest.mark.parametrize(
    "error",
    [
        EmptyCompletionError("nothing"),
        DegenerateCompletionError("the the the"),
        _error(400, "This request was flagged by the content filter"),
        _error(400, "maximum context length is 8192 tokens, please try again"),
        _error(400, upstream="Output blocked by content policy"),
        _error(413),
        _error(422),
        ProviderError("no", context={"reason": "content_policy_violation"}),
    ],
    ids=repr,
)
def test_the_request_gets_no_usable_reply(error: Exception) -> None:
    assert provider_failure(error) is ProviderFailure.REFUSED


@pytest.mark.parametrize(
    "error",
    [
        _error(None, "something broke"),
        _error(400, "Bad Request"),
        # The words can be the person's own, sent back.
        _error(400, "Bad Request: my internet is temporarily down"),
        _error(400, upstream="Provider returned error"),
        ValueError("not from a provider"),
    ],
    ids=repr,
)
def test_it_cannot_be_told(error: Exception) -> None:
    assert provider_failure(error) is ProviderFailure.UNKNOWN


class _Member:
    supports_native_tools = False
    supports_vision = False
    provider_name = "p"
    model_name = "m"

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def chat(self, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise self._error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("errors", "told"),
    [
        ([AuthenticationError("a"), ModelNotFoundError("b")], ProviderFailure.OUTAGE),
        ([DegenerateCompletionError("a")] * 2, ProviderFailure.REFUSED),
        ([AuthenticationError("a"), DegenerateCompletionError("b")], ProviderFailure.UNKNOWN),
    ],
)
async def test_a_chain_that_gave_up_says_what_its_models_did(
    errors: list[Exception], told: ProviderFailure
) -> None:
    chain = MultiModelChatBackend([_Member(e) for e in errors], max_retries_per_backend=0)  # type: ignore[misc]
    message = ConversationMessage(role="user", content="hi", created_at=datetime.now(UTC))
    with pytest.raises(AllModelsFailedError) as failed:
        await chain.chat([message])
    assert provider_failure(failed.value) is told
