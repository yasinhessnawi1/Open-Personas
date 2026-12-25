"""What one turn leaves behind for the next: the stored tokens, and a pause after a failure.

The store is the real one, on SQLite.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from cryptography.fernet import Fernet
from persona_api.config import APIConfig
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import persona_mcp_assignments, personas, user_mcp_servers
from persona_api.mcp import store as mcp_store
from persona_api.mcp.oauth import service, state_store
from persona_api.services.runtime_factory import RuntimeFactory
from pydantic import SecretStr
from sqlalchemy import insert, select

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_CONFIG = APIConfig(
    mcp_credential_key=SecretStr(Fernet.generate_key().decode()),
    mcp_oauth_redirect_base_url="https://api.example",
    mcp_oauth_github_client_id="cid",
    mcp_oauth_github_client_secret=SecretStr("not-a-real-secret"),
)
_REAL_CLIENT = httpx.AsyncClient


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    """A database with one GitHub connection of one persona, about to expire."""
    engine = make_community_engine(tmp_path / "community.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id="u1", email="u1@example.com")
    with engine.begin() as conn:
        conn.execute(insert(personas).values(id="p1", owner_id="u1", yaml="name: x"))
        conn.execute(
            insert(user_mcp_servers).values(
                id="srv", owner_id="u1", name="github", url="https://tool.example/mcp"
            )
        )
        conn.execute(insert(persona_mcp_assignments).values(persona_id="p1", server_id="srv"))
    _store_tokens(engine, "first")
    yield engine
    engine.dispose()


def _store_tokens(engine: Engine, name: str) -> None:
    mcp_store.store_oauth_tokens(
        rls_engine=engine,
        config=_CONFIG,
        server_id="srv",
        provider="github",
        access_token=f"access-{name}",
        refresh_token=f"refresh-{name}",
        access_token_expires_at=datetime.now(UTC) + timedelta(seconds=5),
        scopes=None,
    )


def _stored_access_token(engine: Engine) -> str | None:
    with engine.begin() as conn:
        stored = conn.execute(select(user_mcp_servers.c.credentials_encrypted)).scalar_one()
    cipher = mcp_store.cipher_from_config(_CONFIG)
    assert cipher is not None
    return None if stored is None else cipher.decrypt(stored)


async def _before_a_turn(engine: Engine) -> None:
    await service.refresh_persona_oauth_servers(rls_engine=engine, config=_CONFIG, persona_id="p1")


async def _in_a_turn(engine: Engine) -> None:
    header = await service.reauthenticate_server(rls_engine=engine, config=_CONFIG, server_id="srv")
    assert header is None


def _answer_with(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **_kw: _REAL_CLIENT(transport=httpx.MockTransport(handler)),
    )


@pytest.mark.parametrize("renew", [_before_a_turn, _in_a_turn])
@pytest.mark.parametrize(("other_turn", "kept"), [(True, "access-second"), (False, None)])
@pytest.mark.asyncio
async def test_a_refusal_drops_only_the_token_that_was_refused(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    renew: Callable[[Engine], Any],
    other_turn: bool,
    kept: str | None,
) -> None:
    """A rotating refresh token works once, so the slower of two turns is refused.

    The other turn, in another process, is played by the token address: it stores its result
    before this turn gets the refusal.
    """
    sent: list[str] = []

    def token_address(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        if other_turn:
            _store_tokens(engine, "second")
        return httpx.Response(400, json={"error": "invalid_grant"})

    _answer_with(monkeypatch, token_address)
    await renew(engine)
    assert len(sent) == 1
    assert "refresh_token=refresh-first" in sent[0]
    assert _stored_access_token(engine) == kept


def _connected_tools(engine: Engine) -> list[str]:
    """The tool servers a turn of the persona connects to."""
    factory = object.__new__(RuntimeFactory)
    factory._engine = engine
    factory._api_config = _CONFIG
    persona = SimpleNamespace(persona_id="p1")
    return [c.server_name for c in factory._build_byo_mcp_clients(persona)]  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_turn_does_without_a_paused_tool_until_the_user_signs_in_again(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _connected_tools(engine) == ["github"]

    _answer_with(monkeypatch, lambda _request: httpx.Response(503))
    await _before_a_turn(engine)
    assert _stored_access_token(engine) == "access-first"
    assert _connected_tools(engine) == []

    _answer_with(monkeypatch, lambda _request: httpx.Response(200, json={"access_token": "again"}))
    begun = state_store.StateRecord(
        server_id="srv", provider="github", code_verifier="v", redirect_after=None
    )
    monkeypatch.setattr(state_store, "consume_state", lambda **_kw: begun)
    await service.handle_callback(rls_engine=engine, config=_CONFIG, state="s", code="c")
    assert _stored_access_token(engine) == "again"
    assert _connected_tools(engine) == ["github"]
