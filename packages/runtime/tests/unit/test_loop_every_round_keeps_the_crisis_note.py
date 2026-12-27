"""Every round that can write the answer carries the crisis note and the person's name.

A turn can end in a round of its own: the last one after the tool limit, and the one that
corrects a refused tool. The person in distress reads that round's text, so it needs the
same note as the first round.
"""

# ruff: noqa: SLF001 - sets the loop's name provider, which the shared builder does not take.

from __future__ import annotations

import pytest
from _fakes import ScriptedBackend, ScriptedRound  # type: ignore[import-not-found]
from persona_runtime.safety_intercept import InterceptAction, classify_user_message
from test_loop import (  # type: ignore[import-not-found]
    _code_execution_tool,
    _conv,
    _echo_tool,
    _make_loop,
)

_DISTRESS = "honestly what's the point anymore, i can't go on"
_BENIGN = "what are my rights as a tenant?"


def _after_the_tool_limit() -> list[ScriptedRound]:
    return [
        ScriptedRound(tool_name="echo", tool_args={"message": "a"}, call_id="c0"),
        ScriptedRound(tool_name="echo", tool_args={"message": "b"}, call_id="c1"),
        ScriptedRound(text="final"),
    ]


def _after_a_refused_tool() -> list[ScriptedRound]:
    return [
        ScriptedRound(text="I'm sorry, but I can't run code."),
        ScriptedRound(text="final"),
    ]


async def _last_system_message(rounds: list[ScriptedRound], message: str) -> str:
    backend = ScriptedBackend(rounds)
    loop, _stores, _writer = _make_loop(
        backend, extra_tools=[_echo_tool, _code_execution_tool], max_tool_rounds=1
    )
    loop._user_name_provider = lambda: "Kari"
    _ = [chunk async for chunk in loop.turn(_conv(0), message)]
    assert backend.chat_stream_calls == len(rounds), "the extra round did not run"
    assert backend.last_stream_messages is not None
    return str(backend.last_stream_messages[0].content)


@pytest.mark.asyncio
@pytest.mark.parametrize("rounds", [_after_the_tool_limit, _after_a_refused_tool])
async def test_the_last_round_of_a_turn_in_distress_carries_the_note(
    rounds: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERSONA_REFUSAL_RETRY_ENABLED", "true")
    verdict = classify_user_message(_DISTRESS)
    assert verdict.action is InterceptAction.SOFT
    assert verdict.soft_directive

    system = await _last_system_message(rounds(), _DISTRESS)  # type: ignore[operator]

    assert verdict.soft_directive in system
    assert "You are speaking with Kari." in system


@pytest.mark.asyncio
@pytest.mark.parametrize("rounds", [_after_the_tool_limit, _after_a_refused_tool])
async def test_the_last_round_of_an_ordinary_turn_has_no_note(
    rounds: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERSONA_REFUSAL_RETRY_ENABLED", "true")
    note = classify_user_message(_DISTRESS).soft_directive
    assert note

    system = await _last_system_message(rounds(), _BENIGN)  # type: ignore[operator]

    assert note not in system
