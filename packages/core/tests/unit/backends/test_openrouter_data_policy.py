"""Paid-plan OpenRouter data policy (D-OWNER-12-10-b item 15).

A paid plan's OpenRouter requests ask only for providers that neither store nor train on
prompts (``"provider": {"data_collection": "deny"}``). These pin the pieces in
persona-core: the setting that turns it off, the config transform, the request body the
backend then sends, and what a chain does when OpenRouter finds no provider that
matches the policy (a 404): it moves to the next model instead of ending the turn.
No network: the SDK client is patched.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest
from persona.backends.config import BackendConfig
from persona.backends.errors import ModelNotFoundError
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.backends.openrouter_data_policy import (
    PAID_DATA_POLICY_ENV,
    paid_data_policy_enabled,
    with_paid_data_policy,
)
from persona.backends.openrouter_passthrough import (
    OPENROUTER_KEY_ENV,
    build_openrouter_passthrough,
)
from persona.imagegen import ImageBackendConfig
from persona.imagegen.errors import ImageProviderError
from persona.imagegen.openrouter_image import OpenRouterImageBackend
from persona.schema.conversation import ConversationMessage
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

_DENY = {"data_collection": "deny"}
#: The 404 OpenRouter answers when no endpoint of the model meets the account's or the
#: request's data policy (wording as OpenRouter returns it; only the status matters).
_POLICY_404 = "No endpoints found matching your data policy (Paid model training)"


def _config(provider: str = "openrouter", **extra: object) -> BackendConfig:
    return BackendConfig(
        provider=provider,  # type: ignore[arg-type]
        model="z-ai/glm-5.3",
        api_key=SecretStr("test-key-not-real"),
        **extra,  # type: ignore[arg-type]
    )


def _user(text: str) -> ConversationMessage:
    return ConversationMessage(role="user", content=text, created_at=datetime.now(UTC))


def _completion(text: str = "hello") -> SimpleNamespace:
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    message = SimpleNamespace(content=text, tool_calls=[])
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        model="z-ai/glm-5.3",
        usage=usage,
    )


async def _stream(text: str) -> AsyncIterator[SimpleNamespace]:
    yield SimpleNamespace(
        usage=None,
        choices=[SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=None))],
    )
    yield SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5), choices=[])


def _policy_404() -> openai.NotFoundError:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(404, request=request)
    return openai.NotFoundError(_POLICY_404, response=response, body=None)


_CLOUD = {"PERSONA_EDITION": "cloud"}
_COMMUNITY = {"PERSONA_EDITION": "community"}


class TestSetting:
    """The default follows the edition; the explicit setting overrides it either way."""

    def test_cloud_edition_defaults_on(self) -> None:
        assert paid_data_policy_enabled(_CLOUD) is True

    @pytest.mark.parametrize("edition", [_COMMUNITY, {}, {"PERSONA_EDITION": ""}])
    def test_community_edition_defaults_off(self, edition: dict[str, str]) -> None:
        # An unset PERSONA_EDITION is community, as in every other process.
        assert paid_data_policy_enabled(edition) is False

    @pytest.mark.parametrize("edition", ["cloud", "Cloud", " CLOUD "])
    def test_cloud_is_read_like_voice_and_connectors_read_it(self, edition: str) -> None:
        assert paid_data_policy_enabled({"PERSONA_EDITION": edition}) is True

    @pytest.mark.parametrize("raw", ["true", "1", "yes", "on", "TRUE", " On "])
    @pytest.mark.parametrize("edition", [_CLOUD, _COMMUNITY])
    def test_explicit_on_wins_in_either_edition(self, raw: str, edition: dict[str, str]) -> None:
        assert paid_data_policy_enabled({**edition, PAID_DATA_POLICY_ENV: raw}) is True

    @pytest.mark.parametrize("raw", ["false", "0", "no", "off", "FALSE", " Off "])
    @pytest.mark.parametrize("edition", [_CLOUD, _COMMUNITY])
    def test_explicit_off_wins_in_either_edition(self, raw: str, edition: dict[str, str]) -> None:
        assert paid_data_policy_enabled({**edition, PAID_DATA_POLICY_ENV: raw}) is False

    @pytest.mark.parametrize(("edition", "expected"), [(_CLOUD, True), (_COMMUNITY, False)])
    def test_an_empty_or_unreadable_value_uses_the_edition_default(
        self, edition: dict[str, str], *, expected: bool
    ) -> None:
        for raw in ("", "  ", "flase"):
            assert paid_data_policy_enabled({**edition, PAID_DATA_POLICY_ENV: raw}) is expected

    def test_reads_the_process_environment_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PERSONA_EDITION", "cloud")
        monkeypatch.setenv(PAID_DATA_POLICY_ENV, "false")
        assert paid_data_policy_enabled() is False
        monkeypatch.delenv(PAID_DATA_POLICY_ENV)
        assert paid_data_policy_enabled() is True
        monkeypatch.setenv("PERSONA_EDITION", "community")
        assert paid_data_policy_enabled() is False


class TestConfigTransform:
    """``with_paid_data_policy`` touches OpenRouter configs only, and only when on."""

    def test_openrouter_config_asks_for_no_data_collection(self) -> None:
        config = with_paid_data_policy(_config(), enabled=True)
        assert config.extra_body == {"provider": _DENY}

    def test_off_returns_the_config_unchanged(self) -> None:
        original = _config()
        assert with_paid_data_policy(original, enabled=False) is original

    @pytest.mark.parametrize("provider", ["anthropic", "openai", "deepseek", "nvidia"])
    def test_other_providers_are_unchanged(self, provider: str) -> None:
        original = _config(provider)
        assert with_paid_data_policy(original, enabled=True) is original

    def test_input_config_is_not_mutated(self) -> None:
        original = _config(extra_body={"provider": {"order": ["fireworks"]}})
        with_paid_data_policy(original, enabled=True)
        assert original.extra_body == {"provider": {"order": ["fireworks"]}}

    def test_operator_provider_preferences_are_kept(self) -> None:
        config = with_paid_data_policy(
            _config(extra_body={"provider": {"order": ["fireworks"]}, "reasoning": {"x": 1}}),
            enabled=True,
        )
        assert config.extra_body == {
            "provider": {"data_collection": "deny", "order": ["fireworks"]},
            "reasoning": {"x": 1},
        }

    def test_the_policy_wins_over_an_operator_data_collection_allow(self) -> None:
        config = with_paid_data_policy(
            _config(extra_body={"provider": {"data_collection": "allow", "order": ["a", "b"]}}),
            enabled=True,
        )
        assert config.extra_body == {
            "provider": {"data_collection": "deny", "order": ["a", "b"]},
        }

    def test_an_overridden_operator_value_is_warned_about(self) -> None:
        from loguru import logger as _loguru_logger

        captured: list[str] = []
        sink = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
        try:
            with_paid_data_policy(
                _config(extra_body={"provider": {"data_collection": "allow"}}), enabled=True
            )
            assert any("data_collection=allow" in line for line in captured)
            captured.clear()
            with_paid_data_policy(
                _config(extra_body={"provider": {"data_collection": "deny"}}), enabled=True
            )
            with_paid_data_policy(_config(extra_body={"provider": {"order": ["a"]}}), enabled=True)
            assert captured == []
        finally:
            _loguru_logger.remove(sink)

    def test_everything_else_about_the_config_is_kept(self) -> None:
        original = _config(base_url="https://proxy.example/v1/", request_timeout_s=12.0)
        config = with_paid_data_policy(original, enabled=True)
        assert config.model_dump(exclude={"extra_body"}) == original.model_dump(
            exclude={"extra_body"}
        )


class TestRequestBody:
    """The field reaches the wire on both request paths, next to the usage opt-in."""

    @pytest.mark.asyncio
    async def test_chat_sends_the_policy(self) -> None:
        backend = OpenAICompatibleBackend(with_paid_data_policy(_config(), enabled=True))
        create = AsyncMock(return_value=_completion())
        with patch.object(backend._openai.chat.completions, "create", new=create):  # type: ignore[union-attr]
            await backend.chat([_user("hi")])
        assert create.call_args.kwargs["extra_body"] == {
            "usage": {"include": True},
            "provider": _DENY,
        }

    @pytest.mark.asyncio
    async def test_stream_sends_the_policy(self) -> None:
        backend = OpenAICompatibleBackend(with_paid_data_policy(_config(), enabled=True))
        create = AsyncMock(return_value=_stream("hi"))
        with patch.object(backend._openai.chat.completions, "create", new=create):  # type: ignore[union-attr]
            [c async for c in backend.chat_stream([_user("hi")])]
        assert create.call_args.kwargs["extra_body"]["provider"] == _DENY

    @pytest.mark.asyncio
    async def test_without_the_policy_no_provider_field_is_sent(self) -> None:
        backend = OpenAICompatibleBackend(_config())
        create = AsyncMock(return_value=_completion())
        with patch.object(backend._openai.chat.completions, "create", new=create):  # type: ignore[union-attr]
            await backend.chat([_user("hi")])
        assert "provider" not in create.call_args.kwargs["extra_body"]


class TestPolicy404FallsThrough:
    """No endpoint matching the policy is a dead slot for this model, not a dead turn."""

    @pytest.mark.asyncio
    async def test_policy_404_is_a_model_not_found(self) -> None:
        backend = OpenAICompatibleBackend(with_paid_data_policy(_config(), enabled=True))
        create = AsyncMock(side_effect=_policy_404())
        with (
            patch.object(backend._openai.chat.completions, "create", new=create),  # type: ignore[union-attr]
            pytest.raises(ModelNotFoundError),
        ):
            await backend.chat([_user("hi")])

    @staticmethod
    def _chain() -> tuple[MultiModelChatBackend, AsyncMock, AsyncMock]:
        first = OpenAICompatibleBackend(with_paid_data_policy(_config(), enabled=True))
        second = OpenAICompatibleBackend(
            with_paid_data_policy(_config().model_copy(update={"model": "b/next"}), enabled=True)
        )
        first_create = AsyncMock(side_effect=_policy_404())
        second_create = AsyncMock()
        first._openai.chat.completions.create = first_create  # type: ignore[union-attr,method-assign]
        second._openai.chat.completions.create = second_create  # type: ignore[union-attr,method-assign]
        return MultiModelChatBackend([first, second], tier_name="mid"), first_create, second_create

    @pytest.mark.asyncio
    async def test_chat_chain_moves_to_the_next_model_without_retrying(self) -> None:
        chain, first_create, second_create = self._chain()
        second_create.return_value = _completion("served by the next model")
        with patch("asyncio.sleep", new=AsyncMock()):
            response = await chain.chat([_user("hi")])
        assert response.content == "served by the next model"
        assert first_create.await_count == 1  # permanent for this model: no retry
        assert second_create.await_count == 1

    @pytest.mark.asyncio
    async def test_stream_chain_moves_to_the_next_model(self) -> None:
        chain, first_create, second_create = self._chain()
        second_create.return_value = _stream("streamed by the next model")
        with patch("asyncio.sleep", new=AsyncMock()):
            chunks = [c async for c in chain.chat_stream([_user("hi")])]
        assert "".join(c.delta for c in chunks) == "streamed by the next model"
        assert first_create.await_count == 1
        assert second_create.await_count == 1


class TestPassthrough:
    """A paid plan's per-persona model (the M1 passthrough) carries the policy too."""

    @pytest.fixture(autouse=True)
    def _key(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        monkeypatch.setenv(OPENROUTER_KEY_ENV, "test-key-not-real")
        monkeypatch.setenv("PERSONA_EDITION", "cloud")
        build_openrouter_passthrough.cache_clear()
        yield
        build_openrouter_passthrough.cache_clear()

    @staticmethod
    def _built_config(monkeypatch: pytest.MonkeyPatch) -> BackendConfig:
        seen: list[BackendConfig] = []

        def _capture(config: BackendConfig) -> MagicMock:
            seen.append(config)
            return MagicMock()

        import persona.backends._factory

        monkeypatch.setattr(persona.backends._factory, "load_backend", _capture)
        assert build_openrouter_passthrough("z-ai/glm-5.3") is not None
        assert len(seen) == 1
        return seen[0]

    def test_passthrough_asks_for_no_data_collection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(PAID_DATA_POLICY_ENV, raising=False)
        assert self._built_config(monkeypatch).extra_body == {"provider": _DENY}

    def test_passthrough_follows_the_off_switch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PAID_DATA_POLICY_ENV, "false")
        assert self._built_config(monkeypatch).extra_body is None


class TestOpenRouterImages:
    """Image requests are not split by plan: every one carries the policy while it is on."""

    @staticmethod
    async def _sent_extra_body(monkeypatch: pytest.MonkeyPatch, **env: str) -> dict[str, object]:
        monkeypatch.delenv(PAID_DATA_POLICY_ENV, raising=False)
        monkeypatch.delenv("PERSONA_EDITION", raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        backend = OpenRouterImageBackend(
            ImageBackendConfig(
                provider="openrouter",
                model="google/gemini-2.5-flash-image",
                api_key=SecretStr("test-key-not-real"),
            )
        )
        create = AsyncMock(side_effect=RuntimeError("stop after capturing the request"))
        with (
            patch.object(backend._client.chat.completions, "create", new=create),
            pytest.raises(ImageProviderError),
        ):
            await backend.generate("a cat")
        return dict(create.call_args.kwargs["extra_body"])

    @pytest.mark.asyncio
    async def test_cloud_image_requests_carry_the_policy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = await self._sent_extra_body(monkeypatch, PERSONA_EDITION="cloud")
        assert body["provider"] == _DENY
        assert body["modalities"] == ["image", "text"]

    @pytest.mark.asyncio
    async def test_policy_off_image_requests_do_not(self, monkeypatch: pytest.MonkeyPatch) -> None:
        body = await self._sent_extra_body(
            monkeypatch, PERSONA_EDITION="cloud", **{PAID_DATA_POLICY_ENV: "false"}
        )
        assert "provider" not in body

    @pytest.mark.asyncio
    async def test_community_image_requests_do_not_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert "provider" not in await self._sent_extra_body(monkeypatch)
