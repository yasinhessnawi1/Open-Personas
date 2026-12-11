"""The composition root actually wraps the STT stream and binds its listener (R9-117).

The wrapper and the responder are tested on their own, and both stay green if the
runner stops using them: ``V1STTStreamSeamAdapter`` takes any backend, and a
wrapper with no listener contains the failure but tells nobody and never ends the
call. ``build_agent_session`` needs a live database and a LiveKit room, so, like
the billing-window guard next door, these read its source: the wiring is the fix.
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


def _assigned_name(tree: ast.Module, call: ast.Call) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and node.value is call:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                return target.id
    return None


def test_the_seam_is_built_over_the_resilient_stream() -> None:
    tree = _runner_tree()
    wrappers = _calls_to(tree, "ResilientStreamingSTT")
    assert wrappers, "the runner no longer wraps the STT backend: a failure ends the call again"
    wrapper_names = {_assigned_name(tree, call) for call in wrappers}

    seams = _calls_to(tree, "V1STTStreamSeamAdapter")
    assert seams, "the runner no longer builds the STT seam; this guard needs rewriting"
    for seam in seams:
        backend = {kw.arg: kw.value for kw in seam.keywords}.get("backend")
        assert isinstance(backend, ast.Name), f"seam backend is not a name at line {seam.lineno}"
        assert backend.id in wrapper_names, (
            f"the STT seam at runner.py:{seam.lineno} is built over {backend.id!r}, "
            "not the resilient wrapper, so a provider failure escapes into the audio task"
        )


def test_the_wrapper_reconnects_with_a_factory() -> None:
    wrappers = _calls_to(_runner_tree(), "ResilientStreamingSTT")
    assert wrappers, "the runner no longer wraps the STT backend"
    for call in wrappers:
        kwargs = {kw.arg for kw in call.keywords}
        assert {"initial", "factory"} <= kwargs, f"wrapper at line {call.lineno} lacks a factory"


def test_the_outage_listener_is_bound_to_the_wrapper() -> None:
    """Without it the call goes deaf silently and is never ended."""
    tree = _runner_tree()
    wrapper_names = {
        _assigned_name(tree, call) for call in _calls_to(tree, "ResilientStreamingSTT")
    }
    bound = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Attribute)
        and node.targets[0].attr == "listener"
        and isinstance(node.targets[0].value, ast.Name)
        and node.targets[0].value.id in wrapper_names
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "STTOutageResponder"
    ]
    assert bound, "no STTOutageResponder is bound as the wrapper's listener"
    kwargs = {kw.arg for kw in bound[0].value.keywords}  # type: ignore[attr-defined]
    assert {"speak_line", "floor_is_free", "delete_room", "on_fallback", "on_triggered"} <= kwargs
