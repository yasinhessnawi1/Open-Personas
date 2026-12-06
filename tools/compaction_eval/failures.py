"""Describing a failed provider call without leaking configuration, and retrying it.

A provider error is the only window into why a paid run stopped, but its text can carry a
model id, an endpoint URL or a key. :func:`describe_failure` keeps what the diagnosis needs
(the error class, the HTTP status, the Retry-After hint, whether it is transient) and a
message with every URL, slash-separated slug, the failing backend's own provider and
model names, and anything shaped like a secret removed.

:class:`RetryPolicy` is the eval's leaf-level retry for TRANSIENT errors only (rate limits,
timeouts, connection errors, 408/409/425/429 and 5xx): production absorbs these through the
provider SDKs' own retries, which the eval switches off so every attempt is metered.
Anything else (a 400, an auth error, a missing model) still fails at once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from persona.backends.errors import BackendTimeoutError, RateLimitError
from persona.logging import redact_secrets

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "DEFAULT_RETRY_DELAYS_S",
    "FailureInfo",
    "RetryPolicy",
    "describe_failure",
    "exhausted_attempts",
    "sanitise_message",
]

#: Waits before the 1st, 2nd and 3rd leaf retry.
DEFAULT_RETRY_DELAYS_S: Final = (2.0, 8.0, 20.0)
#: A Retry-After hint is honoured up to this many seconds.
MAX_RETRY_AFTER_S: Final = 60.0
_TRANSIENT_STATUSES: Final = frozenset({408, 409, 425, 429})
_TRANSIENT_NAME_PARTS: Final = ("Timeout", "Connection", "Connect", "RemoteProtocol")
_MESSAGE_MAX_CHARS: Final = 160
_URL: Final = re.compile(r"https?://\S+")
_SLUG: Final = re.compile(r"\S*/\S*")
_ATTEMPT_CLASS: Final = re.compile(r"'last_error_class':\s*'([A-Za-z_]\w*)'")
_ATTEMPT_STATUS: Final = re.compile(r"'last_error_status_code':\s*(\d{3}|None)")


@dataclass(frozen=True)
class FailureInfo:
    """What a failed call is reported as: never a model id, URL or key."""

    error_class: str
    status_code: int | None
    retry_after_s: float | None
    transient: bool
    message: str


def _context(exc: BaseException) -> dict[str, str]:
    raw = getattr(exc, "context", None)
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _status(exc: BaseException) -> int | None:
    value = _context(exc).get("status_code") or getattr(exc, "status_code", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _retry_after(exc: BaseException) -> float | None:
    value = _context(exc).get("retry_after_s")
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _transient(exc: BaseException, status: int | None) -> bool:
    if isinstance(exc, RateLimitError | BackendTimeoutError | ConnectionError | TimeoutError):
        return True
    if status is not None and (status in _TRANSIENT_STATUSES or 500 <= status < 600):
        return True
    underlying = _context(exc).get("underlying", "")
    names = (type(exc).__name__, underlying)
    return any(part in name for name in names for part in _TRANSIENT_NAME_PARTS)


def sanitise_message(text: str, *, also_remove: Iterable[str] = ()) -> str:
    """``text`` with URLs, slugs, the given names and secret-shaped runs removed."""
    cleaned = _URL.sub("<url>", text)
    for name in also_remove:
        if name:
            cleaned = cleaned.replace(name, "<model>")
    cleaned = _SLUG.sub("<id>", cleaned)
    cleaned = redact_secrets(cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:_MESSAGE_MAX_CHARS]


def describe_failure(exc: BaseException, *, names: Iterable[str] = ()) -> FailureInfo:
    """A failed call, reduced to what may be printed (see the module doc)."""
    status = _status(exc)
    removed = [*names, *(v for k, v in _context(exc).items() if k in ("model", "provider"))]
    return FailureInfo(
        error_class=type(exc).__name__,
        status_code=status,
        retry_after_s=_retry_after(exc),
        transient=_transient(exc, status),
        message=sanitise_message(str(exc), also_remove=removed),
    )


def exhausted_attempts(exc: BaseException) -> list[tuple[str, int | None]]:
    """The (error class, status) of each try inside an ``AllModelsFailedError``."""
    raw = _context(exc).get("attempts_json", "")
    classes = _ATTEMPT_CLASS.findall(raw)
    statuses = [None if s == "None" else int(s) for s in _ATTEMPT_STATUS.findall(raw)]
    statuses += [None] * (len(classes) - len(statuses))
    return list(zip(classes, statuses, strict=False))


@dataclass(frozen=True)
class RetryPolicy:
    """How a leaf retries a transient error: one wait per retry, Retry-After honoured."""

    delays_s: tuple[float, ...] = DEFAULT_RETRY_DELAYS_S

    @property
    def max_attempts(self) -> int:
        return len(self.delays_s) + 1

    def delay_before_retry(self, retry: int, retry_after_s: float | None) -> float:
        """The wait before retry number ``retry`` (1-based)."""
        base = self.delays_s[retry - 1]
        hint = min(retry_after_s or 0.0, MAX_RETRY_AFTER_S)
        return max(base, hint)

    @classmethod
    def with_retries(cls, retries: int) -> RetryPolicy:
        """The default waits, cut or extended (repeating the last) to ``retries``."""
        if retries < 0:
            msg = f"leaf retries must not be negative, got {retries}"
            raise ValueError(msg)
        base = DEFAULT_RETRY_DELAYS_S
        delays = tuple(base[min(i, len(base) - 1)] for i in range(retries))
        return cls(delays_s=delays)
