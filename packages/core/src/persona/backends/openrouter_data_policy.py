"""Paid plans ask OpenRouter only for providers that do not store or train on prompts.

D-OWNER-12-10-b item 15. OpenRouter's provider routing takes
``"provider": {"data_collection": "deny"}`` in the request body and then routes only to
endpoints whose provider does not collect user data. When no endpoint of the model
qualifies, OpenRouter answers 404, which the backend maps to
:class:`~persona.backends.errors.ModelNotFoundError`, so a model chain moves on to its
next model rather than ending the turn.

The policy is attached to a :class:`~persona.backends.config.BackendConfig` when a paid
backend is BUILT, never per call: the paid tier registry
(:func:`persona_runtime.tier.tier_registry_from_env`), the per-persona model passthrough
and the authoring override build their OpenRouter configs through
:func:`with_paid_data_policy`, so every turn, side call, compaction, recommender,
initiative scan, delegated run and voice turn on those backends carries it without
remembering to. The free plan's registry never applies it: its free models are served by
providers that may keep or train on prompts, and the privacy page says so.

OpenRouter image requests are not split by plan, so the OpenRouter image backend applies
the policy to every request while it is on (:func:`with_data_policy_body`).

The default follows the edition: on in the cloud edition (``PERSONA_EDITION=cloud``),
off in the community edition, where the paid tiers serve every user of a self-hosted
install and may hold ``:free`` models. ``PERSONA_OPENROUTER_PAID_DENY_DATA_COLLECTION``
overrides that default either way. Each process that builds backends (api, connector
service, voice) reads its own copy.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Final

from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

    from persona.backends.config import BackendConfig

__all__ = [
    "PAID_DATA_POLICY_ENV",
    "paid_data_policy_enabled",
    "with_data_policy_body",
    "with_paid_data_policy",
]

#: The explicit setting. Unset means the edition's default.
PAID_DATA_POLICY_ENV: Final = "PERSONA_OPENROUTER_PAID_DENY_DATA_COLLECTION"

#: The open-core edition switch every process reads (Spec 33). persona-core is MIT and
#: may not import persona-api's ``Edition`` enum, so this reads the same variable the way
#: voice and the connector service do (``VoiceConfig.is_cloud``): ``cloud`` after strip
#: and lower-casing is the cloud edition, anything else (default) is community.
_EDITION_ENV: Final = "PERSONA_EDITION"
_CLOUD: Final = "cloud"

_OPENROUTER: Final = "openrouter"
_PROVIDER_KEY: Final = "provider"
_DATA_COLLECTION: Final = "data_collection"
_DENY: Final = "deny"
_TRUE: Final = frozenset({"1", "true", "yes", "on"})
_FALSE: Final = frozenset({"0", "false", "no", "off"})

_LOG = get_logger("backends.openrouter_data_policy")


def paid_data_policy_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether paid OpenRouter requests ask for providers that do not collect data.

    The explicit setting wins either way. Unset (or unreadable, with a WARNING) it is
    the edition's default: on in the cloud edition, off in the community edition.

    Args:
        env: The environment to read; the process environment when ``None``.

    Returns:
        ``True`` when the policy applies.
    """
    source = os.environ if env is None else env
    raw = source.get(PAID_DATA_POLICY_ENV, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    edition_default = source.get(_EDITION_ENV, "").strip().lower() == _CLOUD
    if raw:
        _LOG.warning(
            "{env} has an unreadable value; using the edition default ({state})",
            env=PAID_DATA_POLICY_ENV,
            state="on" if edition_default else "off",
        )
    return edition_default


def with_data_policy_body(extra_body: Mapping[str, Any] | None) -> dict[str, Any]:
    """A copy of an OpenRouter request ``extra_body`` with ``data_collection: deny`` set.

    Every provider preference already in ``extra_body`` (``order``, ``allow_fallbacks``
    and so on) is kept, as D-20-3 says operator keys win, with one exception:
    ``data_collection`` is always ``deny``. The privacy page promises it on paid plans, so
    a stray ``"allow"`` in an operator's ``extra_body`` must not quietly undo it; the one
    way to turn the policy off is ``PERSONA_OPENROUTER_PAID_DENY_DATA_COLLECTION``. An
    overridden operator value is logged at WARNING so the operator sees it lost.

    Args:
        extra_body: The request body extras so far, or ``None``. Never mutated.

    Returns:
        A new dict carrying ``"provider": {..., "data_collection": "deny"}``.
    """
    configured: dict[str, Any] = dict(extra_body or {})
    operator_prefs = configured.get(_PROVIDER_KEY)
    kept: dict[str, Any] = dict(operator_prefs) if isinstance(operator_prefs, dict) else {}
    operator_value = kept.get(_DATA_COLLECTION)
    if operator_value is not None and operator_value != _DENY:
        _LOG.warning(
            "operator extra_body sets provider.data_collection={value}; the paid data "
            "policy overrides it with deny (turn the policy off with {env} instead)",
            value=operator_value,
            env=PAID_DATA_POLICY_ENV,
        )
    return {**configured, _PROVIDER_KEY: {**kept, _DATA_COLLECTION: _DENY}}


def with_paid_data_policy(config: BackendConfig, *, enabled: bool) -> BackendConfig:
    """``config`` with OpenRouter asked for providers that do not store or train on prompts.

    Only an OpenRouter config changes; any other provider, or ``enabled=False``, returns
    ``config`` itself. The input is never mutated. The body is merged by
    :func:`with_data_policy_body`: the operator's provider preferences are kept, except
    that ``data_collection`` is always ``deny``.

    Args:
        config: The backend config about to be built.
        enabled: Whether the policy applies (:func:`paid_data_policy_enabled`).

    Returns:
        A new config carrying ``"provider": {"data_collection": "deny"}``, or ``config``.
    """
    if not enabled or config.provider != _OPENROUTER:
        return config
    return config.model_copy(update={"extra_body": with_data_policy_body(config.extra_body)})
