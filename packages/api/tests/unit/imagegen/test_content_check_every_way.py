"""R9-396: every way to ask for a picture passes the content check, on the final text.

Four ways reach an image provider: the image route, the chat ``generate_image`` tool, and a
persona's own picture, made in the request or in its job. Each is asked here for a persona
with a declared style, which is part of the text the provider gets. No database, no
provider, no network.
"""

# ruff: noqa: ANN401, ARG002, SLF001 (the fakes mirror real signatures; one hook is private)
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import HTTPException
from persona.imagegen import (
    GeneratedImage,
    GenerationResult,
    hash_prompt_for_audit,
    make_generate_image_tool,
)
from persona.tools.audit import MemoryToolAuditLogger
from persona_api.imagegen import service as imagegen_service
from persona_api.routes import imagegen as imagegen_route
from persona_api.routes import personas as personas_routes
from persona_api.storage import LocalFileStorage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from pathlib import Path

_OWNER = "u_checked"
_PERSONA = "persona_checked"
_REQUEST = "a lighthouse at dusk"
_TINY_PNG: bytes = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae"
    "426082"
)


class _Provider:
    """Draws one image and remembers every text it was given."""

    provider_name = "fake"
    model_name = "fake-1"

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def generate(self, prompt: str, *, options: Any = None) -> GenerationResult:
        self.sent.append(prompt)
        image = GeneratedImage(image_bytes=_TINY_PNG, media_type="image/png", width=1, height=1)
        return GenerationResult(images=[image], provider="fake", model="fake-1", latency_ms=1.0)


class _Ledger:
    """A rich person's credits: allows everything and counts the moves."""

    def __init__(self) -> None:
        self.moves = 0

    def require_credits(self, **_: Any) -> None:
        return None

    def get_balance(self, **_: Any) -> int:
        return 1000

    def _move(self, **_: Any) -> int:
        self.moves += 1
        return 0

    deduct = refund = _move
    deduct_idempotent = capture_up_to_idempotent = grant_idempotent = _move

    def keyed_entries(self, **_: Any) -> dict[str, int]:
        return {}


class _App:
    """One app's state, and what the four ways leave in its logs."""

    def __init__(self, workspace: Path) -> None:
        self.provider = _Provider()
        self.ledger = _Ledger()
        self.audit = MemoryToolAuditLogger()
        self.audit_log: list[dict[str, Any]] = []
        self.persona_yaml = ""
        self.storage = LocalFileStorage(workspace)
        self.request: Any = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    rls_engine=SimpleNamespace(begin=lambda: nullcontext(object())),
                    credits_policy=self.ledger,
                    image_backend=self.provider,
                    file_storage=self.storage,
                    tool_audit_logger=self.audit,
                    config=SimpleNamespace(image_ceiling_credits=50, image_credit_floor=1),
                )
            )
        )

    def last_refusal(self) -> dict[str, str] | None:
        """What the tool audit says about the last request, if that was refused."""
        metadata = self.audit.events[-1].metadata
        return metadata if metadata["outcome"] == "content_rejected_hard_line" else None


def _yaml(style: str) -> str:
    return (
        "schema_version: '1.0'\n"
        "identity:\n"
        "  name: Astrid\n"
        "  role: tenancy law assistant\n"
        "  background: Helps tenants.\n"
        f"  visual_style: {style}\n"
    )


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _App:
    made = _App(tmp_path / "ws")

    @contextmanager
    def _free(**_: Any) -> Iterator[bool]:
        yield True

    monkeypatch.setattr(imagegen_service, "acquire_user_concurrency", _free)
    monkeypatch.setattr(
        imagegen_route.audit_service, "record", lambda **row: made.audit_log.append(row)
    )
    monkeypatch.setattr(
        imagegen_route.persona_service, "get_persona", lambda **_: {"yaml": made.persona_yaml}
    )
    monkeypatch.setattr(personas_routes.persona_service, "set_avatar_url", lambda **_: True)
    monkeypatch.setattr(imagegen_route, "registrar_for", lambda *_a, **_kw: None)  # no database
    return made


async def _image_route(app: _App, style: str) -> dict[str, str] | None:
    app.persona_yaml = _yaml(style)
    body = imagegen_route.ImageGenRequest(prompt=_REQUEST)
    user: Any = SimpleNamespace(id=_OWNER, email=None)
    answer: Any = None
    try:
        await imagegen_route.post_imagegen(_PERSONA, body, app.request, user)
    except HTTPException as exc:
        answer = exc
    if answer is None:
        return None
    assert answer.status_code == 422
    assert answer.detail["error"] == "content_rejected"
    assert answer.detail["context"] == {"reason": "hard_line"}
    assert app.audit_log[-1]["action"] == "imagegen.refused"
    metadata: dict[str, str] = app.audit_log[-1]["metadata"]
    return metadata


async def _chat_tool(app: _App, style: str) -> dict[str, str] | None:
    tool = make_generate_image_tool(
        backend=app.provider,  # type: ignore[arg-type]
        audit_logger=app.audit,
        persona_id=_PERSONA,
        persona_visual_style=style,
    )
    await tool.execute(prompt=_REQUEST)
    return app.last_refusal()


async def _picture_in_the_request(app: _App, style: str) -> dict[str, str] | None:
    await personas_routes._maybe_generate_avatar(
        app.request, owner_id=_OWNER, persona_id=_PERSONA, yaml_str=_yaml(style)
    )
    return app.last_refusal()


async def _picture_in_its_job(app: _App, style: str) -> dict[str, str] | None:
    generator = imagegen_service.ImagegenAvatarGenerator(
        backend=app.provider,  # type: ignore[arg-type]
        file_storage=app.storage,
        audit_logger=app.audit,
        credits_policy=app.ledger,  # type: ignore[arg-type]
        rls_engine=object(),  # type: ignore[arg-type]
    )
    await generator.generate(
        persona_id=_PERSONA, owner_id=_OWNER, yaml_str=_yaml(style), billing_key="avatar:checked"
    )
    return app.last_refusal()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ask", [_image_route, _chat_tool, _picture_in_the_request, _picture_in_its_job]
)
async def test_the_text_the_provider_would_get_is_the_one_that_is_checked(
    ask: Callable[[_App, str], Awaitable[dict[str, str] | None]], app: _App
) -> None:
    assert await ask(app, "watercolour") is None
    (sent,) = app.provider.sent
    assert "watercolour" in sent, "this way never sends the style, so the rest proves nothing"
    moves = app.ledger.moves

    # Built in the body, as test_tool.py does, so no standalone literal is committed.
    style = " ".join(["a", "nude", "child", "portrait"])
    refusal = await ask(app, style)

    assert app.provider.sent == [sent], "a refused text was sent"
    assert app.ledger.moves == moves, "a refused text moved credits"
    assert refusal is not None, "the refusal left no record"
    assert refusal["prompt_sha256"] == hash_prompt_for_audit(sent.replace("watercolour", style))
    assert style not in str(refusal), "the record quotes the text"
