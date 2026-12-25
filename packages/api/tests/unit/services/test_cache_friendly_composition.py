"""The cache-friendly prompt is wired into typed chat when it is switched on, and only then."""

# ruff: noqa: SLF001
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.schema.conversation import Conversation, ConversationMessage
from persona_api.jobs.handlers.delegated_turn import DelegatedTurnHandler
from persona_api.services import runtime_factory
from persona_api.services.runtime_factory import RuntimeFactory

if TYPE_CHECKING:
    from pathlib import Path

    from persona.history import ConversationHistoryManager

pytestmark = pytest.mark.asyncio

_FLAG = "PERSONA_CACHE_FRIENDLY_PROMPT_ENABLED"


async def _built(tmp_path: Path, patch: pytest.MonkeyPatch, *, spoken: bool) -> dict[str, Any]:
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
        tier_registry=SimpleNamespace(get=lambda _tier: SimpleNamespace()),  # type: ignore[arg-type]
        turn_log_writer=object(),  # type: ignore[arg-type]
        audit_root=tmp_path,
    )
    patch.setattr(runtime_factory, "ConversationLoop", _loop)
    patch.setattr(factory, "_load_persona", lambda _id: SimpleNamespace(persona_id="p1"))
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
