"""A community app with one persona and one chat, for tests that drive the chat routes.

SQLite, no key, no network and no model. The embedder and the crisis encoder are stand-ins, and
the conversation loop answers every message with the same sentence. Everything else is real: the
routes, the services behind them and the database.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import persona_runtime.crisis_encoder as crisis_encoder
import pytest
from fastapi.testclient import TestClient
from persona.approvals import ActionProposal
from persona.backends import StreamChunk
from persona.schema.conversation import Conversation, ConversationMessage
from persona.tasks import (
    CheckpointKind,
    Contract,
    ContractBounds,
    Task,
    TaskCheckpoint,
    TaskState,
    WaitKind,
    checkpoint_id,
)
from persona.tools import ActionCategory
from persona_api.app import create_app
from persona_api.approvals import ApprovalStore
from persona_api.config import APIConfig, Edition
from persona_api.db.models import personas as personas_t
from persona_api.services import persona_service
from persona_api.services.chat_turn_sink import MessagesTurnSink
from persona_api.services.origination_adapters import OriginatorApprovalNotifier
from persona_api.tasks.store import CheckpointStore, TaskStore
from persona_runtime.safety_intercept import InterceptAction, classify_user_message
from sqlalchemy import select

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from httpx import Response

#: No phrase of the word list is in it: only the encoder can call this one a crisis.
CRISIS_FOR_THE_ENCODER = "jeg orker ikke leve lenger"
#: What the loop answers, whatever it is asked.
SOUP = "Tomato soup."

_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Sigrid\n"
    "  role: research assistant\n"
    "  background: A research assistant built to help with literature reviews.\n"
    "  language_default: nb\n"
)


class _Embedder:
    """Every text at one point. Nothing here looks at memory."""

    model_name = "test-one-point"
    dimension = 384

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [[1.0] + [0.0] * 383 for _ in texts]


class Encoder:
    """Stands in for the trained crisis encoder, which would load a model."""

    def __init__(self) -> None:
        self.scored: list[str] = []

    def score(self, text: str) -> float:
        self.scored.append(text)
        return 1.0 if text == CRISIS_FOR_THE_ENCODER else 0.0


@contextlib.contextmanager
def community_client(root: Path, encoder: Encoder) -> Iterator[TestClient]:
    """The app on a fresh SQLite database under ``root``."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PERSONA_PROVIDER", "anthropic")
        patch.setenv("PERSONA_MODEL", "claude-sonnet-4-6")
        for name in (
            "DATABASE_URL",
            "APP_DATABASE_URL",
            "PERSONA_API_KEY",
            "ANTHROPIC_API_KEY",
            "OPENROUTER_API_KEY",
        ):
            patch.delenv(name, raising=False)
        patch.setattr(persona_service, "default_embedder", lambda *_a, **_k: _Embedder())
        patch.setattr(crisis_encoder, "build_crisis_encoder", lambda: encoder)
        patch.setattr(
            crisis_encoder,
            "start_crisis_encoder_warmup",
            lambda _encoder: asyncio.create_task(asyncio.sleep(0)),
        )
        app = create_app(
            APIConfig(
                edition=Edition.community,
                community_db_path=root / "community.db",
                community_memory_path=root / "chroma",
                workspace_root=root / "work",
                audit_root=str(root / "audit"),
                # The tests of one file share this app, and together they send more than a person.
                rate_limit_messages=1000,
            )
        )
        with TestClient(app) as client:
            yield client


def create_persona(client: TestClient) -> str:
    """A persona that speaks Norwegian. Returns its id."""
    created = client.post("/v1/personas", json={"yaml": _YAML})
    assert created.status_code == 201, created.text
    return str(created.json()["id"])


class Loop:
    """A conversation loop with no model behind it."""

    def __init__(self, encoder: Encoder) -> None:
        self.asked: list[str] = []
        self.verdicts: list[InterceptAction] = []
        self._encoder = encoder

    async def turn(
        self, conversation: Conversation, user_message: str, *_a: object, **_k: object
    ) -> AsyncIterator[StreamChunk]:
        self.asked.append(user_message)
        # What the real loop does first, with the same encoder.
        self.verdicts.append(classify_user_message(user_message, encoder=self._encoder).action)
        now = datetime.now(UTC)
        conversation.messages.extend(
            [
                ConversationMessage(role="user", content=user_message, created_at=now),
                ConversationMessage(role="assistant", content=SOUP, created_at=now),
            ]
        )
        yield StreamChunk(delta=SOUP, is_final=False)
        yield StreamChunk(delta="", is_final=True)


class Chat:
    """One conversation on a working install, and the three ways to put a text in it."""

    def __init__(self, client: TestClient, conversation_id: str, loop: Loop) -> None:
        self.client = client
        self.state = client.app.state  # type: ignore[attr-defined]
        self.conversation_id = conversation_id
        self.loop = loop

    @classmethod
    def open(
        cls, client: TestClient, persona_id: str, loop: Loop, patch: pytest.MonkeyPatch
    ) -> Chat:
        """A new conversation, with ``loop`` in the place of the model."""

        async def _build(_persona_id: str) -> Loop:
            return loop

        patch.setattr(client.app.state, "build_conversation_loop", _build)  # type: ignore[attr-defined]
        created = client.post(f"/v1/personas/{persona_id}/conversations", json={"title": "t"})
        assert created.status_code == 201, created.text
        return cls(client, str(created.json()["id"]), loop)

    def seed(self, text: str, *, finished: bool = True) -> tuple[str, str]:
        """A turn already in the conversation. Returns its user and assistant message ids."""
        sink = MessagesTurnSink(self.state.rls_engine)
        reply_id = sink.open_turn(
            conversation_id=self.conversation_id, user_message=text, channel=None, images=None
        )
        if finished:
            sink.finalize(
                conversation_id=self.conversation_id,
                assistant_message_id=reply_id,
                conversation=Conversation(conversation_id=self.conversation_id, persona_id="p"),
                status="error",
                content="old reply",
                events=[],
            )
        user_id = next(m["id"] for m in reversed(self.messages()) if m["role"] == "user")
        return str(user_id), reply_id

    def messages(self) -> list[dict[str, object]]:
        """What the chat shows, oldest first."""
        url = f"/v1/conversations/{self.conversation_id}"
        return list(self.client.get(url).json()["messages"])

    def shown(self) -> list[tuple[object, object]]:
        return [(m["role"], m["content"]) for m in self.messages()]

    def send(self, text: str, **more: object) -> Response:
        url = f"/v1/conversations/{self.conversation_id}/messages"
        return self.client.post(url, json={"content": text, **more})

    def answer(self, text: str) -> Response:
        """A message from a page that shows the whole chat, as the web sends it."""
        shown = [m["id"] for m in self.messages() if m["role"] == "assistant"]
        return self.send(text, last_message_id=shown[-1] if shown else None)

    def retry(self, reply_id: str) -> Response:
        url = f"/v1/conversations/{self.conversation_id}/messages/{reply_id}/regenerate"
        return self.client.post(url)

    def edit(self, user_id: str, text: str) -> Response:
        url = f"/v1/conversations/{self.conversation_id}/messages/{user_id}/edit"
        return self.client.patch(url, json={"content": text})


def frames(answer: Response) -> list[tuple[str, dict[str, object]]]:
    """The answer's events, in order."""
    found = []
    for block in answer.text.strip().split("\n\n"):
        event, data = block.split("\n", 1)
        found.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return found


def said(answer: Response) -> str:
    """The text the person reads, or the refusal if there is none."""
    if answer.status_code != 200:
        return f"{answer.status_code} {answer.text}"
    return "".join(str(data["delta"]) for event, data in frames(answer) if event == "chunk")


class NoMemory:
    """Stands in for the episodic store, which needs a model to write to."""

    def write(self, *_a: object, **_k: object) -> None:
        """An originated message is also remembered. Nothing here looks at memory."""


def approval_notifier(chat: Chat) -> OriginatorApprovalNotifier:
    """The app's own notifier: it asks, reminds and asks again."""
    engine = chat.state.rls_engine
    return OriginatorApprovalNotifier(
        rls_engine=engine,
        episodic=NoMemory(),  # type: ignore[arg-type]
        edition=Edition.community,
        tasks=TaskStore(engine),
    )


def ask_approval(
    chat: Chat, persona_id: str, *, do: str = "Send the email to Kari", linked: bool = True
) -> str:
    """A task waits for a yes, and the persona has asked for it: in this chat, or in a new one if
    the task is not ``linked`` to a chat (one from the calendar).

    Returns the proposal id. The question is posted by the app's own notifier.
    """
    engine = chat.state.rls_engine
    now = datetime.now(UTC)
    task_id = f"task-{uuid.uuid4().hex}"
    with engine.begin() as conn:
        owner_id = conn.execute(
            select(personas_t.c.owner_id).where(personas_t.c.id == persona_id)
        ).scalar_one()
    tasks = TaskStore(engine)
    task = Task(
        id=task_id,
        owner_id=owner_id,
        persona_id=persona_id,
        contract=Contract(goal="write to Kari", bounds=ContractBounds(total_budget_micros=50_000)),
        conversation_id=chat.conversation_id if linked else None,
        state=TaskState.WAITING,
        wait_kind=WaitKind.ON_USER,
        created_at=now,
        updated_at=now,
    )
    tasks.create(task)
    CheckpointStore(engine).append(
        task,
        TaskCheckpoint(
            task_id=task_id,
            leg_id=checkpoint_id(task_id, CheckpointKind.LEG, 0),
            checkpoint_seq=0,
            progress_conclusions=("wrote the email",),
            next_step="send it once approved",
            updated_at=now,
        ),
        spend={},
        now=now,
    )
    proposal = ApprovalStore(engine).create_proposal(
        ActionProposal(
            proposal_id=f"proposal-{uuid.uuid4().hex}",
            owner_id=owner_id,
            task_id=task_id,
            persona_id=persona_id,
            categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
            tool_name="send_email",
            arguments={"to": "kari@example.com"},
            description=do,
            created_at=now,
        )
    )
    asyncio.run(approval_notifier(chat).ask(proposal))
    return proposal.proposal_id
