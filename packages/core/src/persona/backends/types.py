"""Data types crossing the backend boundary.

Frozen Pydantic v2 models with ``extra="forbid"`` everywhere — these
shapes are returned by :class:`persona.backends.protocol.ChatBackend`
implementations and consumed by the runtime (spec 05), the audit log
(future), and the HTTP API (spec 08). See ``docs/specs/spec_02/decisions.md``
D-02-2 for the Pydantic-over-dataclass rationale.

Spec 02 §4.1 enumerates these shapes. The validators here enforce the
invariants the spec describes (e.g., ``TokenUsage.total_tokens`` consistency).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from persona.schema.tools import ToolCall  # noqa: TC001 — Pydantic needs runtime ref

if TYPE_CHECKING:
    from persona.tools.protocol import ToolDescriptor

__all__ = [
    "BackendAttempt",
    "ChatResponse",
    "ReasoningBlock",
    "ServedCall",
    "StreamChunk",
    "ToolCallDelta",
    "ToolSpec",
    "TokenUsage",
    "reasoning_as_text",
    "tool_spec_from_tool",
]


class TokenUsage(BaseModel):
    """Token accounting for a single backend call.

    Attributes:
        prompt_tokens: Tokens consumed by the prompt (system + history + user).
        completion_tokens: Tokens emitted by the model in the response.
        total_tokens: Sum of the above. Validated to equal
            ``prompt_tokens + completion_tokens``.
        cost_usd: Response-side ACTUAL cost in USD (Spec M2, D-M2-3) — what the
            routed request really cost, parsed fail-open from OpenRouter usage
            accounting (``usage.cost``; OpenRouter credits ≈ USD). ``None``
            when the provider reported none — every non-OpenRouter backend,
            and any absent/malformed value (never a guess). ``0.0`` is a valid
            actual (``:free`` routes). Additive-optional: pre-M2 constructors
            are untouched.
        cached_tokens: How many of ``prompt_tokens`` the provider read from its prompt
            cache. ``None`` when it did not say, which is not the same as none.
        cache_write_tokens: How many of ``prompt_tokens`` it stored there. ``None`` as above.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    cost_usd: float | None = Field(default=None, ge=0.0)
    cached_tokens: int | None = Field(default=None, ge=0)
    cache_write_tokens: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _total_matches_sum(self) -> TokenUsage:
        expected = self.prompt_tokens + self.completion_tokens
        if self.total_tokens != expected:
            msg = (
                f"TokenUsage.total_tokens={self.total_tokens} does not equal "
                f"prompt_tokens+completion_tokens={expected}"
            )
            raise ValueError(msg)
        return self


class ToolSpec(BaseModel):
    """A tool description the model uses to decide what to call.

    Distinct from :class:`persona.schema.tools.Tool` (the runtime-side
    Protocol) — ``ToolSpec`` is pure data shipped to the provider. Convert
    via :func:`tool_spec_from_tool`.

    Attributes:
        name: Tool name. Must match the persona YAML's ``tools`` allow-list
            and the :class:`persona.schema.tools.ToolCall.name` the model
            emits back.
        description: One-line description the model uses to decide.
        parameters: JSON Schema for the tool's keyword arguments. We do not
            validate well-formedness here — the provider rejects malformed
            schemas with a 400.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    description: str
    parameters: dict[str, Any]


class ToolCallDelta(BaseModel):
    """Incremental tool-call fragment emitted during streaming.

    Backends concatenate ``arguments_delta`` strings keyed by ``call_id``
    until the stream ends, then emit a final :class:`ToolCall` on the
    consumer side. Spec 02 keeps the deltas raw so callers can reconstruct
    or discard as they prefer.

    Attributes:
        call_id: Provider-supplied identifier; concatenation key.
        name_delta: Incremental fragment of the tool name. Most providers
            send the full name in the first delta; some stream it.
        arguments_delta: Incremental fragment of the arguments JSON string.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str
    name_delta: str = ""
    arguments_delta: str = ""


class BackendAttempt(BaseModel):
    """One try of one backend inside a multi-model call (R9-229).

    Every try is recorded, a same-backend retry included, so a caller can tell a clean
    first answer from one that followed a failure. Privacy (D-20-9): only the exception's
    CLASS name is kept, never its message or context values.

    Attributes:
        index: The backend's position in the chain's configured order (not in the walk,
            which an image request narrows to vision-capable backends).
        provider: That backend's ``provider_name``.
        model: That backend's configured ``model_name``.
        error_class: ``type(exc).__name__`` of the failure, or ``None`` for the try that
            served the call.
        status_code: The failure's HTTP status when its context carried one.
        retry: ``True`` when this try repeated the previous try on the same backend.
        elapsed_ms: From the try's start to its failure, or, for the serving try, to the
            response (non-streaming) or the commit to its stream.
        usage: Tokens a FAILED try reported (an empty or degenerate completion is still a
            completion the provider bills). ``None`` for the serving try, whose usage is
            the call's own, and for a failure that reported none. Charged to the
            user at this try's model when it reported tokens (D-ORCH-11-18-s; see
            :attr:`reported_tokens`).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int = Field(ge=0)
    provider: str
    model: str
    error_class: str | None = None
    status_code: int | None = None
    retry: bool = False
    elapsed_ms: float = Field(default=0.0, ge=0.0)
    usage: TokenUsage | None = None

    @property
    def reported_tokens(self) -> bool:
        """Whether this try reported provider tokens or an actual cost (D-ORCH-11-18-s).

        A backend whose provider sent no usage fills ``TokenUsage(0, 0, 0)``, so usage
        being present is not enough: a try that cost nothing reported nothing.
        """
        usage = self.usage
        return usage is not None and (
            usage.prompt_tokens > 0 or usage.completion_tokens > 0 or bool(usage.cost_usd)
        )


class ServedCall(BaseModel):
    """Which backend served ONE call, carried on that call's own result (R9-223).

    A multi-model chain (:class:`~persona.backends.multi_model.MultiModelChatBackend`)
    stamps this on the :class:`ChatResponse` it returns and on every
    :class:`StreamChunk` it yields. A tier's chain is one object shared by every
    conversation on the tier, so the served identity must travel with the call rather
    than be read back afterwards from state on the chain, which a concurrent call can
    overwrite. A bare backend leaves it ``None``: it is its own served identity.

    Attributes:
        provider: The serving sub-backend's ``provider_name``.
        model: The serving sub-backend's configured ``model_name``. This is the id the
            price tables are keyed on, NOT the provider's echo in
            :attr:`ChatResponse.model` (which can be a dated variant).
        attempts: Every try of this call in order, the serving one last (R9-229).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    model: str
    attempts: tuple[BackendAttempt, ...] = ()

    @property
    def first_attempt(self) -> bool:
        """Whether the call was answered with no failed try before it (D-R9-226 ii)."""
        return all(attempt.error_class is None for attempt in self.attempts)

    def charged_failed_tries(self) -> tuple[BackendAttempt, ...]:
        """The failed tries of this call that reported tokens, so are charged.

        D-ORCH-11-18-s: each is priced at the model that made it. The one filter every
        surface uses (chat, voice, agentic steps, authoring, background ops).
        """
        return tuple(a for a in self.attempts if a.error_class is not None and a.reported_tokens)

    def fell_through(self) -> tuple[BackendAttempt, ...]:
        """One record per backend that failed and was left for the next, in chain order.

        The shape of the old per-backend ledger (the TurnLog ``tier_fallback_*``
        fields): the LAST failed try of each backend other than the one that served,
        so a backend that was retried and then failed shows ``retry=True``, and a
        retry on the serving backend is not a fallback.
        """
        served_index = self.attempts[-1].index if self.attempts else None
        last_failure: dict[int, BackendAttempt] = {}
        for attempt in self.attempts:
            if attempt.error_class is not None and attempt.index != served_index:
                last_failure[attempt.index] = attempt
        return tuple(last_failure.values())


class ChatResponse(BaseModel):
    """Single-call response from a :class:`ChatBackend`.

    Attributes:
        content: Assistant text. Empty string is allowed (tool-only
            responses).
        tool_calls: Structured tool requests parsed from the provider's
            native tool-calling response or from the prompt-based shim.
            Empty if the model produced no tool calls.
        usage: Token accounting (always populated).
        model: Echo of the model name the backend used.
        provider: Provider identifier ("anthropic", "openai", "deepseek",
            "groq", "together", "nvidia", "ollama", "local").
        latency_ms: Wall-clock time from request send to response complete,
            measured client-side via :func:`time.perf_counter`.
        served: The backend that served this call, set by a multi-model chain
            (R9-223); ``None`` from a bare backend, which is its own identity.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: str
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: TokenUsage
    model: str
    provider: str
    latency_ms: float = Field(ge=0.0)
    served: ServedCall | None = None


class ReasoningBlock(BaseModel):
    """One structured reasoning block from a provider that emits typed blocks (D-20-2).

    Used in the list arm of ``StreamChunk.reasoning: str | list[ReasoningBlock] | None``.
    The ``str`` arm covers NVIDIA / OpenAI Chat Completions / DeepSeek-R1
    (single concatenated CoT string). The ``list`` arm covers Anthropic
    extended thinking (and OpenAI Responses API summary-vs-text distinction)
    where the on-wire shape is a sequence of typed blocks that cannot be
    losslessly collapsed to a single string (``signature`` is a cryptographic
    HMAC that MUST round-trip; ``data`` on redacted blocks is an opaque
    encrypted blob).

    Attributes:
        kind: Block discriminator. ``"thinking"`` = plaintext reasoning;
            ``"redacted_thinking"`` = opaque encrypted blob (Anthropic);
            ``"summary"`` / ``"text"`` = OpenAI Responses API distinction.
        text: Plaintext content when ``kind in {"thinking", "summary", "text"}``.
            ``None`` for ``"redacted_thinking"``.
        signature: Anthropic per-block cryptographic HMAC. Opaque to Persona;
            MUST round-trip verbatim if Persona re-sends the block to the
            provider as input on a later turn.
        data: Anthropic redacted opaque encrypted blob. Only set when
            ``kind == "redacted_thinking"``.
        index: Anthropic ``content[]`` block position OR OpenAI Responses
            ``output_index``. Provider-assigned; preserved so callers can
            sort or pair with deltas. ``None`` for str-arm shims that emit
            individual blocks without positional metadata.
        id: Provider-assigned item id (OpenAI Responses ``item_id``).
            ``None`` for providers that don't emit one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["thinking", "redacted_thinking", "summary", "text"]
    text: str | None = None
    signature: str | None = None
    data: str | None = None
    index: int | None = None
    id: str | None = None


class StreamChunk(BaseModel):
    """One chunk yielded by :meth:`ChatBackend.chat_stream`.

    Attributes:
        delta: Text fragment. Empty string is allowed (e.g., the final
            chunk carrying only usage data).
        tool_call_delta: Tool-call fragment for this chunk, or None.
        is_final: True on the last chunk of the stream. Consumers stop
            iterating after observing this — backends MAY still close their
            iterator after, but ``is_final=True`` is the authoritative end.
        usage: Token accounting; populated only on the final chunk. None on
            intermediate chunks.
        reasoning: Optional reasoning surface (D-20-2). Two arms:

            * ``str`` — single concatenated CoT delta. Used by NVIDIA
              Nemotron, OpenAI Chat Completions ``reasoning_content``,
              and DeepSeek-R1. The runtime concatenates these per-chunk
              strings into one buffer per turn.
            * ``list[ReasoningBlock]`` — typed structured blocks (Anthropic
              extended thinking with ``signature``-bearing thinking blocks
              and opaque redacted blocks; OpenAI Responses API with
              ``summary`` vs ``text`` distinction). Cannot be losslessly
              collapsed to a single string — use :func:`reasoning_as_text`
              for str-only consumers.

            ``None`` when the provider emitted no reasoning on this chunk.
        served: The backend serving this stream, set by a multi-model chain on
            every chunk it yields (R9-223); ``None`` from a bare backend.
        generation_id: OpenRouter's id of this call, on the first chunk of its stream
            (TC0): the only way to learn what a call cost when it was stopped before its
            usage arrived. ``None`` on every other chunk and from every other provider.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    delta: str
    tool_call_delta: ToolCallDelta | None = None
    is_final: bool = False
    usage: TokenUsage | None = None
    reasoning: str | list[ReasoningBlock] | None = None
    served: ServedCall | None = None
    generation_id: str | None = None


def reasoning_as_text(r: str | list[ReasoningBlock] | None) -> str | None:
    """Collapse the list arm of ``StreamChunk.reasoning`` to plain text (D-20-2).

    For str-only consumers (prompt builder, audit logger, UI text rendering)
    that don't need to round-trip Anthropic ``signature`` or distinguish
    OpenAI Responses ``summary`` from ``text``.

    Args:
        r: A reasoning surface — ``str``, ``list[ReasoningBlock]``, or ``None``.

    Returns:
        The concatenated plain text, or ``None`` if no plaintext content
        was present (e.g., a list containing only ``"redacted_thinking"``
        blocks collapses to ``None``, not the empty string).
    """
    if r is None:
        return None
    if isinstance(r, str):
        return r
    parts = [b.text for b in r if b.text is not None]
    return "".join(parts) if parts else None


def tool_spec_from_tool(tool: ToolDescriptor) -> ToolSpec:
    """Convert a tool's metadata surface into a wire-shape :class:`ToolSpec`.

    Spec 01's ``Tool`` Protocol carries ``name``, ``description``, and
    ``parameters_schema`` and is a :class:`ToolDescriptor` subtype. Spec
    03's ``AsyncTool`` also extends ``ToolDescriptor``. This helper accepts
    either (D-03-2) and produces the JSON-shaped counterpart shipped to
    providers. Callers don't redefine the conversion at every site.

    Args:
        tool: Any object satisfying :class:`persona.tools.protocol.ToolDescriptor`.

    Returns:
        A :class:`ToolSpec` with the same name, description, and JSON
        schema dict.
    """
    return ToolSpec(
        name=tool.name,
        description=tool.description,
        parameters=dict(tool.parameters_schema),
    )
