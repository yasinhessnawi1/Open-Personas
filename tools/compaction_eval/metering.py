"""Metering at the leaf: every provider call is priced, whatever the chain does with it.

The loop's usage callback only hears about a call once a tier's ``chat`` RETURNS. A
fallback chain can spend without ever returning: a degenerate completion that is billed and
then rejected, and a whole walk that ends in ``AllModelsFailedError`` (the chain drops those
tries' usage). The provider SDKs also retry on their own, inside one leaf call.

So the eval wraps every LEAF backend (each member of a ``MultiModelChatBackend``, or a bare
tier backend) in a :class:`MeteredBackend`:

* before a call, it refuses (raises :class:`~spend.SpendCapExceededError`, no request)
  once the guard has tripped, so a chain walking its fallbacks cannot spend either;
* a call that returns is priced from its own usage (:func:`spend.guard_price`) and added
  to the guard at once;
* a call that raises is charged conservatively for its input tokens: once when the leaf's
  SDK retries were switched off (:func:`disable_sdk_retries`), otherwise once per possible
  SDK attempt (:data:`SDK_DEFAULT_RETRIES` + 1), because an attempt that timed out may
  still be billed.

The proxies are built per eval; production backends are never modified except that the
eval's own copies of the SDK clients get ``max_retries=0`` (``with_options``), on the
leaf instances this process created.
"""

# ruff: noqa: ARG002 - chat_stream mirrors the ChatBackend protocol signature.

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from persona.backends import BackendConfig
from persona.backends.multi_model import MultiModelChatBackend
from persona.skills import count_tokens
from persona_runtime.tier import TierConfig, TierRegistry

from tools.compaction_eval.spend import guard_price

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from persona.backends import ChatBackend, ChatResponse
    from persona.backends.types import StreamChunk, TokenUsage, ToolSpec
    from persona.schema.conversation import ConversationMessage
    from persona_runtime.cost import CostSource

    from tools.compaction_eval.spend import SpendGuard

__all__ = [
    "SDK_DEFAULT_RETRIES",
    "LeafCall",
    "LeafMeter",
    "MeteredBackend",
    "disable_sdk_retries",
    "prompt_tokens",
    "wrap_registry",
]

#: The anthropic and openai SDKs' default ``max_retries``.
SDK_DEFAULT_RETRIES: Final = 2
#: Tokens a provider adds per call for roles and framing; a small honest constant.
CALL_OVERHEAD_TOKENS: Final = 12
_SDK_CLIENT_ATTRS: Final = ("_anthropic", "_openai")
_CHAIN_DEFAULT_RETRIES: Final = 1


def prompt_tokens(messages: Sequence[ConversationMessage], tools: list[ToolSpec] | None) -> int:
    """The input a provider is sent: rendered messages plus tool schemas plus framing."""
    rendered = "\n".join(f"{m.role}: {m.content}" for m in messages)
    schema = json.dumps([spec.model_dump(mode="json") for spec in tools]) if tools else ""
    return count_tokens(rendered) + count_tokens(schema) + CALL_OVERHEAD_TOKENS


def disable_sdk_retries(leaf: object) -> bool:
    """Give the leaf's SDK client ``max_retries=0``; ``True`` when one was found."""
    found = False
    for attr in _SDK_CLIENT_ATTRS:
        client = getattr(leaf, attr, None)
        with_options = getattr(client, "with_options", None)
        if callable(with_options):
            setattr(leaf, attr, with_options(max_retries=0))
            found = True
    return found


@dataclass(frozen=True)
class LeafCall:
    """One provider call as the leaf saw it (no model identity, by design)."""

    tier: str
    prompt_tokens: int
    completion_tokens: int
    reported_cost_usd: float | None
    cost_usd: float
    basis: str
    failed: bool


class LeafMeter:
    """Prices every leaf call, feeds the guard, and keeps the current run's calls."""

    def __init__(self, *, guard: SpendGuard | None, source: CostSource | None) -> None:
        self._guard = guard
        self._source = source
        self._calls: tuple[LeafCall, ...] = ()

    @property
    def calls(self) -> tuple[LeafCall, ...]:
        return self._calls

    def begin_run(self) -> None:
        self._calls = ()

    def check_open(self) -> None:
        """Raise ``SpendCapExceededError`` once the guard has tripped."""
        if self._guard is not None:
            self._guard.check_open()

    def _add(self, call: LeafCall) -> None:
        self._calls = (*self._calls, call)
        if self._guard is not None:
            self._guard.add(call.cost_usd)

    def charge(self, tier: str, leaf: ChatBackend, usage: TokenUsage) -> None:
        priced = guard_price(
            provider=leaf.provider_name,
            model=leaf.model_name,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            reported_usd=usage.cost_usd,
            source=self._source,
            label=f"{tier} leaf",
        )
        self._add(
            LeafCall(
                tier=tier,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                reported_cost_usd=priced.reported_usd,
                cost_usd=priced.cost_usd,
                basis=priced.basis,
                failed=False,
            )
        )

    def charge_failure(
        self, tier: str, leaf: ChatBackend, input_tokens: int, attempts: int
    ) -> None:
        tokens = input_tokens * attempts
        priced = guard_price(
            provider=leaf.provider_name,
            model=leaf.model_name,
            prompt_tokens=tokens,
            completion_tokens=0,
            reported_usd=None,
            source=self._source,
            label=f"failed {tier} leaf",
        )
        self._add(
            LeafCall(
                tier=tier,
                prompt_tokens=tokens,
                completion_tokens=0,
                reported_cost_usd=None,
                cost_usd=priced.cost_usd,
                basis=priced.basis,
                failed=True,
            )
        )


class MeteredBackend:
    """A leaf backend whose every call is metered (see the module doc)."""

    def __init__(self, inner: ChatBackend, *, meter: LeafMeter, tier: str) -> None:
        self._inner = inner
        self._meter = meter
        self._tier = tier
        self._attempts = 1 if disable_sdk_retries(inner) else 1 + SDK_DEFAULT_RETRIES

    @property
    def inner(self) -> ChatBackend:
        return self._inner

    @property
    def attempts_per_call(self) -> int:
        return self._attempts

    @property
    def provider_name(self) -> str:
        return self._inner.provider_name

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def supports_native_tools(self) -> bool:
        return self._inner.supports_native_tools

    @property
    def supports_vision(self) -> bool:
        return self._inner.supports_vision

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - transparent forwarding
        return getattr(self._inner, name)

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
        self._meter.check_open()
        try:
            response = await self._inner.chat(
                messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                stop=stop,
                top_p=top_p,
                top_k=top_k,
            )
        except Exception:
            self._meter.charge_failure(
                self._tier, self, prompt_tokens(messages, tools), self._attempts
            )
            raise
        self._meter.charge(self._tier, self, response.usage)
        return response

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
        """The agentic loop never streams; an unmetered stream is refused outright."""
        msg = "the compaction eval meters chat() only; streaming is not supported"
        raise NotImplementedError(msg)
        yield  # pragma: no cover - makes this an async generator


def _wrap_backend(backend: ChatBackend, meter: LeafMeter, tier: str) -> ChatBackend:
    if isinstance(backend, MultiModelChatBackend):
        leaves: list[ChatBackend] = [
            MeteredBackend(leaf, meter=meter, tier=tier) for leaf in backend.backends
        ]
        return MultiModelChatBackend(
            leaves,
            tier_name=backend.tier_name,
            max_retries_per_backend=getattr(backend, "_max_retries", _CHAIN_DEFAULT_RETRIES),
        )
    return MeteredBackend(backend, meter=meter, tier=tier)


def wrap_registry(registry: TierRegistry, meter: LeafMeter) -> TierRegistry:
    """A registry serving the same tiers, every leaf metered by ``meter``.

    A backend shared by several tiers stays shared (one wrapper), so the tier fallback
    the registry applies is unchanged.
    """
    wrapped: dict[int, ChatBackend] = {}
    tiers: dict[str, TierConfig] = {}
    for name in registry.configured_tier_names:
        original = registry.get(name)
        if id(original) not in wrapped:
            wrapped[id(original)] = _wrap_backend(original, meter, name)
        backend = wrapped[id(original)]
        tiers[name] = TierConfig(
            name=name,
            backend_config=BackendConfig(
                provider=backend.provider_name,  # type: ignore[arg-type]
                model=backend.model_name,
                api_key=None,
            ),
            preconstructed_backend=backend,
        )
    return TierRegistry(tiers)
