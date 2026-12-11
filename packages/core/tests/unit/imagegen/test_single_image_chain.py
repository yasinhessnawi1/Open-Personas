"""R9-336: a lone image backend still retries, through our chain, not the SDK.

``PERSONA_IMAGEGEN_MODELS`` with one entry and the legacy image triplet used to
return the concrete backend bare; with the SDK's retries off that would leave
them with none. They now sit behind a one-member :class:`MultiModelImageBackend`
(two same-model retries, as the SDK gave it), and a failure
still raises the member's own error, so the API's 502/503 mapping and the image
tool's error result are what they were.

fal is wrapped too since R9-337: its backend drives fal's queue API itself and
sends one submit per attempt, so the chain is its only retry layer as well.

The wire tests answer from an in-process ``httpx`` transport: nothing leaves the
process.
"""

# ruff: noqa: SLF001 (the tests swap the member's private SDK transport)

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import pytest
from persona.imagegen import (
    ImageBackend,
    ImageBackendConfig,
    ImageGenUnavailableError,
    ImageProviderError,
    load_image_backend_from_env,
)
from persona.imagegen.fal_image import FalImageBackend
from persona.imagegen.multi_model_image import MultiModelImageBackend, single_image_chain
from persona.imagegen.openai_image import OpenAIImageBackend
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import Callable

_OVERLOADED: tuple[int, dict[str, Any]] = (503, {"error": {"message": "overloaded"}})
_UNAUTHORIZED: tuple[int, dict[str, Any]] = (
    401,
    {"error": {"type": "invalid_request_error", "message": "bad key"}},
)
_IMAGE: tuple[int, dict[str, Any]] = (
    200,
    {"created": 0, "data": [{"b64_json": "aGVsbG8=", "revised_prompt": "a lighthouse"}]},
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


def _clear_imagegen_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for suffix in ("MODELS", "PROVIDER", "MODEL", "API_KEY", "BASE_URL"):
        monkeypatch.delenv(f"PERSONA_IMAGEGEN_{suffix}", raising=False)
    for provider in ("OPENAI", "FAL", "NVIDIA", "OPENROUTER", "CLOUDFLARE"):
        monkeypatch.delenv(f"PERSONA_{provider}_API_KEY", raising=False)
        monkeypatch.delenv(f"PERSONA_{provider}_BASE_URL", raising=False)


def _models_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_imagegen_env(monkeypatch)
    monkeypatch.setenv("PERSONA_IMAGEGEN_MODELS", "openai/gpt-image-1")
    monkeypatch.setenv("PERSONA_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("PERSONA_OPENAI_BASE_URL", "https://provider.invalid/v1")


def _triplet_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_imagegen_env(monkeypatch)
    monkeypatch.setenv("PERSONA_IMAGEGEN_PROVIDER", "openai")
    monkeypatch.setenv("PERSONA_IMAGEGEN_MODEL", "gpt-image-1")
    monkeypatch.setenv("PERSONA_IMAGEGEN_API_KEY", "test-key")
    monkeypatch.setenv("PERSONA_IMAGEGEN_BASE_URL", "https://provider.invalid/v1")


_PATHS = {"models_list_of_one": _models_env, "legacy_triplet": _triplet_env}


def _wire(backend: object, transport: _ScriptedTransport) -> None:
    """Point the chain's only member at ``transport``."""
    assert isinstance(backend, MultiModelImageBackend)
    (member,) = backend.backends
    assert isinstance(member, OpenAIImageBackend)
    member._client._client = httpx.AsyncClient(transport=transport)


class TestWrapping:
    @pytest.mark.parametrize("path", sorted(_PATHS))
    def test_a_single_image_backend_is_put_behind_a_one_member_chain(
        self, path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _PATHS[path](monkeypatch)
        backend = load_image_backend_from_env()
        assert isinstance(backend, MultiModelImageBackend)
        (member,) = backend.backends
        assert isinstance(member, OpenAIImageBackend)
        assert backend.provider_name == "openai"
        assert backend.model_name == "gpt-image-1"
        assert backend.tier_name == "imagegen"

    def test_a_chain_is_never_wrapped_in_a_second_chain(self) -> None:
        config = ImageBackendConfig(
            provider="openai", model="gpt-image-1", api_key=SecretStr("test-key")
        )
        chain = MultiModelImageBackend([OpenAIImageBackend(config), OpenAIImageBackend(config)])
        assert single_image_chain(chain) is chain

    def test_fal_is_put_behind_a_one_member_chain(self) -> None:
        # R9-337: fal no longer retries inside its client, so it needs the chain's.
        fal = FalImageBackend(
            ImageBackendConfig(
                provider="fal", model="fal-ai/flux/schnell", api_key=SecretStr("test-key")
            )
        )
        chain = single_image_chain(fal)
        assert isinstance(chain, MultiModelImageBackend)
        assert chain.backends == [fal]


class TestOneRetryThroughTheChain:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", sorted(_PATHS))
    async def test_a_transient_503_is_retried_once_then_succeeds(
        self, path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _PATHS[path](monkeypatch)
        backend = load_image_backend_from_env()
        transport = _ScriptedTransport(_OVERLOADED, _IMAGE)
        _wire(backend, transport)

        result = await backend.generate("a lighthouse at dusk")

        assert len(result.images) == 1
        assert transport.calls == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", sorted(_PATHS))
    async def test_a_persistent_503_fails_after_the_budget_with_the_members_own_error(
        self, path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _PATHS[path](monkeypatch)
        backend = load_image_backend_from_env()
        transport = _ScriptedTransport(_OVERLOADED)
        _wire(backend, transport)

        # The bare backend's ImageProviderError (the API maps it to 502), not the
        # chain's AllModelsFailedError.
        with pytest.raises(ImageProviderError):
            await backend.generate("a lighthouse at dusk")

        assert transport.calls == 3  # a chain of one tries three times

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", sorted(_PATHS))
    async def test_a_permanent_error_is_not_retried(
        self, path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _PATHS[path](monkeypatch)
        backend = load_image_backend_from_env()
        transport = _ScriptedTransport(_UNAUTHORIZED, _IMAGE)
        _wire(backend, transport)

        with pytest.raises(ImageGenUnavailableError):
            await backend.generate("a lighthouse at dusk")

        assert transport.calls == 1


class TestFalRetriesThroughTheChain:
    """R9-337: every fal submit the chain makes is one the chain decided on."""

    @staticmethod
    def _lone_fal(handler: Callable[[httpx.Request], httpx.Response]) -> ImageBackend:
        async def no_sleep(_seconds: float) -> None:
            return None

        fal = FalImageBackend(
            ImageBackendConfig(
                provider="fal", model="fal-ai/flux-pro/v1.1", api_key=SecretStr("test-key")
            ),
            transport=httpx.MockTransport(handler),
            sleep=no_sleep,
        )
        return single_image_chain(fal)

    @pytest.mark.asyncio
    async def test_a_persistent_submit_503_is_three_submits_then_the_members_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(MultiModelImageBackend, "_compute_retry_sleep", lambda *_a: 0.0)
        submits: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            submits.append(request.method)
            return httpx.Response(503, text="<html>nginx</html>", request=request)

        chain = self._lone_fal(handler)

        with pytest.raises(ImageProviderError):
            await chain.generate("a lighthouse at dusk")

        # Before R9-337 the fal client alone sent up to ten per attempt.
        assert submits == ["POST", "POST", "POST"]
