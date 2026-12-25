"""The second memory search is wired into the chat loop when it is switched on, and only then."""

# ruff: noqa: SLF001
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.errors import ProviderError
from persona_api.jobs.handlers.delegated_turn import DelegatedTurnHandler
from persona_api.services import runtime_factory
from persona_api.services.llm_usage_collector import UsageCollectingBackend
from persona_api.services.runtime_factory import RuntimeFactory
from persona_runtime.second_search import ModelSecondSearchInterpreter

if TYPE_CHECKING:
    from pathlib import Path

_FLAG = "PERSONA_MEMORY_SECOND_SEARCH_ENABLED"


class _Registry:
    """Serves one model per tier and remembers which tiers were asked for."""

    def __init__(self, *, keyless: bool = False) -> None:
        self.asked: list[str] = []
        self._keyless = keyless

    def get(self, tier: str) -> object:
        self.asked.append(tier)
        if self._keyless:
            raise ProviderError("no key", context={"tier": tier})
        return SimpleNamespace(tier=tier, owner=self)


def _factory(tmp_path: Path, paid: _Registry, free: _Registry | None = None) -> RuntimeFactory:
    return RuntimeFactory(
        rls_engine=object(),  # type: ignore[arg-type]
        embedder=SimpleNamespace(model_name="fake", dimension=384),  # type: ignore[arg-type]
        tier_registry=paid,  # type: ignore[arg-type]
        free_tier_registry=free,  # type: ignore[arg-type]
        turn_log_writer=object(),  # type: ignore[arg-type]
        audit_root=tmp_path,
    )


@pytest.mark.parametrize("value", [None, "false"])
def test_switched_off_no_model_is_asked_for(
    value: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    if value is not None:
        monkeypatch.setenv(_FLAG, value)
    registry = _Registry()
    assert _factory(tmp_path, registry)._build_second_search_interpreter() is None
    assert registry.asked == []


def test_switched_on_it_holds_the_metered_small_model_and_the_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_FLAG, "true")
    monkeypatch.setenv("PERSONA_MEMORY_SECOND_SEARCH_TIMEOUT_S", "0.7")
    registry = _Registry()
    built = _factory(tmp_path, registry)._build_second_search_interpreter()

    assert isinstance(built, ModelSecondSearchInterpreter)
    assert registry.asked == ["small"]
    # Metered, or the turn would not be priced with the call.
    assert isinstance(built._backend, UsageCollectingBackend)
    assert built._timeout_s == 0.7


def test_a_free_plan_stays_on_free_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "true")
    paid, free = _Registry(), _Registry()
    monkeypatch.setattr(runtime_factory, "select_plan_tier_registry", lambda **_: free)
    assert _factory(tmp_path, paid, free)._build_second_search_interpreter() is not None
    assert (paid.asked, free.asked) == ([], ["small"])


def test_without_a_key_chat_is_built_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_FLAG, "true")
    assert _factory(tmp_path, _Registry(keyless=True))._build_second_search_interpreter() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("spoken", [False, True], ids=["typed chat", "handed over by voice"])
async def test_typed_chat_is_given_it_and_a_turn_from_voice_is_not(
    spoken: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real composition method, with the parts that need a database left out."""
    monkeypatch.setenv(_FLAG, "true")
    given: dict[str, Any] = {}

    def _loop(**kwargs: Any) -> SimpleNamespace:  # noqa: ANN401
        given.update(kwargs)
        return SimpleNamespace()

    async def _toolbox(*_a: object, **_k: object) -> object:
        return object()

    factory = _factory(tmp_path, _Registry())
    persona = SimpleNamespace(persona_id="p1")
    monkeypatch.setattr(runtime_factory, "ConversationLoop", _loop)
    monkeypatch.setattr(factory, "_load_persona", lambda _id: persona)
    monkeypatch.setattr(factory, "_scan_skills", lambda _persona: (object(), []))
    monkeypatch.setattr(factory, "_build_toolbox", _toolbox)
    if spoken:
        # The real handler asks for the loop. What it does with it is not the subject here.
        handler = DelegatedTurnHandler.__new__(DelegatedTurnHandler)
        handler._factory = factory
        monkeypatch.setattr(handler, "_load_conversation", lambda *_: object())
        await handler._run_turn(
            SimpleNamespace(conversation_id="c1", persona_id="p1", verbatim_ask="x"),  # type: ignore[arg-type]
            owner_id="u1",
            delegation_key="k",
            billing_key=None,
            job_id="j",
        )
        assert given["second_search_interpreter"] is None
    else:
        await factory.build_conversation_loop("p1")
        assert isinstance(given["second_search_interpreter"], ModelSecondSearchInterpreter)
