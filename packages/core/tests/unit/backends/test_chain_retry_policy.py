"""R9-336 review: what the chain retries now that the provider SDKs do not.

With ``max_retries=0`` on every SDK client the model chain is the only retry layer,
so it has to cover what the SDKs used to:

* a 408 request timeout is transient (the SDKs retried it; OpenRouter documents it),
  on a chain of one and as a reason to walk a longer chain;
* the provider's ``x-should-retry`` header can only make the chain more careful:
  ``false`` always stops a same-model retry, and ``true`` never overrides a bad key, a
  quota or long rate limit, or a bad request (how a content filter refusal arrives);
* a chain of one (a lone backend) gets two same-model retries with a growing wait and
  waits out a Retry-After of up to 10 s (plus at most 10% or 1 s of jitter), where a
  chain of two or more keeps D-20-10's single retry and 2 s cutoff;
* a chain of one logs a failure as having no fallback, without the provider's body.

The wire tests answer from an in-process ``httpx`` transport and record the chain's
sleeps instead of waiting: nothing leaves the process and nothing really sleeps.
"""

# ruff: noqa: SLF001, ARG002 (the tests swap the members' private SDK transports, and take
#   the ``sleeps`` fixture for its no-real-wait side effect)

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from loguru import logger as _loguru_logger
from persona.backends.config import BackendConfig
from persona.backends.errors import AuthenticationError, ProviderError, RateLimitError
from persona.backends.multi_model import MultiModelChatBackend, single_backend_chain
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.schema.conversation import ConversationMessage
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import Iterator

_Reply = tuple[int, dict[str, str], dict[str, Any]]

_ERROR_BODY: dict[str, Any] = {"error": {"type": "server_error", "message": "secret-body-text"}}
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


def _fail(status: int, **headers: str) -> _Reply:
    return (status, headers, _ERROR_BODY)


def _fail_coded(status: int, code: str, **headers: str) -> _Reply:
    """A failure whose body carries a provider error ``code`` (OpenAI's shape)."""
    return (status, headers, {"error": {"type": code, "code": code, "message": "secret-body-text"}})


_RETRY_TRUE = {"x-should-retry": "true"}


class _ScriptedTransport(httpx.AsyncBaseTransport):
    """Answers with the scripted replies in order (the last one repeats); counts tries."""

    def __init__(self, *script: _Reply) -> None:
        self._script = list(script)
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        status, headers, body = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        return httpx.Response(status, headers=headers, json=body, request=request)


def _user(text: str) -> ConversationMessage:
    return ConversationMessage(role="user", content=text, created_at=datetime.now(UTC))


def _member(transport: _ScriptedTransport, *, model: str = "gpt-4o") -> OpenAICompatibleBackend:
    backend = OpenAICompatibleBackend(
        BackendConfig(
            provider="openrouter",
            model=model,
            api_key=SecretStr("test-key"),
            base_url="https://provider.invalid/v1",
        )
    )
    assert backend._openai is not None
    backend._openai._client = httpx.AsyncClient(transport=transport)
    return backend


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the chain's retry waits instead of sleeping them; fix the jitter at zero."""
    recorded: list[float] = []

    async def _record(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr("persona.backends.multi_model.asyncio.sleep", _record)
    # random() == 0.5 puts the symmetric ±50% jitter at exactly zero.
    monkeypatch.setattr("persona.backends.multi_model.random.random", lambda: 0.5)
    return recorded


@pytest.fixture
def warnings_logged() -> Iterator[list[str]]:
    """Every WARNING's text AND its structured fields (where a body would ride)."""
    captured: list[str] = []
    sink_id = _loguru_logger.add(
        lambda msg: captured.append(f"{msg} {msg.record['extra']!r}"), level="WARNING"
    )
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


class TestRequestTimeout408:
    @pytest.mark.asyncio
    async def test_a_408_then_success_on_a_chain_of_one(self, sleeps: list[float]) -> None:
        transport = _ScriptedTransport(_fail(408), _ANSWER)
        chain = single_backend_chain(_member(transport))

        response = await chain.chat([_user("hi")])

        assert response.content == "hello there"
        assert transport.calls == 2

    @pytest.mark.asyncio
    async def test_a_408_on_the_primary_walks_to_the_second_model(
        self, sleeps: list[float]
    ) -> None:
        primary_wire = _ScriptedTransport(_fail(408))
        second_wire = _ScriptedTransport(_ANSWER)
        chain = MultiModelChatBackend(
            [_member(primary_wire, model="a/free"), _member(second_wire, model="b/free")],
            tier_name="frontier",
        )

        response = await chain.chat([_user("hi")])

        assert response.served is not None
        assert response.served.model == "b/free"
        assert primary_wire.calls == 2  # D-20-10: one same-model retry, then the walk
        assert second_wire.calls == 1


class TestShouldRetryHeader:
    @pytest.mark.asyncio
    async def test_x_should_retry_true_on_a_503_still_retries(self, sleeps: list[float]) -> None:
        transport = _ScriptedTransport(_fail(503, **_RETRY_TRUE), _ANSWER)
        chain = single_backend_chain(_member(transport))

        response = await chain.chat([_user("hi")])

        assert response.content == "hello there"
        assert transport.calls == 2

    @pytest.mark.asyncio
    async def test_x_should_retry_true_does_not_change_a_400(self, sleeps: list[float]) -> None:
        # A bad request surfaces: the header may not turn it into a retry or a fallback.
        transport = _ScriptedTransport(_fail(400, **_RETRY_TRUE), _ANSWER)
        chain = single_backend_chain(_member(transport))

        with pytest.raises(ProviderError):
            await chain.chat([_user("hi")])

        assert transport.calls == 1

    @pytest.mark.asyncio
    async def test_x_should_retry_true_does_not_retry_a_bad_key(self, sleeps: list[float]) -> None:
        transport = _ScriptedTransport(_fail(401, **_RETRY_TRUE), _ANSWER)
        chain = single_backend_chain(_member(transport))

        with pytest.raises(AuthenticationError):
            await chain.chat([_user("hi")])

        assert transport.calls == 1

    @pytest.mark.asyncio
    async def test_a_content_filter_400_with_true_never_reaches_the_next_model(
        self, sleeps: list[float]
    ) -> None:
        primary_wire = _ScriptedTransport(_fail_coded(400, "content_filter", **_RETRY_TRUE))
        second_wire = _ScriptedTransport(_ANSWER)
        chain = MultiModelChatBackend(
            [_member(primary_wire, model="a"), _member(second_wire, model="b")]
        )

        with pytest.raises(ProviderError):
            await chain.chat([_user("hi")])

        assert primary_wire.calls == 1
        assert second_wire.calls == 0

    @pytest.mark.asyncio
    async def test_x_should_retry_true_does_not_override_a_long_retry_after(
        self, sleeps: list[float]
    ) -> None:
        transport = _ScriptedTransport(_fail(429, **{**_RETRY_TRUE, "retry-after": "30"}), _ANSWER)
        chain = single_backend_chain(_member(transport))

        with pytest.raises(RateLimitError):
            await chain.chat([_user("hi")])

        assert transport.calls == 1
        assert sleeps == []

    @pytest.mark.asyncio
    async def test_an_exhausted_quota_is_not_retried_even_with_true(
        self, sleeps: list[float]
    ) -> None:
        transport = _ScriptedTransport(
            _fail_coded(429, "insufficient_quota", **_RETRY_TRUE), _ANSWER
        )
        chain = single_backend_chain(_member(transport))

        with pytest.raises(RateLimitError) as caught:
            await chain.chat([_user("hi")])

        assert transport.calls == 1
        assert caught.value.context.get("reason") == "insufficient_quota"

    @pytest.mark.asyncio
    async def test_x_should_retry_false_on_a_503_does_not_retry(self, sleeps: list[float]) -> None:
        transport = _ScriptedTransport(_fail(503, **{"x-should-retry": "false"}), _ANSWER)
        chain = single_backend_chain(_member(transport))

        with pytest.raises(ProviderError):
            await chain.chat([_user("hi")])

        assert transport.calls == 1

    @pytest.mark.asyncio
    async def test_the_verdict_rides_the_error_context(self) -> None:
        transport = _ScriptedTransport(_fail(400, **_RETRY_TRUE))
        backend = _member(transport)

        with pytest.raises(ProviderError) as caught:
            await backend.chat([_user("hi")])

        assert caught.value.context.get("should_retry") == "true"
        assert caught.value.context.get("status_code") == "400"


class TestChainOfOneRetries:
    @pytest.mark.asyncio
    async def test_a_429_asking_for_5s_is_waited_out_then_succeeds(
        self, sleeps: list[float]
    ) -> None:
        transport = _ScriptedTransport(_fail(429, **{"retry-after": "5"}), _ANSWER)
        chain = single_backend_chain(_member(transport))

        response = await chain.chat([_user("hi")])

        assert response.content == "hello there"
        assert transport.calls == 2
        (waited,) = sleeps
        assert waited >= 5.0  # Retry-After is a floor, never shortened by jitter

    @pytest.mark.asyncio
    async def test_a_429_asking_for_30s_fails_at_once(self, sleeps: list[float]) -> None:
        transport = _ScriptedTransport(_fail(429, **{"retry-after": "30"}), _ANSWER)
        chain = single_backend_chain(_member(transport))

        with pytest.raises(RateLimitError):
            await chain.chat([_user("hi")])

        assert transport.calls == 1
        assert sleeps == []

    @pytest.mark.asyncio
    async def test_a_503_twice_then_success_takes_three_tries_all_recorded(
        self, sleeps: list[float]
    ) -> None:
        transport = _ScriptedTransport(_fail(503), _fail(503), _ANSWER)
        chain = single_backend_chain(_member(transport))

        response = await chain.chat([_user("hi")])

        assert response.content == "hello there"
        assert transport.calls == 3
        assert response.served is not None
        first, second, third = response.served.attempts
        assert (first.status_code, second.status_code) == (503, 503)
        assert (first.retry, second.retry, third.retry) == (False, True, True)
        assert third.error_class is None
        # The wait grows between tries: the D-20-10 baseline, then double.
        assert sleeps == [pytest.approx(0.2), pytest.approx(0.4)]

    @pytest.mark.asyncio
    async def test_a_waited_out_retry_after_adds_little_jitter(
        self, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The largest jitter the chain can draw: a hinted wait above the 2 s range may
        # grow by 10 % or 1 s at most, so two 10 s hints cost 22 s, never 30.
        monkeypatch.setattr("persona.backends.multi_model.random.random", lambda: 1.0)
        transport = _ScriptedTransport(
            _fail(429, **{"retry-after": "10"}),
            _fail(429, **{"retry-after": "5"}),
            _ANSWER,
        )
        chain = single_backend_chain(_member(transport))

        await chain.chat([_user("hi")])

        assert transport.calls == 3
        assert sleeps == [pytest.approx(11.0), pytest.approx(5.5)]

    @pytest.mark.asyncio
    async def test_a_503_three_times_fails_after_three_tries(self, sleeps: list[float]) -> None:
        transport = _ScriptedTransport(_fail(503))
        chain = single_backend_chain(_member(transport))

        with pytest.raises(ProviderError):
            await chain.chat([_user("hi")])

        assert transport.calls == 3


class TestLongerChainsKeepD2010:
    @pytest.mark.asyncio
    async def test_a_member_of_a_longer_chain_is_retried_once(self, sleeps: list[float]) -> None:
        primary_wire = _ScriptedTransport(_fail(503))
        second_wire = _ScriptedTransport(_ANSWER)
        chain = MultiModelChatBackend(
            [_member(primary_wire, model="a"), _member(second_wire, model="b")]
        )

        await chain.chat([_user("hi")])

        assert primary_wire.calls == 2
        assert sleeps == [pytest.approx(0.2)]

    @pytest.mark.asyncio
    async def test_a_longer_chain_still_falls_back_on_a_5s_retry_after(
        self, sleeps: list[float]
    ) -> None:
        primary_wire = _ScriptedTransport(_fail(429, **{"retry-after": "5"}))
        second_wire = _ScriptedTransport(_ANSWER)
        chain = MultiModelChatBackend(
            [_member(primary_wire, model="a"), _member(second_wire, model="b")]
        )

        response = await chain.chat([_user("hi")])

        assert response.served is not None
        assert response.served.model == "b"
        assert primary_wire.calls == 1
        assert sleeps == []


class TestChainOfOneLogging:
    @pytest.mark.asyncio
    async def test_a_failure_logs_no_fallback_and_never_the_body(
        self, sleeps: list[float], warnings_logged: list[str]
    ) -> None:
        transport = _ScriptedTransport(_fail(503))
        chain = single_backend_chain(_member(transport), tier_name="mid")

        with pytest.raises(ProviderError):
            await chain.chat([_user("hi")])

        logged = "\n".join(warnings_logged)
        assert "no fallback configured" in logged
        assert "multi_model fallback engaged" not in logged
        assert "secret-body-text" not in logged
        assert "503" in logged  # the status is kept
