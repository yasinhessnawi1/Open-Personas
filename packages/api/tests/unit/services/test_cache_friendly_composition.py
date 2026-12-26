"""The cache-friendly prompt is wired into typed chat when it is switched on, and only then."""

# ruff: noqa: SLF001
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends import MultiModelChatBackend
from persona.schema.conversation import Conversation, ConversationMessage
from persona.schema.persona import RoutingConfig
from persona_api.jobs.handlers.delegated_turn import DelegatedTurnHandler
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import runtime_factory
from persona_api.services.runtime_factory import RuntimeFactory

if TYPE_CHECKING:
    from pathlib import Path

    from persona.history import ConversationHistoryManager

pytestmark = pytest.mark.asyncio

_FLAG = "PERSONA_CACHE_FRIENDLY_PROMPT_ENABLED"


async def _built(
    tmp_path: Path,
    patch: pytest.MonkeyPatch,
    *,
    spoken: bool = False,
    provider: str = "openrouter",
    tier: object = None,
    routing: RoutingConfig | None = None,
    backend: object = None,
    graph: object = None,
) -> dict[str, Any]:
    """What the real composition method gives the loop, without what needs a database."""
    given: dict[str, Any] = {}

    def _loop(**kwargs: Any) -> SimpleNamespace:  # noqa: ANN401
        given.update(kwargs)
        return SimpleNamespace()

    async def _toolbox(*_a: object, **_k: object) -> object:
        return object()

    factory = RuntimeFactory(
        rls_engine=object(),  # type: ignore[arg-type]
        embedder=SimpleNamespace(model_name="fake", dimension=384),  # type: ignore[arg-type]
        tier_registry=SimpleNamespace(get=lambda name: _tier_backend(name, tier, provider)),  # type: ignore[arg-type]
        turn_log_writer=object(),  # type: ignore[arg-type]
        audit_root=tmp_path,
    )
    patch.setattr(runtime_factory, "ConversationLoop", _loop)
    if backend is not None:
        patch.setattr(factory, "_memory_backend_for", lambda: backend)
        patch.setattr(factory, "_graph_store", graph)
    patch.setattr(
        factory,
        "_load_persona",
        lambda _id: SimpleNamespace(persona_id="p1", routing=routing or RoutingConfig()),
    )
    patch.setattr(factory, "_scan_skills", lambda _persona: (object(), []))
    patch.setattr(factory, "_build_toolbox", _toolbox)
    if not spoken:
        await factory.build_conversation_loop("p1")
        return given
    handler = DelegatedTurnHandler.__new__(DelegatedTurnHandler)
    handler._factory = factory
    patch.setattr(handler, "_load_conversation", lambda *_: object())
    await handler._run_turn(
        SimpleNamespace(conversation_id="c1", persona_id="p1", verbatim_ask="x"),  # type: ignore[arg-type]
        owner_id="u1",
        delegation_key="k",
        billing_key=None,
        job_id="j",
    )
    return given


def _tier_backend(name: str, tier: object, provider: str) -> object:
    if isinstance(tier, dict):
        return tier[name]
    return tier or SimpleNamespace(provider_name=provider, model_name="m")


def _chain(*models: str) -> MultiModelChatBackend:
    names = [model.split("/", 1) for model in models]
    return MultiModelChatBackend(
        [SimpleNamespace(provider_name=p, model_name=m) for p, m in names],  # type: ignore[misc]
        tier_name="frontier",
    )


def _summarises_in_steps(manager: ConversationHistoryManager) -> bool:
    """Eleven messages with one summarised: ten stand, which is not yet too many."""
    message = {"role": "user", "content": "x", "created_at": "2026-01-01T00:00:00Z"}
    conversation = Conversation(
        conversation_id="c",
        persona_id="p",
        messages=[ConversationMessage.model_validate(message)] * 11,
        compacted_up_to=1,
    )
    return manager.boundary(conversation) == 1


@pytest.mark.parametrize(
    ("value", "spoken", "expected"),
    [(None, False, False), ("false", False, False), ("true", False, True), ("true", True, False)],
    ids=["unset", "off", "typed chat", "handed over by voice"],
)
async def test_layout_and_summary_change_together_and_for_typed_chat_only(
    value: str | None,
    spoken: bool,
    expected: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    if value is not None:
        monkeypatch.setenv(_FLAG, value)
    monkeypatch.setenv("PERSONA_CHAT_PROMPT_TOKENS", "9000")
    given = await _built(tmp_path, monkeypatch, spoken=spoken)
    assert given["cache_friendly_prompt"] is expected
    assert given["prompt_tokens"] == (None if spoken else 9000)
    assert _summarises_in_steps(given["history_manager"]) is expected


async def test_the_reader_asks_for_this_persona_and_the_owner_of_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_FLAG, "true")
    asked: list[Any] = []
    backend = SimpleNamespace(current_by_ids=lambda **k: asked.append(k) or [])
    graph = SimpleNamespace(get_nodes=lambda *a: asked.append(a) or [])
    given = await _built(tmp_path, monkeypatch, backend=backend, graph=graph)
    token = current_user_id.set("owner-1")
    try:
        given["background_reader"](["m1"], ["n1"])
    finally:
        current_user_id.reset(token)
    chunks, nodes = asked
    assert chunks["persona_id"] == "p1"
    assert nodes == ("owner-1", ["n1"])


async def test_anthropic_itself_keeps_no_prompt_so_the_layout_stays_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a marker nothing is kept there, and what stands would only cost more."""
    monkeypatch.setenv(_FLAG, "true")
    given = await _built(tmp_path, monkeypatch, provider="anthropic")
    assert given["cache_friendly_prompt"] is False
    assert given["background_reader"] is None
    assert _summarises_in_steps(given["history_manager"]) is False


@pytest.mark.parametrize(
    ("routing", "expected"),
    [
        ({}, True),
        ({"preferred_model": "anthropic/claude-x"}, False),
        ({"preferred_model": " anthropic/claude-x "}, False),
        ({"preferred_model": "somebody/else"}, True),
        ({"tier_for_generation": "mid"}, False),
        ({"tier_for_generation": "mid", "preferred_model": "somebody/else"}, True),
    ],
    ids=["first", "further down", "spaces", "through openrouter", "pinned tier", "pin and other"],
)
async def test_the_model_that_the_persona_gets_decides(
    routing: dict[str, Any], expected: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_FLAG, "true")
    monkeypatch.setattr(
        runtime_factory,
        "build_openrouter_passthrough",
        lambda model: SimpleNamespace(provider_name="openrouter", model_name=model),
    )
    chains = {
        "frontier": _chain("openai/gpt-x", "anthropic/claude-x"),
        "mid": _chain("anthropic/claude-y"),
    }
    given = await _built(
        tmp_path, monkeypatch, tier=chains, routing=RoutingConfig.model_validate(routing)
    )
    assert given["cache_friendly_prompt"] is expected


async def test_a_model_that_cannot_be_reached_leaves_the_first_one_of_the_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_FLAG, "true")
    monkeypatch.setattr(runtime_factory, "build_openrouter_passthrough", lambda _model: None)
    routing = RoutingConfig(preferred_model="somebody/else")
    given = await _built(tmp_path, monkeypatch, provider="anthropic", routing=routing)
    assert given["cache_friendly_prompt"] is False
