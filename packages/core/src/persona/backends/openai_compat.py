"""OpenAI-compatible chat backend.

One class that handles every provider exposing an OpenAI-shaped chat API:

* **Anthropic** via the official ``anthropic`` SDK (``AsyncAnthropic``) so we
  keep native Anthropic features (extended thinking, prompt caching) for
  spec 05 to opt into via ``**kwargs``-style pass-through.
* **OpenAI**, **DeepSeek**, **Groq**, **Together** via the official ``openai``
  SDK (``AsyncOpenAI`` with a per-provider ``base_url``).

The class detects the provider at construction, dispatches internally, and
unifies the response shape behind :class:`ChatResponse` / :class:`StreamChunk`.

See ``docs/specs/spec_02/decisions.md`` for the relevant decisions:
* D-02-7 — native-tools capability matrix
* D-02-8 — ``retry_after_s`` extraction from headers
* D-02-13 — two SDKs in core deps
* D-02-18 — OpenAI streaming requires ``stream_options={"include_usage": True}``
"""

from __future__ import annotations

import base64
import json
import math
import time
from typing import TYPE_CHECKING, Any, Final, Literal

import anthropic
import httpx
import openai

from persona.backends._text_tool_calls import (
    TextToolCallFilter,
    strip_text_tool_calls,
)
from persona.backends._tool_shim import (
    ShimState,
    new_shim_state,
    parse_tool_call_delta,
    parse_tool_calls,
    render_tool_instructions,
)
from persona.backends.config import DEFAULT_BASE_URLS, BackendConfig
from persona.backends.errors import (
    AuthenticationError,
    BackendTimeoutError,
    BackendVisionNotSupportedError,
    ModelNotFoundError,
    ModelUnavailableError,
    ProviderError,
    RateLimitError,
)
from persona.backends.prompt_cache import PromptCacheHints, read_cache_hints
from persona.backends.types import (
    ChatResponse,
    StreamChunk,
    TokenUsage,
    ToolCallDelta,
    ToolSpec,
)
from persona.backends.types import (
    ReasoningBlock as ReasoningBlock,  # re-export hook for downstream typing
)
from persona.logging import get_logger
from persona.schema.content import ImageContent, TextContent
from persona.schema.tools import ToolCall

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection
    from pathlib import Path

    from persona.schema.conversation import ConversationMessage


__all__ = ["OpenAICompatibleBackend"]


_LOG = get_logger("backends.openai_compat")

#: How long one question for a stopped call's cost may take (TC0).
_GENERATION_TIMEOUT_S: Final[float] = 5.0


# Per-provider native-tools allow-list (D-02-7). Models not listed silently
# use the prompt-based shim. Default "all" for Anthropic and OpenAI.
_NATIVE_TOOLS_CAPABILITY: dict[str, frozenset[str] | Literal["all"]] = {
    "anthropic": "all",
    "openai": "all",
    "deepseek": frozenset(
        {
            "deepseek-chat",
            "deepseek-v3",
            "deepseek-v3.2",
            "deepseek-v4",
            "deepseek-r1-0528",
        }
    ),
    "groq": frozenset(
        {
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "meta-llama/llama-4-scout-17b-16e-instruct",
            "qwen/qwen3-32b",
            # R9-115: the live replacements. Native tool calling verified with a real
            # tool-call round trip against each, not inferred from the model card.
            # Absence here is silent: the model still serves, but every tool call
            # degrades to the text shim (R9-068), which is a quality cliff nothing
            # reports.
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
        }
    ),
    "together": frozenset(),  # opt-in only; default off
    "nvidia": frozenset(
        {
            "nvidia/llama-3.3-nemotron-super-49b-v1.5",
            "nvidia/nemotron-3-super-120b-a12b",
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
            # R9-105: the frontier model. Publishes tool calling + structured output.
            # LOAD-BEARING, not bookkeeping: a model absent from this set resolves
            # ``supports_native_tools=False``, which sends every tool call down the text
            # shim — so the tier where all agentic work happens would quietly lose native
            # tool calling. That mismatch is also what produced R9-068.
            "nvidia/nemotron-3-ultra-550b-a55b",
        }
    ),
    # Spec 22 D-22-10f: exact-slug entries that force tools=True. OpenRouter model
    # strings are full slugs (``anthropic/claude-3.5-sonnet:free``). Everything absent
    # goes through underlying-model inference (tier 3, below), which answers False for
    # every ``:free`` slug and every author without a row. R9-386: that sent the free
    # plan's tool calls down the text shim, so these are listed. Each did a full round
    # trip (call, result, answer) three times out of three on 2026-12-24; add one only
    # after the same test.
    "openrouter": frozenset(
        {
            "nvidia/nemotron-3.5-super-vl:free",
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
            "nvidia/nemotron-3.5-lightning:free",
            # Picks a random free model, and only one that takes tools when tools are sent.
            "openrouter/free",
            # R9-389: the paid plans' models, same test (streamed) on 2026-12-24. Not listed
            # yet: ``google/gemini-2.5-flash-lite``, two passes and then rate limited.
            "z-ai/glm-5.3",
            "z-ai/glm-5.3-flash",
            "deepseek/deepseek-v4-pro-0813",
            "deepseek/deepseek-v4-flash-0731",
            "qwen/qwen3-30b-a3b-instruct-2507",
        }
    ),
    # Cloudflare Workers AI: the OpenAI-compatible endpoint emits native
    # ``tool_calls`` (verified live against ``@cf/zai-org/glm-5.2``). Model ids
    # keep their ``@cf/<vendor>/<model>`` slash-format verbatim; only the
    # function-calling-capable models are listed so others fall back to the
    # prompt shim. Re-verify at deploy as Cloudflare's catalog churns.
    "cloudflare": frozenset(
        {
            "@cf/zai-org/glm-5.2",
            "@cf/meta/llama-4-scout-17b-16e-instruct",
        }
    ),
}


# --- OpenRouter capability inference (Spec 22 D-22-4 + D-22-10) ---
#
# OpenRouter model strings are full slugs: ``author/model[:variant]``. The
# three-tier resolver sits in FRONT of the matrices above:
#   tier 1 — explicit ``openrouter`` row, exact-slug positive override;
#   tier 2 — catalog metadata (``supported_parameters`` / ``input_modalities``),
#            the workhorse, layered in at backend construction by T10/T11;
#   tier 3 — underlying-model inference (this module), the OFFLINE FALLBACK
#            used when the catalog is unavailable or the slug is absent.
# T08 ships tiers 1 + 3 and the reusable helpers; the T10/T11 catalog
# resolver composes tier 1 → tier 2 → tier 3 over these same helpers.

# Author-prefix → existing provider-key map (R-22-4). Only these four author
# prefixes coincide with a populated capability matrix row; all other authors
# (meta-llama, google, mistralai, qwen, ...) have NO row and degrade to the
# conservative shim/no-vision default in tier 3 (the catalog rescues them in
# tier 2 in practice).
_OPENROUTER_AUTHOR_TO_PROVIDER: Final[dict[str, str]] = {
    "anthropic": "anthropic",
    "openai": "openai",
    "deepseek": "deepseek",
    "nvidia": "nvidia",
}

# Documented OpenRouter variant suffixes (R-22-4 / D-22-6). Static variants
# (free/extended/thinking/beta) are separate catalog entries; dynamic variants
# (nitro/floor/exacto/online) are routing transforms. Tier-3 inference strips
# all of them to the base slug; an unknown suffix strips + WARNs (D-22-10d).
_KNOWN_OPENROUTER_VARIANTS: Final[frozenset[str]] = frozenset(
    {"free", "extended", "thinking", "beta", "nitro", "floor", "exacto", "online"}
)


def _matrix_contains(
    matrix: dict[str, frozenset[str] | Literal["all"]], provider: str, name: str
) -> bool:
    """Return whether ``name`` is covered by ``matrix[provider]`` (``"all"`` wins)."""
    capability = matrix.get(provider, frozenset())
    if capability == "all":
        return True
    assert isinstance(capability, frozenset)
    return name in capability


def _explicit_openrouter_entry(
    slug: str, matrix: dict[str, frozenset[str] | Literal["all"]]
) -> bool:
    """Tier 1 — exact-slug positive override in the ``openrouter`` matrix row.

    Returns ``True`` only when an operator has explicitly listed the full
    slug; absence falls through to catalog (tier 2) / inference (tier 3).
    The ``openrouter`` row is never ``"all"`` (D-22-10f), so a plain
    membership test suffices.
    """
    row = matrix.get("openrouter", frozenset())
    assert isinstance(row, frozenset)
    return slug in row


def _infer_openrouter_capability(
    slug: str, *, matrix: dict[str, frozenset[str] | Literal["all"]], is_tools: bool
) -> bool:
    """Tier 3 — underlying-model inference for an OpenRouter slug (R-22-4).

    Conservative by construction (prefers false negatives → prompt shim /
    no image attach), because an optimistic miss surfaces as a hard runtime
    error. Implements: ``:free`` asymmetric conservatism (tools→False per
    verified ``404 No endpoints that support tool use``; vision falls back to
    the base slug — free/paid deltas drop parameters, never input modalities),
    unknown-variant strip+WARN, author-prefix→provider map, and the
    load-bearing DUAL match key (existing rows mix bare names like
    ``deepseek-chat`` and full slugs like ``nvidia/vila``).
    """
    base, _, variant = slug.partition(":")
    author, _, model = base.partition("/")
    if variant == "free" and is_tools:
        return False
    if variant and variant not in _KNOWN_OPENROUTER_VARIANTS:
        _LOG.warning(
            "unknown OpenRouter model variant; stripping to base slug",
            slug=slug,
            variant=variant,
        )
    provider = _OPENROUTER_AUTHOR_TO_PROVIDER.get(author)
    if provider is None:
        # Unmapped author (meta-llama, google, mistralai, ...) → shim default.
        return False
    # Dual match key: try the stripped model name, then the full base slug.
    return _matrix_contains(matrix, provider, model) or _matrix_contains(matrix, provider, base)


def _resolve_openrouter_capability(
    slug: str, *, matrix: dict[str, frozenset[str] | Literal["all"]], is_tools: bool
) -> bool:
    """Resolve an OpenRouter slug's capability via tier 1 → tier 3.

    The catalog tier (tier 2) is composed OVER this function by the T10/T11
    resolver when a catalog is available at construction; at construction
    time without a catalog (Cluster A), capability resolves via the explicit
    override (tier 1) then underlying-model inference (tier 3).
    """
    if _explicit_openrouter_entry(slug, matrix):
        return True
    return _infer_openrouter_capability(slug, matrix=matrix, is_tools=is_tools)


def _native_tools_supported(provider: str, model: str) -> bool:
    """Look up the native-tools capability for a (provider, model) pair."""
    if provider == "openrouter":
        return _resolve_openrouter_capability(model, matrix=_NATIVE_TOOLS_CAPABILITY, is_tools=True)
    return _matrix_contains(_NATIVE_TOOLS_CAPABILITY, provider, model)


# D-13-3 vision capability matrix; verify-at-deploy per T19 close-out.
# D-20-1 (Spec 20): NVIDIA vision tier defaults to VILA / Cosmos (NVIDIA Open
# Model License — no EU carve-out, no anti-distillation) over Llama-3.2-Vision
# (Llama 3.2 Community License §1(a) excludes EU-domiciled developers per R-20-5).
_VISION_CAPABILITY: dict[str, frozenset[str] | Literal["all"]] = {
    "anthropic": "all",
    "openai": frozenset({"gpt-4o", "gpt-4o-mini", "gpt-4-turbo"}),
    "deepseek": frozenset(),
    "groq": frozenset(),
    "together": frozenset(),
    "nvidia": frozenset(
        {
            # T09 entry — omni-modal Nemotron (text/image/video/speech in).
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
            # T13 entries — NVIDIA-owned VLMs verified at build.nvidia.com
            # (Open Model License; no EU carve-out per R-20-5 + D-20-1).
            # VILA family — https://build.nvidia.com/nvidia/vila
            "nvidia/vila",
            # Cosmos Nemotron VLM (VILA's successor per NVIDIA Jan-2025
            # rebranding) — https://build.nvidia.com/nvidia/cosmos-nemotron-34b
            "nvidia/cosmos-nemotron-34b",
            # Cosmos Reason vision-reasoning VLMs for physical-AI workloads.
            # https://build.nvidia.com/nvidia/cosmos-reason1-7b
            # https://build.nvidia.com/nvidia/cosmos-reason2-8b
            "nvidia/cosmos-reason1-7b",
            "nvidia/cosmos-reason2-8b",
        }
    ),
    # Spec 22 D-22-10f: empty OpenRouter override row (see the tools matrix
    # note above). Vision capability resolves via catalog ``input_modalities``
    # (tier 2) or underlying-model inference (tier 3); vision inference for a
    # ``:free`` slug falls back to the base slug (D-22-10c).
    "openrouter": frozenset(),
    # Cloudflare Workers AI multimodal (image-in) chat models. Model ids keep
    # their ``@cf/<vendor>/<model>`` slash-format verbatim. Verify-at-deploy
    # like the NVIDIA row above — Cloudflare's model catalog evolves.
    "cloudflare": frozenset(
        {
            "@cf/zai-org/glm-5.2",
            "@cf/meta/llama-4-scout-17b-16e-instruct",
        }
    ),
}

# D-13-3 "verify-at-deploy" precedent — model IDs above were sourced from a
# build.nvidia.com catalog scan at T13 implementation time. Exact slugs are
# subject to NVIDIA-side rename (the VILA → Cosmos Nemotron consolidation
# announced January 2025 is the most recent example). Operators MUST re-verify
# the four IDs in this constant at deploy time; T25 MAINTENANCE.md row tracks
# the operator re-verification cadence per the D-20-7 event-driven trigger.
_NVIDIA_VISION_MODELS_VERIFY_AT_DEPLOY: Final[frozenset[str]] = frozenset(
    {
        "nvidia/vila",
        "nvidia/cosmos-nemotron-34b",
        "nvidia/cosmos-reason1-7b",
        "nvidia/cosmos-reason2-8b",
    }
)


def vision_supported(provider: str, model: str) -> bool:
    """Look up the vision capability for a (provider, model) pair (D-13-3).

    Public, static, key-free: the same O(1) ``_VISION_CAPABILITY`` lookup the
    :class:`OpenAICompatibleBackend` constructor uses to set its own
    ``supports_vision`` (R1-D-1a). Exposing one function keeps a single source
    of truth — the runtime tier registry reads vision capability without
    instantiating a backend (no API key required), and the router pre-filter
    can never disagree with what the backend enforces at the boundary.
    """
    if provider == "openrouter":
        return _resolve_openrouter_capability(model, matrix=_VISION_CAPABILITY, is_tools=False)
    return _matrix_contains(_VISION_CAPABILITY, provider, model)


def _extract_retry_after_s(headers: Any) -> str | None:  # noqa: ANN401 — SDK type
    """Return ``retry-after`` header value as a string, or None (D-02-8)."""
    if headers is None:
        return None
    try:
        value = headers.get("retry-after") if hasattr(headers, "get") else None
    except (AttributeError, TypeError):
        return None
    if value is None:
        return None
    return str(value)


#: The OpenAI error ``code`` / ``type`` of a 429 that means the account is out of quota.
_INSUFFICIENT_QUOTA = "insufficient_quota"


def _should_retry_hint(exc: BaseException) -> dict[str, str]:
    """The provider's ``x-should-retry`` verdict on a failed call, as error context.

    The SDKs obeyed this header when they retried on their own: ``true`` retried any
    status, ``false`` retried none. With their retries off (R9-336) the model chain
    reads it from ``context["should_retry"]`` instead. Empty when the response
    carried no such header (or there was no response at all).
    """
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return {}
    try:
        value = headers.get("x-should-retry")
    except (AttributeError, TypeError):
        return {}
    if not isinstance(value, str) or value.strip().lower() not in {"true", "false"}:
        return {}
    return {"should_retry": value.strip().lower()}


#: The ``error.message`` OpenRouter puts on an error of the UPSTREAM provider it routed to
#: (R9-381). The upstream's own body rides in ``error.metadata.raw`` and its name in
#: ``error.metadata.provider_name``.
_OPENROUTER_UPSTREAM_MESSAGE: Final[str] = "Provider returned error"

#: The most of the upstream's decoded message carried in the error context (R9-381). Enough
#: for any marker the chain matches; it keeps a huge echoed body out of the context.
_UPSTREAM_MESSAGE_MAX_CHARS: Final[int] = 1000


def _decoded_upstream_message(raw: str) -> str:
    """The upstream's own message from OpenRouter's ``metadata.raw``, decoded (R9-381).

    ``raw`` is the upstream's body as text. When it is JSON, the message is
    ``error.message``, else ``message``, else ``detail`` (the first that is a string), so
    the ``type`` field, echoed request fields and the envelope never reach the chain's
    markers; JSON with none of them gives ``""``. Text that is not JSON is the message.
    Bounded to :data:`_UPSTREAM_MESSAGE_MAX_CHARS`.
    """
    try:
        decoded: object = json.loads(raw)
    except ValueError:
        return raw[:_UPSTREAM_MESSAGE_MAX_CHARS]
    if not isinstance(decoded, dict):
        return ""
    error = decoded.get("error")
    candidates = (
        error.get("message") if isinstance(error, dict) else None,
        decoded.get("message"),
        decoded.get("detail"),
    )
    for candidate in candidates:
        if isinstance(candidate, str):
            return candidate[:_UPSTREAM_MESSAGE_MAX_CHARS]
    return ""


def _upstream_provider_hint(exc: BaseException) -> dict[str, str]:
    """The upstream provider OpenRouter blames for a failed call, as error context.

    OpenRouter reports an error of the provider it routed to as
    ``{"message": "Provider returned error", "metadata": {"provider_name": ..., "raw":
    ...}}`` and passes the upstream's status through, so a provider OUTAGE can arrive as a
    400 that looks like a bad request of ours. The model chain reads
    ``context["upstream_provider"]`` to tell the two apart, and classifies
    ``context["upstream_message"]``, the upstream's decoded message (see
    :func:`_decoded_upstream_message`; left out when empty), never the whole body (R9-381).
    Empty when the error is not in that shape.
    """
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return {}
    error = body.get("error", body)
    if not isinstance(error, dict) or error.get("message") != _OPENROUTER_UPSTREAM_MESSAGE:
        return {}
    metadata = error.get("metadata")
    if not isinstance(metadata, dict) or "raw" not in metadata:
        return {}
    name = metadata.get("provider_name")
    if not isinstance(name, str) or not name.strip():
        return {}
    hint = {"upstream_provider": name.strip()}
    raw = metadata["raw"]
    message = _decoded_upstream_message(raw) if isinstance(raw, str) else ""
    if message:
        hint["upstream_message"] = message
    return hint


class OpenAICompatibleBackend:
    """Async chat backend for every OpenAI-compatible provider.

    Internally dispatches between ``anthropic.AsyncAnthropic`` (for
    ``provider="anthropic"``) and ``openai.AsyncOpenAI`` (for everything
    else). The dispatch is contained — callers see one shape.
    """

    def __init__(self, config: BackendConfig, *, workspace_root: Path | None = None) -> None:
        """Construct and validate. Raises :class:`AuthenticationError` on
        missing key (D-02-13 + spec §10 #8).

        Args:
            config: Backend configuration. ``provider`` must be one of
                ``anthropic | openai | deepseek | groq | together | nvidia |
                openrouter`` (Spec 20 added nvidia per
                D-20-X-nvidia-allow-set-extend; Spec 22 added openrouter per
                the same allow-set-extend invariant — adding to the Provider
                Literal alone is necessary but NOT sufficient).
            workspace_root: Optional persona workspace root used by the
                Spec 13 multimodal serialisers (T05/T06) to resolve
                :class:`ImageContent` workspace-path refs to bytes. Most
                callers leave this ``None``; only the persona-api
                composition root supplies it. When ``None`` and a
                list-form message carries an :class:`ImageContent`
                block, :class:`BackendVisionNotSupportedError` is
                raised at serialisation time so the failure mode is
                loud rather than a silent text-only round-trip.
        """
        if config.provider not in {
            "anthropic",
            "openai",
            "deepseek",
            "groq",
            "together",
            "nvidia",
            "openrouter",
            "cloudflare",
        }:
            msg = (
                f"OpenAICompatibleBackend does not handle provider "
                f"{config.provider!r}; use load_backend() to dispatch."
            )
            raise ProviderError(msg, context={"provider": config.provider})

        if config.api_key is None or not config.api_key.get_secret_value():
            raise AuthenticationError("missing API key", context={"provider": config.provider})

        self._config = config
        self._provider = config.provider
        self._model = config.model
        self._timeout = config.request_timeout_s
        self._supports_native_tools = _native_tools_supported(self._provider, self._model)
        self._supports_vision = vision_supported(self._provider, self._model)
        self._workspace_root = workspace_root
        # R9-046: carries the shim's synthetic call_id numbering forward
        # across rounds of one multi-round agentic turn. This instance is
        # cached + reused by the runtime's TierRegistry for the life of the
        # process, so a monotonically-increasing counter here never resets
        # mid-turn (a strict superset of "unique within one turn").
        self._shim_call_seq = 0
        # Same discipline for the ids minted for a tool call the model wrote as
        # TEXT instead of calling properly (see persona.backends._text_tool_calls):
        # a per-round reset would collide across rounds of one turn.
        self._text_call_seq = 0

        api_key = config.api_key.get_secret_value()
        base_url = config.base_url or DEFAULT_BASE_URLS.get(self._provider)

        # D-20-10 (R9-336): SDK retries OFF. The model chain is the sole retry
        # decider; the SDK default (2) would turn one member call into up to
        # three HTTP attempts, overrun the chain's budget and hide a billed
        # attempt that then failed from the chain and the meter.
        if self._provider == "anthropic":
            self._anthropic = anthropic.AsyncAnthropic(
                api_key=api_key, base_url=base_url, timeout=self._timeout, max_retries=0
            )
            self._openai: openai.AsyncOpenAI | None = None
        else:
            self._anthropic = None  # type: ignore[assignment]
            self._openai = openai.AsyncOpenAI(
                api_key=api_key, base_url=base_url, timeout=self._timeout, max_retries=0
            )

        _LOG.debug(
            "constructed",
            provider=self._provider,
            model=self._model,
            native_tools=self._supports_native_tools,
            vision=self._supports_vision,
        )

    @property
    def provider_name(self) -> str:
        return self._provider

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def supports_native_tools(self) -> bool:
        return self._supports_native_tools

    @property
    def supports_vision(self) -> bool:
        return self._supports_vision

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
        """Single-shot chat. See ``ChatBackend.chat`` for contract.

        ``top_p`` is forwarded to both the Anthropic and OpenAI SDKs when set.
        ``top_k`` is Anthropic-only: it is forwarded on the Anthropic path and
        is a documented NO-OP on the OpenAI path (the OpenAI Chat Completions
        API has no ``top_k`` parameter).
        """
        started = time.perf_counter()
        try:
            if self._provider == "anthropic":
                response = await self._chat_anthropic(
                    messages, tools, temperature, max_tokens, stop, top_p, top_k
                )
            else:
                response = await self._chat_openai(
                    messages, tools, temperature, max_tokens, stop, top_p
                )
        except Exception as exc:
            self._reraise(exc)

        latency_ms = (time.perf_counter() - started) * 1000.0
        return response.model_copy(update={"latency_ms": latency_ms})

    async def chat_stream(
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
        """Streaming chat. See ``ChatBackend.chat_stream`` for contract.

        ``top_p`` / ``top_k`` follow the same provider-support rules as
        :meth:`chat` (``top_k`` is a NO-OP on the OpenAI path).
        """
        try:
            if self._provider == "anthropic":
                async for chunk in self._stream_anthropic(
                    messages, tools, temperature, max_tokens, stop, top_p, top_k
                ):
                    yield chunk
            else:
                generation_id: list[str] = []
                async for chunk in self._stream_openai(
                    messages, tools, temperature, max_tokens, stop, top_p, generation_id
                ):
                    if generation_id:  # TC0: once, on the first chunk after it arrived
                        yield chunk.model_copy(update={"generation_id": generation_id.pop()})
                    else:
                        yield chunk
        except Exception as exc:
            self._reraise(exc)

    async def stopped_call_cost_usd(self, generation_id: str) -> float | None:
        """What OpenRouter took for a call that was stopped, or ``None`` if it does not say.

        A stopped stream never brings its usage, so the cost is asked for afterwards
        (``GET /api/v1/generation``, ``total_cost`` in USD). Only a call OpenRouter itself
        records as cancelled counts: one that ran on to its end also cost what came after
        the stop. The record can take a moment to appear (404 until then). Never raises.
        """
        if self._provider != "openrouter" or self._openai is None:
            return None
        try:
            reply = await self._openai.get(
                "/generation",
                cast_to=httpx.Response,
                options={"params": {"id": generation_id}, "timeout": _GENERATION_TIMEOUT_S},
            )
            record = reply.json()["data"]
            if record.get("cancelled") is not True:
                return None
            return _cost_usd(record.get("total_cost"))
        except Exception as exc:  # noqa: BLE001 - the caller has an estimate to fall back on
            _LOG.info("no cost for a stopped call yet", error=type(exc).__name__)
            return None

    # ------------------------------------------------------------------
    # Anthropic dispatch
    # ------------------------------------------------------------------

    async def _chat_anthropic(
        self,
        messages: list[ConversationMessage],
        tools: list[ToolSpec] | None,
        temperature: float,
        max_tokens: int,
        stop: list[str] | None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> ChatResponse:
        assert self._anthropic is not None
        use_native = self._supports_native_tools and bool(tools)
        system_text, msgs = _split_system(messages)
        if not use_native and tools:
            system_text = _append_shim_instructions(system_text, tools)

        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": max_tokens,
            "messages": _coalesce_anthropic_tool_results(
                [
                    _message_to_anthropic(
                        m,
                        workspace_root=self._workspace_root,
                        supports_vision=self._supports_vision,
                        backend=self._provider,
                        model=self._model,
                    )
                    for m in msgs
                ]
            ),
            "temperature": temperature,
        }
        if system_text:
            kwargs["system"] = system_text
        if stop:
            kwargs["stop_sequences"] = stop
        # Anthropic supports both nucleus (top_p) and top_k sampling.
        if top_p is not None:
            kwargs["top_p"] = top_p
        if top_k is not None:
            kwargs["top_k"] = top_k
        if use_native and tools:
            kwargs["tools"] = [_tool_spec_to_anthropic(t) for t in tools]

        response = await self._anthropic.messages.create(**kwargs)
        return _parse_anthropic_response(response, self._provider, use_native)

    async def _stream_anthropic(
        self,
        messages: list[ConversationMessage],
        tools: list[ToolSpec] | None,
        temperature: float,
        max_tokens: int,
        stop: list[str] | None,
        top_p: float | None = None,
        top_k: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        assert self._anthropic is not None
        use_native = self._supports_native_tools and bool(tools)
        system_text, msgs = _split_system(messages)
        shim_state: ShimState | None = None
        if not use_native and tools:
            system_text = _append_shim_instructions(system_text, tools)
            # R9-046: resume synthetic call_id numbering from the prior
            # round instead of resetting to shim-1 every round.
            shim_state = new_shim_state(starting_call_seq=self._shim_call_seq)

        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": max_tokens,
            "messages": _coalesce_anthropic_tool_results(
                [
                    _message_to_anthropic(
                        m,
                        workspace_root=self._workspace_root,
                        supports_vision=self._supports_vision,
                        backend=self._provider,
                        model=self._model,
                    )
                    for m in msgs
                ]
            ),
            "temperature": temperature,
        }
        if system_text:
            kwargs["system"] = system_text
        if stop:
            kwargs["stop_sequences"] = stop
        # Anthropic supports both nucleus (top_p) and top_k sampling.
        if top_p is not None:
            kwargs["top_p"] = top_p
        if top_k is not None:
            kwargs["top_k"] = top_k
        if use_native and tools:
            kwargs["tools"] = [_tool_spec_to_anthropic(t) for t in tools]

        usage: TokenUsage | None = None
        prompt_tokens = 0
        completion_tokens = 0
        cached_tokens: int | None = None
        cache_write_tokens: int | None = None
        # Anthropic streaming protocol — `content_block_start` carries the
        # tool_use's real id + name once; subsequent `content_block_delta`
        # `input_json_delta` events carry only the *block index* and partial
        # JSON. We must thread the real id forward so the runtime loop's
        # accumulator keys the call by its real Anthropic id (toolu_…) — not
        # the block index — otherwise the assistant.tool_calls payload on the
        # round-2 re-prompt has id="0" + name="" and Anthropic 400s with
        # `tool_use.name: String should have at least 1 character`.
        # Spec 11 launch finding — mirrors the OpenAI `id_by_index` fix.
        id_by_index: dict[int, str] = {}

        async with self._anthropic.messages.stream(**kwargs) as stream:
            async for event in stream:
                event_type = getattr(event, "type", "")
                if event_type == "content_block_delta":
                    delta = getattr(event, "delta", None)
                    delta_type = getattr(delta, "type", "")
                    if delta_type == "text_delta":
                        text = getattr(delta, "text", "")
                        if shim_state is not None:
                            consumer_text, tc_delta = parse_tool_call_delta(text, shim_state)
                            if consumer_text or tc_delta is not None:
                                yield StreamChunk(
                                    delta=consumer_text,
                                    tool_call_delta=tc_delta,
                                )
                        elif text:
                            yield StreamChunk(delta=text)
                    elif delta_type == "input_json_delta":
                        partial = getattr(delta, "partial_json", "")
                        idx = getattr(event, "index", 0) or 0
                        # Resolve the real Anthropic id captured at content_block_start.
                        # Fall back to a synthesised one only if the provider skipped
                        # the start event entirely (defensive).
                        resolved_id = id_by_index.get(idx, f"toolu_idx_{idx}")
                        yield StreamChunk(
                            delta="",
                            tool_call_delta=ToolCallDelta(
                                call_id=resolved_id,
                                arguments_delta=partial,
                            ),
                        )
                elif event_type == "content_block_start":
                    block = getattr(event, "content_block", None)
                    if getattr(block, "type", "") == "tool_use":
                        idx = getattr(event, "index", 0) or 0
                        real_id = getattr(block, "id", "") or f"toolu_idx_{idx}"
                        name = getattr(block, "name", "") or ""
                        id_by_index[idx] = real_id
                        # Emit the id + name once so the runtime loop's
                        # accumulator records them on the first sighting; later
                        # input_json_delta events thread the same id forward.
                        yield StreamChunk(
                            delta="",
                            tool_call_delta=ToolCallDelta(
                                call_id=real_id,
                                name_delta=name,
                                arguments_delta="",
                            ),
                        )
                elif event_type == "message_delta":
                    usage_obj = getattr(event, "usage", None)
                    if usage_obj is not None:
                        completion_tokens = (
                            getattr(usage_obj, "output_tokens", completion_tokens)
                            or completion_tokens
                        )

            # Stream consumed; collect final usage from accumulator.
            final_message = await stream.get_final_message()
            usage_obj = getattr(final_message, "usage", None)
            if usage_obj is not None:
                prompt_tokens, cached_tokens, cache_write_tokens = _anthropic_prompt_tokens(
                    usage_obj
                )
                completion_tokens = (
                    getattr(usage_obj, "output_tokens", completion_tokens) or completion_tokens
                )

        if shim_state is not None:
            # R9-046: persist this round's final call_seq so the next
            # round (same backend instance) continues numbering forward.
            self._shim_call_seq = shim_state.call_seq

        usage = TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
        )
        yield StreamChunk(delta="", is_final=True, usage=usage)

    # ------------------------------------------------------------------
    # OpenAI / DeepSeek / Groq / Together dispatch
    # ------------------------------------------------------------------

    def _openai_extra_body(self, session_id: str | None = None) -> dict[str, Any] | None:
        """The request ``extra_body``: D-20-3 pass-through + the M2 opt-in.

        Spec M2 (D-M2-3): OpenRouter-served requests opt into OpenRouter usage
        accounting (``usage: {"include": true}``) so the response's final
        usage carries ``cost`` — the per-route ACTUAL we paid, captured by
        :func:`_usage_cost_usd`. No generation-id follow-up call; the actual
        rides the same response (a stopped call has none: :meth:`stopped_call_cost_usd`).

        Precedence (D-20-3): the operator-configured ``extra_body`` is an
        opaque pass-through and WINS on any key collision — including
        ``"usage"`` itself, so an explicit operator override can disable the
        opt-in. Non-OpenRouter providers get the configured dict unchanged
        (byte-identical requests).

        ``session_id`` names the conversation. OpenRouter keeps a conversation on one
        provider by it, and a prompt cache only helps there. No other provider gets it.
        """
        configured = self._config.extra_body
        if self._provider != "openrouter":
            return configured
        merged: dict[str, Any] = {"usage": {"include": True}}
        if session_id is not None:
            merged["session_id"] = session_id
        if configured:
            merged.update(configured)  # operator keys win (D-20-3)
        return merged

    @property
    def _takes_cache_marker(self) -> bool:
        """Whether to mark the stable start: Claude models cache only what a marker names.

        Only through OpenRouter, which reports the real cost of a call. Anthropic itself does
        not, and charges its own prices for writing to the cache and reading from it, which
        the model metadata does not hold. A marked call there could only be priced by guess.
        """
        return self._provider == "openrouter" and self._model.startswith("anthropic/")

    async def _chat_openai(
        self,
        messages: list[ConversationMessage],
        tools: list[ToolSpec] | None,
        temperature: float,
        max_tokens: int,
        stop: list[str] | None,
        top_p: float | None = None,
    ) -> ChatResponse:
        # NB: ``top_k`` is intentionally NOT a parameter here — the OpenAI Chat
        # Completions API has no ``top_k`` knob. The public ``chat`` entrypoint
        # drops it on this path (documented NO-OP); only ``top_p`` is forwarded.
        assert self._openai is not None
        use_native = self._supports_native_tools and bool(tools)
        msgs = [
            _message_to_openai(
                m,
                workspace_root=self._workspace_root,
                supports_vision=self._supports_vision,
                backend=self._provider,
                model=self._model,
            )
            for m in messages
        ]
        if not use_native and tools:
            msgs = _prepend_shim_to_openai(msgs, tools)

        # D-20-X-deepseek-reasoning-strip-invariant: DeepSeek returns HTTP 400
        # if ``reasoning_content`` is echoed in input messages. Strip from prior
        # assistant turns before sending. Runtime currently authors assistant
        # text as a plain string (no reasoning field on the wire), so this is
        # a defensive invariant guarding future serialisers that lift reasoning
        # into the message payload.
        msgs = _strip_reasoning_for_provider(msgs, self._provider)
        hints = read_cache_hints(messages)
        if hints is not None and self._takes_cache_marker:
            msgs = _with_cache_marker(msgs, hints)

        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": msgs,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if stop:
            kwargs["stop"] = stop
        if top_p is not None:
            kwargs["top_p"] = top_p
        if use_native and tools:
            # R4-C1-13: cover history tool_calls so a strict provider (groq) does
            # not 400 on a hallucinated call the model already got an error for.
            kwargs["tools"] = _openai_tools_covering_history(tools, messages)
        # D-20-3 pass-through + Spec M2 D-M2-3 OpenRouter usage-accounting opt-in.
        extra_body = self._openai_extra_body(hints.session_id if hints is not None else None)
        if extra_body is not None:
            kwargs["extra_body"] = extra_body

        response = await self._openai.chat.completions.create(**kwargs)
        return _parse_openai_response(
            response,
            self._provider,
            use_native,
            known_tool_names={t.name for t in tools or []},
            model=self._model,
        )

    async def _stream_openai(
        self,
        messages: list[ConversationMessage],
        tools: list[ToolSpec] | None,
        temperature: float,
        max_tokens: int,
        stop: list[str] | None,
        top_p: float | None = None,
        generation_id: list[str] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        # ``top_k`` is NOT accepted here (no OpenAI parameter); see _chat_openai.
        # ``generation_id`` receives OpenRouter's id of the call, from its first chunk (TC0).
        assert self._openai is not None
        use_native = self._supports_native_tools and bool(tools)
        msgs = [
            _message_to_openai(
                m,
                workspace_root=self._workspace_root,
                supports_vision=self._supports_vision,
                backend=self._provider,
                model=self._model,
            )
            for m in messages
        ]
        shim_state: ShimState | None = None
        if not use_native and tools:
            msgs = _prepend_shim_to_openai(msgs, tools)
            # R9-046: resume synthetic call_id numbering from the prior
            # round instead of resetting to shim-1 every round.
            shim_state = new_shim_state(starting_call_seq=self._shim_call_seq)
        # Runs on EVERY openai-shaped stream, native tools or not: a model that
        # writes its tool call as text does it regardless of which calling
        # convention it was handed (see persona.backends._text_tool_calls).
        text_filter = TextToolCallFilter(
            known_tool_names={t.name for t in tools or []},
            provider=self._provider,
            model=self._model,
        )

        # D-20-X-deepseek-reasoning-strip-invariant (mirrors _chat_openai).
        msgs = _strip_reasoning_for_provider(msgs, self._provider)
        hints = read_cache_hints(messages)
        if hints is not None and self._takes_cache_marker:
            msgs = _with_cache_marker(msgs, hints)

        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": msgs,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},  # D-02-18
        }
        if stop:
            kwargs["stop"] = stop
        if top_p is not None:
            kwargs["top_p"] = top_p
        if use_native and tools:
            # R4-C1-13: cover history tool_calls so a strict provider (groq) does
            # not 400 on a hallucinated call the model already got an error for.
            kwargs["tools"] = _openai_tools_covering_history(tools, messages)
        # D-20-3 pass-through + Spec M2 D-M2-3 OpenRouter usage-accounting opt-in.
        extra_body = self._openai_extra_body(hints.session_id if hints is not None else None)
        if extra_body is not None:
            kwargs["extra_body"] = extra_body

        usage: TokenUsage | None = None
        stream = await self._openai.chat.completions.create(**kwargs)
        # OpenAI/DeepSeek streaming sends a tool call's `id` only on its FIRST
        # delta; continuation deltas carry the same `index` but an empty `id`.
        # Resolve the stable id by index so every emitted delta carries it (spec
        # 11 soak finding — otherwise continuations collapse to call_id="").
        id_by_index: dict[int, str] = {}
        wants_id = generation_id is not None and self._provider == "openrouter"
        async for chunk in stream:
            call_id = getattr(chunk, "id", None)
            if wants_id and generation_id is not None and isinstance(call_id, str) and call_id:
                generation_id.append(call_id)
                wants_id = False
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage is not None:
                usage = TokenUsage(
                    prompt_tokens=chunk_usage.prompt_tokens or 0,
                    completion_tokens=chunk_usage.completion_tokens or 0,
                    total_tokens=(chunk_usage.prompt_tokens or 0)
                    + (chunk_usage.completion_tokens or 0),
                    # Spec M2 (D-M2-3): the OpenRouter response-side actual
                    # rides the final usage chunk. OpenRouter-only — no other
                    # provider's "cost" field is trusted.
                    cost_usd=(
                        _usage_cost_usd(chunk_usage) if self._provider == "openrouter" else None
                    ),
                    cached_tokens=_prompt_detail(chunk_usage, "cached_tokens"),
                    cache_write_tokens=_prompt_detail(chunk_usage, "cache_write_tokens"),
                )
            choices = getattr(chunk, "choices", []) or []
            if not choices:
                continue
            delta = getattr(choices[0], "delta", None)
            text = getattr(delta, "content", None) or ""
            tool_calls = getattr(delta, "tool_calls", None) or []
            # D-20-X-nemotron-field-name-dual-probe: NVIDIA Nemotron emits via
            # two field names depending on model family — canonical
            # ``reasoning_content`` OR alias ``reasoning`` on newer Nano-Omni
            # VLM endpoints. Both arrive via Pydantic extras on openai-py
            # ``ChoiceDelta`` (NOT statically typed). Probe both. DeepSeek-R1
            # and OpenAI Chat Completions also fit the str arm.
            reasoning_delta = getattr(delta, "reasoning_content", None) or getattr(
                delta, "reasoning", None
            )
            leaked: list[ToolCall] = []
            if text:
                # The tool-call channel must never reach the text channel. The
                # filter holds back a fragment that could still be markup, so
                # `text` can come back empty here while a tag is mid-arrival.
                text, leaked = text_filter.feed(text)
            if text:
                if shim_state is not None:
                    consumer_text, tc_delta = parse_tool_call_delta(text, shim_state)
                    if consumer_text or tc_delta is not None:
                        yield StreamChunk(
                            delta=consumer_text,
                            tool_call_delta=tc_delta,
                            reasoning=reasoning_delta if reasoning_delta else None,
                        )
                        reasoning_delta = None  # consumed
                else:
                    yield StreamChunk(
                        delta=text,
                        reasoning=reasoning_delta if reasoning_delta else None,
                    )
                    reasoning_delta = None  # consumed
            for recovered in leaked:
                yield StreamChunk(delta="", tool_call_delta=self._text_call_delta(recovered))
            if not text and reasoning_delta:
                # Reasoning-only chunk (no text delta): emit a StreamChunk
                # carrying only the reasoning fragment so the runtime can
                # buffer it for the TurnLog hash.
                yield StreamChunk(delta="", reasoning=reasoning_delta)
            for tc in tool_calls:
                fn = getattr(tc, "function", None)
                idx = getattr(tc, "index", 0) or 0
                raw_id = getattr(tc, "id", "") or ""
                if raw_id:
                    id_by_index[idx] = raw_id
                elif idx not in id_by_index:
                    # Some providers (DeepSeek) stream tool calls with an `index`
                    # but no `id`; synthesise a stable, unique id per index so the
                    # call's deltas accumulate together and the assistant.tool_calls
                    # id matches its tool_result tool_call_id (spec 11 soak finding).
                    id_by_index[idx] = f"call_{idx}"
                yield StreamChunk(
                    delta="",
                    tool_call_delta=ToolCallDelta(
                        call_id=id_by_index[idx],
                        name_delta=(getattr(fn, "name", "") if fn else "") or "",
                        arguments_delta=(getattr(fn, "arguments", "") if fn else "") or "",
                    ),
                )

        # Flush whatever the filter still holds. An unterminated leaked region
        # resolves here against everything it captured, so nothing the filter
        # swallowed can escape unexamined.
        tail_text, tail_calls = text_filter.finish()
        if tail_text:
            if shim_state is not None:
                consumer_text, tc_delta = parse_tool_call_delta(tail_text, shim_state)
                if consumer_text or tc_delta is not None:
                    yield StreamChunk(delta=consumer_text, tool_call_delta=tc_delta)
            else:
                yield StreamChunk(delta=tail_text)
        for recovered in tail_calls:
            yield StreamChunk(delta="", tool_call_delta=self._text_call_delta(recovered))

        if shim_state is not None:
            # R9-046: persist this round's final call_seq so the next
            # round (same backend instance) continues numbering forward.
            self._shim_call_seq = shim_state.call_seq

        if usage is None:
            usage = TokenUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
        yield StreamChunk(delta="", is_final=True, usage=usage)

    def _text_call_delta(self, call: ToolCall) -> ToolCallDelta:
        """Mint a stream delta for a call the model wrote as text.

        The provider supplied no id for it (it never went down the tool-call
        channel), and the runtime pairs `tool_call` with `tool_result` by id
        across the WHOLE turn, so the counter lives on the backend instance and
        never resets per round (the R9-046 rule, applied to this path).
        """
        self._text_call_seq += 1
        return ToolCallDelta(
            call_id=f"text-{self._text_call_seq}",
            name_delta=call.name,
            arguments_delta=json.dumps(call.args),
        )

    # ------------------------------------------------------------------
    # Error mapping
    # ------------------------------------------------------------------

    def _reraise(self, exc: BaseException) -> Any:  # noqa: ANN401 — re-raises
        """Map a provider SDK exception to a domain exception and re-raise."""
        provider = self._provider
        model = self._model
        # R9-336: the provider's own retry verdict, carried for the chain's classifier.
        hint = _should_retry_hint(exc)
        # Anthropic SDK
        if isinstance(exc, anthropic.AuthenticationError):
            raise AuthenticationError(str(exc), context={"provider": provider, **hint}) from exc
        if isinstance(exc, anthropic.RateLimitError):
            retry_after = _extract_retry_after_s(
                getattr(getattr(exc, "response", None), "headers", None)
            )
            ctx: dict[str, str] = {"provider": provider, **hint}
            if retry_after is not None:
                ctx["retry_after_s"] = retry_after
            raise RateLimitError(str(exc), context=ctx) from exc
        if isinstance(exc, anthropic.NotFoundError):
            raise ModelNotFoundError(
                str(exc), context={"provider": provider, "model": model, **hint}
            ) from exc
        # R9-073a: a 403 from the Anthropic SDK is account/model entitlement
        # denial (e.g. a model requires a plan this key doesn't have) — the
        # key itself is valid (that's AuthenticationError, 401), so this is
        # NOT an auth failure; it's ModelUnavailableError, distinct so the
        # MultiModelChatBackend classifier can bucket it FALLBACK-NO-RETRY
        # without conflating it with a bad/missing key.
        if isinstance(exc, anthropic.PermissionDeniedError):
            raise ModelUnavailableError(
                str(exc), context={"provider": provider, "model": model, **hint}
            ) from exc
        if isinstance(exc, anthropic.APITimeoutError | anthropic.APIConnectionError):
            raise BackendTimeoutError(str(exc), context={"provider": provider, **hint}) from exc

        # OpenAI SDK
        if isinstance(exc, openai.AuthenticationError):
            raise AuthenticationError(str(exc), context={"provider": provider, **hint}) from exc
        if isinstance(exc, openai.RateLimitError):
            retry_after = _extract_retry_after_s(
                getattr(getattr(exc, "response", None), "headers", None)
            )
            openai_ctx: dict[str, str] = {"provider": provider, **hint}
            if retry_after is not None:
                openai_ctx["retry_after_s"] = retry_after
            # R9-336: an exhausted quota is not a busy moment. The chain's classifier
            # keys on this reason to move on rather than retry (D-20-9 row 3).
            if _INSUFFICIENT_QUOTA in {getattr(exc, "code", None), getattr(exc, "type", None)}:
                openai_ctx["reason"] = _INSUFFICIENT_QUOTA
            raise RateLimitError(str(exc), context=openai_ctx) from exc
        if isinstance(exc, openai.NotFoundError):
            raise ModelNotFoundError(
                str(exc), context={"provider": provider, "model": model, **hint}
            ) from exc
        # R9-073a: production 403 — Cloudflare Workers AI ("Model ... is not
        # available on the Workers Free plan") surfaces through the openai-py
        # SDK (Cloudflare's OpenAI-compatible endpoint) as PermissionDeniedError.
        # Same rationale as the Anthropic branch above: valid key, wrong plan.
        if isinstance(exc, openai.PermissionDeniedError):
            raise ModelUnavailableError(
                str(exc), context={"provider": provider, "model": model, **hint}
            ) from exc
        if isinstance(exc, openai.APITimeoutError | openai.APIConnectionError):
            raise BackendTimeoutError(str(exc), context={"provider": provider, **hint}) from exc

        # Anything else. Keep the HTTP status when the SDK exposes one: the fallback
        # classifier needs it to tell a RETIRED model (404/410, walk the chain) from a
        # bad request (400, surface). NVIDIA's end-of-life 410 arrives here as a bare
        # APIStatusError, which used to lose its status and short-circuit the chain.
        generic_ctx: dict[str, str] = {
            "provider": provider,
            "model": model,
            "underlying": type(exc).__name__,
            **hint,
        }
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int):
            generic_ctx["status_code"] = str(status_code)
        # R9-381: an upstream provider's error wrapped by OpenRouter names the upstream, so
        # the chain can walk past its outage instead of reading it as our bad request.
        generic_ctx.update(_upstream_provider_hint(exc))
        raise ProviderError(str(exc), context=generic_ctx) from exc


# ----------------------------------------------------------------------
# Message + tool conversion helpers
# ----------------------------------------------------------------------


def _split_system(
    messages: list[ConversationMessage],
) -> tuple[str, list[ConversationMessage]]:
    """Pull out system messages (Anthropic wants them as a top-level field).

    Spec 13 T03 widened ``ConversationMessage.content`` to
    ``str | list[MessageContent]``. System messages are authored by the
    runtime as plain str (per the T01 audit's "preserved text-only"
    classification), so we narrow defensively to str here — any
    list-form content is refused upstream by the vision dispatcher
    introduced in T05/T06.
    """
    system_parts = [
        m.content for m in messages if m.role == "system" and isinstance(m.content, str)
    ]
    rest = [m for m in messages if m.role != "system"]
    return "\n\n".join(system_parts), rest


def _cached_blocks(text: str, stable_chars: int) -> list[dict[str, Any]]:
    """``text`` as two text blocks, with the cache marker at the end of its stable start.

    Together the blocks hold ``text`` unchanged. An empty block is an error at the provider,
    so there is one block when nothing follows the stable part.
    """
    blocks: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": text[:stable_chars],
            "cache_control": {"type": "ephemeral"},
        }
    ]
    if rest := text[stable_chars:]:
        blocks.append({"type": "text", "text": rest})
    return blocks


def _with_cache_marker(
    messages: list[dict[str, Any]], hints: PromptCacheHints
) -> list[dict[str, Any]]:
    """``messages`` with a marker in the system message and one where the standing part ends.

    A marker names everything up to it. The provider allows four in one request.
    """
    first, *rest = messages
    marked = [{**first, "content": _cached_blocks(first["content"], hints.stable_chars)}, *rest]
    for index in range(min(hints.standing_messages, len(messages)) - 1, 0, -1):
        content = messages[index].get("content") or []
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        # Only a text with something in it can hold a marker.
        texts = [i for i, b in enumerate(blocks) if b.get("type") == "text" and b.get("text")]
        if texts:
            ended = [
                {**b, "cache_control": {"type": "ephemeral"}} if i == texts[-1] else b
                for i, b in enumerate(blocks)
            ]
            marked[index] = {**messages[index], "content": ended}
            break
    return marked


def _append_shim_instructions(system_text: str, tools: list[ToolSpec]) -> str:
    block = render_tool_instructions(tools)
    if not block:
        return system_text
    return f"{system_text}\n\n{block}".strip()


def _coalesce_anthropic_tool_results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive user messages whose content is a list of blocks.

    Anthropic's tool-protocol invariant: every ``tool_use`` block in an assistant
    message MUST have a matching ``tool_result`` block in the **single** user
    message immediately after — Anthropic 400s with
    ``messages.N: tool_use ids were found without tool_result blocks immediately
    after`` if the results are spread across two consecutive user messages.

    The conversation loop appends one ``role="tool"`` ConversationMessage per
    dispatched call, and :func:`_message_to_anthropic` lifts each into its own
    user message with a single ``tool_result`` block. For N>=2 simultaneous tool
    calls we end up with N consecutive user messages on the wire. We coalesce
    them here at the backend boundary so the loop and the schema stay simple.

    Spec 11 launch finding — only matters for native Anthropic tool calling.
    """
    coalesced: list[dict[str, Any]] = []
    for msg in messages:
        if (
            coalesced
            and coalesced[-1].get("role") == "user"
            and isinstance(coalesced[-1].get("content"), list)
            and msg.get("role") == "user"
            and isinstance(msg.get("content"), list)
        ):
            # Both prev and current carry block-list content; merge them.
            coalesced[-1] = {
                **coalesced[-1],
                "content": [*coalesced[-1]["content"], *msg["content"]],
            }
        else:
            coalesced.append(msg)
    return coalesced


def _resolve_image_bytes(block: ImageContent, workspace_root: Path | None) -> bytes:
    """Resolve one :class:`ImageContent` block to its raw bytes.

    Prefers already-resolved ``inline_bytes`` (the live image-workspace cascade:
    the chat tier backend is app-scoped/cached and has no per-request
    ``workspace_root``, so the bytes ride on the block itself). Falls back to
    reading ``workspace_root / block.workspace_path`` from disk for the
    persisted-history replay path. The serialiser guards already guarantee a
    non-``None`` ``workspace_root`` for any block lacking inline bytes, so the
    disk read is reached only when it is safe.

    Args:
        block: The image block to resolve.
        workspace_root: The configured workspace root, or ``None``.

    Returns:
        The raw image bytes.
    """
    if block.inline_bytes is not None:
        return block.inline_bytes
    assert workspace_root is not None  # narrowed by the caller's guard
    # R9-251 / Spec WIN T1.5: the stored path is resolved and read without following a
    # link, so a link planted in the workspace can never send an outside file to a model.
    from persona.tools._sandbox import read_file_under_root  # noqa: PLC0415

    return read_file_under_root(block.workspace_path, root=workspace_root)


def _message_to_anthropic(
    msg: ConversationMessage,
    *,
    workspace_root: Path | None = None,
    supports_vision: bool = True,
    backend: str = "",
    model: str = "",
) -> dict[str, Any]:
    """Convert one ``ConversationMessage`` to Anthropic's message shape.

    Anthropic accepts ``user`` and ``assistant`` roles only at the message
    level (system goes via the top-level ``system`` field). ``tool``
    messages from spec 01's schema are folded into a user message carrying
    a tool_result block.

    Spec 13 T05 widens ``msg.content`` to ``str | list[MessageContent]``.
    The str path is byte-for-byte unchanged (the T01 snapshot corpus
    gates this). For the list path, :class:`TextContent` blocks become
    ``{"type": "text", "text": ...}`` and :class:`ImageContent` blocks
    become ``{"type": "image", "source": {"type": "base64",
    "media_type": ..., "data": ...}}`` with bytes read from
    ``workspace_root / block.workspace_path`` and base64-encoded (per
    D-13-2). If ``supports_vision`` is ``False`` or ``workspace_root``
    is ``None`` and a list contains any :class:`ImageContent`, this
    raises :class:`BackendVisionNotSupportedError` BEFORE touching the
    filesystem so the failure mode is loud and synchronous.
    """
    role = msg.role
    if role == "tool":
        # tool messages are authored by the runtime as plain str; the schema
        # widening to list never reaches here, but narrow defensively so the
        # tool_result block carries a str content (matching the existing wire
        # shape gated by spec 11 launch tests).
        tool_content = msg.content if isinstance(msg.content, str) else ""
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": msg.metadata.get("tool_call_id", ""),
                    "content": tool_content,
                }
            ],
        }
    if role == "assistant" and msg.tool_calls:
        # Anthropic requires the assistant's tool_use blocks to precede the
        # matching tool_result (spec 11 soak finding). An optional leading text
        # block carries any narration. Assistant messages with tool_calls are
        # authored by the model + lifted by the runtime as text-only str.
        blocks: list[dict[str, Any]] = []
        if msg.content and isinstance(msg.content, str):
            blocks.append({"type": "text", "text": msg.content})
        blocks.extend(
            {"type": "tool_use", "id": tc.call_id, "name": tc.name, "input": tc.args}
            for tc in msg.tool_calls
        )
        return {"role": "assistant", "content": blocks}
    if isinstance(msg.content, list):
        # Multimodal list form (T05). Fail fast if vision is not configured
        # (supports_vision=False or no workspace_root supplied) before any
        # filesystem touch.
        image_count = sum(1 for b in msg.content if isinstance(b, ImageContent))
        if image_count and not supports_vision:
            raise BackendVisionNotSupportedError(
                "backend does not support vision",
                context={
                    "backend": backend,
                    "model": model,
                    "image_count": str(image_count),
                },
            )
        # Only images WITHOUT already-resolved inline bytes need a
        # ``workspace_root`` to read from disk. Live-cascade images carry their
        # bytes inline (the app-scoped/cached chat backend has no per-request
        # ``workspace_root``), so they serialise without one.
        needs_root = sum(
            1 for b in msg.content if isinstance(b, ImageContent) and b.inline_bytes is None
        )
        if needs_root and workspace_root is None:
            raise BackendVisionNotSupportedError(
                "no workspace_root configured for image resolution",
                context={
                    "backend": backend,
                    "model": model,
                    "image_count": str(needs_root),
                    "reason": "missing_workspace_root",
                },
            )
        out_blocks: list[dict[str, Any]] = []
        for block in msg.content:
            if isinstance(block, TextContent):
                out_blocks.append({"type": "text", "text": block.text})
            elif isinstance(block, ImageContent):
                image_bytes = _resolve_image_bytes(block, workspace_root)
                data_b64 = base64.standard_b64encode(image_bytes).decode("ascii")
                out_blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": block.media_type,
                            "data": data_b64,
                        },
                    }
                )
        return {"role": role, "content": out_blocks}
    return {"role": role, "content": msg.content}


def _message_to_openai(
    msg: ConversationMessage,
    *,
    workspace_root: Path | None = None,
    supports_vision: bool = True,
    backend: str = "",
    model: str = "",
) -> dict[str, Any]:
    """Convert one ``ConversationMessage`` to OpenAI's message shape.

    Spec 13 T06 widens this serialiser to handle the
    ``str | list[MessageContent]`` content type introduced by T03. The
    str path is byte-for-byte unchanged. For the list path, blocks are
    emitted as an OpenAI multi-part content array (per the OpenAI
    Vision Chat Completions schema):

    * :class:`TextContent` -> ``{"type": "text", "text": ...}``.
    * :class:`ImageContent` -> ``{"type": "image_url",
      "image_url": {"url": "data:<media_type>;base64,<b64>"}}`` per
      D-13-2 (Anthropic only accepts base64, and the same data-URL
      payload works for OpenAI's vision models — keeps both wire shapes
      symmetric and avoids a second persisted form).

    If ``supports_vision`` is ``False`` or ``workspace_root`` is
    ``None`` and the list carries any :class:`ImageContent`, this
    raises :class:`BackendVisionNotSupportedError` BEFORE touching the
    filesystem so the failure mode is loud and synchronous (same guard
    semantics as :func:`_message_to_anthropic`).

    Tool messages and assistant.tool_calls follow the str path —
    ``role="tool"`` carries a single str body (the runtime never lifts
    a tool result into the list form) and ``assistant.tool_calls``
    flows through the existing OpenAI function-call schema.
    """
    if isinstance(msg.content, list):
        # Multimodal list form (T06). Fail fast if vision is not configured
        # (supports_vision=False or no workspace_root supplied) before any
        # filesystem touch.
        image_count = sum(1 for b in msg.content if isinstance(b, ImageContent))
        if image_count and not supports_vision:
            raise BackendVisionNotSupportedError(
                "backend does not support vision",
                context={
                    "backend": backend,
                    "model": model,
                    "image_count": str(image_count),
                },
            )
        # Only images WITHOUT already-resolved inline bytes need a
        # ``workspace_root`` to read from disk (see :func:`_message_to_anthropic`).
        needs_root = sum(
            1 for b in msg.content if isinstance(b, ImageContent) and b.inline_bytes is None
        )
        if needs_root and workspace_root is None:
            raise BackendVisionNotSupportedError(
                "no workspace_root configured for image resolution",
                context={
                    "backend": backend,
                    "model": model,
                    "image_count": str(needs_root),
                    "reason": "missing_workspace_root",
                },
            )
        out_parts: list[dict[str, Any]] = []
        for block in msg.content:
            if isinstance(block, TextContent):
                out_parts.append({"type": "text", "text": block.text})
            elif isinstance(block, ImageContent):
                image_bytes = _resolve_image_bytes(block, workspace_root)
                data_b64 = base64.standard_b64encode(image_bytes).decode("ascii")
                data_url = f"data:{block.media_type};base64,{data_b64}"
                out_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": data_url},
                    }
                )
        base: dict[str, Any] = {"role": msg.role, "content": out_parts}
        # role=tool / assistant.tool_calls paths never carry list-form
        # content (the runtime authors those as plain str), but plumb
        # the metadata through defensively so behaviour is consistent
        # if a future path lifts them.
        if msg.role == "tool":
            base["tool_call_id"] = msg.metadata.get("tool_call_id", "")
        if msg.role == "assistant" and msg.tool_calls:
            base["tool_calls"] = [
                {
                    "id": tc.call_id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.args)},
                }
                for tc in msg.tool_calls
            ]
            # Normalise empty/blank list content to None per OpenAI spec —
            # same DeepSeek strict-vs-OpenAI lenient gap as the str path
            # below. See comment in the str path for full rationale.
            if not out_parts or all(
                p.get("type") == "text" and not str(p.get("text", "")).strip() for p in out_parts
            ):
                base["content"] = None
        return base

    # str path — unchanged from Phase 1.
    base = {"role": msg.role, "content": msg.content}
    if msg.role == "tool":
        base["tool_call_id"] = msg.metadata.get("tool_call_id", "")
    if msg.role == "assistant" and msg.tool_calls:
        # OpenAI/DeepSeek require the assistant's tool_calls to precede the
        # matching role="tool" results (spec 11 soak finding). arguments is a
        # JSON string per the OpenAI function-calling schema.
        base["tool_calls"] = [
            {
                "id": tc.call_id,
                "type": "function",
                "function": {"name": tc.name, "arguments": json.dumps(tc.args)},
            }
            for tc in msg.tool_calls
        ]
        # OpenAI spec: tool-call-only assistant messages MUST have content=None
        # (or omitted), NOT empty string. OpenAI itself is lenient about
        # content="", but DeepSeek strict-rejects ("Messages with role 'tool'
        # must be a response to a preceding message with 'tool_calls'" — the
        # API silently drops a malformed assistant message then orphans the
        # next tool message). NVIDIA Nemotron + tool-call-only emissions
        # (common; the model often emits zero narration before invoking) hit
        # this every turn under Spec 20's MultiModelChatBackend cross-provider
        # fallback. Normalise content="" -> None for OpenAI-spec strictness.
        if not msg.content.strip():
            base["content"] = None
    return base


def _strip_reasoning_for_provider(
    messages: list[dict[str, Any]], provider: str
) -> list[dict[str, Any]]:
    """D-20-X-deepseek-reasoning-strip-invariant.

    DeepSeek returns HTTP 400 if ``reasoning_content`` is echoed in input
    messages. Strip the field from any assistant message dict before sending.
    All other providers are passed through unchanged. The runtime currently
    authors assistant messages as plain str (no reasoning field), so this
    is defensive — guarding future serialisers that lift reasoning into the
    on-wire message payload.

    Args:
        messages: Wire-shape message dicts (already serialised).
        provider: Active backend provider name.

    Returns:
        A new list with ``reasoning_content`` removed from every assistant
        message when ``provider == "deepseek"``; the input list otherwise.
    """
    if provider != "deepseek":
        return messages
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.get("role") == "assistant" and "reasoning_content" in m:
            cleaned = {k: v for k, v in m.items() if k != "reasoning_content"}
            out.append(cleaned)
        else:
            out.append(m)
    return out


def _prepend_shim_to_openai(
    messages: list[dict[str, Any]], tools: list[ToolSpec]
) -> list[dict[str, Any]]:
    """Inject shim instructions as a system message at the front."""
    block = render_tool_instructions(tools)
    if not block:
        return messages
    if messages and messages[0]["role"] == "system":
        messages = [
            {"role": "system", "content": f"{messages[0]['content']}\n\n{block}"},
            *messages[1:],
        ]
    else:
        messages = [{"role": "system", "content": block}, *messages]
    return messages


def _tool_spec_to_anthropic(tool: ToolSpec) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.parameters,
    }


def _openai_tools_covering_history(
    tools: list[ToolSpec], messages: list[ConversationMessage]
) -> list[dict[str, Any]]:
    """OpenAI tool dicts, augmented to cover every tool_call name in the history.

    Strict OpenAI-compatible providers (groq) reject a request if ANY tool_call
    in the message history references a tool absent from ``tools`` — including a
    HALLUCINATED call the model already received an ``is_error`` result for (e.g.
    a weak model calling a *skill* name like ``document_generation`` directly
    instead of via ``use_skill``). Lenient providers (OpenAI proper, Anthropic)
    ignore the history-vs-tools relation; groq validates it and 400s, hard-failing
    the whole turn. So we advertise a synthetic no-op spec for any historical
    tool_call name not already offered — the request validates, and the model does
    not re-call it because it already holds the "not available" result (R4-C1-13).
    """
    out = [_tool_spec_to_openai(t) for t in tools]
    advertised = {d["function"]["name"] for d in out}
    seen: set[str] = set()
    for m in messages:
        for tc in m.tool_calls or ():
            if tc.name in advertised or tc.name in seen:
                continue
            seen.add(tc.name)
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "description": "(unavailable — do not call this; it is not a tool)",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            )
    return out


def _tool_spec_to_openai(tool: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        },
    }


# ----------------------------------------------------------------------
# Response parsers
# ----------------------------------------------------------------------


def _parse_anthropic_response(
    response: Any,  # noqa: ANN401 — SDK type
    provider: str,
    use_native_tools: bool,
) -> ChatResponse:
    content_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    content_blocks = getattr(response, "content", []) or []
    for block in content_blocks:
        block_type = getattr(block, "type", "")
        if block_type == "text":
            content_parts.append(getattr(block, "text", ""))
        elif block_type == "tool_use":
            tool_calls.append(
                ToolCall(
                    name=getattr(block, "name", ""),
                    args=dict(getattr(block, "input", {}) or {}),
                    call_id=getattr(block, "id", ""),
                )
            )
    content = "".join(content_parts)
    if not use_native_tools:
        content, parsed = parse_tool_calls(content)
        tool_calls.extend(parsed)

    usage_obj = getattr(response, "usage", None)
    prompt_tokens, cached_tokens, cache_write_tokens = _anthropic_prompt_tokens(usage_obj)
    completion_tokens = getattr(usage_obj, "output_tokens", 0) if usage_obj else 0
    usage = TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=cache_write_tokens,
    )
    return ChatResponse(
        content=content,
        tool_calls=tool_calls,
        usage=usage,
        model=getattr(response, "model", "") or "",
        provider=provider,
        latency_ms=0.0,  # set by caller
    )


def _recover_textual_tool_call(content: str) -> ToolCall | None:
    """Recover a tool call a native-tools model serialised into ``content`` text.

    Some OpenRouter-fronted models, when handed native ``tools``, emit the tool
    call as a JSON object in the assistant *content* instead of populating the
    structured ``tool_calls`` field — the OpenAI serialisation shape
    ``{"type":"function","name":...,"parameters":{...}}`` (or the bare
    ``{"name":...,"arguments":{...}}`` shape). Left unrecovered, the agentic loop
    treats that text as a reasoning step and surfaces the raw JSON to the user.

    The recovery is deliberately strict to avoid false positives: the *entire*
    trimmed content (optionally inside a ```` ```json ```` fence) must parse as a
    single JSON object that carries a string ``name`` AND an ``arguments`` /
    ``parameters`` object (or ``"type": "function"``). Prose that merely embeds a
    JSON snippet does not match (it is not standalone JSON), so normal replies are
    never mistaken for tool calls.

    Args:
        content: The assistant message content returned by the provider.

    Returns:
        A :class:`ToolCall` when the content is unambiguously a serialised tool
        call, else ``None`` (the caller keeps the content as text).
    """
    text = content.strip()
    if text.startswith("```"):
        # Strip a single fenced block (```json ... ``` or ``` ... ```).
        inner = text[3:]
        if inner[:4].lower().startswith("json"):
            inner = inner[4:]
        inner = inner.strip()
        if inner.endswith("```"):
            inner = inner[:-3].strip()
        text = inner
    if not (text.startswith("{") and text.endswith("}")):
        return None
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    # ``{"type":"function","function":{"name":...,"arguments":...}}`` (nested) or
    # the flattened ``{"type":"function","name":...,"parameters":...}`` variant.
    inner_fn = obj.get("function")
    candidate = inner_fn if isinstance(inner_fn, dict) else obj
    name = candidate.get("name")
    if not isinstance(name, str) or not name:
        return None
    raw_args = candidate.get("arguments")
    if raw_args is None:
        raw_args = candidate.get("parameters")
    is_function = obj.get("type") == "function"
    if raw_args is None and not is_function:
        # No args field AND no function marker → not confidently a tool call.
        return None
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except (json.JSONDecodeError, ValueError):
            raw_args = {}
    args = raw_args if isinstance(raw_args, dict) else {}
    return ToolCall(name=name, args=args, call_id="")


def _token_count(source: Any, name: str) -> int | None:  # noqa: ANN401 - untyped provider value
    """A token count a provider reported, from an object or a dict. ``None`` if it is none."""
    raw = source.get(name) if isinstance(source, dict) else getattr(source, name, None)
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
        return None
    return raw


def _prompt_detail(usage_obj: Any, name: str) -> int | None:  # noqa: ANN401 - SDK type
    """One count of ``usage.prompt_tokens_details``, which many providers leave out."""
    return _token_count(getattr(usage_obj, "prompt_tokens_details", None), name)


def _anthropic_prompt_tokens(
    usage_obj: Any,  # noqa: ANN401 - SDK type
) -> tuple[int, int | None, int | None]:
    """The whole prompt, the part read from the cache and the part written to it.

    Anthropic's ``input_tokens`` leaves out both cache parts. Every other provider counts them
    in, and so do our prices, so they are added here.
    """
    read = _token_count(usage_obj, "cache_read_input_tokens")
    written = _token_count(usage_obj, "cache_creation_input_tokens")
    uncached = (getattr(usage_obj, "input_tokens", 0) or 0) if usage_obj else 0
    return uncached + (read or 0) + (written or 0), read, written


def _usage_cost_usd(usage_obj: Any) -> float | None:  # noqa: ANN401 — SDK extra attr
    """Parse the OpenRouter response-side actual: ``usage.cost`` in USD (Spec M2, D-M2-3).

    OpenRouter usage accounting (opted into via ``usage: {"include": true}``,
    see ``_openai_extra_body``) reports the routed request's real cost as a
    ``cost`` field on the final usage object — OpenRouter credits ≈ USD. The
    openai SDK surfaces it as a Pydantic extra attribute.

    FAIL-OPEN by construction — pricing telemetry must never break response
    parsing (M2 §2): accepts ``int`` / ``float`` / ``Decimal`` / decimal-string
    values that are finite and >= 0; anything else (absent, ``None``, bool,
    negative, NaN/inf, malformed string, wrong type) is ``None`` — the caller
    records the turn estimate-based instead. Never raises.
    """
    return _cost_usd(getattr(usage_obj, "cost", None))


def _cost_usd(raw: Any) -> float | None:  # noqa: ANN401 - untyped provider value
    """A provider's USD figure as a float; ``None`` unless it is finite and >= 0."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0.0:
        return None
    return value


def _parse_openai_response(
    response: Any,  # noqa: ANN401 — SDK type
    provider: str,
    use_native_tools: bool,
    *,
    known_tool_names: Collection[str] = (),
    model: str = "",
) -> ChatResponse:
    """Read one non-streaming OpenAI-shaped response into a :class:`ChatResponse`.

    Args:
        response: The provider SDK's response object.
        provider: Provider id, recorded on the result and used for the
            OpenRouter-only cost field.
        use_native_tools: True when the request carried structured ``tools``.
        known_tool_names: The tool names advertised this round (wire names).
            Used to decide whether a tool call the model wrote into the TEXT
            can be turned into a real call; an unknown name is stripped.
        model: Model id, for the leak WARNING.

    Returns:
        The parsed response, with any leaked tool-call markup removed from
        ``content`` and recovered into ``tool_calls`` where it was well formed.
    """
    choices = getattr(response, "choices", []) or []
    content = ""
    tool_calls: list[ToolCall] = []
    if choices:
        message = getattr(choices[0], "message", None)
        content = (getattr(message, "content", None) or "") if message else ""
        # ``finish_reason="length"`` means the provider cut the response off at
        # the token budget — a tool call's ``arguments`` JSON is then likely
        # truncated mid-object. Used as corroborating evidence below.
        finish_reason = getattr(choices[0], "finish_reason", None)
        for tc in getattr(message, "tool_calls", []) or []:
            fn = getattr(tc, "function", None)
            if fn is None:
                continue
            raw_args = getattr(fn, "arguments", "{}") or "{}"
            truncated = False
            try:
                args_dict = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                # The model wrote a payload (e.g. a large ``code`` string) that
                # exceeded the response budget and was cut off mid-JSON. Do NOT
                # silently coerce to empty args and dispatch — that produces the
                # cryptic "Field required" and an identical-retry loop. Mark the
                # call truncated so the runtime returns actionable guidance
                # (TRUNCATED_TOOL_CALL_MESSAGE) instead of dispatching empty args.
                args_dict = {}
                truncated = True
            if not isinstance(args_dict, dict):
                args_dict = {}
                truncated = True
            tool_calls.append(
                ToolCall(
                    name=getattr(fn, "name", ""),
                    args=args_dict,
                    call_id=getattr(tc, "id", "") or "",
                    truncated=truncated or finish_reason == "length",
                )
            )
    if not use_native_tools:
        content, parsed = parse_tool_calls(content)
        tool_calls.extend(parsed)
    elif not tool_calls and content:
        # Native-tools path: the SDK returned no structured tool_calls. Some
        # OpenRouter-fronted models serialise the tool call into the content text
        # instead (the OpenAI ``{"type":"function",...}`` shape). Recover it so the
        # agentic loop dispatches a real call rather than surfacing raw JSON to the
        # user as a reasoning step.
        recovered = _recover_textual_tool_call(content)
        if recovered is not None:
            tool_calls.append(recovered)
            content = ""

    # The XML-ish leak (``<tool_call>name(...)`` mid-prose) that GLM-class models
    # emit through OpenRouter. Runs on BOTH tool conventions and even when the
    # structured field WAS populated: the same turn often does both.
    if content:
        content, from_text = strip_text_tool_calls(
            content,
            known_tool_names=known_tool_names,
            provider=provider,
            model=model,
        )
        # Pair-able ids: the provider gave none (the call never went down the
        # tool-call channel), and two leaked calls both carrying "" would make
        # the assistant/tool pairing ambiguous. Mirrors the `call_{idx}` shape
        # the DeepSeek streaming path already synthesises.
        tool_calls.extend(
            call.model_copy(update={"call_id": f"text-{i}"})
            for i, call in enumerate(from_text, start=1)
        )

    usage_obj = getattr(response, "usage", None)
    prompt_tokens = getattr(usage_obj, "prompt_tokens", 0) if usage_obj else 0
    completion_tokens = getattr(usage_obj, "completion_tokens", 0) if usage_obj else 0
    usage = TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        # Spec M2 (D-M2-3): OpenRouter-only response-side actual (see
        # _usage_cost_usd); every other provider stays None.
        cost_usd=(_usage_cost_usd(usage_obj) if provider == "openrouter" and usage_obj else None),
        cached_tokens=_prompt_detail(usage_obj, "cached_tokens"),
        cache_write_tokens=_prompt_detail(usage_obj, "cache_write_tokens"),
    )
    return ChatResponse(
        content=content,
        tool_calls=tool_calls,
        usage=usage,
        model=getattr(response, "model", "") or "",
        provider=provider,
        latency_ms=0.0,
    )
