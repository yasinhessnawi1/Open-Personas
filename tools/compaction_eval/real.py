"""Composing the eval from the configuration the app loads (``--real`` and ``--plan``).

Secrets discipline: this module reads the ``.env`` only through ``python-dotenv`` (the
loader ``persona_api.__main__`` uses, ``override=False`` so an exported variable wins) and
the app's own builders. It never prints, logs or writes a configured value: not a key,
not a model id, not a provider. A failure while composing is reported by its exception
CLASS only, because a parse error's message can quote the value it failed on.

The runtime's own log lines are switched off for the same reason (a warning about an
unpriced model names it), but only for the duration of a command line run
(:func:`runtime_logs_silenced`, entered by ``__main__``): the switch is global to loguru,
and leaving it off would silence every later test in the same process.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final

from persona_runtime.agentic.pruner import DEFAULT_COST_CEILING_TOKENS

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona_runtime.cost import CostSource
    from persona_runtime.tier import TierRegistry

__all__ = [
    "ConfigurationError",
    "build_metadata_source",
    "build_real_registry",
    "configured_prune_ceiling",
    "load_env_file",
    "runtime_logs_silenced",
]

_RUNTIME_LOGGERS: Final = (
    "persona",
    "persona_runtime",
    "persona_api",
    "persona_voice",
    "persona_connectors",
)


class ConfigurationError(RuntimeError):
    """The app's configuration could not be composed; the message never quotes a value."""


def load_env_file(env_file: Path | None) -> Path | None:
    """Load ``env_file``, or the nearest ``.env`` above the working directory, like the app.

    Returns:
        The file loaded, or ``None`` when there was none.

    Raises:
        ConfigurationError: ``env_file`` was given and is not a file.
    """
    from dotenv import load_dotenv

    if env_file is not None:
        if not env_file.is_file():
            msg = f"no environment file at {env_file}"
            raise ConfigurationError(msg)
        load_dotenv(env_file, override=False)
        return env_file
    start = Path.cwd()
    for directory in (start, *start.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            load_dotenv(candidate, override=False)
            return candidate
    return None


@contextmanager
def runtime_logs_silenced(*, enabled: bool = True) -> Iterator[None]:
    """Switch the persona packages' log lines off for the block, and back on after.

    They can name configured models, so a real or plan run keeps them off. Loguru's
    switch is process-wide, which is why this is scoped and never a lasting side effect.
    """
    if not enabled:
        yield
        return
    from loguru import logger

    for name in _RUNTIME_LOGGERS:
        logger.disable(name)
    try:
        yield
    finally:
        for name in _RUNTIME_LOGGERS:
            logger.enable(name)


def build_real_registry(*, probe_openrouter: bool) -> tuple[TierRegistry, str]:
    """The paid tier registry exactly as the api builds it at startup.

    ``probe_openrouter`` runs the app's OpenRouter subscription-mode probe (one key-info
    request, no model call). ``--plan`` skips it, so planning makes no request at all.

    Returns:
        The registry, and the resolved OpenRouter mode: ``free``, ``paid``, ``none`` (no
        OpenRouter key, or the probe was rejected) or ``not probed``.

    Raises:
        ConfigurationError: the tier configuration did not compose (class name only).
    """
    from persona_runtime.openrouter_subscription import resolve_openrouter_subscription_mode
    from persona_runtime.tier import tier_registry_from_env

    try:
        mode = resolve_openrouter_subscription_mode() if probe_openrouter else None
        registry = tier_registry_from_env(openrouter_subscription_mode=mode)
    except Exception as exc:  # noqa: BLE001 - re-raised without the message on purpose
        msg = f"the tier configuration did not load ({type(exc).__name__})"
        raise ConfigurationError(msg) from None
    if not probe_openrouter:
        return registry, "not probed"
    return registry, "none" if mode is None else str(mode)


def build_metadata_source(*, warm_catalog: bool) -> CostSource:
    """The api's shared metadata chain: static tables plus the OpenRouter catalog.

    ``warm_catalog`` builds the catalog index the way the api's lifespan task does (one
    catalog request, no model call); without it the chain answers from the static tables
    only, exactly as a cold api would.

    Raises:
        ConfigurationError: the chain did not build or warm (class name only).
    """
    try:
        from persona_api.services.runtime_factory import RuntimeFactory

        _client, openrouter, resolver = RuntimeFactory._build_metadata_resolver()  # noqa: SLF001
        if warm_catalog and openrouter is not None:
            openrouter.reindex()
    except Exception as exc:  # noqa: BLE001 - re-raised without the message on purpose
        msg = f"the metadata chain did not build ({type(exc).__name__})"
        raise ConfigurationError(msg) from None
    return resolver


def configured_prune_ceiling() -> int:
    """The api's configured agentic prune ceiling, or the ruled default."""
    try:
        from persona_api.config import APIConfig

        return APIConfig().agentic_context_cost_ceiling_tokens
    except Exception as exc:  # noqa: BLE001 - fall back, but say so (class name only)
        print(
            f"WARNING: the api config did not load ({type(exc).__name__}); using the default "
            f"prune ceiling {DEFAULT_COST_CEILING_TOKENS}",
            file=sys.stderr,
        )
        return DEFAULT_COST_CEILING_TOKENS
