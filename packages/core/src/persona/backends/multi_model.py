"""MultiModelChatBackend — cross-provider ordered fallback wrapper (Spec 20).

Composes N concrete :class:`ChatBackend` instances into a single
Protocol-compatible backend per D-20-9 / D-20-10 / D-20-12 / D-20-15:

* **D-20-9** — three-bucket classifier:
  RETRY-THEN-FALLBACK (transient: timeouts, 5xx, 409, short rate-limits) /
  FALLBACK-NO-RETRY (semi-permanent: auth, model-missing, model-unavailable
  (R9-073a — 403 plan/entitlement denial), credit-out, long rate-limits) /
  SURFACE (semantic: bad-request, content-policy). R9-381: a 400 that OpenRouter
  reports as an error of the UPSTREAM provider falls back with no retry when the
  upstream's message names an outage and no refusal or request fault; otherwise it
  surfaces like any 400.
* **D-20-10** — N=1 same-model retry with a 200ms ± jittered ±50% sleep
  before falling through. Wrapper is the SOLE retry decider; the SDK-level
  retry loops MUST be disabled (``max_retries=0`` on openai/anthropic SDK
  constructors) so this budget is enforced verbatim.
* **D-20-12** — cross-provider AuthenticationError → SKIP-AND-FALLBACK with
  a structured WARNING log; the next backend has a DIFFERENT key under a
  DIFFERENT env var, so silent-mask risk is acknowledged via the WARNING.
* **D-20-15** — runtime :class:`ProviderCredentialMissingError` (the
  resolver did not catch the slot at construction) → FALLBACK-NO-RETRY.
* **D-20-16** — :class:`AllModelsFailedError` is a :class:`PersonaError`
  (wrapper-layer), NOT a :class:`ProviderError`.

The wrapper implements the :class:`ChatBackend` Protocol verbatim so
callers (ConversationLoop, AgenticLoop) cannot distinguish it from a bare
single-backend.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from persona.backends.config import LOCAL_PROVIDERS
from persona.backends.degenerate import is_degenerate_repetition
from persona.backends.errors import (
    AllModelsFailedError,
    AuthenticationError,
    BackendTimeoutError,
    BackendVisionNotSupportedError,
    DegenerateCompletionError,
    EmptyCompletionError,
    FirstReplyTimeoutError,
    ModelNotFoundError,
    ModelUnavailableError,
    NoVisionCapableModelError,
    ProviderCredentialMissingError,
    ProviderError,
    RateLimitError,
)
from persona.backends.types import BackendAttempt, ServedCall
from persona.errors import PersonaError
from persona.logging import get_logger
from persona.schema.content import ImageContent

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona.backends.protocol import ChatBackend
    from persona.backends.types import ChatResponse, StreamChunk, TokenUsage, ToolSpec
    from persona.schema.conversation import ConversationMessage

__all__ = [
    "AllModelsFailedError",
    "AttemptRecord",
    "MultiModelChatBackend",
    "ProviderFailure",
    "provider_failure",
    "single_backend_chain",
]

_LOG = get_logger("backends.multi_model")

#: How many delta chunks between repetition checks on a stream (R9-090). The
#: measure is O(words), and a collapse runs for thousands of tokens, so checking
#: every chunk would cost far more than it buys.
_DEGENERATE_CHECK_EVERY = 50

# D-20-10 lock — single same-model retry budget per backend.
_DEFAULT_MAX_RETRIES_PER_BACKEND: Final[int] = 1
# D-20-9 row 3 cutoff — Retry-After above this triggers FALLBACK-NO-RETRY.
_RATE_LIMIT_RETRY_AFTER_CUTOFF_S: Final[float] = 2.0
# R9-336: a chain of one (a lone backend behind :func:`single_backend_chain`) has no
# other model to fall back to, so retrying is its only resilience. It gets the
# same-model retries the provider SDK used to give it (two), and waits out a
# Retry-After of up to this many seconds instead of failing at once.
_LONE_MAX_RETRIES: Final[int] = 2
_LONE_RETRY_AFTER_CAP_S: Final[float] = 10.0
# A Retry-After waited out above the D-20-9 range is a floor; the jitter only adds to
# it, by at most 10% or 1 s, whichever is smaller (two 10 s hints cost 22 s, not 30).
_LONG_WAIT_JITTER_FRAC: Final[float] = 0.1
_LONG_WAIT_JITTER_MAX_S: Final[float] = 1.0
# D-20-10 jittered retry sleep — 200ms baseline, ±50% jitter.
_RETRY_BASE_SLEEP_S: Final[float] = 0.2
_RETRY_JITTER_FRAC: Final[float] = 0.5

# Classifier bucket labels (kept as strings — caller-facing only via logs).
_RETRY_THEN_FALLBACK: Final[str] = "RETRY-THEN-FALLBACK"
_FALLBACK_NO_RETRY: Final[str] = "FALLBACK-NO-RETRY"
_SURFACE: Final[str] = "SURFACE"

# HTTP status codes in the transient bucket (D-20-9). 408 is a request timeout
# (OpenRouter documents it; the SDKs retried it, R9-336); 409 covers concurrent
# session/conflict cases observed on Anthropic; 529 is Anthropic's "overloaded".
_TRANSIENT_STATUS_CODES: Final[frozenset[int]] = frozenset({408, 409, 500, 502, 503, 504, 529})

# A model that no longer exists is a property of the SLOT, not of the moment: a 404 or
# 410 from the provider, or a body that announces the retirement (NVIDIA: "has reached
# its end of life ... no longer available"; Groq: "model_decommissioned"). Such an error
# must walk to the next model, never SURFACE. Surfacing it short-circuited the whole
# chain and left Claude, sitting right behind the dead slot, untried (R9-124).
_RETIRED_MODEL_STATUS_CODES: Final[frozenset[int]] = frozenset({404, 410})
_RETIRED_MODEL_MARKERS: Final[tuple[str, ...]] = (
    "end of life",
    "no longer available",
    "decommissioned",
    "has been retired",
    "has been deprecated",
)


#: A provider saying it is BUSY, in a body with no HTTP status attached.
#:
#: NVIDIA's NIM endpoints return "Service temporarily overloaded" as a bare ``APIError``
#: carrying no ``status_code``, which fell into the conservative SURFACE default below and
#: killed the turn — with the operator's alternate models sitting right behind the busy one,
#: untried. That is the R9-124 shape again (a recoverable condition short-circuiting the whole
#: chain), reached by a different door: there, a retired model; here, a busy one.
#:
#: Matched on the message because there is no status to match on. Kept to phrases that can
#: only mean "come back later" — the statusless default stays SURFACE, so a genuine bug in our
#: own request still stops the chain loudly instead of being retried against every model in the
#: tier.
_OVERLOADED_MARKERS: Final[tuple[str, ...]] = (
    "temporarily overloaded",
    "server is overloaded",
    "overloaded_error",
    "capacity",
    "try again later",
    "temporarily unavailable",
    "service unavailable",
)


#: R9-381: an UPSTREAM provider's 400, as OpenRouter reports it, that is a content filter
#: or moderation refusal. Another model must not be tried (that would shop the prompt
#: around a moderation decision), so it SURFACES as every 400 did before. Deliberately
#: broad, and not only English: a false match only restores the old behaviour. Matched
#: case-insensitively on the upstream's decoded message (``context["upstream_message"]``),
#: never on the ``type`` field, echoed request fields or OpenRouter's envelope. Checked
#: first.
_UPSTREAM_REFUSAL_MARKERS: Final[tuple[str, ...]] = (
    "content filter",
    "content_filter",
    "content policy",
    "content_policy",
    "content management",
    "content exists risk",
    "data_inspection_failed",
    "moderation",
    "flagged",
    "safety system",
    "safety polic",
    "safety filter",
    "safety reason",
    "safety guideline",
    "unsafe",
    "inappropri",
    "inapropiad",
    "high risk",
    "usage polic",
    "policy violation",
    "violates",
    "prohibited",
    "harmful",
    "sensitive",
    "blocked",
    # German, then Chinese (Zhipu, Qwen, DeepSeek and others answer in it).
    "richtlinie",
    "blockiert",
    "unangemessen",
    "敏感",
    "不安全",
    "违规",
    "审核",
)

#: R9-381: an UPSTREAM provider's 400 that shows the REQUEST is at fault: a context or
#: output length overflow, malformed messages or tools (the orphaned tool message of the
#: ``supports_native_tools`` note below), an invalid or unsupported parameter. No other
#: model would help, so it SURFACES. Whole phrases, not bare words such as "invalid" or
#: "unsupported": outage bodies use those too ("Received invalid response from upstream").
_UPSTREAM_REQUEST_FAULT_MARKERS: Final[tuple[str, ...]] = (
    "invalid value for",
    "invalid parameter",
    "invalid_parameter",
    "invalid 'messages",
    "invalid type for",
    "unsupported parameter",
    "unsupported value",
    "is not supported with this model",
    "unrecognized request argument",
    "extra inputs are not permitted",
    "context_length_exceeded",
    "maximum context length",
    "context length exceeded",
    "context window",
    "reduce the length",
    "prompt is too long",
    "too many tokens",
    "max_tokens must",
    "max_tokens is too large",
    "tool_call_id",
    "role 'tool'",
)

#: R9-381: words of an UPSTREAM provider saying it is down, busy or unable to serve this
#: route (NVIDIA's "DEGRADED function cannot be invoked" was the production case). Only
#: such a 400, with no refusal or request-fault marker, falls back to the next model, with
#: no same-model retry: a degraded upstream does not recover in 200 ms. An upstream 400
#: with no marker of any list SURFACES (see :func:`_classify_upstream_400`).
_UPSTREAM_OUTAGE_MARKERS: Final[tuple[str, ...]] = (
    "degraded",
    "unavailable",
    "overloaded",
    "capacity",
    "temporarily",
    "internal error",
    "internal server error",
    "cannot be invoked",
    "try again",
    "please retry",
    "timed out",
    "took too long",
    "backend error",
    "restarting",
    "crashed",
    "from upstream",
    "upstream returned",
    "upstream error",
    "malformed response",
    "unsupported state",
    "location is not supported",
)

#: The longest description of an unrecognised upstream 400 the INFO line carries.
_UPSTREAM_DESCRIPTION_MAX_CHARS: Final[int] = 80

#: A model answered, with nothing that can be used.
_UNUSABLE_REPLIES: Final = (EmptyCompletionError, DegenerateCompletionError)

#: A quoted span of an upstream message: where an echo of the request usually sits.
_QUOTED_SPAN: Final[re.Pattern[str]] = re.compile(r"'[^']*'|\"[^\"]*\"")


def _is_overloaded_error(exc: ProviderError) -> bool:
    """Whether ``exc`` is the provider saying it is busy right now (no status attached)."""
    message = str(exc).lower()
    return any(marker in message for marker in _OVERLOADED_MARKERS)


def _status_code(exc: Exception) -> int | None:
    """The HTTP status a :class:`PersonaError`'s context carries, parsed best-effort."""
    if not isinstance(exc, PersonaError):
        return None
    raw = exc.context.get("status_code", "")
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _is_retired_model_error(exc: ProviderError) -> bool:
    """Whether ``exc`` says the model itself is gone (404/410, or a retirement body)."""
    status_raw = exc.context.get("status_code", "")
    if status_raw.isdigit() and int(status_raw) in _RETIRED_MODEL_STATUS_CODES:
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _RETIRED_MODEL_MARKERS)


def _upstream_400_verdict(exc: PersonaError) -> tuple[str, str]:
    """R9-381: the verdict on an upstream provider's 400, and the marker that decided it.

    Reads the upstream's decoded message (``context["upstream_message"]``), lowered, and
    checks the refusal markers, then the request-fault markers, then the outage markers.
    ``("unrecognised", "")`` when none matches (also when there is no message).
    """
    return _verdict_on(exc.context.get("upstream_message", ""))


def _verdict_on(message: str) -> tuple[str, str]:
    """What a provider's own words say about a 400: the verdict, and the marker for it."""
    message = message.lower()
    for verdict, markers in (
        ("refusal", _UPSTREAM_REFUSAL_MARKERS),
        ("request_fault", _UPSTREAM_REQUEST_FAULT_MARKERS),
        ("outage", _UPSTREAM_OUTAGE_MARKERS),
    ):
        for marker in markers:
            if marker in message:
                return verdict, marker
    return "unrecognised", ""


class ProviderFailure(StrEnum):
    """What a failed model call says about asking the same thing again later."""

    #: No provider was there to answer: later one may be.
    OUTAGE = "outage"
    #: A provider answered, and this request gets no usable reply: a refusal, a fault in the
    #: request, or a reply that was empty or one long repetition.
    REFUSED = "refused"
    #: It cannot be told.
    UNKNOWN = "unknown"


#: 402 is the account's own credits at the provider, 429 a rate limit.
_NOT_NOW_STATUS_CODES: Final[frozenset[int]] = _TRANSIENT_STATUS_CODES | {402, 429}

#: The lowest status with which a provider says that the failure is its own.
_SERVER_ERROR: Final = 500


def provider_failure(exc: BaseException) -> ProviderFailure:
    """Whether work that can wait should ask again after ``exc``, for hours if it has to (R9-094).

    Not the chain's own question, which is whether ANOTHER model may answer now. It shares the
    chain's markers, so a new wording is added in one place.
    """
    if isinstance(exc, AllModelsFailedError):
        unusable = exc.context.get("unusable_replies", "0")
        if unusable == "0":
            return ProviderFailure.OUTAGE
        all_answered = unusable == exc.context.get("attempt_count")
        return ProviderFailure.REFUSED if all_answered else ProviderFailure.UNKNOWN
    if isinstance(exc, _UNUSABLE_REPLIES):
        return ProviderFailure.REFUSED
    if isinstance(
        exc,
        BackendTimeoutError
        | RateLimitError
        | AuthenticationError
        | ModelNotFoundError
        | ModelUnavailableError,
    ):
        return ProviderFailure.OUTAGE
    if not isinstance(exc, ProviderError):
        return ProviderFailure.UNKNOWN
    if exc.context.get("reason") == "content_policy_violation":
        return ProviderFailure.REFUSED
    if _is_retired_model_error(exc):
        return ProviderFailure.OUTAGE
    status = _status_code(exc)
    if status is None or status == 400:  # noqa: PLR2004
        return _failure_in_words(exc)
    if status in _NOT_NOW_STATUS_CODES or status >= _SERVER_ERROR:
        return ProviderFailure.OUTAGE
    return ProviderFailure.REFUSED


def _failure_in_words(exc: ProviderError) -> ProviderFailure:
    """The same for a failure whose status, if it has one, does not say enough."""
    upstream = exc.context.get("upstream_message", "")
    verdict, _ = _verdict_on(upstream or exc.message)
    if verdict in {"refusal", "request_fault"}:
        return ProviderFailure.REFUSED
    busy = _status_code(exc) is None and _is_overloaded_error(exc)
    if busy or (upstream and verdict == "outage"):
        return ProviderFailure.OUTAGE
    return ProviderFailure.UNKNOWN


def _short_upstream_description(exc: PersonaError) -> str:
    """A short, bounded description of an unrecognised upstream 400, for the INFO log.

    The upstream's decoded message with every quoted span (where an echo of the request
    usually sits) replaced by ``<q>``, cut at any quote left unclosed, whitespace folded,
    and at most :data:`_UPSTREAM_DESCRIPTION_MAX_CHARS` long.
    """
    text = _QUOTED_SPAN.sub("<q>", exc.context.get("upstream_message", ""))
    text = re.split(r"['\"]", text, maxsplit=1)[0]
    return " ".join(text.split())[:_UPSTREAM_DESCRIPTION_MAX_CHARS]


def _classify_upstream_400(exc: ProviderError) -> str:
    """R9-381: the bucket of a 400 that OpenRouter reports as the upstream provider's error.

    Only a positive outage marker, with no refusal or request-fault marker, falls back to
    the next model (with no same-model retry). Everything else SURFACES, as every 400 did
    before: a refusal, a request fault, and a body with no marker at all. Surfacing an
    unknown wording costs no more than before; falling back after a refusal would send the
    prompt to another model after a moderation decision.

    Logs at INFO the verdict, the matched marker and the upstream provider's name, never
    the message (it can echo the user's words). An unrecognised 400 also logs a short
    description (:func:`_short_upstream_description`), so new outage wordings can be added
    from the logs.
    """
    verdict, marker = _upstream_400_verdict(exc)
    action = _FALLBACK_NO_RETRY if verdict == "outage" else _SURFACE
    fields: dict[str, str] = {
        "upstream_provider": exc.context.get("upstream_provider", ""),
        "provider": exc.context.get("provider", ""),
        "model": exc.context.get("model", ""),
        "verdict": verdict,
        "marker": marker,
        "action": action,
    }
    if verdict == "unrecognised":
        fields["description"] = _short_upstream_description(exc)
    _LOG.info("upstream provider error reported as 400", **fields)
    return action


@dataclass(frozen=True)
class AttemptRecord:
    """Per-backend attempt outcome for :class:`AllModelsFailedError` context.

    One record is appended per backend the wrapper has tried (whether the
    backend fell through or surfaced); the records ride inside the final
    ``AllModelsFailedError`` so operators can see the full fallback walk in
    one log line.

    Attributes:
        provider: ``backend.provider_name`` at attempt time.
        model: ``backend.model_name`` at attempt time.
        last_error_class: Class name of the exception that caused fallback
            (or the surface-bucket raise).
        last_error_status_code: HTTP status code if the exception was a
            :class:`ProviderError` carrying ``status_code`` in its context
            (parsed best-effort), else ``None``.
        retried_same_model: ``True`` iff the wrapper consumed at least one
            same-model retry on this backend before giving up.
    """

    provider: str
    model: str
    last_error_class: str
    last_error_status_code: int | None
    retried_same_model: bool


class MultiModelChatBackend:
    """Ordered cross-provider fallback wrapper over N ChatBackend instances.

    Implements :class:`persona.backends.protocol.ChatBackend` verbatim;
    callers depend on the Protocol, not on this concrete type. Construction
    invariant: ``backends`` length ≥ 1 (a single-entry list is the
    degenerate single-backend pass-through path).

    Args:
        backends: Ordered list of concrete :class:`ChatBackend` instances.
            Position 0 is the primary; position N-1 is the last-resort.
        tier_name: Configured tier label (``"frontier"``, ``"mid"``, ...);
            used only to thread through into :class:`AllModelsFailedError`
            context and WARNING-log records.
        max_retries_per_backend: D-20-10 budget. Default 1; set to 0 to
            disable retries entirely (operator escape hatch, e.g. tests).
        reraise_member_error: When the walk is exhausted, raise the last
            member's own exception instead of :class:`AllModelsFailedError`.
            :func:`single_backend_chain` sets it so a lone backend put behind
            the chain for its retry (R9-336) fails exactly as it did bare.
        retry_after_cap_s: The longest Retry-After a rate limit may ask for and
            still be waited out with a same-model retry; above it the backend is
            given up at once. Default: the D-20-9 cutoff (2 s).
            :func:`single_backend_chain` raises it, since a chain of one has
            nowhere else to go.
    """

    def __init__(
        self,
        backends: list[ChatBackend],
        *,
        tier_name: str | None = None,
        max_retries_per_backend: int = _DEFAULT_MAX_RETRIES_PER_BACKEND,
        reraise_member_error: bool = False,
        retry_after_cap_s: float = _RATE_LIMIT_RETRY_AFTER_CUTOFF_S,
        first_reply_timeout_s: float | None = None,
    ) -> None:
        if not backends:
            msg = "MultiModelChatBackend requires at least one backend"
            raise ValueError(msg)
        self._backends: list[ChatBackend] = backends
        self._tier_name: str | None = tier_name
        self._max_retries: int = max_retries_per_backend
        self._reraise_member_error: bool = reraise_member_error
        self._retry_after_cap_s: float = retry_after_cap_s
        self._first_reply_timeout_s: float | None = first_reply_timeout_s
        # R9-223: NO per-call state lives here. One chain serves every conversation
        # on its tier, so an attempt ledger stored on it (removed in R9-223) could be
        # reset by a concurrent call before the first call read it. Each call's
        # served identity and attempt history ride its own result instead
        # (``ServedCall`` on the response and on every chunk).

    # ------------------------------------------------------------------ #
    # ChatBackend Protocol properties — delegate to PRIMARY backend.
    # ------------------------------------------------------------------ #

    def with_backends(self, backends: list[ChatBackend]) -> MultiModelChatBackend:
        """A chain for the same tier (its name and first-reply limit) over other members.

        For callers that reorder or front a tier's chain: building a new one by hand
        silently drops the limit. The retry settings are not carried: the non-default
        ones belong to a one-member chain (:func:`single_backend_chain`).
        """
        return MultiModelChatBackend(
            backends,
            tier_name=self._tier_name,
            first_reply_timeout_s=self._first_reply_timeout_s,
        )

    @property
    def first_reply_timeout_s(self) -> float | None:
        """How long a streaming member may take to start its reply; ``None`` is no limit."""
        return self._first_reply_timeout_s

    @property
    def tier_name(self) -> str | None:
        """Configured tier label passed at construction (read-only).

        T17 wiring + TurnLog instrumentation read this to surface the tier
        in fallback-chain audit fields.
        """
        return self._tier_name

    @property
    def backends(self) -> list[ChatBackend]:
        """Composed backends in fallback order (read-only view)."""
        return self._backends

    @property
    def provider_name(self) -> str:
        """Primary backend's provider; not the currently-active one."""
        return self._backends[0].provider_name

    @property
    def model_name(self) -> str:
        """Primary backend's model; not the currently-active one."""
        return self._backends[0].model_name

    @property
    def supports_native_tools(self) -> bool:
        """``True`` iff ANY backend in the chain supports native tools.

        Permissive ceiling: at call time the wrapper dispatches to whichever
        backend serves the request (primary on success; any of the secondaries
        if fallback fires). If ANY backend supports native tools, the wrapper
        can deliver native tool_calls — so the runtime must treat the wrapper
        as native-capable and append the ``assistant`` message carrying
        ``tool_calls`` to history per the OpenAI/Anthropic protocol.

        Earlier ``all(...)`` semantics surfaced a production bug 2026-06-10
        19:44 UTC: in a mixed chain (e.g., nvidia + deepseek + openai where
        one specific model wasn't in the native-tools allow-list), the wrapper
        reported False; the runtime skipped the ``assistant_with_tool_calls``
        append; ``format_tool_result`` still emitted ``role="tool"``; the next
        round's history had an orphaned tool message → DeepSeek 400
        ("Messages with role 'tool' must be a response to a preceding message
        with 'tool_calls'"). The active backend's own ``supports_native_tools``
        still gates whether THAT backend uses native vs shim for the call;
        the wrapper just promises "at least one of us can".
        """
        return any(getattr(b, "supports_native_tools", False) for b in self._backends)

    @property
    def supports_vision(self) -> bool:
        """``True`` iff ANY backend in the chain supports vision.

        Same permissive-ceiling rationale as :attr:`supports_native_tools` —
        the wrapper dispatches to whichever backend serves the request; if any
        one supports vision, the wrapper can serve a vision-bearing turn (via
        fallback if the primary doesn't). Callers requesting vision still get
        a fail-loud :class:`BackendVisionNotSupportedError` from the active
        backend if NONE of the chain supports it.
        """
        return any(getattr(b, "supports_vision", False) for b in self._backends)

    # ------------------------------------------------------------------ #
    # ChatBackend Protocol — non-streaming chat.
    # ------------------------------------------------------------------ #

    async def chat(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        stop: list[str] | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> ChatResponse:
        """Walk backends per D-20-9 / D-20-10 / D-20-12; return first success.

        ``top_p`` / ``top_k`` are forwarded verbatim to each wrapped backend
        (each backend applies its own provider-support rules).

        Raises:
            AllModelsFailedError: every backend exhausted its per-bucket path.
            Any SURFACE-bucket exception: short-circuits the walk.
        """
        # The per-backend records for this call's AllModelsFailedError (local: R9-223).
        attempts: list[AttemptRecord] = []
        # Image-workspace cascade: when the request carries an ImageContent
        # block, restrict + order the candidate walk to vision-capable
        # backends. Raises NoVisionCapableModelError if none qualify (honest
        # failure — never a silent text-only dispatch).
        candidates = self._vision_aware_candidates(messages)
        # R9-229: this call's own history of every try, retries included. Local to the
        # call, so a concurrent call on this shared object cannot touch it.
        history: list[BackendAttempt] = []
        # Each member's final error, in walk order (for ``reraise_member_error``).
        failures: list[Exception] = []
        for backend in candidates:
            outcome = await self._try_backend_chat(
                backend,
                messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                stop=stop,
                top_p=top_p,
                top_k=top_k,
                attempts=attempts,
                history=history,
                failures=failures,
            )
            if outcome is not None:
                # R9-223 / R9-227: the served identity rides the response itself. It
                # names the sub-backend that answered, so neither a concurrent call on
                # this shared object nor a vision walk that skipped a backend can move it.
                return outcome.model_copy(update={"served": self._served_by(backend, history)})
        raise self._exhausted_error(attempts, failures)

    # ------------------------------------------------------------------ #
    # ChatBackend Protocol — streaming chat.
    # ------------------------------------------------------------------ #

    def chat_stream(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        stop: list[str] | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Walk backends per D-20-9 / D-20-10 / D-20-12; relay chunks.

        ``top_p`` / ``top_k`` are forwarded verbatim to each wrapped backend.

        Two-phase semantics (R9-033 refinement): once a backend's stream
        emits its first PAYLOAD chunk (non-whitespace ``delta`` or a
        ``tool_call_delta``) the wrapper is committed to that backend —
        partial output cannot be unstreamed. Errors raised AFTER that
        commit surface directly to the caller (no fallback). Errors raised
        BEFORE it follow the D-20-9 classifier (retry/fallback/surface),
        and a stream that completes cleanly WITHOUT ever emitting a payload
        chunk is an empty completion — a provider failure that engages the
        same retry-then-fallback walk (never a silent empty reply).
        """
        return self._chat_stream_walk(
            messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            stop=stop,
            top_p=top_p,
            top_k=top_k,
        )

    async def _chat_stream_walk(
        self,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None,
        temperature: float,
        max_tokens: int,
        stop: list[str] | None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        # The per-backend records for this call's AllModelsFailedError (local: R9-223).
        attempts: list[AttemptRecord] = []
        # Image-workspace cascade — same vision-aware candidate restriction as
        # chat(); raises NoVisionCapableModelError BEFORE any stream opens.
        candidates = self._vision_aware_candidates(messages)
        # R9-229: this call's own history of every try (see chat()).
        history: list[BackendAttempt] = []
        # Each member's final error, in walk order (for ``reraise_member_error``).
        failures: list[Exception] = []
        for backend in candidates:
            index = self._chain_index(backend)
            retries_left = self._max_retries
            retried = False
            # R9-386: one limit for the member, its retry included. The last member has
            # none: a late reply is better than none.
            deadline = (
                None
                if self._first_reply_timeout_s is None or backend is candidates[-1]
                else time.perf_counter() + self._first_reply_timeout_s
            )
            while True:
                started = time.perf_counter()
                is_retry = retried
                # R9-033: commitment is now keyed on the first PAYLOAD chunk
                # (non-whitespace delta or a tool-call delta), not on the first
                # chunk of any kind. Payload-less chunks (usage-only finals,
                # reasoning-only deltas, whitespace) are held back until a
                # payload chunk commits the stream; a stream that completes
                # cleanly WITHOUT ever committing is an empty completion — a
                # provider failure that walks the same retry-then-fallback
                # path as any other transient ProviderError (the held-back
                # chunks are discarded: they carried no user-visible reply).
                committed = False
                # R9-223: set at commit, stamped on every chunk yielded from then on.
                served: ServedCall | None = None
                pending: list[StreamChunk] = []
                # R9-090: the streamed half of the repetition guard. Once text has
                # been yielded it cannot be taken back, so unlike the non-streaming
                # path this CANNOT fail over -- the honest intervention is to stop
                # digging. A model cycling to its 4096-token cap sends the user
                # thousands of tokens of salad in the persona's voice and bills for
                # every one; cutting the stream at the point the collapse is certain
                # leaves a short, obviously-wrong reply instead of a long one, and
                # stops paying for the rest. Truncating garbage is never worse than
                # more garbage, which is why this needs no fallback decision.
                seen: list[str] = []
                degenerate = False
                try:
                    stream = backend.chat_stream(
                        messages,
                        tools=tools,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        stop=stop,
                        top_p=top_p,
                        top_k=top_k,
                    )
                    while True:
                        try:
                            chunk = await self._next_chunk(
                                stream, backend, None if committed else deadline
                            )
                        except StopAsyncIteration:
                            break
                        if not committed:
                            if not self._chunk_has_payload(chunk):
                                pending.append(chunk)
                                continue
                            committed = True
                            history.append(
                                self._attempt(index, backend, None, retry=is_retry, started=started)
                            )
                            served = self._served_by(backend, history)
                            for held in pending:
                                yield held.model_copy(update={"served": served})
                            pending.clear()
                        yield chunk.model_copy(update={"served": served})
                        if chunk.delta:
                            seen.append(chunk.delta)
                            # The check is O(words), so it runs on a cadence rather
                            # than per token; the collapse runs for thousands of
                            # tokens, so a coarse cadence still catches it early.
                            if len(seen) % _DEGENERATE_CHECK_EVERY == 0 and (
                                is_degenerate_repetition("".join(seen))
                            ):
                                degenerate = True
                                break
                    if degenerate:
                        words = "".join(seen).split()
                        _LOG.warning(
                            "stream cut: completion collapsed into repetition "
                            "provider={provider} model={model} words={words} distinct={distinct}",
                            provider=backend.provider_name,
                            model=backend.model_name,
                            words=len(words),
                            distinct=len(set(words)),
                        )
                        return
                    if committed:
                        # Stream completed cleanly — done with the whole wrapper.
                        return
                    raise EmptyCompletionError(
                        "backend stream completed with no content and no tool calls",
                        context={
                            "provider": backend.provider_name,
                            "model": backend.model_name,
                        },
                    )
                except Exception as exc:  # noqa: BLE001 — classifier branches below
                    if committed:
                        # Past the point of no return — surface verbatim.
                        self._record_attempt(backend, exc, retried, attempts)
                        raise
                    history.append(
                        self._attempt(
                            index,
                            backend,
                            exc,
                            retry=is_retry,
                            started=started,
                            usage=self._held_usage(pending),
                        )
                    )
                    action = self._classify(exc)
                    if action == _SURFACE:
                        self._record_attempt(backend, exc, retried, attempts)
                        raise
                    if action == _RETRY_THEN_FALLBACK and retries_left > 0:
                        retries_left -= 1
                        retried = True
                        retry_number = self._max_retries - retries_left
                        await asyncio.sleep(self._compute_retry_sleep(exc, retry_number))
                        continue
                    self._log_fallback(backend, exc, action)
                    self._record_attempt(backend, exc, retried, attempts)
                    failures.append(exc)
                    break  # advance to next backend
        raise self._exhausted_error(attempts, failures)

    async def _next_chunk(
        self, stream: AsyncIterator[StreamChunk], backend: ChatBackend, deadline: float | None
    ) -> StreamChunk:
        """The stream's next chunk, or :class:`FirstReplyTimeoutError` past ``deadline``.

        ``deadline`` is on the ``time.perf_counter`` clock; ``None`` waits as long as the
        provider client does. A timeout cancels the read, which ends the stream.
        """
        if deadline is None:
            return await anext(stream)
        limit = asyncio.timeout(max(0.0, deadline - time.perf_counter()))
        try:
            async with limit:
                return await anext(stream)
        except TimeoutError as exc:
            if not limit.expired():
                raise  # the provider's own, not this limit
            raise FirstReplyTimeoutError(
                "backend did not start its reply in time",
                context={
                    "provider": backend.provider_name,
                    "model": backend.model_name,
                    "limit_s": str(self._first_reply_timeout_s),
                },
            ) from exc

    @staticmethod
    def _served_by(backend: ChatBackend, history: list[BackendAttempt]) -> ServedCall:
        """The served identity of ``backend`` for one call (R9-223), with its history.

        The configured ``provider_name`` / ``model_name`` of the sub-backend that
        answered, which is what the price tables key on. A chain is never nested inside
        another chain (the tier registry composes sub-backends only), so the identity
        of the answering sub-backend is the identity of the call.
        """
        return ServedCall(
            provider=backend.provider_name, model=backend.model_name, attempts=tuple(history)
        )

    def _chain_index(self, backend: ChatBackend) -> int:
        """``backend``'s position in the configured chain (by identity, not the walk)."""
        return next(i for i, member in enumerate(self._backends) if member is backend)

    @staticmethod
    def _attempt(
        index: int,
        backend: ChatBackend,
        exc: Exception | None,
        *,
        retry: bool,
        started: float,
        usage: TokenUsage | None = None,
    ) -> BackendAttempt:
        """One try's record (R9-229): class name only, never the message (D-20-9)."""
        return BackendAttempt(
            index=index,
            provider=backend.provider_name,
            model=backend.model_name,
            error_class=None if exc is None else type(exc).__name__,
            status_code=None if exc is None else _status_code(exc),
            retry=retry,
            elapsed_ms=max(0.0, (time.perf_counter() - started) * 1000.0),
            usage=usage,
        )

    @staticmethod
    def _held_usage(pending: list[StreamChunk]) -> TokenUsage | None:
        """The usage a stream reported before failing uncommitted (an empty completion)."""
        return next((c.usage for c in reversed(pending) if c.usage is not None), None)

    @staticmethod
    def _chunk_has_payload(chunk: StreamChunk) -> bool:
        """``True`` iff the chunk carries part of an actual reply (R9-033).

        Payload = non-whitespace text delta OR a tool-call delta. Usage-only
        finals, reasoning-only deltas, and whitespace do NOT commit the
        stream — a completion made solely of those is an empty completion.
        """
        return bool(chunk.delta.strip()) or chunk.tool_call_delta is not None

    # ------------------------------------------------------------------ #
    # Single-backend attempt loop (non-streaming).
    # ------------------------------------------------------------------ #

    async def _try_backend_chat(
        self,
        backend: ChatBackend,
        messages: list[ConversationMessage],
        *,
        tools: list[ToolSpec] | None,
        temperature: float,
        max_tokens: int,
        stop: list[str] | None,
        attempts: list[AttemptRecord],
        history: list[BackendAttempt],
        failures: list[Exception],
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> ChatResponse | None:
        """Try a single backend with D-20-10 bounded same-model retry.

        Returns:
            :class:`ChatResponse` on success; ``None`` when the wrapper
            should fall through to the next backend.

        Raises:
            The original exception: when the classifier bucketed it as
                SURFACE (no more backends tried).
        """
        index = self._chain_index(backend)
        retries_left = self._max_retries
        retried = False
        while True:
            started = time.perf_counter()
            is_retry = retried
            # Usage a completion reported before it was rejected as empty or degenerate.
            failed_usage: TokenUsage | None = None
            try:
                response = await backend.chat(
                    messages,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stop=stop,
                    top_p=top_p,
                    top_k=top_k,
                )
                # R9-033: nothing-at-all is not a reply. A completion with no
                # non-whitespace text AND no tool calls is a provider failure —
                # raise into the classifier below so it walks the same
                # retry-then-fallback path as any other transient ProviderError.
                if not response.content.strip() and not response.tool_calls:
                    failed_usage = response.usage
                    raise EmptyCompletionError(
                        "backend returned a completion with no content and no tool calls",
                        context={
                            "provider": backend.provider_name,
                            "model": backend.model_name,
                        },
                    )
                # R9-090: the opposite failure with the same worthlessness. A model
                # that collapses into a repetition loop runs to the output cap and
                # the result is delivered in the persona's own voice, which reads
                # as the product being broken rather than busy. Raised into the
                # same classifier as an empty completion so the next model in the
                # chain answers instead.
                if is_degenerate_repetition(response.content):
                    words = response.content.split()
                    failed_usage = response.usage
                    raise DegenerateCompletionError(
                        "backend returned a completion that collapsed into repetition",
                        context={
                            "provider": backend.provider_name,
                            "model": backend.model_name,
                            "words": str(len(words)),
                            "distinct_words": str(len(set(words))),
                        },
                    )
                history.append(self._attempt(index, backend, None, retry=is_retry, started=started))
                return response
            except Exception as exc:  # noqa: BLE001 — classifier branches below
                history.append(
                    self._attempt(
                        index, backend, exc, retry=is_retry, started=started, usage=failed_usage
                    )
                )
                action = self._classify(exc)
                if action == _SURFACE:
                    self._record_attempt(backend, exc, retried, attempts)
                    raise
                if action == _RETRY_THEN_FALLBACK and retries_left > 0:
                    retries_left -= 1
                    retried = True
                    retry_number = self._max_retries - retries_left
                    await asyncio.sleep(self._compute_retry_sleep(exc, retry_number))
                    continue
                # FALLBACK-NO-RETRY, or RETRY-THEN-FALLBACK with budget gone.
                self._log_fallback(backend, exc, action)
                self._record_attempt(backend, exc, retried, attempts)
                failures.append(exc)
                return None

    # ------------------------------------------------------------------ #
    # Vision-aware candidate selection (image-workspace cascade).
    # ------------------------------------------------------------------ #

    @staticmethod
    def _request_has_image(messages: list[ConversationMessage]) -> bool:
        """Return ``True`` iff any message carries an :class:`ImageContent` block.

        A turn is a "vision request" when at least one message's list-form
        ``content`` holds an image reference. The text-only path (every
        message ``content`` is ``str``) returns ``False`` and skips all
        vision reordering — back-compat by construction.
        """
        return any(
            isinstance(m.content, list) and any(isinstance(b, ImageContent) for b in m.content)
            for m in messages
        )

    def _vision_aware_candidates(self, messages: list[ConversationMessage]) -> list[ChatBackend]:
        """Order the candidate walk for the request's modality.

        Text-only requests keep the configured order verbatim (criterion:
        first-candidate fallback is unchanged). Image-bearing requests are
        restricted to vision-capable candidates (in configured order) so an
        image turn on a ``[non-vision, vision]`` tier dispatches to the
        vision backend — and never silently lands text-only on a non-vision
        primary.

        Args:
            messages: The request messages about to be dispatched.

        Returns:
            The ordered list of candidate backends to walk.

        Raises:
            NoVisionCapableModelError: The request carries an image but no
                composed candidate reports ``supports_vision`` — the honest
                failure the runtime surfaces to the user.
        """
        if not self._request_has_image(messages):
            return self._backends
        vision_capable = [b for b in self._backends if bool(getattr(b, "supports_vision", False))]
        if not vision_capable:
            image_count = sum(
                sum(1 for b in m.content if isinstance(b, ImageContent))
                for m in messages
                if isinstance(m.content, list)
            )
            raise NoVisionCapableModelError(
                "no vision-capable model is configured in this tier",
                context={
                    "tier": self._tier_name or "",
                    "image_count": str(image_count),
                    "candidate_count": str(len(self._backends)),
                },
            )
        return vision_capable

    # ------------------------------------------------------------------ #
    # Classifier (D-20-9).
    # ------------------------------------------------------------------ #

    def _classify(self, exc: Exception) -> str:
        """Bucket an exception: the D-20-9 table, then the provider's own retry verdict.

        A provider may send ``x-should-retry`` (carried as ``context["should_retry"]``,
        R9-336). It can only make the chain more careful, never bolder than D-20-9:

        * ``false`` always wins: no same-model retry (the walk goes on as the table says).
        * ``true`` may only turn a FALLBACK-NO-RETRY into a same-model retry, and only
          for a generic :class:`ProviderError` or a :class:`BackendTimeoutError`. A
          refused key, a missing or unavailable model, a missing credential, a monetary
          or quota rate limit and a Retry-After above the cap keep their bucket (their
          classes are all more specific than a generic ProviderError), and a SURFACE (a
          bad request, which is how a content filter refusal arrives) is never changed.
          Nor is any 400: an upstream provider's 400 that falls back (R9-381) is never
          made a same-model retry.
        """
        action = self._classify_bucket(exc)
        if not isinstance(exc, PersonaError):
            return action
        verdict = exc.context.get("should_retry", "")
        if verdict == "false":
            return _FALLBACK_NO_RETRY if action == _RETRY_THEN_FALLBACK else action
        if (
            verdict == "true"
            and action == _FALLBACK_NO_RETRY
            and (type(exc) is ProviderError or isinstance(exc, BackendTimeoutError))
            and _status_code(exc) != 400  # noqa: PLR2004 (R9-381, see the docstring)
        ):
            return _RETRY_THEN_FALLBACK
        return action

    def _classify_bucket(self, exc: Exception) -> str:
        """Bucket an exception per the D-20-9 lock table.

        Maps to one of ``RETRY-THEN-FALLBACK`` / ``FALLBACK-NO-RETRY`` /
        ``SURFACE``. Non-:class:`PersonaError` exceptions (programmer bugs)
        always SURFACE — the wrapper never papers over them with fallback.
        """
        # R9-386: the member used up its whole limit, so there is no time for a retry.
        if isinstance(exc, FirstReplyTimeoutError):
            return _FALLBACK_NO_RETRY

        # Transient timeouts always retry-then-fallback.
        if isinstance(exc, BackendTimeoutError):
            return _RETRY_THEN_FALLBACK

        # R9-033: an empty completion (no non-whitespace text, no tool calls)
        # is a provider flake — retry the same model once, then fall through.
        # Never SURFACE: nothing-at-all must not flow onward as a reply.
        if isinstance(exc, EmptyCompletionError):
            return _RETRY_THEN_FALLBACK

        # R9-090: a repetition collapse is a property of the MODEL, not of the
        # moment -- the same prompt on the same model collapses again. So unlike
        # an empty completion it does NOT retry the same backend; it falls
        # straight through to the next one. Retrying would pay a second full-cap
        # generation to receive the same garbage.
        if isinstance(exc, DegenerateCompletionError):
            return _FALLBACK_NO_RETRY

        # Rate limits split by Retry-After cutoff + monetary-reason context.
        if isinstance(exc, RateLimitError):
            return self._classify_rate_limit(exc)

        # Image-workspace cascade: a vision-flagged candidate that still
        # REFUSES the image (e.g. missing workspace_root, or a model the
        # matrix marks vision but the provider rejects this image) must FALL
        # THROUGH to the next vision-capable candidate — never SURFACE as a
        # hard error that drops the turn. The candidate walk was already
        # restricted to vision-capable backends (_vision_aware_candidates);
        # if they all refuse, the wrapper exhausts to AllModelsFailedError.
        if isinstance(exc, BackendVisionNotSupportedError):
            return _FALLBACK_NO_RETRY

        # Auth / model-missing / model-unavailable / runtime cred-missing all
        # FALLBACK-NO-RETRY. (Auth covers D-20-12 cross-provider
        # SKIP-AND-FALLBACK case.) R9-073a: ModelUnavailableError (403
        # plan/entitlement denial, e.g. Cloudflare "not available on the
        # Workers Free plan") is permanent for THIS model — retrying it is
        # pointless — but the whole point of a multi-model tier is that the
        # operator listed alternates for exactly this case, so it skips
        # straight to the next backend rather than surfacing and killing the
        # turn.
        if isinstance(exc, AuthenticationError | ModelNotFoundError | ModelUnavailableError):
            return _FALLBACK_NO_RETRY
        if isinstance(exc, ProviderCredentialMissingError):
            return _FALLBACK_NO_RETRY

        # Generic ProviderError — split by HTTP status when known.
        if isinstance(exc, ProviderError):
            return self._classify_provider_error(exc)

        # Anything else (non-PersonaError programmer bug) → surface verbatim.
        return _SURFACE

    def _classify_rate_limit(self, exc: RateLimitError) -> str:
        """D-20-9 row 3: Retry-After above the cap OR monetary reason → FALLBACK-NO-RETRY.

        The cap is 2 s for a chain (D-20-9) and 10 s for a chain of one (R9-336).
        """
        ctx = exc.context
        reason = ctx.get("reason", "")
        if reason in {"insufficient_quota", "credits_expired"}:
            return _FALLBACK_NO_RETRY
        retry_after_raw = ctx.get("retry_after_s", "")
        if retry_after_raw:
            try:
                if float(retry_after_raw) > self._retry_after_cap_s:
                    return _FALLBACK_NO_RETRY
            except ValueError:
                # Malformed header — treat as missing; default to retry path.
                pass
        return _RETRY_THEN_FALLBACK

    @staticmethod
    def _classify_provider_error(exc: ProviderError) -> str:
        """D-20-9 ProviderError split — status / content-policy aware."""
        ctx = exc.context
        # SURFACE-bucket overrides: explicit content policy & 422 validation.
        if ctx.get("reason") == "content_policy_violation":
            return _SURFACE
        # R9-124: a retired model walks the chain; it is never a reason to stop.
        if _is_retired_model_error(exc):
            return _FALLBACK_NO_RETRY
        status_raw = ctx.get("status_code", "")
        if status_raw:
            try:
                status = int(status_raw)
            except ValueError:
                return _SURFACE
            if status in _TRANSIENT_STATUS_CODES:
                return _RETRY_THEN_FALLBACK
            # R9-381: OpenRouter passes an upstream provider's 400 through, outages
            # included ("DEGRADED function cannot be invoked"); only a named outage walks on.
            if status == 400 and ctx.get("upstream_provider"):  # noqa: PLR2004
                return _classify_upstream_400(exc)
            # 400 generic / 413 payload-too-large / 422 validation → SURFACE.
            return _SURFACE
        # A statusless body that SAYS it is busy is transient: retry once, then walk the
        # chain. Checked only when no status was supplied, so a coded response is still
        # classified by its code alone.
        if _is_overloaded_error(exc):
            return _RETRY_THEN_FALLBACK
        # Any other ProviderError with no status_code context — conservative SURFACE.
        return _SURFACE

    # ------------------------------------------------------------------ #
    # Logging + bookkeeping.
    # ------------------------------------------------------------------ #

    def _log_fallback(self, backend: ChatBackend, exc: Exception, action: str) -> None:
        """Emit a structured WARNING per D-20-12 (auth) + D-20-15 (cred-missing).

        All fallback events log at WARNING — the silent-mask risk is the
        whole reason D-20-12 chose SKIP-AND-FALLBACK over surface-immediately.

        A chain of one (R9-336) has nothing to fall back to, so it says so, and logs
        only the error's class and status: the message can carry the provider's
        response body. An upstream provider's 400 (R9-381) logs its status, verdict and
        matched marker instead of the message, for the same reason.
        """
        if len(self._backends) == 1:
            _LOG.warning(
                "model call failed, no fallback configured",
                tier=self._tier_name or "",
                provider=backend.provider_name,
                model=backend.model_name,
                error_class=type(exc).__name__,
                status_code=_status_code(exc),
            )
            return
        if (
            isinstance(exc, PersonaError)
            and _status_code(exc) == 400  # noqa: PLR2004 (R9-381)
            and exc.context.get("upstream_provider")
        ):
            # R9-381: an upstream provider's 400 carries the upstream's body, which can
            # echo the user's words. Log the verdict and the matched marker, never the body.
            verdict, marker = _upstream_400_verdict(exc)
            _LOG.warning(
                "multi_model fallback engaged",
                tier=self._tier_name or "",
                provider=backend.provider_name,
                model=backend.model_name,
                action=action,
                error_class=type(exc).__name__,
                status_code=400,
                upstream_provider=exc.context.get("upstream_provider", ""),
                verdict=verdict,
                marker=marker,
            )
            return
        _LOG.warning(
            "multi_model fallback engaged",
            tier=self._tier_name or "",
            provider=backend.provider_name,
            model=backend.model_name,
            action=action,
            error_class=type(exc).__name__,
            error_message=str(exc),
        )

    @staticmethod
    def _record_attempt(
        backend: ChatBackend,
        exc: Exception,
        retried: bool,
        attempts: list[AttemptRecord],
    ) -> None:
        """Append a frozen :class:`AttemptRecord` summarising this backend's outcome."""
        status = _status_code(exc)
        attempts.append(
            AttemptRecord(
                provider=backend.provider_name,
                model=backend.model_name,
                last_error_class=type(exc).__name__,
                last_error_status_code=status,
                retried_same_model=retried,
            )
        )

    def _exhausted_error(
        self, attempts: list[AttemptRecord], failures: list[Exception]
    ) -> Exception:
        """The error a walk that served nothing raises.

        :class:`AllModelsFailedError` (D-20-16), unless this chain stands in for a lone
        backend (``reraise_member_error``): then the member's own last error, so callers
        that handle a provider failure see the error the bare backend raised (R9-336).
        """
        if self._reraise_member_error and failures:
            return failures[-1]
        return self._build_exhausted_error(attempts)

    def _build_exhausted_error(self, attempts: list[AttemptRecord]) -> AllModelsFailedError:
        """Construct the terminal :class:`AllModelsFailedError` (D-20-16)."""
        final_cls = attempts[-1].last_error_class if attempts else ""
        unusable = {error.__name__ for error in _UNUSABLE_REPLIES}
        return AllModelsFailedError(
            "every backend in MultiModelChatBackend exhausted",
            context={
                "tier": self._tier_name or "",
                "attempt_count": str(len(attempts)),
                "attempts_json": str([asdict(a) for a in attempts]),
                "final_error_class": final_cls,
                "unusable_replies": str(sum(a.last_error_class in unusable for a in attempts)),
            },
        )

    # ------------------------------------------------------------------ #
    # Retry sleep computation (D-20-10).
    # ------------------------------------------------------------------ #

    def _compute_retry_sleep(self, exc: Exception, retry_number: int = 1) -> float:
        """D-20-10: 200ms baseline doubling per retry, jittered ±50%; honour Retry-After.

        ``retry_number`` counts this backend's retries in the call (1 for the first).
        The first retry waits the D-20-10 baseline, so a chain's single retry is
        unchanged; a chain of one, which retries twice (R9-336), waits twice as long
        before its second.

        If the exception is a :class:`RateLimitError` carrying a ``retry_after_s``
        within the D-20-9 cutoff, the provider's hint replaces the baseline (still
        jittered ±50% to avoid thundering-herd alignment across colocated workers).
        A longer hint reaches here only in a chain of one (cap 10 s): it is waited out
        in full, the jitter only ever adding to it, by at most 10% or 1 s.
        """
        base = _RETRY_BASE_SLEEP_S * (2.0 ** max(0, retry_number - 1))
        hinted = _retry_after_s(exc)
        if hinted is not None and _RATE_LIMIT_RETRY_AFTER_CUTOFF_S < hinted <= (
            self._retry_after_cap_s
        ):
            extra = min(hinted * _LONG_WAIT_JITTER_FRAC, _LONG_WAIT_JITTER_MAX_S)
            return hinted + extra * random.random()  # noqa: S311 (not crypto)
        if hinted is not None and 0.0 < hinted <= _RATE_LIMIT_RETRY_AFTER_CUTOFF_S:
            base = hinted
        jitter = base * _RETRY_JITTER_FRAC * (2.0 * random.random() - 1.0)  # noqa: S311 (not crypto)
        return max(0.0, base + jitter)


def _retry_after_s(exc: Exception) -> float | None:
    """The Retry-After seconds a :class:`RateLimitError` carries, or ``None``."""
    if not isinstance(exc, RateLimitError):
        return None
    raw = exc.context.get("retry_after_s", "")
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


def single_backend_chain(backend: ChatBackend, *, tier_name: str | None = None) -> ChatBackend:
    """Put a lone provider backend behind a one-member chain (R9-336, D-20-10).

    The provider SDK clients are built with ``max_retries=0`` so the chain is the only
    retry layer. A backend used on its own (a tier of one model, the authoring override,
    the CLI) would then have no retry at all; behind a one-member chain it gets the
    retries the SDK used to give it: two same-model retries with a growing wait, and a
    rate limit's Retry-After of up to 10 s waited out rather than failed on (a chain of
    two or more keeps D-20-10's single retry: falling back is its resilience). Every try
    lands in the call's attempt history
    (``ServedCall.attempts``), so a failed try that reported tokens is charged like one
    in a longer chain. A failure that exhausts the chain raises the member's own error,
    as the bare backend did, not :class:`AllModelsFailedError`.

    Left as it is: a chain (never nested, see :meth:`MultiModelChatBackend._served_by`)
    and a local backend (``ollama`` / ``local``), which D-20-18 keeps out of chains.

    Args:
        backend: The backend to wrap.
        tier_name: The tier it serves, for logs and error context; ``None`` off-tier.

    Returns:
        A one-member :class:`MultiModelChatBackend`, or ``backend`` itself.
    """
    if isinstance(backend, MultiModelChatBackend) or backend.provider_name in LOCAL_PROVIDERS:
        return backend
    return MultiModelChatBackend(
        [backend],
        tier_name=tier_name,
        max_retries_per_backend=_LONE_MAX_RETRIES,
        reraise_member_error=True,
        retry_after_cap_s=_LONE_RETRY_AFTER_CAP_S,
    )
