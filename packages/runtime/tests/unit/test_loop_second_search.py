"""The second memory search of a chat turn: when it runs, what it may touch, what it costs.

Driven through a REAL :class:`ConversationLoop`, retrieval and prompt builder. Fakes stand only at
the edge: the small model, the answering model and the stores.
"""

# Test doubles keep the loose signatures of the protocols they stand in for.
# ruff: noqa: ANN401, ARG002
from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from _fakes import FakeStore  # type: ignore[import-not-found]
from loguru import logger as _loguru_logger
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.types import ChatResponse  # noqa: TC002 - an annotation of the fakes
from persona.schema.chunks import PersonaChunk
from persona_runtime.initiative.verbs import InitiativeVerb
from persona_runtime.prompt import GraphContext
from persona_runtime.retrieval import EARLY_RETRIEVE_TOP_K
from persona_runtime.second_search import ModelSecondSearchInterpreter
from persona_runtime.unified_recall import UnifiedProjection
from test_loop_per_round_pricing import _Member  # type: ignore[import-not-found]
from test_loop_side_call_pricing import (  # type: ignore[import-not-found]
    _DIAL_MESSAGE,
    _conversation,
    _DialVerbs,
    _logs,
    _loop,
    _MeteredSideModel,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from persona_runtime.loop import ConversationLoop

pytestmark = pytest.mark.asyncio

_K = EARLY_RETRIEVE_TOP_K  # the budget of a first turn
_START = datetime(2026, 1, 1, tzinfo=UTC)
_MESSAGE = "what was the boat called again?"
_REPLY = json.dumps({"words": ["Havfruen", "sailing"], "sentence": "We named her Havfruen."})
_WARNING = "memory second search skipped"


def _chunk(name: str, day: int) -> PersonaChunk:
    return PersonaChunk(id=name, text=f"text-{name}.", created_at=_START + timedelta(days=day))


#: The newest memories, what the message finds, and what only the second search finds.
_RECENT = [_chunk(f"recent{i}", 100 + i) for i in range(4)]
_FIRST = [_chunk(f"first{i}", 50 + i) for i in range(_K)]
_SECOND = [_chunk(f"again{i}", 10 + i) for i in range(_K)]


class _Episodic(FakeStore):  # type: ignore[misc]
    """Answers the first query with ``first`` and every later one with ``second``."""

    def __init__(
        self, first: list[PersonaChunk] | None = None, second: list[PersonaChunk] | None = None
    ) -> None:
        super().__init__()
        self.first = _FIRST if first is None else first
        self.second = _SECOND if second is None else second
        self.asks: list[tuple[str, str, int]] = []
        self.reinforced: list[list[str]] = []
        self.fail_second = False

    def query(self, persona_id: str, query: str, top_k: int, **filters: Any) -> list[PersonaChunk]:
        self.asks.append((persona_id, query, top_k))
        if len(self.asks) == 1:
            return self.first[:top_k]
        if self.fail_second:
            msg = f"store failed on {query}"
            raise RuntimeError(msg)
        return self.second[:top_k]

    def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
        return _RECENT[::-1][:limit]

    def reinforce(self, persona_id: str, chunk_ids: list[str]) -> None:
        self.reinforced.append(chunk_ids)


class _SmallModel(_MeteredSideModel):  # type: ignore[misc]
    """The metered small model of the pricing tests, with a scripted reply."""

    def __init__(self, reply: str | Exception = _REPLY) -> None:
        super().__init__()
        self.reply = reply
        self.prompts: list[str] = []

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:
        self.prompts.append("\n".join(str(m.content) for m in messages))
        if isinstance(self.reply, Exception):
            self.calls += 1
            raise self.reply
        response: ChatResponse = await super().chat(messages)
        return response.model_copy(update={"content": self.reply})


class _HangingModel(_SmallModel):
    """Never answers. Records how its call ended."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.cancelled = False

    async def chat(self, messages: Any, **_kwargs: Any) -> ChatResponse:
        self.calls += 1
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError


class _Answer(_Member):  # type: ignore[misc]
    """The answering model; keeps the prompt it was given."""

    def __init__(self) -> None:
        super().__init__("dear", ["text"])
        self.prompt = ""

    async def chat_stream(self, messages: Any, **kwargs: Any) -> AsyncIterator[Any]:
        self.prompt = "\n".join(str(m.content) for m in messages)
        async for chunk in super().chat_stream(messages, **kwargs):
            yield chunk


class _Turn:
    """One loop with its fakes, ready to take a message."""

    def __init__(
        self,
        model: _SmallModel | None,
        *,
        episodic: _Episodic | None = None,
        timeout_s: float = 5.0,
        **extra: Any,
    ) -> None:
        self.model = model
        self.answer = _Answer()
        self.episodic = episodic or _Episodic()
        interpreter = (
            ModelSecondSearchInterpreter(backend=model, timeout_s=timeout_s)  # type: ignore[arg-type]
            if model is not None
            else None
        )
        self.loop: ConversationLoop = _loop(
            MultiModelChatBackend([self.answer]), second_search_interpreter=interpreter, **extra
        )
        self.loop._stores["episodic"] = self.episodic  # noqa: SLF001
        self.events: list[Any] = []

    async def run(self, message: str = _MESSAGE, prior: int = 0) -> None:
        async def on_event(event: Any) -> None:
            self.events.append(event)

        async for _ in self.loop.turn(_conversation(prior), message, on_event=on_event):
            pass

    @property
    def queries(self) -> list[str]:
        return [query for _, query, _ in self.episodic.asks]

    def shown(self) -> set[str]:
        """The memories that stand in the prompt of the answer."""
        every = [*_RECENT, *_FIRST, *_SECOND]
        return {c.id for c in every if c.text in self.answer.prompt}


@pytest.fixture
def lines() -> Iterator[list[str]]:
    """Every log line of the test, with its level."""
    kept: list[str] = []
    sink = _loguru_logger.add(
        lambda m: kept.append(str(m)), level="INFO", format="{level} {message}"
    )
    yield kept
    with contextlib.suppress(ValueError):
        _loguru_logger.remove(sink)


def _of_the_search(lines: list[str]) -> list[str]:
    return [line.strip() for line in lines if "memory second search" in line]


class _Score:
    """A crisis encoder that gives every message the same score."""

    def __init__(self, score: float) -> None:
        self._score = score

    def score(self, text: str) -> float:
        return self._score


# ----- off ---------------------------------------------------------------------------


async def test_switched_off_a_turn_searches_once_and_says_nothing(lines: list[str]) -> None:
    turn = _Turn(None)
    await turn.run()

    assert turn.episodic.asks == [("astrid", _MESSAGE, _K)]
    assert turn.shown() == {c.id for c in (*_RECENT, *_FIRST[:4])}
    assert _of_the_search(lines) == []
    assert turn.loop.last_turn_cost_cents == pytest.approx(20.0)  # the answer alone


async def test_switched_on_without_a_result_the_prompt_is_the_one_of_switched_off() -> None:
    off, on = _Turn(None), _Turn(_SmallModel("no idea"))
    await off.run()
    await on.run()

    assert on.model is not None
    assert on.model.calls == 1
    assert off.answer.prompt
    assert on.answer.prompt == off.answer.prompt


# ----- on ----------------------------------------------------------------------------


async def test_the_second_search_uses_the_message_the_words_and_the_sentence() -> None:
    turn = _Turn(_SmallModel())
    await turn.run()

    [first, second] = turn.episodic.asks
    assert first == ("astrid", _MESSAGE, _K)
    # Same persona, so the same scope, and the same budget.
    assert second == ("astrid", f"Havfruen sailing\nWe named her Havfruen.\n{_MESSAGE}", _K)


async def test_the_model_reads_the_message_the_chat_and_the_first_hits() -> None:
    turn = _Turn(_SmallModel())
    await turn.run(prior=2)

    assert turn.model is not None
    [prompt] = turn.model.prompts
    assert _MESSAGE in prompt
    assert "turn 0" in prompt
    assert _FIRST[0].text in prompt


async def test_both_lists_are_joined_within_the_same_budget() -> None:
    # The second search ranks ``first3`` first, so it leads; the rest alternate by rank.
    turn = _Turn(_SmallModel(), episodic=_Episodic(second=[_FIRST[3], *_SECOND]))
    await turn.run()

    shown = turn.shown()
    assert len(shown) == _K
    assert {c.id for c in _RECENT} <= shown, "the newest memories keep their place"
    assert shown - {c.id for c in _RECENT} == {"first3", "first0", "first1", "again0"}


@pytest.mark.parametrize("prior", [4, 0], ids=["two places", "four places"])
@pytest.mark.parametrize("again_id", ["a", "z"], ids=["lower id", "higher id"])
async def test_on_equal_ranks_the_first_searchs_hit_wins(prior: int, again_id: str) -> None:
    """``first0`` and the second search's best both rank first. Both orders of the ids."""
    second = [
        c.model_copy(update={"id": f"{again_id}{i}", "text": f"NEW{i}."})
        for i, c in enumerate(_SECOND)
    ]
    turn = _Turn(_SmallModel(), episodic=_Episodic(second=second))
    await turn.run(prior=prior)

    ranks = 1 if prior else 2  # two places hold one rank of each search, four hold two
    [reinforced] = turn.episodic.reinforced
    expected = {f"{who}{rank}" for who in ("first", again_id) for rank in range(ranks)}
    assert {i for i in reinforced if not i.startswith("recent")} == expected


async def test_an_odd_place_goes_to_the_first_search_whatever_the_ids() -> None:
    # Three newest memories are stored, so a first turn has five places beside them.
    class _ThreeRecent(_Episodic):
        def recent(self, persona_id: str, limit: int) -> list[PersonaChunk]:
            return super().recent(persona_id, 3)

    turn = _Turn(_SmallModel(), episodic=_ThreeRecent())  # "again2" sorts before "first2"
    await turn.run()

    found = {i for i in turn.episodic.reinforced[0] if not i.startswith("recent")}
    assert found == {"first0", "again0", "first1", "again1", "first2"}


async def test_with_one_place_left_there_is_no_second_search(lines: list[str]) -> None:
    turn = _Turn(_SmallModel())
    await turn.run(prior=5)

    assert turn.episodic.asks == [("astrid", _MESSAGE, 3)]
    assert turn.model is not None
    assert turn.model.calls == 0
    assert "first0" in turn.shown(), "the best hit keeps the one place"
    assert _of_the_search(lines) == ["INFO memory second search ran=0 ms=0 new=0"]


async def test_a_memory_both_searches_found_beats_the_best_of_one() -> None:
    # Fourth in both lists: 2/64 is more than 1/61. A small constant would turn that around.
    second = [*_SECOND[:3], _FIRST[3]]
    turn = _Turn(_SmallModel(), episodic=_Episodic(second=second))
    await turn.run(prior=4)

    assert {i for i in turn.shown() if not i.startswith("recent")} == {"first3", "first0"}


async def test_a_memory_both_searches_found_is_the_first_searchs_copy() -> None:
    other_copy = _FIRST[0].model_copy(update={"text": "OTHER COPY"})
    turn = _Turn(_SmallModel(), episodic=_Episodic(second=[other_copy, *_SECOND]))
    await turn.run()

    assert "first0" in turn.shown()
    assert "OTHER COPY" not in turn.answer.prompt


async def test_the_memories_shown_are_the_ones_reinforced_and_only_once() -> None:
    turn = _Turn(_SmallModel())
    await turn.run()

    [reinforced] = turn.episodic.reinforced
    assert set(reinforced) == turn.shown()
    assert any(name.startswith("again") for name in reinforced)


async def test_the_display_rules_hold_for_what_the_second_search_found() -> None:
    class _Fading(_Episodic):
        def resolve_display(self, persona_id: str, chunks: list[PersonaChunk]) -> list[Any]:
            return [
                c.model_copy(update={"text": "FADED"}) if c.id.startswith("again") else c
                for c in chunks
            ]

    turn = _Turn(_SmallModel(), episodic=_Fading())
    await turn.run()

    assert "FADED" in turn.answer.prompt
    assert not any(name.startswith("again") for name in turn.shown())
    # What was found is reinforced, not what it is shown as.
    assert any(name.startswith("again") for name in turn.episodic.reinforced[0])


async def test_the_models_words_reach_no_other_store_and_not_the_graph() -> None:
    graph_asks: list[str] = []

    def graph(query: str) -> GraphContext:
        graph_asks.append(query)
        return GraphContext()

    turn = _Turn(_SmallModel(), graph_retrieval=graph)
    others = {name: _Episodic([], []) for name in ("self_facts", "worldview")}
    turn.loop._stores.update(others)  # noqa: SLF001
    await turn.run()

    assert len(turn.episodic.asks) == 2
    assert graph_asks == [_MESSAGE]
    for store in others.values():
        assert [query for _, query, _ in store.asks] == [_MESSAGE]


async def test_the_recall_event_counts_what_is_shown() -> None:
    class _Merging(_Episodic):
        """Shows all memories of the second search as one."""

        def resolve_display(self, persona_id: str, chunks: list[PersonaChunk]) -> list[Any]:
            again = [c for c in chunks if c.id.startswith("again")]
            return [c for c in chunks if c not in again[1:]]

    turn = _Turn(_SmallModel(), episodic=_Merging())
    await turn.run()

    counts = {e.data["store"]: e.data["count"] for e in turn.events if e.type == "memory_recall"}
    assert counts["episodic"] == len(turn.shown()) < _K


# ----- when it is skipped --------------------------------------------------------------


@pytest.mark.parametrize("score", [0.99, None], ids=["hard", "soft"])
async def test_a_person_in_distress_is_not_kept_waiting(
    score: float | None,
) -> None:
    from persona_runtime.safety_intercept import SafetyInterceptSettings

    settings = SafetyInterceptSettings()
    value = score if score is not None else (settings.encoder_t_soft + settings.encoder_t_hard) / 2
    turn = _Turn(_SmallModel(), crisis_encoder=_Score(value))
    await turn.run()

    assert turn.model is not None
    assert turn.model.calls == 0
    assert len(turn.episodic.asks) == (0 if score is not None else 1)
    # The two cases really are the two verdicts: only a soft one is answered by the model.
    assert bool(turn.answer.prompt) is (score is None)
    if score is None:
        assert len(turn.episodic.reinforced) == 1


async def test_a_turn_a_gate_answers_does_not_pay_for_it() -> None:
    turn = _Turn(
        _SmallModel(),
        initiative_verb_interpreter=_DialVerbs(_MeteredSideModel(), InitiativeVerb.DIAL_ACT),
    )
    await turn.run(_DIAL_MESSAGE)

    assert turn.answer.prompt == "", "the gate answered"
    assert turn.model is not None
    assert turn.model.calls == 0
    assert turn.queries == [_DIAL_MESSAGE]


async def test_a_turn_a_gate_answers_reinforces_nothing_when_switched_on() -> None:
    """It shows no memory. Switched off, it reinforces what it found, as before."""
    reinforced = []
    for model in (_SmallModel(), None):
        verbs = _DialVerbs(_MeteredSideModel(), InitiativeVerb.DIAL_ACT)
        turn = _Turn(model, initiative_verb_interpreter=verbs)
        await turn.run(_DIAL_MESSAGE)
        assert turn.answer.prompt == "", "the gate answered"
        reinforced.append(len(turn.episodic.reinforced))
    assert reinforced == [0, 1]


async def test_a_memory_that_was_seen_whole_is_not_searched_again(lines: list[str]) -> None:
    turn = _Turn(_SmallModel(), episodic=_Episodic(first=_FIRST[: _K - 1]))
    await turn.run()

    assert turn.model is not None
    assert turn.model.calls == 0
    assert len(turn.episodic.asks) == 1
    assert len(turn.episodic.reinforced) == 1
    assert _of_the_search(lines) == ["INFO memory second search ran=0 ms=0 new=0"]


async def test_an_empty_message_is_not_searched_again() -> None:
    turn = _Turn(_SmallModel())
    await turn.run("  \n")

    assert turn.answer.prompt
    assert turn.model is not None
    assert turn.model.calls == 0
    assert len(turn.episodic.asks) == 1


async def test_with_the_unified_recall_there_is_no_second_search() -> None:
    asks: list[str] = []

    def unified(query: str) -> UnifiedProjection:
        asks.append(query)
        return UnifiedProjection(episodic=list(_FIRST), graph=GraphContext())

    turn = _Turn(_SmallModel(), unified_recall=unified)
    await turn.run()

    assert asks == [_MESSAGE]
    assert turn.episodic.asks == []
    assert turn.model is not None
    assert turn.model.calls == 0


# ----- when it fails -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "store_fails", "reason"),
    [
        (RuntimeError(f"provider said no to {_MESSAGE}"), False, "RuntimeError"),
        (f"about {_FIRST[0].text}: nothing", False, "unusable model reply"),
        (_REPLY, True, "RuntimeError"),
    ],
    ids=["model error", "bad output", "store error"],
)
async def test_a_failure_leaves_the_first_result_and_logs_no_text(
    reply: str | Exception, store_fails: bool, reason: str, lines: list[str]
) -> None:
    model = _SmallModel(reply)
    turn = _Turn(model)
    turn.episodic.fail_second = store_fails
    await turn.run()

    assert model.calls == 1
    first_result = {c.id for c in (*_RECENT, *_FIRST[:4])}
    assert turn.shown() == first_result
    assert [set(ids) for ids in turn.episodic.reinforced] == [first_result]
    [warning, summary] = _of_the_search(lines)
    assert warning == f"WARNING {_WARNING}: {reason}"
    assert summary.startswith("INFO memory second search ran=0 ms=")
    logged = "".join(lines)
    assert _MESSAGE not in logged
    assert "text-" not in logged
    assert "Havfruen" not in logged


async def test_past_the_time_limit_the_turn_goes_on_and_no_task_is_left(lines: list[str]) -> None:
    model = _HangingModel()
    turn = _Turn(model, timeout_s=0.01)
    before = asyncio.all_tasks()
    await turn.run()

    assert model.calls == 1
    assert model.cancelled
    assert asyncio.all_tasks() == before
    assert turn.shown() == {c.id for c in (*_RECENT, *_FIRST[:4])}
    assert _of_the_search(lines)[0] == f"WARNING {_WARNING}: TimeoutError"
    # A call that was cut off reported no usage, so the turn costs its answer alone.
    assert turn.loop.last_turn_cost_cents == pytest.approx(20.0)


async def test_a_cancelled_turn_ends_during_the_model_call() -> None:
    model = _HangingModel()
    turn = _Turn(model, timeout_s=60)
    task = asyncio.create_task(turn.run())
    await model.started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert model.cancelled
    assert turn.answer.prompt == "", "nothing was answered after the stop"


# ----- cost and log --------------------------------------------------------------------


async def test_the_call_is_priced_with_the_turn() -> None:
    turn = _Turn(_SmallModel())
    await turn.run()

    [log] = _logs(turn.loop)
    assert turn.loop.last_turn_cost_cents == pytest.approx(22.0)  # 20.0 answer + 2.0 small call
    assert log.cost_cents == pytest.approx(22.0)


async def test_one_line_of_numbers_says_what_it_did(lines: list[str]) -> None:
    turn = _Turn(_SmallModel())
    await turn.run()

    new = sum(name.startswith("again") for name in turn.shown())
    assert new == 2
    [line] = _of_the_search(lines)
    start, _, rest = line.partition("ms=")
    ms, _, count = rest.partition(" new=")
    assert start == "INFO memory second search ran=1 "
    assert ms.isdigit()
    assert count == str(new)
