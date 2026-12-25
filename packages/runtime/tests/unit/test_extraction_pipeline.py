"""The runtime LLM extractor pipeline (Spec K2, T2; the ratified layering split).

``LlmExtractor`` implements the persona-CORE ``Extractor`` Protocol in
persona-RUNTIME: build the versioned prompt → one ``backend.chat`` call (the
small/mid tier is injected at composition, D-K2-3) → lenient parse → bounded
candidates. Mocked-LLM tests: the LLM is a stub backend returning canned content,
so these grade the *pipeline logic*, not a real model (that is T6's job).
"""

# ruff: noqa: ANN401 — the ChatBackend stub mirrors the protocol's loose **kwargs sig.

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger as _loguru_logger
from persona.backends.types import ChatResponse, TokenUsage
from persona.extraction import ExtractionInput, Extractor, InteractionKind
from persona_runtime.extraction.errors import ExtractionFailure, ExtractionOutputError
from persona_runtime.extraction.pipeline import LlmExtractor

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.schema.conversation import ConversationMessage


@pytest.fixture
def loguru_capture() -> Iterator[list[str]]:
    """Capture emitted loguru messages (the project wraps loguru, so caplog is blind)."""
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="INFO")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


class _StubBackend:
    """A ChatBackend stub that returns a fixed ``content`` and records the call."""

    def __init__(self, content: str, *, completion_tokens: int = 5) -> None:
        self._content = content
        self._completion_tokens = completion_tokens
        self.calls: list[dict[str, Any]] = []

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def model_name(self) -> str:
        return "claude-haiku-4-5-20251001"

    @property
    def supports_native_tools(self) -> bool:
        return False

    @property
    def supports_vision(self) -> bool:
        return False

    async def chat(
        self, messages: list[ConversationMessage], *, temperature: float = 0.0, **kwargs: Any
    ) -> ChatResponse:
        self.calls.append({"messages": messages, "temperature": temperature, **kwargs})
        return ChatResponse(
            content=self._content,
            tool_calls=[],
            usage=TokenUsage(
                prompt_tokens=10,
                completion_tokens=self._completion_tokens,
                total_tokens=10 + self._completion_tokens,
            ),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=0.0,
        )

    def chat_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - unused
        raise NotImplementedError


def _input(content: str = "USER: I'm vegetarian now.") -> ExtractionInput:
    return ExtractionInput(
        interaction_kind=InteractionKind.CONVERSATION,
        interaction_id="c1",
        persona_id="p1",
        content=content,
    )


def test_llm_extractor_satisfies_the_core_protocol() -> None:
    assert isinstance(LlmExtractor(backend=_StubBackend("{}")), Extractor)


@pytest.mark.asyncio
async def test_extract_parses_the_models_candidates() -> None:
    backend = _StubBackend(
        '{"candidates": [{"concept_name": "vegetarian", "content": "user is vegetarian",'
        ' "node_kind": "preference", "evidence_span": "I\'m vegetarian now"}]}'
    )
    out = await LlmExtractor(backend=backend).extract(_input())
    assert [c.concept_name for c in out] == ["vegetarian"]


@pytest.mark.asyncio
async def test_extract_is_deterministic_temperature_zero() -> None:
    backend = _StubBackend('{"candidates": []}')
    await LlmExtractor(backend=backend).extract(_input())
    assert backend.calls[0]["temperature"] == 0.0


@pytest.mark.asyncio
async def test_extract_sends_system_prompt_and_interaction_content() -> None:
    backend = _StubBackend('{"candidates": []}')
    await LlmExtractor(backend=backend).extract(_input("USER: my daughter is named Lina"))
    msgs = backend.calls[0]["messages"]
    assert msgs[0].role == "system"
    assert any("Lina" in m.content for m in msgs if isinstance(m.content, str))


@pytest.mark.asyncio
async def test_unparseable_output_raises_a_typed_error_not_an_empty_result() -> None:
    """R9-254: output that cannot be read is a failure the synthesis job retries, not
    "nothing to learn", which would mark the window synthesised for good."""
    with pytest.raises(ExtractionOutputError) as caught:
        await LlmExtractor(backend=_StubBackend("The user is a nurse.")).extract(_input())
    assert caught.value.failure is ExtractionFailure.UNPARSEABLE


@pytest.mark.asyncio
async def test_a_reply_saying_there_is_nothing_to_extract_is_not_a_failure() -> None:
    """R9-357: no retry, so one model call and one free request for this window."""
    backend = _StubBackend("sorry, nothing to extract")
    assert await LlmExtractor(backend=backend).extract(_input()) == ()


@pytest.mark.asyncio
async def test_output_cut_off_at_the_cap_is_reported_as_cut_off() -> None:
    """A reasoning model that spent the whole cap stops mid-JSON (the R9-248 class)."""
    backend = _StubBackend('{"candidates": [{"concept_name": "nur', completion_tokens=1536)
    with pytest.raises(ExtractionOutputError) as caught:
        await LlmExtractor(backend=backend, max_tokens=1536).extract(_input())
    assert caught.value.failure is ExtractionFailure.CUT_OFF


@pytest.mark.asyncio
async def test_an_empty_reply_at_the_cap_is_cut_off() -> None:
    """A reasoning model can spend the cap on reasoning and return no text at all."""
    backend = _StubBackend("", completion_tokens=1536)
    with pytest.raises(ExtractionOutputError) as caught:
        await LlmExtractor(backend=backend, max_tokens=1536).extract(_input())
    assert caught.value.failure is ExtractionFailure.CUT_OFF


@pytest.mark.asyncio
async def test_the_error_carries_no_model_output_text() -> None:
    """The error text becomes the job's ``last_error`` and log lines: no user content."""
    secret_text = "the user said their sister is called Mariam"
    with pytest.raises(ExtractionOutputError) as caught:
        await LlmExtractor(backend=_StubBackend(secret_text)).extract(_input())
    assert "Mariam" not in str(caught.value)
    assert "Mariam" not in repr(caught.value.args)


@pytest.mark.asyncio
async def test_a_valid_empty_answer_is_an_empty_result_not_an_error() -> None:
    out = await LlmExtractor(backend=_StubBackend('{"candidates": []}')).extract(_input())
    assert out == ()


@pytest.mark.asyncio
async def test_restraint_cap_truncates_and_logs(loguru_capture: list[str]) -> None:
    # A runaway model is bounded by a structural backstop (the prompt anchors 0–3;
    # the cap is defense-in-depth). The drop is logged, never silent.
    items = ", ".join(
        f'{{"concept_name": "c{i}", "content": "d", "node_kind": "fact", "evidence_span": "e{i}"}}'
        for i in range(10)
    )
    backend = _StubBackend(f'{{"candidates": [{items}]}}')
    out = await LlmExtractor(backend=backend, max_candidates=3).extract(_input())
    assert len(out) == 3
    assert any("truncat" in m.lower() or "max_candidates" in m for m in loguru_capture)
