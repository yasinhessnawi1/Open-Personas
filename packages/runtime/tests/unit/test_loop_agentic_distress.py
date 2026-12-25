"""Every prompt of a run whose text the person reads carries the care directive in distress."""

from __future__ import annotations

import pytest
from persona.schema.tools import ToolCall
from persona_runtime.safety_intercept import R1_SOFT_DIRECTIVE
from test_loop_agentic import _make_loop, _resp  # type: ignore[import-not-found]

pytestmark = pytest.mark.asyncio

_DISTRESS = "plan my week, i can't go on like this"
_ORDINARY = "plan my week"


def _step() -> object:
    return _resp(tool_calls=[ToolCall(name="echo", args={"message": "a"}, call_id="c1")])


def _with_note(backend: object) -> list[bool]:
    contexts = backend.chat_contexts  # type: ignore[attr-defined]
    return [str(context[0].content).count(R1_SOFT_DIRECTIVE) == 1 for context in contexts]


@pytest.mark.parametrize(("task", "note"), [(_DISTRESS, True), (_ORDINARY, False)])
async def test_the_steps_and_the_summary_at_the_step_limit(task: str, note: bool) -> None:
    loop, _, backend = _make_loop([_step(), _step(), _resp("so far")], max_steps=2)

    run = await loop.run(task)

    assert run.output == "so far"
    assert _with_note(backend) == [note] * 3


@pytest.mark.parametrize(
    ("answer", "note"),
    [("i can't go on", True), ("i want to end my life", True), ("on monday", False)],
)
async def test_an_answer_given_during_the_run_adds_it(answer: str, note: bool) -> None:
    loop, _, backend = _make_loop(
        [_resp("[ASK_USER] When do you start?"), _step(), _resp("so far")], max_steps=2
    )

    async def respond(_question: str) -> str:
        return answer

    await loop.run(_ORDINARY, user_respond=respond)

    assert _with_note(backend) == [False, note, note]


async def test_the_next_run_starts_without_it() -> None:
    loop, _, backend = _make_loop([_resp("[FINAL] a"), _resp("[FINAL] b")])
    await loop.run(_DISTRESS)
    await loop.run(_ORDINARY)
    assert _with_note(backend) == [True, False]


@pytest.mark.parametrize("answer", ["no", "stop", "nei"])
async def test_a_plain_answer_does_not_add_it_when_only_the_encoder_is_worried(
    answer: str,
) -> None:
    class _Worried:
        def score(self, text: str) -> float:
            return 0.6 if text == answer else 0.0

    loop, _, backend = _make_loop(
        [_resp("[ASK_USER] Shall I include Sunday?"), _step(), _resp("so far")], max_steps=2
    )
    loop._crisis_encoder = _Worried()  # noqa: SLF001

    async def respond(_question: str) -> str:
        return answer

    await loop.run(_ORDINARY, user_respond=respond)

    assert _with_note(backend) == [False] * 3
