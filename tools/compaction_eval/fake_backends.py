"""Deterministic stand-ins for the frontier and background (small) tiers.

``--fake`` mode runs the whole pipeline (the real loop, compactor, pruner, pricing, spend
cap, records and summary) with these instead of provider backends, so it costs nothing and
gives the same result on every run.

* :class:`FakeAgentBackend` (frontier) is STATELESS: each step it reads the context it is
  handed. No tool result yet: open the task's first record. The latest tool result names a
  next record: open it. It says it is the last: answer, by applying the task's own
  ``solve`` to the fields it can still SEE in the context. A field lost to compaction or
  pruning is simply not there, so the answer goes wrong the way a real model's would.
* :class:`FakeSummariserBackend` (small) is a lossy summariser: it keeps the first
  :data:`SUMMARY_FACT_LIMIT` field lines it finds, oldest first, and drops the rest.
  Repeated compactions summarise earlier summaries, so a run that compacts often loses
  more.

Both report token usage counted with the same tokenizer the compactor uses, over what a
provider would actually be sent (the rendered messages plus the tool schemas), and both
report ``cost_usd=None`` like every non-OpenRouter provider, so the pricing path prices
them from the static tables under their (provider, model) identity. The default
identities are in those tables, so the window bound is known and a budget is never
clamped to the 4,096 fallback.
"""

# ruff: noqa: ARG002 - the fakes implement the ChatBackend protocol's full signatures.

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

from persona.backends import ChatResponse
from persona.backends.types import TokenUsage
from persona.schema.tools import ToolCall
from persona.skills import count_tokens

from tools.compaction_eval.records import FACT_PATTERN, NEXT_PATTERN
from tools.compaction_eval.tasks import OPEN_RECORD_TOOL

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from persona.backends.types import StreamChunk, ToolSpec
    from persona.schema.conversation import ConversationMessage

    from tools.compaction_eval.tasks import EvalTask

__all__ = [
    "FAKE_FRONTIER_IDENTITY",
    "FAKE_SMALL_IDENTITY",
    "SUMMARY_FACT_LIMIT",
    "FakeAgentBackend",
    "FakeSummariserBackend",
    "visible_fields",
]

#: Priced in the static tables ($3 / $15 per Mtok, 1M window).
FAKE_FRONTIER_IDENTITY: Final = ("anthropic", "claude-sonnet-4-6")
#: Priced in the static tables ($1 / $5 per Mtok, 200k window).
FAKE_SMALL_IDENTITY: Final = ("anthropic", "claude-haiku-4-5")
#: How many field lines the fake summary keeps; everything after is lost.
SUMMARY_FACT_LIMIT: Final = 8
#: Tokens a provider adds per call for roles and framing; a small honest constant.
_CALL_OVERHEAD_TOKENS: Final = 12


def _render(messages: Sequence[ConversationMessage]) -> str:
    return "\n".join(f"{m.role}: {m.content}" for m in messages)


def _prompt_tokens(messages: Sequence[ConversationMessage], tools: list[ToolSpec] | None) -> int:
    schema = json.dumps([spec.model_dump(mode="json") for spec in tools]) if tools else ""
    return count_tokens(_render(messages)) + count_tokens(schema) + _CALL_OVERHEAD_TOKENS


def visible_fields(text: str) -> dict[str, dict[str, str]]:
    """Every ``record <id> <field>: <value>`` line in ``text``: id -> field -> value."""
    found: dict[str, dict[str, str]] = {}
    for record_id, label, value in FACT_PATTERN.findall(text):
        found.setdefault(record_id, {})[label] = value
    return found


def _latest_tool_result(messages: Sequence[ConversationMessage]) -> str | None:
    for message in reversed(messages):
        if "tool_call_id" in (message.metadata or {}):
            content = message.content
            return content if isinstance(content, str) else str(content)
    return None


class _FakeBackend:
    """The ChatBackend surface the loop reads. No ``max_tokens``: the window decides."""

    def __init__(self, identity: tuple[str, str]) -> None:
        self._provider, self._model = identity
        self.chat_calls = 0

    @property
    def provider_name(self) -> str:
        return self._provider

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def supports_native_tools(self) -> bool:
        return True

    @property
    def supports_vision(self) -> bool:
        return False

    def _response(
        self, content: str, prompt_tokens: int, tool_calls: list[ToolCall] | None = None
    ) -> ChatResponse:
        calls = tool_calls or []
        emitted = content + json.dumps([call.args for call in calls])
        completion = count_tokens(emitted) + _CALL_OVERHEAD_TOKENS
        return ChatResponse(
            content=content,
            tool_calls=calls,
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion,
                total_tokens=prompt_tokens + completion,
            ),
            model=self._model,
            provider=self._provider,
            latency_ms=0.0,
        )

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
        """Never used by the agentic loop; present for the protocol."""
        msg = "the compaction eval fakes do not stream"
        raise NotImplementedError(msg)
        yield  # pragma: no cover - makes this an async generator


class FakeAgentBackend(_FakeBackend):
    """The frontier tier: follows the chain, then answers from what it can still see."""

    def __init__(
        self, task: EvalTask, *, identity: tuple[str, str] = FAKE_FRONTIER_IDENTITY
    ) -> None:
        super().__init__(identity)
        self._task = task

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
        **_kwargs: Any,  # noqa: ANN401 - forward-compatible sampling knobs
    ) -> ChatResponse:
        self.chat_calls += 1
        prompt_tokens = _prompt_tokens(messages, tools)
        if not tools:
            # The best-effort summary at the step cap: no tools are offered.
            return self._response("Partial result: the chain was not finished.", prompt_tokens)
        latest = _latest_tool_result(messages)
        next_id = self._task.start_id
        if latest is not None:
            match = NEXT_PATTERN.search(latest)
            if match is None or match.group(1) == "none":
                answer = self._task.solve(visible_fields(_render(messages)))
                return self._response(f"[FINAL] ANSWER: {answer}", prompt_tokens)
            next_id = match.group(1)
        call = ToolCall(
            name=OPEN_RECORD_TOOL,
            args={"record_id": next_id},
            call_id=f"call-{self.chat_calls}",
        )
        return self._response("", prompt_tokens, [call])


class FakeSummariserBackend(_FakeBackend):
    """The background tier: a lossy summary keeping the oldest field lines only."""

    def __init__(
        self,
        *,
        identity: tuple[str, str] = FAKE_SMALL_IDENTITY,
        fact_limit: int = SUMMARY_FACT_LIMIT,
    ) -> None:
        super().__init__(identity)
        self._fact_limit = fact_limit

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
        **_kwargs: Any,  # noqa: ANN401 - forward-compatible sampling knobs
    ) -> ChatResponse:
        self.chat_calls += 1
        text = _render(messages)
        lines: list[str] = []
        for match in FACT_PATTERN.finditer(text):
            line = match.group(0)
            if line not in lines:
                lines.append(line)
        kept = lines[: self._fact_limit]
        summary = "Earlier steps read archive records. Notes: " + " ; ".join(kept)
        return self._response(summary, _prompt_tokens(messages, tools))
