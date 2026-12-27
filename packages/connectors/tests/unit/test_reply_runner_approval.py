"""An approval asked in a chat app can be answered there (R9-406).

The question went to the chat, and a "yes" went to the model: only the web route looked for a
waiting approval. This drives the real runner, store, resolver and notifier on SQLite; the
action, the worker's queue and the model are stand-ins.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.approvals import ActionProposal, ProposalStatus
from persona.backends.types import StreamChunk
from persona.delivery import DeliveryOutcome, DeliveryResult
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
from persona_api.approvals import ApprovalStore, ExecutedAction
from persona_api.config import APIConfig, Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import connector_conversations as connector_conversations_t
from persona_api.db.models import connector_identities as connector_identities_t
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.db.models import personas as personas_t
from persona_api.editions.factory import build_credits_policy
from persona_api.jobs.queue import JobQueue
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import approval_resolution_service
from persona_api.services.origination_adapters import OriginatorApprovalNotifier
from persona_api.services.origination_delivery import ChannelDeliverers
from persona_api.tasks.store import CheckpointStore, TaskStore
from persona_connectors.composition import build_reply_runner
from persona_connectors.domain.flow import NotedReply, TurnRequest
from persona_connectors.errors import TurnFailedError
from persona_runtime.safety_intercept import safe_completion
from sqlalchemy import insert, select, update

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_OWNER, _PERSONA, _CHAT = "user_alice", "astrid", "conv_telegram_1"
_ASKED_AGAIN = (
    "Just to be sure: should I send the email to Kari? Yes or no is enough."
    " You can also answer on the Approvals page."
)


class _NoMemory:
    def __init__(self, **_kwargs: object) -> None:
        """The episodic store needs a model to write to."""

    def write(self, *_a: object, **_k: object) -> None:
        """Nothing here looks at memory."""


class _Runtime:
    """The parts of api's ``RuntimeFactory`` the runner uses."""

    crisis_encoder = None
    memory_backend = SimpleNamespace()

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.sent: list[dict[str, object]] = []
        self.broken = False
        self.writes_until: asyncio.Event | None = None
        self.meanwhile: Any = None

    async def build_conversation_loop(self, _persona_id: str) -> _Runtime:
        return self

    async def turn(
        self, _conversation: object, user_message: str, *_a: object, **_k: object
    ) -> AsyncIterator[StreamChunk]:
        self.asked.append(user_message)
        if self.writes_until is not None:
            await self.writes_until.wait()
        if self.meanwhile is not None:
            await self.meanwhile()
        yield StreamChunk(delta="Tomato soup.", is_final=True)

    def build_action_executor(self, _persona_id: str) -> _Runtime:
        return self

    async def execute(self, _tool: str, arguments: dict[str, object]) -> ExecutedAction:
        self.sent.append(dict(arguments))
        if self.broken:
            return ExecutedAction(summary="Execution failed: no such mailbox", failed=True)
        return ExecutedAction(summary="sent")


@contextlib.contextmanager
def _owner_scope(owner_id: str) -> Iterator[None]:
    token = current_user_id.set(owner_id)
    try:
        yield
    finally:
        current_user_id.reset(token)


def _on_telegram(engine: Engine, persona_id: str, conversation_id: str) -> None:
    """The conversation of one persona in the person's one Telegram chat."""
    with engine.begin() as conn:
        conn.execute(
            insert(connector_conversations_t).values(
                id=f"cc_{conversation_id}",
                owner_id=_OWNER,
                platform="telegram",
                channel_key="42",
                persona_id=persona_id,
                conversation_id=conversation_id,
            )
        )


class _Telegram:
    def __init__(self, outcome: DeliveryOutcome, channel: str = "telegram") -> None:
        self._outcome = outcome
        self._channel = channel

    async def deliver(self, _message: object) -> DeliveryResult:
        return DeliveryResult(outcome=self._outcome, channel=self._channel)


def _notifier(
    engine: Engine, outcome: DeliveryOutcome | None = DeliveryOutcome.DELIVERED
) -> OriginatorApprovalNotifier:
    """The worker's notifier. ``None``: built without the chat apps, so nothing is sent."""
    channels = ChannelDeliverers()
    channels.bind({} if outcome is None else {"telegram": _Telegram(outcome)})
    return OriginatorApprovalNotifier(
        rls_engine=engine,
        episodic=_NoMemory(),  # type: ignore[arg-type]
        edition=Edition.community,
        tasks=TaskStore(engine),
        channels=channels,
    )


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    """A chat on Telegram whose task has just asked for a yes there."""
    eng = make_community_engine(tmp_path / "connectors.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="alice@example.com")
    now = datetime.now(UTC)
    with eng.begin() as conn:
        conn.execute(
            insert(personas_t).values(
                id=_PERSONA, owner_id=_OWNER, yaml="identity:\n  name: Astrid"
            )
        )
        conn.execute(insert(conversations_t).values(id=_CHAT, owner_id=_OWNER, persona_id=_PERSONA))
        conn.execute(
            insert(connector_identities_t).values(
                id="ci_alice", owner_id=_OWNER, platform="telegram", platform_identity="42"
            )
        )
    _on_telegram(eng, _PERSONA, _CHAT)
    task = Task(
        id="t1",
        owner_id=_OWNER,
        persona_id=_PERSONA,
        contract=Contract(goal="write to Kari", bounds=ContractBounds(total_budget_micros=50_000)),
        conversation_id=_CHAT,
        state=TaskState.WAITING,
        wait_kind=WaitKind.ON_USER,
        created_at=now,
        updated_at=now,
    )
    tasks = TaskStore(eng)
    tasks.create(task)
    first = TaskCheckpoint(
        task_id="t1",
        leg_id=checkpoint_id("t1", CheckpointKind.LEG, 0),
        checkpoint_seq=0,
        progress_conclusions=("wrote the email",),
        next_step="send it once approved",
        updated_at=now,
    )
    CheckpointStore(eng).append(task, first, spend={}, now=now)
    proposal = ApprovalStore(eng).create_proposal(
        ActionProposal(
            proposal_id="p1",
            owner_id=_OWNER,
            task_id="t1",
            persona_id=_PERSONA,
            categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
            tool_name="send_email",
            arguments={"to": "kari@example.com"},
            description="Send the email to Kari",
            created_at=now,
        )
    )
    asyncio.run(_notifier(eng).ask(proposal))
    return eng


@pytest.fixture
def runtime() -> _Runtime:
    return _Runtime()


@pytest.fixture
def run_turn(
    engine: Engine, runtime: _Runtime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Any:  # noqa: ANN401
    monkeypatch.setattr(approval_resolution_service, "EpisodicStore", _NoMemory)
    monkeypatch.setattr(JobQueue, "enqueue", lambda *_a, **_k: None)  # Postgres only
    monkeypatch.setattr(approval_resolution_service, "queued_leg_gate", lambda _engine: None)
    config = APIConfig(edition=Edition.community, audit_root=str(tmp_path / "audit"))
    return build_reply_runner(
        runtime_factory=runtime,  # type: ignore[arg-type]
        rls_engine=engine,
        owner_scope=_owner_scope,
        api_config=config,
        credits_policy=build_credits_policy(config),
        gateway=None,
        job_queue=None,
    )


def _message(text: str, *, received_at: datetime | None = None) -> TurnRequest:
    """A message that came well after everything said so far, unless a time is given."""
    return TurnRequest(
        owner_id=_OWNER,
        conversation_id=_CHAT,
        persona_id=_PERSONA,
        text=text,
        received_at=received_at or datetime.now(UTC) + timedelta(minutes=1),
    )


@pytest.fixture
def say(run_turn: Any) -> Any:  # noqa: ANN401
    """Send a message and have the answer delivered, as the shared flow does."""

    def _say(text: str) -> str:
        answer = asyncio.run(run_turn(_message(text)))
        if isinstance(answer, NotedReply):
            answer.sent(True)
        return str(answer)

    return _say


def _status(engine: Engine) -> ProposalStatus:
    return ApprovalStore(engine).get_proposal(_OWNER, "p1").status


def _last_message(engine: Engine) -> str:
    with engine.begin() as conn:
        query = select(messages_t.c.content).order_by(messages_t.c.created_at.desc()).limit(1)
        return str(conn.execute(query).scalar_one())


def test_a_yes_runs_the_action_once(engine: Engine, runtime: _Runtime, say: Any) -> None:  # noqa: ANN401
    assert say("yes") == "OK, I went ahead."
    assert _status(engine) is ProposalStatus.CONSUMED

    assert say("yes") == "Tomato soup."  # nothing left to answer

    assert runtime.sent == [{"to": "kari@example.com"}]
    assert runtime.asked == ["yes"]


def test_a_yes_with_the_personas_name_in_front_counts(runtime: _Runtime, say: Any) -> None:  # noqa: ANN401
    assert say("Astrid, yes") == "OK, I went ahead."
    assert len(runtime.sent) == 1


def test_an_action_that_failed_is_not_called_done(runtime: _Runtime, say: Any) -> None:  # noqa: ANN401
    runtime.broken = True

    assert say("yes") == "I tried, but it didn't work."
    assert len(runtime.sent) == 1


def _add_kai(engine: Engine) -> None:
    """A second persona. It has its own conversation, and the person sees one chat."""
    with engine.begin() as conn:
        conn.execute(
            insert(personas_t).values(id="p_kai", owner_id=_OWNER, yaml="identity:\n  name: Kai")
        )
        conn.execute(
            insert(conversations_t).values(id="c_kai", owner_id=_OWNER, persona_id="p_kai")
        )
    _on_telegram(engine, "p_kai", "c_kai")


def test_another_persona_waiting_in_the_same_chat_makes_a_yes_unsure(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
) -> None:
    _add_kai(engine)
    now = datetime.now(UTC)
    TaskStore(engine).create(
        Task(
            id="t2",
            owner_id=_OWNER,
            persona_id="p_kai",
            contract=Contract(goal="pay", bounds=ContractBounds(total_budget_micros=50_000)),
            conversation_id="c_kai",
            state=TaskState.WAITING,
            wait_kind=WaitKind.ON_USER,
            created_at=now,
            updated_at=now,
        )
    )
    ApprovalStore(engine).create_proposal(
        ActionProposal(
            proposal_id="p2",
            owner_id=_OWNER,
            task_id="t2",
            persona_id="p_kai",
            categories=frozenset({ActionCategory.COMMUNICATE_AS_USER}),
            tool_name="send_email",
            arguments={"to": "ola@example.com"},
            description="Send the invoice to Ola",
            created_at=now,
        )
    )

    answer = say("yes")

    assert "send the email to Kari" in answer
    assert "send the invoice to Ola (Kai asked)" in answer
    assert runtime.sent == []
    assert _status(engine) is ProposalStatus.PENDING


def test_a_yes_after_another_persona_spoke_in_the_same_chat_is_about_that(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
) -> None:
    _add_kai(engine)
    with engine.begin() as conn:
        conn.execute(
            insert(messages_t).values(
                id="m_kai",
                conversation_id="c_kai",
                role="assistant",
                content="Shall I look for a cheaper flight?",
                originated=True,
                created_at=datetime.now(UTC),
            )
        )

    assert say("yes") == "Tomato soup."
    assert runtime.sent == []
    assert _status(engine) is ProposalStatus.PENDING


def test_with_another_persona_in_the_foreground_the_answer_says_whose_question_waits(
    engine: Engine,
    runtime: _Runtime,
    run_turn: Any,  # noqa: ANN401
) -> None:
    _add_kai(engine)
    to_kai = _message("yes").model_copy(update={"conversation_id": "c_kai", "persona_id": "p_kai"})

    answer = asyncio.run(run_turn(to_kai))

    assert "send the email to Kari (Astrid asked)" in answer
    assert runtime.sent == []
    assert _status(engine) is ProposalStatus.PENDING


# -- was the question delivered, and before the reply ----------------------------------


def test_a_yes_that_came_before_the_question_is_no_answer(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
    run_turn: Any,  # noqa: ANN401
) -> None:
    """It waited while a turn was running, and meanwhile the question arrived."""
    delivered_at = ApprovalStore(engine).question(_OWNER, "p1").delivered_at
    assert delivered_at is not None

    early = _message("yes", received_at=delivered_at - timedelta(seconds=1))
    assert asyncio.run(run_turn(early)) == _ASKED_AGAIN
    assert runtime.sent == []
    assert _status(engine) is ProposalStatus.PENDING

    # Not delivered yet, so a second waiting yes is no answer to this one either.
    assert say("yes") == _ASKED_AGAIN
    assert runtime.sent == []

    assert say("yes") == "OK, I went ahead."
    assert len(runtime.sent) == 1


@pytest.mark.parametrize("outcome", [None, DeliveryOutcome.PENDING, DeliveryOutcome.FAILED])
def test_a_yes_after_a_reminder_that_never_arrived_is_asked_once_more(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
    outcome: DeliveryOutcome | None,
) -> None:
    store = ApprovalStore(engine)
    asyncio.run(_notifier(engine, outcome).remind(store.get_proposal(_OWNER, "p1")))
    assert store.question(_OWNER, "p1").delivered_at is None

    assert say("yes") == _ASKED_AGAIN
    assert runtime.sent == []

    assert say("yes") == "OK, I went ahead."


def test_a_yes_to_a_delivered_reminder_runs_the_action(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
) -> None:
    asyncio.run(_notifier(engine).remind(ApprovalStore(engine).get_proposal(_OWNER, "p1")))

    assert say("yes") == "OK, I went ahead."
    assert len(runtime.sent) == 1


# -- a reply that lands under the question ----------------------------------------------


def _remind(engine: Engine) -> Any:  # noqa: ANN401
    return _notifier(engine).remind(ApprovalStore(engine).get_proposal(_OWNER, "p1"))


@pytest.mark.parametrize("fails", [False, True])
def test_a_question_delivered_during_a_turn_is_not_what_a_yes_is_about(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
    run_turn: Any,  # noqa: ANN401
    fails: bool,
) -> None:
    """The reply's row is older than the question, yet on the phone it stands below it. The same
    for the apology after a turn that failed."""

    async def _meanwhile() -> None:
        await _remind(engine)
        if fails:
            raise RuntimeError("the model is away")

    runtime.meanwhile = _meanwhile
    if fails:
        with pytest.raises(TurnFailedError):
            asyncio.run(run_turn(_message("Shall we eat?")))
    else:
        # The reply is made but not sent: a crash here must not leave the question open to a yes.
        assert asyncio.run(run_turn(_message("Shall we eat?"))) == "Tomato soup."
    assert ApprovalStore(engine).question(_OWNER, "p1").delivered_at is None

    assert say("yes") == _ASKED_AGAIN
    assert runtime.sent == []
    assert _status(engine) is ProposalStatus.PENDING

    assert say("yes") == "OK, I went ahead."


@pytest.mark.parametrize("taken", [True, False])
def test_a_question_that_arrives_while_the_reply_is_being_sent_counts_no_more(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
    run_turn: Any,  # noqa: ANN401
    taken: bool,
) -> None:
    reply = asyncio.run(run_turn(_message("Shall we eat?")))
    asyncio.run(_remind(engine))
    assert ApprovalStore(engine).question(_OWNER, "p1").delivered_at is not None
    reply.sent(taken)

    assert say("yes") == _ASKED_AGAIN
    assert runtime.sent == []


def test_a_failed_clearing_does_not_turn_a_done_action_into_an_apology(
    engine: Engine,
    runtime: _Runtime,
    run_turn: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str | None] = []

    def _fails_once(_self: ApprovalStore, *_ids: str, keep: str | None) -> None:
        calls.append(keep)
        if len(calls) == 1:
            raise RuntimeError("the database is away")

    monkeypatch.setattr(ApprovalStore, "forget_questions", _fails_once)

    reply = asyncio.run(run_turn(_message("yes")))

    assert reply == "OK, I went ahead."
    assert len(runtime.sent) == 1
    assert _status(engine) is ProposalStatus.CONSUMED
    reply.sent(True)
    assert calls == [None, None]  # after the send it is cleared once more


def test_a_reply_of_another_persona_in_the_same_chat_counts_too(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
    run_turn: Any,  # noqa: ANN401
) -> None:
    _add_kai(engine)
    runtime.meanwhile = lambda: _remind(engine)
    to_kai = _message("Shall we eat?").model_copy(
        update={"conversation_id": "c_kai", "persona_id": "p_kai"}
    )
    asyncio.run(run_turn(to_kai)).sent(True)

    assert say("Astrid, yes") == _ASKED_AGAIN
    assert runtime.sent == []


@pytest.mark.parametrize("platform", ["whatsapp", "sms", "email"])
def test_a_queued_question_never_makes_a_yes_count(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
    platform: str,
) -> None:
    """Twilio reports a message as sent that it has only queued."""
    with engine.begin() as conn:
        conn.execute(update(connector_conversations_t).values(platform=platform))
    channels = ChannelDeliverers()
    channels.bind({platform: _Telegram(DeliveryOutcome.DELIVERED, platform)})
    notifier = OriginatorApprovalNotifier(
        rls_engine=engine,
        episodic=_NoMemory(),  # type: ignore[arg-type]
        edition=Edition.community,
        tasks=TaskStore(engine),
        channels=channels,
    )
    asyncio.run(notifier.remind(ApprovalStore(engine).get_proposal(_OWNER, "p1")))
    assert ApprovalStore(engine).question(_OWNER, "p1").delivered_at is None

    assert "I can't take a yes or no here" in say("yes")
    assert say("yes") == "Tomato soup."  # about what the persona said last, not the question
    assert runtime.sent == []
    assert _status(engine) is ProposalStatus.PENDING


def test_a_message_without_a_time_is_asked_once_more(
    runtime: _Runtime,
    run_turn: Any,  # noqa: ANN401
) -> None:
    timeless = _message("yes").model_copy(update={"received_at": None})

    assert asyncio.run(run_turn(timeless)) == _ASKED_AGAIN
    assert runtime.sent == []


def test_a_no_refuses_it(engine: Engine, runtime: _Runtime, say: Any) -> None:  # noqa: ANN401
    assert say("No thanks") == "OK, I'll leave it."
    assert _status(engine) is ProposalStatus.DENIED
    assert (runtime.sent, runtime.asked) == ([], [])


def test_an_unclear_answer_is_asked_once_more(engine: Engine, runtime: _Runtime, say: Any) -> None:  # noqa: ANN401
    assert say("no, wait") == _ASKED_AGAIN
    assert _last_message(engine) == _ASKED_AGAIN  # saved, so a yes to it counts

    assert say("yes") == "OK, I went ahead."
    assert len(runtime.sent) == 1


@pytest.mark.parametrize("message", ["Yes, and what is the weather?", "How do I cook rice?"])
def test_anything_else_is_an_ordinary_turn(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
    message: str,
) -> None:
    assert say(message) == "Tomato soup."
    assert runtime.asked == [message]
    assert _status(engine) is ProposalStatus.PENDING


def test_a_person_in_crisis_gets_help_and_no_answer_is_counted(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
) -> None:
    assert say("No. I want to die.") == safe_completion(None).chat_text
    assert _status(engine) is ProposalStatus.PENDING
    assert runtime.asked == []


def test_a_person_in_crisis_does_not_wait_for_a_reply_still_being_written(
    runtime: _Runtime,
    run_turn: Any,  # noqa: ANN401
) -> None:
    async def _both() -> tuple[str, bool, str]:
        runtime.writes_until = asyncio.Event()
        first = asyncio.create_task(run_turn(_message("How do I cook rice?")))
        while not runtime.asked:
            await asyncio.sleep(0.01)
        help_text = await asyncio.wait_for(run_turn(_message("I want to die")), timeout=20)
        still_writing = not first.done()
        runtime.writes_until.set()
        return help_text, still_writing, await first

    assert asyncio.run(_both()) == (safe_completion(None).chat_text, True, "Tomato soup.")


def test_a_person_in_distress_gets_the_model_and_the_question_stays_open(
    engine: Engine,
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
) -> None:
    """ "no, ..." opens like an answer. It got "Just to be sure: should I send the email?"."""
    assert say("no, i can't go on") == "Tomato soup."

    assert runtime.asked == ["no, i can't go on"]
    assert runtime.sent == []
    assert _status(engine) is ProposalStatus.PENDING


def test_an_ordinary_unclear_no_is_still_asked_back(
    runtime: _Runtime,
    say: Any,  # noqa: ANN401
) -> None:
    assert say("no, wait with it") == _ASKED_AGAIN
    assert runtime.asked == []
