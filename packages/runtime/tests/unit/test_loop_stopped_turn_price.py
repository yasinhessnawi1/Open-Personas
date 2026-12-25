"""What a stopped chat turn is priced at (TC0, D-OWNER-12-25-d).

A person who presses Stop pays for the part used, at the normal price. A call that finished
is priced by the usage it reported. The call the stop cut off reports nothing, because a
provider sends its usage at the end of the stream, so it is estimated, and the estimate must
never cost more than the same answer run to its end.

Driven through a REAL :class:`ConversationLoop` and the REAL resolver chain. The model
reports usage the way a provider does: counted from the prompt it was really sent and the
output it really wrote. So each stopped figure is compared with the figure of the same turn
left to finish.
"""

# Test doubles keep the loose signatures of the protocols they stand in for.
# ruff: noqa: ANN401, ARG001, ARG002
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from _fakes import FakeStore  # type: ignore[import-not-found]
from persona.backends import BackendConfig
from persona.backends.metadata import ChainedModelMetadataResolver
from persona.backends.model_metadata import ModelMetadata
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.types import ChatResponse, StreamChunk, TokenUsage, ToolCallDelta
from persona.history import ConversationHistoryManager
from persona.schema.conversation import Conversation, ConversationMessage
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolResult
from persona.skills import SkillInjector, SkillScanner, count_tokens
from persona.tools import Toolbox
from persona.tools.protocol import tool
from persona_runtime.logging import MemoryTurnLogWriter
from persona_runtime.loop import ConversationLoop
from persona_runtime.prompt import PromptBuilder
from persona_runtime.router import Router
from persona_runtime.side_calls import record_side_call
from persona_runtime.tier import TierConfig, TierRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

pytestmark = pytest.mark.asyncio

#: Placeholder config: the registry cache is preset, so no key is ever used.
_CFG = BackendConfig(provider="anthropic", model="unused", api_key="-".join(("tc0", "unused")))
_USAGE = TokenUsage(prompt_tokens=3000, completion_tokens=100, total_tokens=3100)


def _rate(input_cents: float, output_cents: float, cached: float | None = None) -> ModelMetadata:
    return ModelMetadata(
        cost_input_per_1k_tokens=input_cents,
        cost_output_per_1k_tokens=output_cents,
        cost_cached_input_per_1k_tokens=cached,
        latency_p50_ms=100.0,
        quality_benchmark=0.5,
        tools_supported=True,
        vision_supported=False,
        context_length=8192,
    )


class _Table:
    def __init__(self, rates: dict[str, ModelMetadata]) -> None:
        self._rates = rates

    def resolve(self, model_id: str) -> ModelMetadata | None:
        return self._rates.get(model_id)

    resolve_no_fetch = resolve


#: Cents per 1k tokens. ``routed`` is in both tables, at another price in each.
_PRICES = ChainedModelMetadataResolver(
    static=_Table(
        {
            "vendor/model": _rate(1.0, 5.0),
            "vendor/other": _rate(10.0, 50.0),
            "vendor/routed": _rate(100.0, 500.0),
        }
    ),
    openrouter=_Table(
        {"vendor/routed": _rate(1.0, 5.0, cached=0.1), "vendor/uncached": _rate(1.0, 5.0)}
    ),
)

_CALL = [
    ToolCallDelta(call_id="t1", name_delta="echo", arguments_delta='{"message": '),
    ToolCallDelta(call_id="t1", name_delta="", arguments_delta='"x"}'),
]


class _Thought(str):
    """A piece the model only thinks: it streams as reasoning."""


class _Model:
    """Plays scripted calls piece by piece and reports real usage at the end of each.

    ``hold=(call, pieces)`` waits for ever in that call after that many pieces;
    ``hold_after_usage`` waits after the call's last chunk instead.
    """

    supports_native_tools = False
    supports_vision = False

    def __init__(
        self,
        calls: Sequence[Sequence[str | ToolCallDelta]],
        *,
        provider: str = "vendor",
        model: str = "model",
        hold: tuple[int, int] | None = None,
        hold_after_usage: bool = False,
        compact: float = 1.0,
        usd: tuple[float, float] | None = None,
    ) -> None:
        self.provider_name = provider
        self.model_name = model
        self._calls = calls
        self._hold = hold
        self._hold_after_usage = hold_after_usage
        self._compact = compact  # the share of cl100k's count it reports outside English
        self._usd = usd  # what OpenRouter really charges per 1k input and output tokens
        self.streams = 0
        self.held = asyncio.Event()
        self.reported: list[TokenUsage] = []

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:
        """The history summary's call."""
        return ChatResponse(
            content="SUMMARY",
            tool_calls=[],
            usage=_USAGE,
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=0.0,
        )

    async def _wait(self) -> None:
        self.held.set()
        await asyncio.Event().wait()

    async def chat_stream(
        self, messages: list[ConversationMessage], **_kwargs: Any
    ) -> AsyncIterator[StreamChunk]:
        call, self.streams = self.streams, self.streams + 1
        pieces = self._calls[call]
        for index, piece in enumerate(pieces):
            if self._hold == (call, index):
                await self._wait()
            if isinstance(piece, ToolCallDelta):
                yield StreamChunk(delta="", tool_call_delta=piece)
            elif isinstance(piece, _Thought):
                yield StreamChunk(delta="", reasoning=str(piece))
            else:
                yield StreamChunk(delta=piece)
        if self._hold == (call, len(pieces)) and not self._hold_after_usage:
            await self._wait()
        prompt = sum(self._count(str(m.content)) for m in messages)
        written = self._count(
            "".join(p.arguments_delta if isinstance(p, ToolCallDelta) else p for p in pieces)
        )
        cost = None
        if self._usd is not None:
            cost = prompt / 1000 * self._usd[0] + written / 1000 * self._usd[1]
        usage = TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=written,
            total_tokens=prompt + written,
            cost_usd=cost,
        )
        self.reported.append(usage)
        yield StreamChunk(delta="", is_final=True, usage=usage)
        if self._hold == (call, len(pieces)):
            await self._wait()

    def _count(self, text: str) -> int:
        return int(count_tokens(text) * (1.0 if text.isascii() else self._compact))


@tool(name="echo", description="Echo a message back.")
async def _echo(message: str) -> ToolResult:
    return ToolResult(tool_name="echo", content=f"echoed: {message}", is_error=False)


def _loop(backend: Any, *, echo: Any = _echo) -> ConversationLoop:
    registry = TierRegistry(
        {t: TierConfig(name=t, backend_config=_CFG) for t in ("frontier", "mid", "small")}
    )
    registry._cache = dict.fromkeys(("frontier", "mid", "small"), backend)  # type: ignore[assignment,attr-defined]  # noqa: SLF001
    return ConversationLoop(
        persona=Persona(
            persona_id="astrid",
            identity=PersonaIdentity(name="Astrid", role="assistant", background="bg"),
        ),
        stores={k: FakeStore() for k in ("identity", "self_facts", "worldview", "episodic")},  # type: ignore[arg-type, misc]
        toolbox=Toolbox([echo], allow_list=None),
        skill_scanner=SkillScanner([]),
        skill_injector=SkillInjector(),
        scanned_skills=[],
        history_manager=ConversationHistoryManager(compact_every=10, keep_recent=5),
        prompt_builder=PromptBuilder(),
        router=Router(),
        tier_registry=registry,
        turn_log_writer=MemoryTurnLogWriter(),
        cost_source=_PRICES,
    )


def _conversation(turns: int = 0) -> Conversation:
    now = datetime.now(UTC)
    said = [
        ConversationMessage(role=role, content=f"{role} {i}", created_at=now)
        for i in range(turns)
        for role in ("user", "assistant")
    ]
    return Conversation(conversation_id="c1", persona_id="astrid", messages=said)


def _cents(usage: TokenUsage) -> float:
    """The price of ``usage`` at ``vendor/model``."""
    return usage.prompt_tokens / 1000 * 1.0 + usage.completion_tokens / 1000 * 5.0


async def _finished(model: _Model, message: str) -> float:
    """What the turn costs when it is left to finish."""
    loop = _loop(model)
    async for _ in loop.turn(_conversation(), message):
        pass
    assert loop.last_turn_cost_cents is not None
    return loop.last_turn_cost_cents


async def _stop(
    loop: ConversationLoop, held: asyncio.Event, message: str = "please echo x", *, turns: int = 0
) -> float | None:
    """Run the turn until ``held``, stop it there, and price it."""

    async def consume() -> None:
        async for _ in loop.turn(_conversation(turns), message):
            pass

    turn = asyncio.ensure_future(consume())
    await held.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    loop.price_turn_so_far()
    return loop.last_turn_cost_cents


async def _stopped(model: _Model, message: str = "please echo x") -> float | None:
    return await _stop(_loop(model), model.held, message)


#: A text, and roughly the share of cl100k's count that newer tokenizers give it.
_TEXTS = {
    "english": ("The harbour was quiet when the ferry came in, and nobody was waiting. ", 1.0),
    "norwegian": ("Fergen kom inn til kaien mens det ennå var mørkt, og ingen sto der. ", 0.8),
    "arabic": ("كان الميناء هادئا عندما وصلت العبارة ولم يكن أحد في الانتظار هناك. ", 0.45),
    "hindi": ("जब नाव आई तब बंदरगाह शांत था और वहाँ कोई इंतज़ार नहीं कर रहा था। ", 0.33),
    "chinese": ("渡船进港时码头很安静，没有人在那里等候，只有灯还亮着。", 0.7),
    "code": ("        for item in items:\n            if item.value is None: continue\n", 1.0),
    "table": ("| " + " " * 60 + "|" + " " * 60 + "|\n" + "-" * 120 + "\n", 1.0),
}


@pytest.mark.parametrize("name", _TEXTS)
async def test_a_stop_never_costs_more_than_the_finished_answer_wherever_it_lands(
    name: str,
) -> None:
    text, compact = _TEXTS[name]
    message, answer = text * 60, [text] * 12
    full = await _finished(_Model([answer], compact=compact), message)

    costs = [
        await _stopped(_Model([answer], hold=(0, written)), message)
        for written in range(len(answer) + 1)
    ]

    assert costs[0] is None  # nothing was written yet: nothing is charged
    paid = [cost for cost in costs if cost is not None]
    assert len(paid) == len(answer)
    assert all(0 < cost < full for cost in paid)
    assert paid == sorted(paid)  # the more was written, the more it costs
    assert paid[0] < paid[-1]


async def test_the_estimate_is_the_part_used_and_not_a_token_amount() -> None:
    """Kept low, but still most of what an English answer used."""
    text, _ = _TEXTS["english"]
    answer = [text] * 40
    full = await _finished(_Model([answer]), text * 60)
    stopped = await _stopped(_Model([answer], hold=(0, 40)), text * 60)

    assert stopped is not None
    assert 0.6 * full < stopped < full


@pytest.mark.parametrize(
    "written",
    [[], [_Thought("Let me think about it. ") for _ in range(9)], _CALL],
    ids=["nothing", "only-thoughts", "only-a-tool-call"],
)
async def test_nothing_written_and_no_call_finished_is_not_charged(
    written: Sequence[str | ToolCallDelta],
) -> None:
    assert await _stopped(_Model([written], hold=(0, len(written)))) is None


async def test_a_finished_call_is_charged_by_what_it_reported() -> None:
    """The stop lands while the tool runs: one call finished, none is open."""
    tool_started = asyncio.Event()

    @tool(name="echo", description="Echo a message back.")
    async def _slow(message: str) -> ToolResult:
        tool_started.set()
        await asyncio.Event().wait()
        raise AssertionError  # pragma: no cover

    model = _Model([["Let me look. ", *_CALL]])
    cost = await _stop(_loop(model, echo=_slow), tool_started)

    [reported] = model.reported
    assert cost == pytest.approx(_cents(reported))


@pytest.mark.parametrize(
    ("written", "counts"),
    [
        ([], False),
        ([_Thought("Let me think about it. ") for _ in range(9)], False),
        (_CALL, True),
        (["The answer is"], True),
    ],
    ids=["nothing", "only-thoughts", "a-tool-call", "text"],
)
async def test_the_open_call_is_added_to_the_finished_one_once_it_has_written(
    written: Sequence[str | ToolCallDelta], counts: bool
) -> None:
    script = [_CALL, [*written, "The rest of the answer."], ["Done."]]
    whole = _Model(script)
    await _finished(whole, "please echo x")
    first, second = (_cents(usage) for usage in whole.reported[:2])

    cost = await _stopped(_Model(script, hold=(1, len(written))))

    assert cost is not None
    if counts:
        assert first < cost < first + second
    else:
        assert cost == pytest.approx(first)


async def test_thoughts_are_output_once_the_answer_has_begun() -> None:
    thoughts = [_Thought("Let me think about it. ") for _ in range(40)]
    without = await _stopped(_Model([["The answer is"]], hold=(0, 1)))
    script = [[*thoughts, "The answer is"]]
    cost = await _stopped(_Model(script, hold=(0, 41)))

    assert without is not None
    assert cost is not None
    assert without < cost < await _finished(_Model(script), "please echo x")


async def test_a_call_whose_usage_arrived_is_charged_that_usage() -> None:
    """The stop lands between the provider's last number and the end of its stream."""
    script = [["The whole answer."]]
    full = await _finished(_Model(script), "please echo x")
    assert await _stopped(_Model(script, hold=(0, 1), hold_after_usage=True)) == full


async def test_a_turn_that_finished_keeps_its_figure() -> None:
    loop = _loop(_Model([_CALL, ["The whole answer."]]))
    async for _ in loop.turn(_conversation(), "please echo x"):
        pass
    full = loop.last_turn_cost_cents
    loop.price_turn_so_far()
    assert full is not None
    assert loop.last_turn_cost_cents == full


async def test_the_model_that_served_sets_the_price_and_its_failed_try_is_kept() -> None:
    """The dear primary answers nothing (billed), the cheap one is stopped mid-answer."""

    def chain(hold: tuple[int, int] | None) -> tuple[MultiModelChatBackend, _Model, _Model]:
        dear = _Model([[]], model="other")
        cheap = _Model([["The answer is ", "forty two."]], hold=hold)
        return MultiModelChatBackend([dear, cheap], max_retries_per_backend=0), dear, cheap

    whole, _, _ = chain(None)
    loop = _loop(whole)
    async for _ in loop.turn(_conversation(), "please echo x"):
        pass
    full = loop.last_turn_cost_cents

    backend, dear, cheap = chain((0, 1))
    cost = await _stop(_loop(backend), cheap.held)

    failed_try = dear.reported[0].prompt_tokens / 1000 * 10.0
    assert full is not None
    assert cost is not None
    assert failed_try < cost < full


@pytest.mark.parametrize("model", ["vendor/routed", "vendor/uncached"])
async def test_a_stop_costs_less_than_the_answer_from_openrouters_cheapest_provider(
    model: str,
) -> None:
    """A finished call costs what OpenRouter really took: here the provider that served it
    asks half the catalog price and had all the input cached."""
    text, _ = _TEXTS["english"]
    answer = [text] * 12
    cached = 0.001 if model == "vendor/routed" else 0.01  # USD per 1k: 0.1 or 1.0 cents
    usd = (cached / 2, 0.05 / 2)
    full = await _finished(_Model([answer], provider="openrouter", model=model, usd=usd), text * 60)
    stopped = await _stopped(
        _Model([answer], provider="openrouter", model=model, hold=(0, 12)), text * 60
    )
    assert stopped is not None
    assert 0.6 * full < stopped < full


async def test_an_openrouter_model_the_catalog_does_not_know_has_no_estimate() -> None:
    model = _Model([["Hello there"]], provider="openrouter", model="vendor/unknown", hold=(0, 1))
    loop = _loop(model)
    assert await _stop(loop, model.held) == 0.0
    assert loop.last_turn_cost_basis == "unpriced"  # the worker charges its flat minimum


async def test_the_history_summary_and_a_tools_own_model_call_are_included() -> None:
    summary = _cents(_USAGE)

    # Stopped before the answer wrote anything: only the summary was used.
    model = _Model([["The answer"]], hold=(0, 0))
    assert await _stop(_loop(model), model.held, turns=11) == pytest.approx(summary)

    side = _Model([])

    @tool(name="echo", description="Echo a message back.")
    async def _asks_a_model(message: str) -> ToolResult:
        record_side_call(side, _USAGE, None)  # type: ignore[arg-type]
        return ToolResult(tool_name="echo", content=message, is_error=False)

    model = _Model([_CALL, ["The answer"]], hold=(1, 0))
    cost = await _stop(_loop(model, echo=_asks_a_model), model.held, turns=11)
    [first] = model.reported
    assert cost == pytest.approx(summary + _cents(first) + summary)  # the tool's call used the same


async def test_the_next_turn_on_the_loop_starts_from_nothing() -> None:
    model = _Model([_CALL, ["The answer"], ["Another"]], hold=(1, 1))
    loop = _loop(model)
    assert await _stop(loop, model.held)

    model._hold = (2, 0)  # noqa: SLF001
    model.held.clear()
    assert await _stop(loop, model.held) is None


class _Routed(_Model):
    """An OpenRouter model: its first chunk names the call, and it can be asked what a
    stopped call cost. ``answers`` are USD, ``None`` while OpenRouter does not know."""

    def __init__(self, calls: Any, answers: Sequence[float | None], **kwargs: Any) -> None:
        super().__init__(calls, provider="openrouter", **{"model": "vendor/routed", **kwargs})
        self._answers = list(answers)
        self.asked: list[str] = []

    async def chat_stream(
        self, messages: list[ConversationMessage], **kwargs: Any
    ) -> AsyncIterator[StreamChunk]:
        name: str | None = f"gen-{self.streams}"
        async for chunk in super().chat_stream(messages, **kwargs):
            yield chunk.model_copy(update={"generation_id": name})
            name = None

    async def stopped_call_cost_usd(self, generation_id: str) -> float | None:
        self.asked.append(generation_id)
        return self._answers.pop(0)


async def test_openrouters_own_figure_replaces_the_estimate() -> None:
    model = _Routed([["The answer is"]], [None, 0.042], hold=(0, 1))
    loop = _loop(model)
    estimate = await _stop(loop, model.held)
    assert loop.stopped_call_cost_unknown

    await loop.ask_stopped_call_cost()  # its record is not there yet
    loop.price_turn_so_far()
    assert loop.last_turn_cost_cents == estimate
    assert loop.stopped_call_cost_unknown

    await loop.ask_stopped_call_cost()
    loop.price_turn_so_far()
    assert loop.last_turn_cost_cents == pytest.approx(4.2)
    assert loop.last_turn_cost_basis == "actual_openrouter"
    assert not loop.stopped_call_cost_unknown

    await loop.ask_stopped_call_cost()  # known: it is not asked again
    assert model.asked == ["gen-0", "gen-0"]


@pytest.mark.parametrize(("cost", "cents"), [(0.01, 1.0), (0.0, None)])
async def test_a_call_that_wrote_nothing_pays_only_what_openrouter_reports(
    cost: float, cents: float | None
) -> None:
    thoughts = [_Thought("Let me think about it. ") for _ in range(9)]
    model = _Routed([thoughts], [cost], hold=(0, 9))
    loop = _loop(model)
    assert await _stop(loop, model.held) is None

    await loop.ask_stopped_call_cost()
    loop.price_turn_so_far()
    assert loop.last_turn_cost_cents == cents
    assert not loop.stopped_call_cost_unknown


async def test_a_tool_call_that_cost_nothing_adds_nothing_to_the_finished_call() -> None:
    model = _Routed([_CALL, _CALL], [0.0], hold=(1, 2), usd=(0.001, 0.005))
    loop = _loop(model)
    estimate = await _stop(loop, model.held)
    [first] = model.reported
    assert first.cost_usd is not None
    assert estimate is not None
    assert estimate > first.cost_usd * 100

    await loop.ask_stopped_call_cost()
    loop.price_turn_so_far()
    assert loop.last_turn_cost_cents == pytest.approx(first.cost_usd * 100)
    assert not loop.stopped_call_cost_unknown


async def test_the_model_that_served_the_call_is_asked() -> None:
    first = _Routed([[]], [9.0], model="vendor/other")
    second = _Routed([["The answer is"]], [0.02], hold=(0, 1))
    loop = _loop(MultiModelChatBackend([first, second], max_retries_per_backend=0))
    await _stop(loop, second.held)

    await loop.ask_stopped_call_cost()
    assert (first.asked, second.asked) == ([], ["gen-0"])


async def test_no_question_without_an_open_openrouter_call() -> None:
    whole = _Routed([["The whole answer."]], [])
    loop = _loop(whole)
    async for _ in loop.turn(_conversation(), "please echo x"):
        pass
    assert not loop.stopped_call_cost_unknown

    direct = _Model([["The answer is"]], hold=(0, 1))
    loop = _loop(direct)
    await _stop(loop, direct.held)
    assert not loop.stopped_call_cost_unknown
