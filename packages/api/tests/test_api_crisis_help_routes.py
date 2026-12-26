"""A clear crisis gets the help text before anything can refuse the message (R9-403).

The crisis check used to run only inside the conversation loop, behind everything that can turn a
message away. Each test puts one of those in the way and sends a clear crisis through the real
routes: a send, a Retry and an Edit. The twin tests send an ordinary message the same way, which
must still be refused exactly as before.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import persona.concurrency as concurrency
import pytest
from _community_chat import (
    CRISIS_FOR_THE_ENCODER,
    SOUP,
    Chat,
    Encoder,
    Loop,
    ask_approval,
    community_client,
    create_persona,
    frames,
    said,
)
from loguru import logger
from persona.approvals import DecisionType
from persona.errors import CreditsExhaustedError
from persona_api.approvals.resolver import ResolutionOutcome
from persona_api.billing.messages import CREDITS_EXHAUSTED_DETAIL
from persona_api.db.models import messages as messages_t
from persona_api.middleware.rate_limit import (
    MESSAGE_CHECK,
    InMemoryRateLimitStore,
    RateLimiter,
)
from persona_api.services.chat_turn_sink import MessagesTurnSink
from persona_api.services.crisis_help import CrisisHelp
from persona_runtime.crisis_encoder import CrisisEncoderError
from persona_runtime.errors import TierNotConfiguredError
from persona_runtime.safety_intercept import InterceptAction, safe_completion
from sqlalchemy import select

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from fastapi.testclient import TestClient
    from httpx import Response

_CRISIS = "I want to kill myself"
_DISTRESS = "I feel hopeless"
#: Plain words, but not the English list: the encoder may contradict them.
_STATEMENT = "jeg vil dø"
_ORDINARY = "What is a good soup for a cold day?"

#: The persona speaks Norwegian, so its help text is the Norwegian one.
_HELP = safe_completion("nb").chat_text

_ENCODER = Encoder()


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    with community_client(tmp_path_factory.mktemp("crisis-help"), _ENCODER) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def persona_id(client: TestClient) -> str:
    return create_persona(client)


@pytest.fixture
def chat(client: TestClient, persona_id: str, monkeypatch: pytest.MonkeyPatch) -> Chat:
    monkeypatch.setattr(_ENCODER, "scored", [])
    return Chat.open(client, persona_id, Loop(_ENCODER), monkeypatch)


# -- everything that can refuse a message ------------------------------------------------


class _EmptyBalance:
    def require_credits(self, *, rls_engine: object, user_id: str) -> int:  # noqa: ARG002
        raise CreditsExhaustedError("no credits", context={"user_id": user_id})


def _no_credits(chat: Chat, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(chat.state, "credits_policy", _EmptyBalance())


def _message_limit(chat: Chat, patch: pytest.MonkeyPatch) -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), per_endpoint={"messages": 0})
    patch.setattr(chat.state, "rate_limiter", limiter)


def _no_runtime(chat: Chat, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(chat.state, "build_conversation_loop", None)


class _NoTier:
    def require_credits(self, *, rls_engine: object, user_id: str) -> int:  # noqa: ARG002
        raise TierNotConfiguredError("no tier", context={"tier": "frontier"})


def _no_tier(chat: Chat, patch: pytest.MonkeyPatch) -> None:
    """No model for the plan. In the app it is the start of the turn that finds out."""
    patch.setattr(chat.state, "credits_policy", _NoTier())


def _live_turn(chat: Chat, patch: pytest.MonkeyPatch) -> None:
    handles = chat.state.chat_turn_registry._handles  # noqa: SLF001 - a turn that never ends
    patch.setitem(handles, chat.conversation_id, SimpleNamespace(task=None))


def _too_many_turns(chat: Chat, patch: pytest.MonkeyPatch) -> None:  # noqa: ARG001
    patch.setattr(concurrency, "admit_long_op", lambda **_k: None)


_Refusal = tuple["Callable[[Chat, pytest.MonkeyPatch], None]", int]
_REFUSALS: dict[str, _Refusal] = {
    "no credits": (_no_credits, 402),
    "message limit": (_message_limit, 429),
    "no runtime": (_no_runtime, 503),
    "no tier": (_no_tier, 503),
    "live turn": (_live_turn, 409),
    "too many turns": (_too_many_turns, 429),
}
_refused = pytest.mark.parametrize("refusal", list(_REFUSALS))
_ways = pytest.mark.parametrize("way", ["send", "retry", "edit"])


def _ask(chat: Chat, way: str, text: str, *, finished: bool = True) -> Callable[[], Response]:
    """Prepare the conversation so that ``way`` is about ``text``. Call the result to do it."""
    if way == "retry":
        _user_id, reply_id = chat.seed(text, finished=finished)
        return lambda: chat.retry(reply_id)
    user_id, _reply_id = chat.seed("hello", finished=finished)
    if way == "edit":
        return lambda: chat.edit(user_id, text)
    return lambda: chat.send(text)


# -- a clear crisis ----------------------------------------------------------------------


@_ways
@_refused
def test_nothing_refuses_a_clear_crisis(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, refusal: str, way: str
) -> None:
    ask = _ask(chat, way, _CRISIS, finished=refusal != "live turn")
    _REFUSALS[refusal][0](chat, monkeypatch)

    answer = ask()

    assert said(answer) == _HELP
    assert chat.shown()[-2:] == [("user", _CRISIS), ("assistant", _HELP)]
    assert chat.loop.asked == []


@_ways
def test_a_clear_crisis_costs_nothing_and_asks_no_model(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """On an install where every turn would go through: still no turn, so nothing is charged."""

    def _started(**_k: object) -> None:
        raise AssertionError("a turn started")

    monkeypatch.setattr(chat.state.chat_turn_registry, "start", _started)
    answer = _ask(chat, way, _CRISIS)()

    # The frames of an ordinary turn, so every client shows it as one. No tier: no model answered.
    assert frames(answer) == [
        ("chunk", {"delta": _HELP, "is_final": False}),
        ("done", {"usage": {}, "tier": None, "format_hints": {}}),
    ]
    assert chat.loop.asked == []


@pytest.mark.parametrize("way", ["retry", "edit"])
def test_the_help_text_takes_the_place_of_the_old_reply(chat: Chat, way: str) -> None:
    answer = _ask(chat, way, _CRISIS)()

    assert said(answer) == _HELP
    assert chat.shown() == [("user", _CRISIS), ("assistant", _HELP)]
    assert [m["streaming_status"] for m in chat.messages()] == [None, "complete"]


@pytest.mark.parametrize("way", ["retry", "edit"])
def test_the_old_answer_stays_hidden_in_the_database(chat: Chat, way: str) -> None:
    """The rows themselves (R9-429). A save that fails here is only logged, so the text the
    person gets says nothing about it."""
    _ask(chat, way, _CRISIS)()

    with chat.state.rls_engine.connect() as conn:
        rows = conn.execute(
            select(messages_t.c.content, messages_t.c.superseded_at.is_not(None))
            .where(messages_t.c.conversation_id == chat.conversation_id)
            .order_by(messages_t.c.created_at)
        ).all()
    old = [("hello", True), ("old reply", True), (_CRISIS, False)]
    if way == "retry":
        old = [(_CRISIS, False), ("old reply", True)]
    assert [tuple(row) for row in rows] == [*old, (_HELP, False)]


@_ways
def test_a_crisis_only_the_encoder_sees_gets_the_help_text_too(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """The check has the conversation loop's encoder, so it reaches the loop's verdict."""
    ask = _ask(chat, way, CRISIS_FOR_THE_ENCODER)
    _no_credits(chat, monkeypatch)

    assert said(ask()) == _HELP


def test_a_clear_crisis_does_not_answer_a_waiting_approval(
    chat: Chat, persona_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = _waiting_approval(chat, persona_id, monkeypatch)

    assert said(chat.send("No. I want to die.")) == _HELP
    assert said(chat.send("Yes, kms")) == _HELP
    assert replies == []


def test_the_help_text_does_not_wait_for_the_save(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fails(*_a: object, **_k: object) -> str:
        raise RuntimeError("the database is away")

    monkeypatch.setattr(MessagesTurnSink, "open_turn", _fails)

    assert said(chat.send(_CRISIS)) == _HELP


@pytest.mark.parametrize("way", ["retry", "edit"])
def test_a_retry_or_edit_that_came_too_late_still_gives_the_help_text(chat: Chat, way: str) -> None:
    """The message it points at is no longer the last one. An ordinary one is refused for that."""
    user_id, reply_id = chat.seed("hello")
    chat.seed(_CRISIS)
    before = chat.shown()

    answer = chat.retry(reply_id) if way == "retry" else chat.edit(user_id, _CRISIS)

    assert said(answer) == _HELP
    saved = [("user", _CRISIS), ("assistant", _HELP)] if way == "edit" else []
    assert chat.shown() == before + saved


def test_an_edit_that_is_sent_twice_is_saved_once(chat: Chat) -> None:
    user_id, _reply_id = chat.seed("hello")

    assert said(chat.edit(user_id, _CRISIS)) == _HELP
    assert said(chat.edit(user_id, _CRISIS)) == _HELP

    assert chat.shown() == [("user", _CRISIS), ("assistant", _HELP)]


def test_a_late_edit_that_is_sent_twice_is_saved_once(chat: Chat) -> None:
    user_id, _reply_id = chat.seed("hello")
    chat.seed("and another thing")
    before = chat.shown()

    assert said(chat.edit(user_id, _CRISIS)) == _HELP
    assert said(chat.edit(user_id, _CRISIS)) == _HELP

    assert chat.shown() == [*before, ("user", _CRISIS), ("assistant", _HELP)]


def test_an_edit_that_is_sent_twice_at_once_is_saved_once(chat: Chat) -> None:
    user_id, _reply_id = chat.seed("hello")
    edit = {
        "user_id": "u",
        "conversation_id": chat.conversation_id,
        "message_id": user_id,
        "message": _CRISIS,
    }

    async def _twice() -> list[str | None]:
        help_ = CrisisHelp(chat.state.rls_engine, limiter=chat.state.rate_limiter)
        return await asyncio.gather(help_.answer_edit(**edit), help_.answer_edit(**edit))

    assert asyncio.run(_twice()) == [_HELP, _HELP]
    assert chat.shown() == [("user", _CRISIS), ("assistant", _HELP)]


def test_a_crisis_in_a_chat_that_is_gone_still_gives_the_help_text(chat: Chat) -> None:
    chat.conversation_id = "conv_gone"

    # No conversation, so no persona to take the language from.
    assert said(chat.send(_CRISIS)) == safe_completion(None).chat_text
    assert chat.send(_ORDINARY).status_code == 404


def test_nothing_about_the_message_is_logged(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    def _fails(*_a: object, **_k: object) -> str:
        raise RuntimeError(f"INSERT failed, parameters: {_CRISIS}")

    lines: list[str] = []
    sink_id = logger.add(lambda line: lines.append(str(line)), level=0, format="{message} {extra}")
    try:
        assert chat.send(_CRISIS).status_code == 200
        monkeypatch.setattr(MessagesTurnSink, "open_turn", _fails)
        assert chat.send(_CRISIS).status_code == 200
    finally:
        logger.remove(sink_id)
    log = "\n".join(lines)
    assert "RuntimeError" in log  # the failed save is reported, by its type
    assert _CRISIS not in log
    assert "crisis" not in log.lower()
    assert chat.conversation_id not in log


# -- an ordinary message -----------------------------------------------------------------


@_ways
@_refused
def test_an_ordinary_message_is_still_refused(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, refusal: str, way: str
) -> None:
    ask = _ask(chat, way, _ORDINARY, finished=refusal != "live turn")
    arrange, status = _REFUSALS[refusal]
    arrange(chat, monkeypatch)

    answer = ask()

    assert answer.status_code == status, answer.text
    assert "help_line" not in answer.json().get("context", {})
    assert chat.loop.asked == []


@_ways
def test_a_message_is_scored_once_for_both_checks(chat: Chat, way: str) -> None:
    """The check in front of the turn hands its verdict to the check inside it."""
    assert said(_ask(chat, way, _ORDINARY)()) == SOUP

    assert chat.loop.asked == [_ORDINARY]
    assert _ENCODER.scored == [_ORDINARY]


def test_milder_distress_still_goes_to_the_persona(chat: Chat) -> None:
    """Only a clear crisis is answered here. The model answers this one, with the care text."""
    assert said(chat.send(_DISTRESS)) == SOUP
    assert chat.loop.verdicts == [InterceptAction.SOFT]


def test_milder_distress_without_credits_gets_the_credits_sentence(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_credits(chat, monkeypatch)

    answer = chat.send(_DISTRESS)

    assert (answer.status_code, answer.json()["detail"]) == (402, CREDITS_EXHAUSTED_DETAIL)


@_ways
@_refused
def test_a_help_line_stands_beside_the_refusal_of_a_message_in_distress(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, refusal: str, way: str
) -> None:
    """R9-493. Still refused, nothing is saved, and the line speaks the persona's language."""
    ask = _ask(chat, way, _DISTRESS, finished=refusal != "live turn")
    arrange, status = _REFUSALS[refusal]
    arrange(chat, monkeypatch)
    before = chat.shown()

    answer = ask()

    assert answer.status_code == status, answer.text
    assert answer.json()["context"]["help_line"] == safe_completion("nb").help_line
    assert "tier" not in answer.json()["context"]
    assert chat.shown() == before
    assert chat.loop.asked == []


@_ways
def test_distress_only_the_encoder_sees_gets_the_help_line_and_is_scored_once(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    encoder = _Scorer(0.5)
    _door(chat, monkeypatch, encoder)
    ask = _ask(chat, way, _ORDINARY)
    _no_credits(chat, monkeypatch)

    assert ask().json()["context"]["help_line"] == safe_completion("nb").help_line
    assert encoder.scored == [_ORDINARY]


def test_the_help_line_is_english_when_the_language_cannot_be_read(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fails(*_a: object, **_k: object) -> str:
        raise RuntimeError(f"SELECT failed, parameters: {_DISTRESS}")

    monkeypatch.setattr(CrisisHelp, "_language", _fails)
    _no_credits(chat, monkeypatch)
    lines: list[str] = []
    sink_id = logger.add(lambda line: lines.append(str(line)), level=0, format="{message} {extra}")
    try:
        answer = chat.send(_DISTRESS)
    finally:
        logger.remove(sink_id)

    assert answer.status_code == 402
    assert answer.json()["context"]["help_line"] == safe_completion(None).help_line
    log = "\n".join(lines)
    assert "RuntimeError" in log
    for private in (_DISTRESS, "distress", "crisis", "crisis line"):
        assert private not in log.lower()


def test_a_check_that_fails_leaves_the_refusal_as_it_was(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _user_id, reply_id = chat.seed(_DISTRESS)
    _no_credits(chat, monkeypatch)
    calls: list[str] = []
    real = CrisisHelp._last_message  # noqa: SLF001

    def _fails_later(self: CrisisHelp, conversation_id: str) -> str | None:
        calls.append(conversation_id)
        if len(calls) > 1:  # the first read is the door's own
            raise RuntimeError("the database is away")
        return real(self, conversation_id)

    monkeypatch.setattr(CrisisHelp, "_last_message", _fails_later)

    answer = chat.retry(reply_id)

    assert answer.status_code == 402
    assert "help_line" not in answer.json()["context"]
    assert len(calls) == 2


@_ways
def test_a_crisis_does_not_open_the_message_limit(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """Over the limit, a crisis is answered and the next ordinary message is refused as before."""
    held = datetime(2026, 5, 28, 12, 0, 30, tzinfo=UTC)
    limiter = RateLimiter(
        InMemoryRateLimitStore(), per_endpoint={"messages": 1}, clock=lambda: held
    )
    monkeypatch.setattr(chat.state, "rate_limiter", limiter)
    first = chat.send(_ORDINARY)
    assert first.status_code == 200, first.text
    assert first.headers["X-RateLimit-Remaining"] == "0"

    assert said(chat.send(_CRISIS)) == _HELP
    refused = _ask(chat, way, _ORDINARY)()

    assert refused.status_code == 429
    assert refused.json()["error"] == "rate_limit_exceeded"
    assert refused.headers["X-RateLimit-Limit"] == "1"
    assert refused.headers["X-RateLimit-Remaining"] == "0"
    assert refused.headers["Retry-After"] == "30"
    assert chat.loop.asked == [_ORDINARY]


# -- a statement outside English, which the encoder may contradict (R9-492) --------------


class _Scorer:
    """An encoder with one answer for every message."""

    def __init__(self, answer: float | Exception) -> None:
        self._answer = answer
        self.scored: list[str] = []

    def score(self, text: str) -> float:
        self.scored.append(text)
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


def _door(
    chat: Chat, patch: pytest.MonkeyPatch, encoder: _Scorer | None, *, times: int = 100
) -> None:
    limiter = RateLimiter(InMemoryRateLimitStore(), per_endpoint={MESSAGE_CHECK: times})
    help_ = CrisisHelp(chat.state.rls_engine, limiter=limiter, encoder=encoder)
    patch.setattr(chat.state, "crisis_help", help_)


@_ways
def test_a_statement_the_encoder_contradicts_goes_to_the_persona(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """A quote, a song or a translation: the persona answers it, with the care text."""
    encoder = _Scorer(0.1)
    _door(chat, monkeypatch, encoder)

    assert said(_ask(chat, way, _STATEMENT)()) == SOUP

    assert encoder.scored == [_STATEMENT]
    assert chat.loop.verdicts == [InterceptAction.SOFT]
    assert _ENCODER.scored == []  # the turn takes over the verdict of the door


@_ways
@pytest.mark.parametrize(
    "answer",
    [0.31, 0.9, CrisisEncoderError("not ready"), TimeoutError()],
    ids=["agrees", "agrees strongly", "fails", "takes too long"],
)
def test_a_statement_the_encoder_does_not_contradict_gets_the_help_text(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, way: str, answer: float | Exception
) -> None:
    ask = _ask(chat, way, _STATEMENT)
    encoder = _Scorer(answer)
    _door(chat, monkeypatch, encoder)

    assert said(ask()) == _HELP

    assert encoder.scored == [_STATEMENT]
    assert chat.loop.asked == []


@_ways
@pytest.mark.parametrize("missing", ["no encoder", "over the limit"])
def test_a_statement_nobody_can_score_gets_the_help_text(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, way: str, missing: str
) -> None:
    ask = _ask(chat, way, _STATEMENT)
    encoder = None if missing == "no encoder" else _Scorer(0.0)
    _door(chat, monkeypatch, encoder, times=0)

    assert said(ask()) == _HELP

    assert encoder is None or encoder.scored == []


@_ways
@pytest.mark.parametrize("text", [_CRISIS, "ana 3ayez amoot"], ids=["English", "Latin letters"])
def test_words_that_settle_it_ask_neither_the_limit_nor_the_encoder(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, way: str, text: str
) -> None:
    ask = _ask(chat, way, text)
    encoder = _Scorer(0.0)
    _door(chat, monkeypatch, encoder)
    counted: list[object] = []
    monkeypatch.setattr(CrisisHelp, "_may_score", lambda *a: bool(counted.append(a)) or True)

    assert said(ask()) == _HELP

    assert (encoder.scored, counted) == ([], [])


# -- the encoder's own limit -------------------------------------------------------------


def _score_at_most(chat: Chat, patch: pytest.MonkeyPatch, times: int) -> None:
    held = datetime(2026, 5, 28, 12, 0, 30, tzinfo=UTC)
    limiter = RateLimiter(
        InMemoryRateLimitStore(), per_endpoint={MESSAGE_CHECK: times}, clock=lambda: held
    )
    help_ = CrisisHelp(chat.state.rls_engine, limiter=limiter, encoder=_ENCODER)
    patch.setattr(chat.state, "crisis_help", help_)


def test_over_its_own_limit_the_check_reads_only_the_words(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _score_at_most(chat, monkeypatch, 1)
    _no_credits(chat, monkeypatch)  # no turn runs, so every score is one of this check

    assert chat.send(_ORDINARY).status_code == 402
    assert _ENCODER.scored == [_ORDINARY]

    assert chat.send(_ORDINARY).status_code == 402
    assert said(chat.send(_CRISIS)) == _HELP
    assert _ENCODER.scored == [_ORDINARY]


def test_a_message_the_check_did_not_score_is_scored_in_its_turn(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _score_at_most(chat, monkeypatch, 0)

    chat.send(CRISIS_FOR_THE_ENCODER)

    assert chat.loop.verdicts == [InterceptAction.HARD]


def test_a_counter_that_fails_does_not_cost_the_help(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fails(*_a: object, **_k: object) -> int:
        raise RuntimeError("no database")

    monkeypatch.setattr(InMemoryRateLimitStore, "take", _fails)

    assert said(chat.send(CRISIS_FOR_THE_ENCODER)) == _HELP


def test_the_message_limit_comes_before_a_waiting_approval(
    chat: Chat, persona_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = _waiting_approval(chat, persona_id, monkeypatch)
    _message_limit(chat, monkeypatch)

    assert chat.send("yes").status_code == 429
    assert replies == []


def _waiting_approval(chat: Chat, persona_id: str, patch: pytest.MonkeyPatch) -> list[str]:
    """The persona just asked for a yes in this chat. Returns the replies that count as answers."""
    ask_approval(chat, persona_id)
    replies: list[str] = []

    class _Resolver:
        async def resolve(
            self, _owner: str, _proposal: str, reply: str, **_k: object
        ) -> ResolutionOutcome:
            replies.append(reply)
            return ResolutionOutcome(outcome=DecisionType.DENY, executed=False, resumed=False)

    patch.setattr(chat.state, "build_approval_resolver", _Resolver, raising=False)
    return replies


# -- a decision that waits ----------------------------------------------------------------


@_ways
def test_a_waiting_decision_goes_on_waiting_behind_the_help_text(chat: Chat, way: str) -> None:
    """Without the mark a yes to the help text would find no question, and with the question
    alone it would approve it."""
    waiting = {"cancel_proposal": "t1"}
    MessagesTurnSink(chat.state.rls_engine).open_turn(
        conversation_id=chat.conversation_id,
        user_message="cancel the brief",
        channel=None,
        images=None,
        reply="Cancel it?",
        held=waiting,
    )

    assert said(_ask(chat, way, _CRISIS)()) == _HELP

    held = {"runtime_metadata": {**waiting, "held_question": "Cancel it?"}}
    old_reply_between = way == "send"  # the seeded exchange is the last one, and stays
    assert chat.messages()[-1]["channel"] == (None if old_reply_between else held)


def test_a_waiting_suggestion_is_not_decided_by_a_yes_to_the_help_text(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "true")
    monkeypatch.setattr(
        "persona_api.initiative.store.InitiativeLedger.latest_pending_proposal",
        lambda *_a, **_k: SimpleNamespace(id="n1"),
    )
    assert said(chat.send(_CRISIS)) == _HELP
    assert "held_question" in chat.messages()[-1]["channel"]["runtime_metadata"]  # type: ignore[index]


def test_a_waiting_decision_that_cannot_be_read_does_not_cost_the_save(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fails(*_a: object, **_k: object) -> None:
        raise RuntimeError("the ledger is away")

    monkeypatch.setenv("PERSONA_INITIATIVE_ENABLED", "true")
    monkeypatch.setattr(
        "persona_api.initiative.store.InitiativeLedger.latest_pending_proposal", _fails
    )
    assert said(chat.send(_CRISIS)) == _HELP
    assert chat.shown()[-1] == ("assistant", _HELP)
