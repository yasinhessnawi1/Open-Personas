"""The lifetime guard is actually handed to every session the runner builds (R9-204).

``AgentSession`` takes ``lifetime_guard`` as an optional argument, and ``None``
is the defect: nothing ends the call but the room, the agent never leaves, and
the room lives until a worker drain (sixteen days, once). The guard and the
session are tested on their own; ``build_agent_session`` needs a live database
and a LiveKit room, so these read its source instead, the R9-202 wiring guard's
shape.
"""

from __future__ import annotations

import ast
from pathlib import Path

from persona_voice.agent import runner as runner_module


def _runner_tree() -> ast.Module:
    return ast.parse(Path(runner_module.__file__).read_text(encoding="utf-8"))


def _calls_to(tree: ast.Module, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    ]


def _kwargs(call: ast.Call) -> dict[str | None, ast.expr]:
    return {kw.arg: kw.value for kw in call.keywords}


def test_every_session_is_built_with_a_lifetime_guard() -> None:
    builds = _calls_to(_runner_tree(), "AgentSession")

    assert builds, "the runner no longer builds an AgentSession; this guard needs rewriting"
    for call in builds:
        passed = _kwargs(call)
        assert "lifetime_guard" in passed, (
            f"AgentSession built without lifetime_guard at runner.py:{call.lineno}; "
            "a call whose caller left would then never end (R9-204)."
        )
        assert isinstance(passed["lifetime_guard"], ast.Name), (
            f"lifetime_guard at runner.py:{call.lineno} is not a named guard. "
            "A literal None here is the defect with the keyword present."
        )


def test_the_guard_ends_calls_through_the_cutoff_path_with_the_configured_bounds() -> None:
    builds = _calls_to(_runner_tree(), "CallLifetimeGuard")

    assert len(builds) == 1, "expected one CallLifetimeGuard in the runner"
    passed = {name: ast.unparse(value) for name, value in _kwargs(builds[0]).items()}
    # The same room deletion the credit cutoff uses, then the session's own end.
    assert passed["delete_room"] == "_delete_call_room"
    assert passed["on_ended"] == "ended.set"
    # The fixed line mechanism: never the model, never the turn meter.
    assert passed["speak_line"] == "loop.speak_fixed_line"
    assert passed["call_id"] == "call_record_id"
    # The bounds come from configuration, not a constant the env cannot move.
    assert passed["caller_left_grace_s"] == "config.caller_left_grace_s"
    assert passed["max_call_s"] == "config.max_call_minutes * 60"
    assert passed["caller_never_joined_s"] == "config.caller_never_joined_s"
    assert "on_max_duration" in passed
    # The closing line plays out before the room is deleted.
    assert passed["wait_for_playout"] == "voice_room.wait_for_outbound_playout"


def test_the_agent_identity_is_the_one_the_guard_ignores() -> None:
    """The guard tells the agent from a caller by this prefix, so the token must use it."""
    builds = _calls_to(_runner_tree(), "mint_room_access_token")

    assert builds
    for call in builds:
        user_id = ast.unparse(_kwargs(call)["user_id"])
        assert user_id.startswith("f'{AGENT_IDENTITY_PREFIX}"), user_id
