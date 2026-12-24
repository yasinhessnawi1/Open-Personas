"""One surface pinned to one model by a setting (``PERSONA_AUTHORING_MODEL`` and the like)."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast, get_args

from persona.backends import (
    BackendConfig,
    Provider,
    ProviderCredentialMissingError,
    ProviderCredentialResolver,
    load_backend,
)
from persona.backends.credentials import is_free_openrouter_slot
from persona.backends.errors import ProviderError
from persona.backends.multi_model import single_backend_chain
from persona.backends.openrouter_data_policy import (
    paid_data_policy_enabled,
    with_paid_data_policy,
)
from persona.logging import get_logger

if TYPE_CHECKING:
    from persona.backends import ChatBackend

__all__ = ["build_override_backend"]

_LOG = get_logger("api.model_override")

#: Valid backend provider symbols (the ``Provider`` Literal).
_VALID_PROVIDERS: frozenset[str] = frozenset(get_args(Provider))


def build_override_backend(model_str: str, *, setting: str) -> ChatBackend | None:
    """The backend for a ``provider/model`` override string, or ``None`` when unusable.

    ``model_str`` is e.g. ``anthropic/claude-sonnet-5`` or an OpenRouter slug. Reuses the
    tier machinery: resolve the provider's credentials (``ProviderCredentialResolver``) then
    :func:`load_backend` over a :class:`BackendConfig`. **Fail-soft:** a malformed string, an
    unknown provider, or a missing/empty API key returns ``None`` with a warning naming
    ``setting``, and the caller falls back to its tier. The provider is split on the FIRST
    ``/`` so OpenRouter slugs (``openrouter/z-ai/glm-4.6``) keep their embedded slashes in
    the model. The backend sits behind a one-member model chain (R9-336): with the provider
    SDK's own retries off, the chain is its only retry layer.
    """
    provider_str, _, model = model_str.partition("/")
    if not provider_str or not model or provider_str not in _VALID_PROVIDERS:
        _LOG.warning(
            "{setting} malformed or unknown provider; using the tier",
            setting=setting,
            model=model_str,
        )
        return None
    provider = cast("Provider", provider_str)
    try:
        creds = ProviderCredentialResolver().resolve(provider)
        # The override serves every plan and is usually a paid model, so it takes the paid
        # data policy when it goes through OpenRouter (D-OWNER-12-10-b item 15). A free
        # model there would mostly 404 under the policy, so that case is warned about.
        policy_on = paid_data_policy_enabled()
        if policy_on and is_free_openrouter_slot(provider, model):
            _LOG.warning(
                "{setting} names a free OpenRouter model while the paid data policy is on; "
                "its providers mostly keep or train on prompts, so its requests will likely "
                "404 and fail. Name a paid model, or turn the policy off with "
                "PERSONA_OPENROUTER_PAID_DENY_DATA_COLLECTION",
                setting=setting,
                model=model_str,
            )
        config = with_paid_data_policy(
            BackendConfig(
                provider=provider,
                model=model,
                api_key=creds.api_key,
                base_url=creds.base_url or None,
            ),
            enabled=policy_on,
        )
        return single_backend_chain(load_backend(config))
    except (ProviderError, ProviderCredentialMissingError) as exc:
        _LOG.warning(
            "{setting} backend unavailable; using the tier: {err}",
            setting=setting,
            err=str(exc),
        )
        return None
