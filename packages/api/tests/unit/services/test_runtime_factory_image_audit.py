"""The app gives chat's ``generate_image`` its tool audit, like every other way to a picture."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.imagegen import ImageProviderError
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.tools import ToolCall
from persona.tools.audit import MemoryToolAuditLogger
from persona_api import app as app_module
from persona_api.app import create_app
from persona_api.config import APIConfig, Edition
from persona_api.routes import personas as personas_routes
from persona_api.services import persona_service
from persona_api.services.runtime_factory import RuntimeFactory

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from persona.stores.embedder import Embedder


class _Provider:
    provider_name = "fake"
    model_name = "fake-1"

    async def generate(self, prompt: str, *, options: Any = None) -> Any:  # noqa: ANN401, ARG002
        raise ImageProviderError("no", context={"reason": "bad_request"})


class _NoTiers:
    def get(self, tier: str) -> Any:  # noqa: ANN401, ARG002
        return object()


@pytest.mark.asyncio
async def test_chat_records_what_its_image_tool_did(tmp_path: Path) -> None:
    audit = MemoryToolAuditLogger()
    factory = RuntimeFactory(
        rls_engine=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        tier_registry=_NoTiers(),  # type: ignore[arg-type]
        turn_log_writer=None,  # type: ignore[arg-type]
        audit_root=tmp_path / "audit",
        image_backend=_Provider(),  # type: ignore[arg-type]
        tool_audit_logger=audit,
    )
    persona = Persona(
        persona_id="persona_audited",
        identity=PersonaIdentity(name="Astrid", role="assistant", background="Helps."),
        tools=["generate_image"],
    )
    toolbox = await factory._build_toolbox(persona, [])  # noqa: SLF001

    await toolbox.dispatch(
        ToolCall(call_id="c1", name="generate_image", args={"prompt": "a lighthouse at dusk"})
    )

    assert [(e.persona_id, e.metadata["outcome"]) for e in audit.events] == [
        ("persona_audited", "error")
    ]


class _FactoryBuiltError(Exception):
    pass


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> FastAPI:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    monkeypatch.setattr(persona_service, "default_embedder", lambda *_a, **_k: embedder)
    return create_app(
        APIConfig(
            edition=Edition.community,
            community_db_path=str(tmp_path / "community.db"),
            community_memory_path=str(tmp_path / "memory"),
            audit_root=str(tmp_path / "audit"),
            workspace_root=str(tmp_path / "workspace"),
        )
    )


def test_the_app_hands_chat_its_tool_audit(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    given: dict[str, object] = {}

    def _built(**kwargs: object) -> None:
        given.update(kwargs)
        raise _FactoryBuiltError  # nothing after this matters here, and no model is needed

    monkeypatch.setenv("PERSONA_SAFETY_ENCODER_ENABLED", "false")
    monkeypatch.setattr(app_module, "tier_registry_from_env", lambda **_: object())
    monkeypatch.setattr(app_module, "RuntimeFactory", _built)

    with pytest.raises(_FactoryBuiltError), TestClient(app):
        pass

    assert given["tool_audit_logger"] is app.state.tool_audit_logger


def test_a_started_app_remembers_which_pictures_it_is_making(app: FastAPI) -> None:
    """R9-400: a second request has to find the picture that the first one is making."""
    request: Any = SimpleNamespace(app=app)

    with TestClient(app):
        assert personas_routes._inline_avatars(request).claim("persona_x")  # noqa: SLF001
        assert not personas_routes._inline_avatars(request).claim("persona_x")  # noqa: SLF001
