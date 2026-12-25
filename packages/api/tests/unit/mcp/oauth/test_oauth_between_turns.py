"""Two turns renew one connection at the same moment: what one of them stored is kept.

A rotating refresh token works once, so the slower turn is refused. The store is the real one,
on SQLite; the other turn is played by the token address, which stores its result first.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from cryptography.fernet import Fernet
from persona_api.config import APIConfig
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import persona_mcp_assignments, personas, user_mcp_servers
from persona_api.mcp import store as mcp_store
from persona_api.mcp.oauth import service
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
    sent: list[str] = []

    def token_address(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        if other_turn:
            _store_tokens(engine, "second")
        return httpx.Response(400, json={"error": "invalid_grant"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **_kw: real_client(transport=httpx.MockTransport(token_address)),
    )
    await renew(engine)
    assert len(sent) == 1
    assert "refresh_token=refresh-first" in sent[0]
    assert _stored_access_token(engine) == kept
