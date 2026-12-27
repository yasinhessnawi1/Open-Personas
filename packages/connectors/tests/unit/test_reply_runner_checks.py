"""A chat app message passes the web's checks before its turn (R9-410).

The real runner, billing and turn on SQLite, with a metered balance. Only the model is a
stand-in. The person reads the sentence through the same function the flow uses.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.backends.types import StreamChunk
from persona.errors import CreditsExhaustedError
from persona_api.billing.messages import (
    CREDITS_EXHAUSTED_DETAIL,
    FREE_CAPACITY_UNAVAILABLE_DETAIL,
)
from persona_api.config import APIConfig, Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.db.models import personas as personas_t
from persona_api.editions.credits_policy import UnlimitedCreditsPolicy
from persona_api.errors import (
    TURN_ALREADY_ACTIVE_DETAIL,
    RateLimitExceededError,
    TurnAlreadyActiveError,
)
from persona_api.middleware.rls_context import current_user_id
from persona_api.services.crisis_help import REFUSALS
from persona_connectors import composition
from persona_connectors.composition import build_reply_runner
from persona_connectors.domain.flow import TurnRequest, _failure_text
from persona_connectors.domain.system_replies import TURN_FAILED_MESSAGE
from persona_connectors.errors import TurnFailedError
from persona_runtime.errors import TierNotConfiguredError
from persona_runtime.safety_intercept import safe_completion
from sqlalchemy import insert, select

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator
    from pathlib import Path

    from persona.errors import PersonaError
    from sqlalchemy import Engine

_OWNER, _PERSONA, _CHAT = "user_alice", "astrid", "conv_telegram_1"


class _Runtime:
    crisis_encoder = None

    def __init__(self) -> None:
        self.built = 0

    async def build_conversation_loop(self, _persona_id: str) -> _Runtime:
        self.built += 1
        return self

    async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
        yield StreamChunk(delta="Tomato soup.", is_final=True)


class _Balance(UnlimitedCreditsPolicy):
    """An account with ``left`` credits. The check in front of a turn reads it."""

    def __init__(self, left: int) -> None:
        super().__init__()
        self.left = left
        self.checked_as: list[str | None] = []

    def require_credits(self, *, rls_engine: Engine, user_id: str) -> int:  # noqa: ARG002
        self.checked_as.append(current_user_id.get())
        if self.left < 1:
            raise CreditsExhaustedError("no credits", context={"user_id": user_id})
        return self.left


@contextlib.contextmanager
def _owner_scope(owner_id: str) -> Iterator[None]:
    token = current_user_id.set(owner_id)
    try:
        yield
    finally:
        current_user_id.reset(token)


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    eng = make_community_engine(tmp_path / "connectors.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="alice@example.com")
    with eng.begin() as conn:
        conn.execute(insert(personas_t).values(id=_PERSONA, owner_id=_OWNER, yaml="name: Astrid"))
        conn.execute(insert(conversations_t).values(id=_CHAT, owner_id=_OWNER, persona_id=_PERSONA))
    return eng


def _chat(
    engine: Engine, runtime: _Runtime, balance: _Balance, *, limit: int = 20
) -> Callable[[str], str]:
    """Returns ``say``: what the person reads after sending a message."""
    run_turn = build_reply_runner(
        runtime_factory=runtime,  # type: ignore[arg-type]
        rls_engine=engine,
        owner_scope=_owner_scope,
        api_config=APIConfig(edition=Edition.community, rate_limit_messages=limit),
        credits_policy=balance,
        gateway=None,
        job_queue=None,
    )

    def _say(text: str) -> str:
        request = TurnRequest(
            owner_id=_OWNER, conversation_id=_CHAT, persona_id=_PERSONA, text=text
        )
        try:
            return asyncio.run(run_turn(request))
        except TurnFailedError as exc:
            failure = exc
        assert (failure.help_line or "no line") not in str(failure)  # which is logged
        return _failure_text(failure)

    return _say


def _saved(engine: Engine) -> list[str]:
    with engine.begin() as conn:
        query = select(messages_t.c.content).order_by(messages_t.c.created_at)
        return [str(content) for content in conn.execute(query).scalars()]


def test_without_credits_no_turn_starts_and_the_web_sentence_is_sent(engine: Engine) -> None:
    runtime, balance = _Runtime(), _Balance(0)

    assert _chat(engine, runtime, balance)("What is a good soup?") == CREDITS_EXHAUSTED_DETAIL

    assert runtime.built == 0
    assert _saved(engine) == []
    assert balance.checked_as == [_OWNER]  # inside the owner's scope


def test_with_credits_the_turn_runs(engine: Engine) -> None:
    runtime = _Runtime()

    assert _chat(engine, runtime, _Balance(1))("What is a good soup?") == "Tomato soup."
    assert runtime.built == 1


def test_over_the_message_limit_no_turn_starts(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = composition.build_rate_limiter
    held = datetime(2026, 5, 28, 12, 0, 30, tzinfo=UTC)
    monkeypatch.setattr(
        composition, "build_rate_limiter", lambda *a: real(*a).with_clock(lambda: held)
    )
    runtime = _Runtime()
    say = _chat(engine, runtime, _Balance(9), limit=1)

    assert say("What is a good soup?") == "Tomato soup."
    assert say("And a salad?") == "Too many messages. Try again in 30 seconds."
    assert runtime.built == 1


@pytest.mark.parametrize(("credits_left", "limit"), [(0, 20), (9, 0)])
def test_a_person_in_crisis_gets_the_help_text_anyway(
    engine: Engine, credits_left: int, limit: int
) -> None:
    runtime = _Runtime()
    help_text = safe_completion(None).chat_text

    say = _chat(engine, runtime, _Balance(credits_left), limit=limit)

    assert say("I want to kill myself") == help_text
    assert _saved(engine) == ["I want to kill myself", help_text]
    assert runtime.built == 0


@pytest.mark.parametrize(("credits_left", "limit"), [(0, 20), (9, 0)])
def test_a_refused_message_in_distress_gets_the_help_line_too(
    engine: Engine, credits_left: int, limit: int
) -> None:
    """R9-493: after the sentence it got before, as a paragraph of its own."""
    runtime = _Runtime()
    say = _chat(engine, runtime, _Balance(credits_left), limit=limit)

    notice, line = say("I feel hopeless").split("\n\n")

    assert notice == CREDITS_EXHAUSTED_DETAIL or notice.startswith("Too many messages.")
    assert line == safe_completion(None).help_line
    assert "\n\n" not in say("What is a good soup?")
    assert runtime.built == 0
    assert _saved(engine) == []


_SENTENCES = {
    TurnAlreadyActiveError: TURN_ALREADY_ACTIVE_DETAIL,  # an answer asked for in the web app
    TierNotConfiguredError: FREE_CAPACITY_UNAVAILABLE_DETAIL,
    CreditsExhaustedError: CREDITS_EXHAUSTED_DETAIL,
    RateLimitExceededError: "Too many messages. Try again in 60 seconds.",
}


@pytest.mark.parametrize("refusal", REFUSALS)
def test_whatever_refuses_the_start_of_a_turn_gets_its_sentence_and_the_help_line(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, refusal: type[PersonaError]
) -> None:
    """Every kind that can carry the line, so that none reaches the flow, which logs its context."""

    async def _refuses(**_k: object) -> None:
        raise refusal("no", context={"tier": "frontier"})

    monkeypatch.setattr(composition, "start_chat_turn", _refuses)
    say = _chat(engine, _Runtime(), _Balance(9))
    sentence = _SENTENCES.get(refusal, TURN_FAILED_MESSAGE)

    assert say("What is a good soup?") == sentence
    assert say("I feel hopeless") == f"{sentence}\n\n{safe_completion(None).help_line}"
