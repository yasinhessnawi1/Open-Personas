"""A chat app goes on after its conversation was deleted in the web app (R9-414).

The real store, flow, schema (with its foreign keys) and delete service on SQLite. The turn and
the platform are stand-ins. The same on Postgres, under row-level security, is in
``tests/integration/test_boundaries_rls.py``.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.delivery import DeliveryOutcome, DeliveryResult
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import conversations, personas
from persona_api.services import chat_service
from persona_connectors.domain.flow import SharedInboundFlow
from persona_connectors.domain.normalise import NormalisedInbound
from persona_connectors.domain.resolution import ResolvedIdentity
from persona_connectors.domain.system_replies import NEW_CONVERSATION_MESSAGE
from persona_connectors.infra.conversation_store import PostgresConversationStateStore
from sqlalchemy import insert, select

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from persona_connectors.domain.flow import TurnRequest
    from persona_connectors.domain.normalise import NormalisedOutbound
    from sqlalchemy import Engine

_OWNER = "user_a"
_NAMES = {"ada": ["Ada"], "kai": ["Kai"]}


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    engine = make_community_engine(tmp_path / "chat.db")
    create_community_schema(engine)
    # Postgres makes the ids of these two tables. SQLite has no gen_random_uuid(), so give it a
    # default that does the same.
    with engine.connect() as conn:
        raw = conn.connection.driver_connection
        for table in ("connector_channels", "connector_conversations"):
            (ddl,) = raw.execute(
                "select sql from sqlite_master where name = ?", (table,)
            ).fetchone()
            made_here = ddl.replace("id TEXT NOT NULL", "id TEXT DEFAULT (hex(randomblob(16)))", 1)
            assert made_here != ddl
            raw.execute(f"drop table {table}")
            raw.execute(made_here)
        raw.commit()
    ensure_owner(engine, owner_id=_OWNER, email="a@example.com")
    with engine.begin() as conn:
        for persona_id in _NAMES:
            conn.execute(insert(personas).values(id=persona_id, owner_id=_OWNER, yaml="name: X"))
    return engine


class _Chat:
    """One person's chat. Each message is answered with the persona and the conversation."""

    def __init__(self, engine: Engine, *names: str) -> None:
        self._engine = engine
        self._answers: list[str] = []
        self._turns: list[tuple[str, str]] = []

        class Resolver:
            def resolve(self, _inbound: object) -> ResolvedIdentity:
                return ResolvedIdentity(owner_id=_OWNER)

        self._flow = SharedInboundFlow(
            resolver=Resolver(),  # type: ignore[arg-type]
            conversation_store=PostgresConversationStateStore(rls_engine=engine),
            list_persona_names=lambda _owner: {name: _NAMES[name] for name in names},
            run_turn=self._turn,
        )

    async def _turn(self, request: TurnRequest) -> str:
        self._turns.append((request.persona_id, request.conversation_id))
        return "an answer"

    async def send_system(self, *, conversation_key: str, text: str) -> None:  # noqa: ARG002
        self._answers.append(text)

    async def send_persona(self, outbound: NormalisedOutbound) -> DeliveryResult:
        self._answers.append(outbound.text)
        return DeliveryResult(outcome=DeliveryOutcome.DELIVERED, channel="telegram", detail="")

    @contextlib.asynccontextmanager
    async def typing(self, _conversation_key: str) -> AsyncIterator[None]:
        yield

    async def say(self, text: str) -> str:
        """Send one message; returns what came back."""
        self._answers.clear()
        inbound = NormalisedInbound(
            platform="telegram",
            sender_id="777",
            conversation_key="777",
            message_id="1",
            text=text,
            received_at=datetime.now(UTC),
        )
        await self._flow.handle_text(inbound, transport=self)
        (answer,) = self._answers
        return answer

    async def ask(self, text: str) -> tuple[str, str]:
        """Send one message that a persona answers; returns the persona and the conversation."""
        assert await self.say(text) == "an answer"
        return self._turns[-1]

    def delete_in_the_web_app(self, conversation_id: str) -> None:
        chat_service.delete_conversation(rls_engine=self._engine, conversation_id=conversation_id)

    def in_the_web_app(self) -> list[str]:
        with self._engine.connect() as conn:
            return list(conn.execute(select(conversations.c.id)).scalars())


@pytest.mark.asyncio
async def test_the_next_message_starts_a_new_conversation(engine: Engine) -> None:
    chat = _Chat(engine, "ada")
    _, deleted = await chat.ask("hello")
    chat.delete_in_the_web_app(deleted)

    _, new = await chat.ask("hello again")

    assert new != deleted
    assert await chat.ask("and a third time") == ("ada", new)
    assert chat.in_the_web_app() == [new]


@pytest.mark.asyncio
async def test_the_new_command_works_too_and_leaves_no_empty_conversation(engine: Engine) -> None:
    chat = _Chat(engine, "ada")
    _, deleted = await chat.ask("hello")
    chat.delete_in_the_web_app(deleted)

    assert await chat.say("/new") == NEW_CONVERSATION_MESSAGE
    _, new = await chat.ask("hello again")

    assert new != deleted
    assert chat.in_the_web_app() == [new]


@pytest.mark.asyncio
async def test_with_several_personas_the_one_that_was_talking_answers(engine: Engine) -> None:
    """Nobody else was named since, so the person does not have to name the persona again."""
    chat = _Chat(engine, "ada", "kai")
    _, deleted = await chat.ask("Kai, hello")
    chat.delete_in_the_web_app(deleted)

    persona, new = await chat.ask("hello again")

    assert persona == "kai"
    assert new != deleted


@pytest.mark.asyncio
async def test_the_conversation_with_another_persona_goes_on(engine: Engine) -> None:
    chat = _Chat(engine, "ada", "kai")
    _, with_ada = await chat.ask("Ada, hello")
    _, deleted = await chat.ask("Kai, hello")
    chat.delete_in_the_web_app(deleted)

    assert await chat.ask("Ada, hello again") == ("ada", with_ada)
