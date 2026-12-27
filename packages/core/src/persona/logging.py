"""Per-component logging built on loguru.

Library code never imports ``loguru.logger`` directly. Callers obtain a logger
through :func:`get_logger`, which returns a logger pre-bound with
``component=<name>``. Sinks are configured **once** at first call, behind an
idempotency flag protected by a lock, so repeated imports — common in test
suites, multi-module apps, and REPL reloads — do not stack duplicate sinks.

The library deliberately does not call ``logger.remove()``. Downstream apps
that also use loguru keep their existing sinks and see ours added alongside.
Per D-01-7 in ``docs/specs/spec_01/decisions.md``.
"""

from __future__ import annotations

import contextlib
import re
import sys
import threading
from typing import TYPE_CHECKING, Final, TextIO

from loguru import logger as _root_logger

from persona.config import PersonaCoreConfig

if TYPE_CHECKING:
    from collections.abc import Callable

    from loguru import Logger, Record

__all__ = ["get_logger", "looks_like_secret", "redact_secrets", "reset_for_testing"]

# Marker substituted for anything that looks like a credential in a free-form
# string headed for a log. Deliberately ASCII-plain so it round-trips through
# any sink encoding.
_SECRET_MARKER: Final[str] = "<redacted>"

# Default cap for a redacted error message: long enough to keep the operator
# signal (the provider's own phrasing of *what* failed), short enough that a
# multi-KB HTML error body or a stack-embedded token dump cannot flood the log.
_ERROR_MESSAGE_MAX_CHARS: Final[int] = 300

# Patterns that scrub anything resembling a secret out of a provider error
# string BEFORE it reaches a sink. Order matters: the labelled forms
# (``Bearer …`` / ``api_key=…``) run first so their value is masked whole;
# the long-opaque-run catch-all mops up bare keys/hashes/base64 the labelled
# passes missed. Over-redaction here is acceptable — a masked hash still lets
# the operator see the surrounding "invalid model id" / "quota exceeded" text.
#
# R9-213 split the list in two so the model-chain boot line can share it. The
# RECOGNISABLE shapes below are credentials you can name on sight (a prefix or a
# label); :func:`looks_like_secret` answers from them alone. The long-opaque-run
# catch-all stays redaction-only: real model slugs such as
# ``openrouter/nvidia/llama-3.3-nemotron-super-49b-v1.5`` are 40+ characters of
# exactly that alphabet, so as a yes/no test it would call half the catalogue a key.
#
# The key/hash/base64 alphabet. Every prefixed shape continues in it after its prefix,
# because keys carry ``.``, ``+``, ``/`` and ``=``: a pattern that stopped at the first
# of them masked the head of a key and printed the rest (a ``rk_live_<21>.<24>`` key did).
_KEY_CHARS: Final[str] = r"[A-Za-z0-9._~+/=-]"

#: A value in quotes, to the closing one: ``"..."``, ``'...'``, and ``\\"...\\"`` as JSON inside
#: a string writes it. One without a closing quote runs to the end of the text.
_QUOTED: Final[str] = r"""(?:\\*"[^"]*"?|\\*'[^']*'?)"""

#: One ``name=value`` of an Authorization header that is signed instead of carrying a key.
_AUTH_PARAMETER: Final[str] = rf"""[\w-]+=(?:{_QUOTED}|[^\s"',]*)"""

#: What follows ``Authorization:``. The scheme is masked with its value: a known scheme with
#: whatever comes next, any other word only when what comes next looks like a key.
_AUTH_VALUE: Final[str] = (
    rf"(?:{_QUOTED}"
    rf"|[\w-]+\s+{_AUTH_PARAMETER}(?:\s*,\s*{_AUTH_PARAMETER})*"
    r"""|(?:basic|bearer|token|api-?key|negotiate|ntlm|dpop)\s+[^\s"',&]+"""
    rf"|[\w-]+\s+(?=[A-Za-z._~+/-]*[0-9=]){_KEY_CHARS}{{8,}}"
    r"""|[^\s"',&]+)"""
)

#: The end of a label: its own closing quote, then ``=`` or ``:``.
_LABEL_END: Final[str] = r"""\\*["'`]?\s*[=:]\s*"""

#: Characters that take no place on the screen. One inside a key or a label hides it from the
#: patterns below, while a person or a model still reads the whole key.
_INVISIBLE: Final[re.Pattern[str]] = re.compile(
    "[\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]+"
)

_RECOGNISABLE_SECRET_SHAPES: Final[tuple[re.Pattern[str], ...]] = (
    # ``Authorization: <scheme> <credentials>``, whole and first: ``Bearer`` alone would
    # leave the other schemes.
    re.compile(rf"(?i)[\"'`]?\bauthorization{_LABEL_END}{_AUTH_VALUE}"),
    # ``Bearer <token>`` (case-insensitive), token = non-space run.
    re.compile(r"(?i)\bbearer\s+[^\s\"']+"),
    # ``sk-...`` in any form: OpenAI (``sk-proj-``), OpenRouter (``sk-or-v1-``),
    # Anthropic (``sk-ant-``) and every OpenAI-compatible provider.
    re.compile(rf"\bsk-{_KEY_CHARS}{{6,}}"),
    # Stripe secret / restricted keys and webhook secrets. Live and test only, so an
    # identifier such as ``sk_learn_compat_module_enabled`` is not masked.
    re.compile(rf"\b(?:sk|rk)_(?:live|test)_{_KEY_CHARS}{{8,}}"),
    re.compile(rf"\bwhsec_{_KEY_CHARS}{{16,}}"),
    # Groq and NVIDIA keys, both providers this stack calls.
    re.compile(rf"\bgsk_{_KEY_CHARS}{{20,}}"),
    re.compile(rf"\bnvapi-{_KEY_CHARS}{{20,}}"),
    # GitHub: classic (ghp/gho/ghu/ghs/ghr) and fine-grained tokens.
    re.compile(rf"\bgh[pousr]_{_KEY_CHARS}{{20,}}"),
    re.compile(rf"\bgithub_pat_{_KEY_CHARS}{{20,}}"),
    # AWS access key id, Google API key, Hugging Face token, Slack token.
    re.compile(rf"\bAKIA[0-9A-Z]{{16}}{_KEY_CHARS}*"),
    re.compile(rf"\bAIza{_KEY_CHARS}{{35,}}"),
    re.compile(rf"\bhf_{_KEY_CHARS}{{30,}}"),
    re.compile(rf"\bxox[a-z][.-]{_KEY_CHARS}{{8,}}"),
    # A JSON Web Token: base64url header (always ``eyJ``), a dot, then payload and
    # signature in the key alphabet.
    re.compile(rf"\beyJ[A-Za-z0-9_-]{{10,}}\.{_KEY_CHARS}{{10,}}"),
    # A PEM or PGP PRIVATE key header (the base64 body falls to the opaque-run
    # catch-all). A public key or a certificate is not a secret and is left alone.
    re.compile(
        r"-----BEGIN (?:(?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY"
        r"|PGP PRIVATE KEY BLOCK)-----"
    ),
    # ``api_key=...`` / ``api-key: ...`` / ``token=...`` / ``secret=...`` /
    # ``password=...``: label + delimiter + value, either in quotes or not. The label may end
    # a longer name (``client_secret``).
    re.compile(
        r"""(?i)["'`]?(?<![A-Za-z0-9])(?:api[_-]?key|access[_-]?token|token|secret|password)"""
        rf"""{_LABEL_END}(?:{_QUOTED}|[^\s"',&]+)"""
    ),
)

_SECRET_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    *_RECOGNISABLE_SECRET_SHAPES,
    # Bare long opaque runs (>=40 chars of key/hash/base64 alphabet).
    re.compile(rf"\b{_KEY_CHARS}{{40,}}\b"),
)


def _without_hiding(text: str) -> str:
    """``text`` without the invisible characters that touch a plain ASCII character.

    Between other letters they are kept: Persian and the Indic scripts are written with them,
    and they join emoji.
    """

    def _kept(found: re.Match[str]) -> str:
        around = (
            text[max(found.start() - 1, 0) : found.start()] + text[found.end() : found.end() + 1]
        )
        return "" if any("!" <= char <= "~" for char in around) else found.group()

    return _INVISIBLE.sub(_kept, text)


def looks_like_secret(text: str) -> bool:
    """True when ``text`` contains a recognisable credential shape.

    Uses the same list :func:`redact_secrets` masks with, minus the long-opaque-run
    catch-all (see the note above the list). A heuristic that errs toward yes: use it
    to decide NOT to print something, never to decide that something is safe to store.

    Args:
        text: Any string about to be shown or logged.

    Returns:
        Whether any recognisable credential shape occurs in ``text``.
    """
    shown = _without_hiding(text)
    return any(pattern.search(shown) for pattern in _RECOGNISABLE_SECRET_SHAPES)


def redact_secrets(text: str, *, max_chars: int = _ERROR_MESSAGE_MAX_CHARS) -> str:
    """Scrub credential-looking substrings out of ``text`` and cap its length.

    Defence-in-depth for logging free-form provider error strings (``str(exc)``):
    an upstream SDK can echo the request ``Authorization`` header, a bad
    ``sk-…`` key, or a signed URL into its exception message. This masks the
    known credential shapes (Bearer tokens, ``sk-…`` keys, ``api_key=…`` and
    friends, and long opaque hex/base64 runs) with :data:`_SECRET_MARKER`, then
    truncates to ``max_chars`` (appending an ``…`` ellipsis) so an oversized
    error body cannot flood the sink.

    This is a heuristic, not a guarantee — it errs toward over-redaction. Use it
    at the log boundary, never to sanitise data for storage or return.

    Args:
        text: The raw string (typically ``str(exc)``) about to be logged.
        max_chars: Cap on the returned length; defaults to
            :data:`_ERROR_MESSAGE_MAX_CHARS`.

    Returns:
        The redacted, length-capped string.
    """
    scrubbed = _without_hiding(text)
    for pattern in _SECRET_PATTERNS:
        scrubbed = pattern.sub(_SECRET_MARKER, scrubbed)
    if len(scrubbed) > max_chars:
        scrubbed = scrubbed[:max_chars] + "…"
    return scrubbed


# Idempotency guards. These two variables together implement the
# "configure sinks exactly once per process" property required by D-01-7.
# The lock is held only briefly during the check-and-set; the work inside
# is a few `logger.add` calls, so contention is negligible in practice.
_configured: bool = False
_lock: threading.Lock = threading.Lock()
# Sink ids returned by `logger.add()`; tracked so `reset_for_testing` can
# remove only what we added without touching downstream sinks.
_sink_ids: list[int] = []

# Pretty format mirrors the loguru default but adds the bound ``component`` and the
# rendered structured context (``{extra[_ctx]}``, set by :func:`_attach_ctx`). Without
# ``_ctx``, loguru's pretty sink templates ONLY ``{message}`` + ``{component}`` and every
# other structured field passed as a log kwarg is INVISIBLE in dev (R9-019) — the JSON
# sink serialises them, but developers reading the console saw bare messages. ``_ctx`` is
# substituted LITERALLY (like ``{message}``), so arbitrary values — braces, ``<tags>`` —
# are safe: loguru parses color markup in the format string BEFORE substituting fields.
_PRETTY_FORMAT: str = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{extra[component]}</cyan> | "
    "<level>{message}</level>{extra[_ctx]}"
)

# Extra keys that are structural (rendered elsewhere or internal), never part of the
# human-facing context suffix.
_CTX_SKIP: frozenset[str] = frozenset({"component", "_ctx"})


def _attach_ctx(record: Record) -> None:
    """Loguru patcher (R9-019): render the record's structured fields into ``extra[_ctx]``.

    A log call like ``logger.warning("x fell back", provider=p, error=e)`` binds
    ``provider``/``error`` into ``record["extra"]`` — but loguru's pretty format only shows
    fields the template names, so they vanished in dev. This computes a ``key=value``
    suffix from every non-structural extra so the pretty sink can append it; the field is
    ALWAYS set (empty string when there is no context) so ``{extra[_ctx]}`` never KeyErrors.
    Applied globally via ``configure(patcher=...)``, so even records from a raw logger get it.
    """
    extra = record["extra"]
    fields = {k: v for k, v in extra.items() if k not in _CTX_SKIP}
    extra["_ctx"] = " | " + " ".join(f"{k}={v}" for k, v in fields.items()) if fields else ""


def _stderr_sink() -> TextIO | Callable[[str], None]:
    """The stderr sink: ``sys.stderr`` itself, or a UTF-8 writer when it is not UTF-8.

    On Windows a redirected stderr (a log file, a service, a pipe) uses the ANSI code
    page (cp1252), so every non-ASCII character in a log line was mangled (Spec WIN T2).
    Then the record is written to the underlying binary buffer as UTF-8. A UTF-8 stderr
    (a Windows console, and every normal Linux or macOS setup) is used unchanged. The
    buffer is written directly rather than wrapped, because a wrapper would close the
    real stderr when it is garbage-collected.
    """
    stream = sys.stderr
    encoding = (getattr(stream, "encoding", None) or "").lower().replace("_", "-")
    buffer = getattr(stream, "buffer", None)
    if encoding in ("utf-8", "utf8") or buffer is None:
        return stream

    def write_utf8(message: str) -> None:
        stream.flush()
        buffer.write(message.encode("utf-8", errors="backslashreplace"))
        buffer.flush()

    return write_utf8


def _configure_sinks(config: PersonaCoreConfig) -> None:
    """Add the configured sinks to the root loguru logger.

    Caller MUST hold ``_lock``. Does not check the idempotency flag — that is
    the caller's responsibility (see :func:`get_logger`).
    """
    # R9-019: render structured log kwargs into ``extra[_ctx]`` for EVERY record (global
    # patcher, so a raw ``loguru.logger`` call also gets it — keeps ``{extra[_ctx]}`` safe).
    _root_logger.configure(patcher=_attach_ctx)
    if config.log_format == "json":
        sink_id = _root_logger.add(
            _stderr_sink(),
            level=config.log_level,
            serialize=True,
            backtrace=False,
            diagnose=False,
        )
    else:
        sink_id = _root_logger.add(
            _stderr_sink(),
            level=config.log_level,
            format=_PRETTY_FORMAT,
            backtrace=False,
            diagnose=False,
        )
    _sink_ids.append(sink_id)

    if config.log_file is not None:
        config.log_file.parent.mkdir(parents=True, exist_ok=True)
        if config.log_format == "json":
            file_sink_id = _root_logger.add(
                config.log_file,
                level=config.log_level,
                serialize=True,
                backtrace=False,
                diagnose=False,
                enqueue=True,
            )
        else:
            file_sink_id = _root_logger.add(
                config.log_file,
                level=config.log_level,
                format=_PRETTY_FORMAT,
                backtrace=False,
                diagnose=False,
                enqueue=True,
            )
        _sink_ids.append(file_sink_id)


def get_logger(component: str, *, config: PersonaCoreConfig | None = None) -> Logger:
    """Return a loguru logger bound to ``component``.

    The first call (process-wide) configures sinks from ``config`` (or a
    freshly-constructed :class:`PersonaCoreConfig` if not provided). Subsequent
    calls reuse the existing configuration. The check-and-set is locked so
    concurrent calls cannot race past the idempotency guard and stack
    duplicate sinks.

    Args:
        component: Dotted lowercase identifier mirroring the package path.
            Examples: ``"stores.episodic"``, ``"audit"``, ``"cli"``.
        config: Optional config override, mainly for tests. Production code
            should let this default and configure via env vars.

    Returns:
        A loguru ``Logger`` with ``component`` already bound.
    """
    global _configured  # noqa: PLW0603 — idempotency flag is the whole point

    if not _configured:
        with _lock:
            if not _configured:
                _configure_sinks(config or PersonaCoreConfig())
                _configured = True

    # `bind` returns a child logger with the extra fields attached.
    return _root_logger.bind(component=component)


def reset_for_testing() -> None:
    """Remove sinks added by this module and clear the idempotency flag.

    Test-only helper. Production code must not call this — it would defeat
    the singleton guarantee. Removes only sinks this module added; never
    touches sinks owned by downstream code.
    """
    global _configured  # noqa: PLW0603 — symmetric reset for the flag above
    with _lock:
        for sink_id in _sink_ids:
            with contextlib.suppress(ValueError):
                # ValueError = sink already removed by an earlier reset.
                _root_logger.remove(sink_id)
        _sink_ids.clear()
        _configured = False
