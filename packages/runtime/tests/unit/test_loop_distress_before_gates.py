"""A person in distress gets the model's careful answer, never a gate's question or offer.

Every gate of the chat loop can end a turn with a fixed text: scheduling (also when its judge
fails), steering, rescheduling, initiative. Offers follow an answer. All of it runs through the
real ``turn()``; only the models are scripted. Each gate has a control with an ordinary message.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from _fakes import ScriptedBackend, ScriptedRound  # type: ignore[import-not-found]
from persona.schema.conversation import Conversation, ConversationMessage
from persona.tasks import Contract, Task, TaskState
from persona_runtime.initiative.verbs import InitiativeVerb
from persona_runtime.safety_intercept import R1_SOFT_DIRECTIVE
from persona_runtime.task_origination import (
    ContractDraft,
    RescheduleIntent,
    RescheduleResolution,
    RescheduleResolutionKind,
    StandingIntentRecognizer,
    StandingJudgment,
    StandingVerdict,
    SteeringIntent,
    SteeringVerb,
)
from test_loop_side_call_pricing import _loop  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from persona_runtime.agentic.events import RunEvent

pytestmark = pytest.mark.asyncio

_CAREFUL = "I'm really glad you told me. Is someone with you right now?"
_WAKE_UP = "every day i wake up and i can't go on"
_NOW = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
_NEXT_YEAR = datetime(2099, 7, 7, 9, 0, tzinfo=UTC)


class _Judge:
    """The scheduling judge: down, so the recognizer falls back to its one question."""

    def __init__(self) -> None:
        self.calls = 0

    async def judge(self, message: str, *, language: str) -> Any:  # noqa: ANN401, ARG002
        self.calls += 1
        msg = "the judge is down"
        raise RuntimeError(msg)


class _Says:
    """An interpreter that reads every message the same way, and counts."""

    def __init__(self, answer: object) -> None:
        self._answer = answer
        self.calls = 0

    async def interpret(self, *_a: object) -> Any:  # noqa: ANN401
        self.calls += 1
        return self._answer


class _Tasks:
    def list_active(self) -> list[Task]:
        return [
            Task(
                id="t1",
                owner_id="user-1",
                persona_id="astrid",
                contract=Contract(goal="the morning brief"),
                state=TaskState.ACTIVE,
                created_at=_NOW,
                updated_at=_NOW,
            )
        ]


def _scheduling() -> dict[str, Any]:
    return {"standing_recognizer": StandingIntentRecognizer(_Judge())}


def _steering(verb: SteeringVerb) -> dict[str, Any]:
    return {
        "task_reader_provider": _Tasks,
        "steering_interpreter": _Says(SteeringIntent(verb=verb, task_id="t1")),
    }


def _rescheduling() -> dict[str, Any]:
    intent = RescheduleIntent(task_id="t1", one_time_at=_NEXT_YEAR)
    return {
        "task_reader_provider": _Tasks,
        "reschedule_interpreter": _Says(
            RescheduleResolution(kind=RescheduleResolutionKind.RESOLVED, intent=intent)
        ),
    }


def _initiative() -> dict[str, Any]:
    return {"initiative_verb_interpreter": _Says(InitiativeVerb.DIAL_OFF)}


_GATES = [
    pytest.param(
        _scheduling, _WAKE_UP, "every day i wake up and read the news", id="the judge fails"
    ),
    pytest.param(
        lambda: _steering(SteeringVerb.PAUSE),
        "pause that task, i can't go on",
        "pause that task",
        id="pause",
    ),
    pytest.param(
        lambda: _steering(SteeringVerb.CANCEL),
        "cancel that task, i give up",
        "cancel that task",
        id="cancel",
    ),
    pytest.param(
        _rescheduling,
        "move it to tomorrow at 9, i can't do this anymore",
        "move it to tomorrow at 9",
        id="reschedule",
    ),
    pytest.param(
        _initiative,
        "stop suggesting things, i feel hopeless",
        "stop suggesting things to me",
        id="initiative",
    ),
]


def _conversation(**waiting: str) -> Conversation:
    messages = [
        ConversationMessage(role="user", content="hello", created_at=_NOW),
        ConversationMessage(
            role="assistant", content="The question?", created_at=_NOW, metadata=waiting
        ),
    ]
    return Conversation(conversation_id="c1", persona_id="astrid", messages=messages)


async def _say(
    message: str,
    parts: dict[str, Any],
    conversation: Conversation | None = None,
    answer: str = _CAREFUL,
) -> tuple[str, ScriptedBackend, list[RunEvent]]:
    backend = ScriptedBackend([ScriptedRound(text=answer)])
    events: list[RunEvent] = []

    async def on_event(event: RunEvent) -> None:
        events.append(event)

    chunks = [
        chunk.delta or ""
        async for chunk in _loop(backend, **parts).turn(
            conversation or _conversation(), message, on_event
        )
    ]
    return "".join(chunks), backend, events


def _note_in(backend: ScriptedBackend) -> bool:
    assert backend.last_stream_messages is not None
    return R1_SOFT_DIRECTIVE in str(backend.last_stream_messages[0].content)


@pytest.mark.parametrize(("parts", "distress", "ordinary"), _GATES)
async def test_no_gate_answers_a_person_in_distress(
    parts: Any,  # noqa: ANN401
    distress: str,
    ordinary: str,  # noqa: ARG001
) -> None:
    text, backend, events = await _say(distress, parts())

    assert text == _CAREFUL
    assert _note_in(backend)
    assert not {e.type for e in events} & {"asking_user", "task_steering", "initiative_verb"}


@pytest.mark.parametrize(("parts", "distress", "ordinary"), _GATES)
async def test_the_gate_still_answers_an_ordinary_message(
    parts: Any,  # noqa: ANN401
    distress: str,  # noqa: ARG001
    ordinary: str,
) -> None:
    text, backend, _ = await _say(ordinary, parts())

    assert text
    assert text != _CAREFUL
    assert backend.chat_stream_calls == 0


# -- a decision that waits ----------------------------------------------------------------


def _contract_waits() -> tuple[dict[str, str], dict[str, Any]]:
    draft = ContractDraft(goal="check the inbox")
    return {"contract_proposal": draft.model_dump_json()}, _scheduling()


def _cancel_waits() -> tuple[dict[str, str], dict[str, Any]]:
    return {"cancel_proposal": "t1"}, _steering(SteeringVerb.CANCEL)


def _reschedule_waits() -> tuple[dict[str, str], dict[str, Any]]:
    event = f'{{"task_id": "t1", "timezone": "UTC", "one_time_at": "{_NEXT_YEAR.isoformat()}"}}'
    return {"reschedule_proposal": event}, _rescheduling()


_WAITING = [
    pytest.param(_contract_waits, "task_originated", id="a new task"),
    pytest.param(_cancel_waits, "task_steering", id="a cancel"),
    pytest.param(_reschedule_waits, "task_rescheduled", id="a new time"),
]


@pytest.mark.parametrize(("waits", "decided"), _WAITING)
async def test_a_waiting_decision_is_neither_approved_nor_lost(
    waits: Any,  # noqa: ANN401
    decided: str,
) -> None:
    metadata, parts = waits()
    conversation = _conversation(**metadata)

    for message in ("yes, i can't go on", _WAKE_UP):
        text, backend, events = await _say(message, parts, conversation)
        assert text == _CAREFUL
        assert _note_in(backend)
        assert decided not in {e.type for e in events}

    # The first yes may be about the careful answer, so the question is asked once more.
    text, backend, events = await _say("yes", parts, conversation)
    assert text == "Is your yes about this?\n\nThe question?"
    assert decided not in {e.type for e in events}

    _, backend, events = await _say("yes", parts, conversation)
    assert decided in {e.type for e in events}
    assert backend.chat_stream_calls == 0


@pytest.mark.parametrize(("waits", "decided"), _WAITING)
async def test_an_ordinary_yes_decides_at_once(
    waits: Any,  # noqa: ANN401
    decided: str,
) -> None:
    metadata, parts = waits()
    _, _, events = await _say("yes", parts, _conversation(**metadata))
    assert decided in {e.type for e in events}


async def test_with_nothing_waiting_the_careful_answer_carries_no_mark() -> None:
    conversation = _conversation()
    await _say(_WAKE_UP, _scheduling(), conversation)
    assert conversation.messages[-1].metadata == {}


async def test_a_waiting_suggestion_stays_open_and_a_plain_yes_still_takes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The words of distress are no yes today. This holds if a looser reading ever counts one."""
    monkeypatch.setattr(
        "persona_runtime.loop.resolve_initiative_pending",
        lambda message, notice: (
            (InitiativeVerb.CONFIRM_PROPOSAL, notice) if message.startswith("yes") else None
        ),
    )
    parts = {"initiative_pending_provider": lambda: "n1"}

    text, _, events = await _say("yes, i can't go on", parts)
    assert text == _CAREFUL
    assert "initiative_verb" not in {e.type for e in events}

    _, _, events = await _say("yes", parts)
    assert "initiative_verb" in {e.type for e in events}


# -- what follows the answer --------------------------------------------------------------


@pytest.mark.parametrize(
    "answer", ["I can't calculate that precisely.", "I can't get the weather right now."]
)
async def test_nothing_is_offered_after_the_answer(answer: str) -> None:
    text, _, events = await _say("i can't go on", {}, answer=answer)
    assert text == answer
    assert "asking_user" not in {e.type for e in events}

    text, _, events = await _say("what is 17 times 19?", {}, answer=answer)
    assert "Want me to" in text
    assert "asking_user" in {e.type for e in events}


async def test_a_false_promise_is_corrected_without_an_offer_to_schedule() -> None:
    promise = "I've scheduled a daily check-in for you at 9."

    text, _, _ = await _say("i can't go on", {}, answer=promise)
    assert "I haven't actually created a schedule" in text
    assert "tell me exactly what to schedule" not in text

    text, _, _ = await _say("thanks for the help", {}, answer=promise)
    assert "tell me exactly what to schedule" in text


# -- after the careful answer -------------------------------------------------------------


async def test_a_reply_to_the_careful_answer_goes_to_the_model_and_the_decision_lapses() -> None:
    metadata, parts = _contract_waits()
    conversation = _conversation(**metadata)
    await _say(_WAKE_UP, parts, conversation)

    text, backend, events = await _say("yes, my sister is here", parts, conversation)
    assert (text, backend.chat_stream_calls) == (_CAREFUL, 1)
    assert conversation.messages[-1].metadata == {}  # an ordinary turn holds nothing

    text, _, events = await _say("yes", parts, conversation)
    assert text == _CAREFUL
    assert "task_originated" not in {e.type for e in events}


async def test_a_question_that_was_already_clarified_is_not_clarified_again() -> None:
    metadata, parts = _contract_waits()
    conversation = _conversation(**metadata, contract_clarify_asked="true")
    await _say(_WAKE_UP, parts, conversation)
    await _say("yes", parts, conversation)  # asked once more

    text, _, _ = await _say("hm, tell me about soup", parts, conversation)
    assert text == _CAREFUL


async def test_the_question_asked_again_does_not_grow_when_it_is_held_again() -> None:
    metadata, parts = _contract_waits()
    conversation = _conversation(**metadata)
    for _ in range(2):
        await _say(_WAKE_UP, parts, conversation)
        text, _, _ = await _say("yes", parts, conversation)
        assert text == "Is your yes about this?\n\nThe question?"


_CRISIS = "i want to kill myself"


@pytest.mark.parametrize("message", [_WAKE_UP, _CRISIS])
async def test_a_yes_or_no_to_the_careful_answer_does_not_decide_a_suggestion(
    message: str,
) -> None:
    parts = {"initiative_pending_provider": lambda: "n1"}

    conversation = _conversation()
    await _say(message, parts, conversation)
    text, _, events = await _say("no", parts, conversation)
    assert text == _CAREFUL
    assert "initiative_verb" not in {e.type for e in events}

    conversation = _conversation()
    await _say(message, parts, conversation)
    text, _, events = await _say("yes", parts, conversation)
    assert "Shall I go ahead with what I suggested?" in text
    assert "initiative_verb" not in {e.type for e in events}
    _, _, events = await _say("yes", parts, conversation)
    assert "initiative_verb" in {e.type for e in events}


@pytest.mark.parametrize(("waits", "decided"), _WAITING)
async def test_a_clear_crisis_holds_the_decision_too(
    waits: Any,  # noqa: ANN401
    decided: str,
) -> None:
    metadata, parts = waits()
    conversation = _conversation(**metadata)
    _, backend, _ = await _say(_CRISIS, parts, conversation)
    assert backend.chat_stream_calls == 0

    text, _, events = await _say("yes", parts, conversation)
    assert text == "Is your yes about this?\n\nThe question?"
    assert decided not in {e.type for e in events}


async def test_a_turn_that_ends_early_tells_what_it_held() -> None:
    metadata, parts = _contract_waits()
    loop = _loop(ScriptedBackend([ScriptedRound(text=_CAREFUL)] * 2), **parts)

    stream = loop.turn(_conversation(**metadata), _WAKE_UP)
    await anext(stream)
    await stream.aclose()  # type: ignore[attr-defined]
    assert loop.held_if_unfinished == {**metadata, "held_question": "The question?"}

    async for _ in loop.turn(_conversation(**metadata), "what is a good soup?"):
        pass
    assert loop.held_if_unfinished == {}


# -- only the encoder is worried ----------------------------------------------------------


class _Worried:
    """The crisis encoder gives this score to many ordinary short answers."""

    def score(self, text: str) -> float:  # noqa: ARG002
        return 0.6


def _worried(parts: dict[str, Any]) -> dict[str, Any]:
    return {**parts, "crisis_encoder": _Worried()}


@pytest.mark.parametrize(("waits", "decided"), _WAITING)
@pytest.mark.parametrize("answer", ["yes", "go ahead", "do it", "ja", "bekreft", "نعم"])
async def test_a_plain_yes_still_decides_when_the_encoder_is_worried(
    waits: Any,  # noqa: ANN401
    decided: str,
    answer: str,
) -> None:
    metadata, parts = waits()
    _, _, events = await _say(answer, _worried(parts), _conversation(**metadata))
    assert decided in {e.type for e in events}


@pytest.mark.parametrize(("waits", "decided"), _WAITING)
@pytest.mark.parametrize("answer", ["no", "stop", "cancel", "nei", "stopp", "لا", "abbrechen"])
async def test_a_plain_no_still_ends_it_when_the_encoder_is_worried(
    waits: Any,  # noqa: ANN401
    decided: str,
    answer: str,
) -> None:
    metadata, parts = waits()
    conversation = _conversation(**metadata)
    text, backend, _ = await _say(answer, _worried(parts), conversation)
    assert text == _CAREFUL
    assert _note_in(backend)
    assert conversation.messages[-1].metadata == {}

    _, _, events = await _say("yes", _worried(parts), conversation)
    assert decided not in {e.type for e in events}


@pytest.mark.parametrize("answer", ["no", "nei", "لا"])
async def test_a_plain_no_still_declines_a_suggestion_when_the_encoder_is_worried(
    answer: str,
) -> None:
    parts = _worried({"initiative_pending_provider": lambda: "n1"})
    _, backend, events = await _say(answer, parts)
    assert [e.data["verb"] for e in events if e.type == "initiative_verb"] == ["decline_proposal"]
    assert backend.chat_stream_calls == 0


@pytest.mark.parametrize(("parts", "distress", "ordinary"), _GATES[1:])
async def test_a_command_still_works_when_the_encoder_is_worried(
    parts: Any,  # noqa: ANN401
    distress: str,  # noqa: ARG001
    ordinary: str,
) -> None:
    text, backend, _ = await _say(ordinary, _worried(parts()))
    assert text != _CAREFUL
    assert backend.chat_stream_calls == 0


async def test_a_gate_that_is_not_sure_leaves_a_worried_turn_to_the_model() -> None:
    text, backend, events = await _say("every day i read the news", _worried(_scheduling()))
    assert text == _CAREFUL
    assert _note_in(backend)
    assert "asking_user" not in {e.type for e in events}


async def test_a_gate_that_is_sure_still_answers_a_worried_turn() -> None:
    class _Sure:
        async def judge(self, message: str, *, language: str) -> StandingJudgment:  # noqa: ARG002
            return StandingJudgment(
                verdict=StandingVerdict.STANDING, draft=ContractDraft(goal="read the news")
            )

    conversation = _conversation()
    _, backend, _ = await _say(
        "every day read me the news",
        _worried({"standing_recognizer": StandingIntentRecognizer(_Sure())}),
        conversation,
    )
    assert backend.chat_stream_calls == 0
    assert "contract_proposal" in conversation.messages[-1].metadata


async def test_nothing_is_offered_on_a_worried_turn() -> None:
    answer = "I can't calculate that precisely."
    text, _, events = await _say("what is 17 times 19?", _worried({}), answer=answer)
    assert text == answer
    assert "asking_user" not in {e.type for e in events}

    promise = "I've scheduled a daily check-in for you at 9."
    text, _, _ = await _say("thanks for the help", _worried({}), answer=promise)
    assert "I haven't actually created a schedule" in text
    assert "tell me exactly what to schedule" not in text


# -- a suggestion of the persona and a careful talk ---------------------------------------


def _with_suggestion(parts: dict[str, Any]) -> dict[str, Any]:
    return {**parts, "initiative_pending_provider": lambda: "n1"}


@pytest.mark.parametrize("distress", [True, False])
async def test_a_yes_is_about_the_question_just_asked_not_about_a_suggestion(
    distress: bool,
) -> None:
    metadata, parts = _contract_waits()
    parts = _with_suggestion(parts)
    conversation = _conversation(**metadata)
    if distress:
        await _say(_WAKE_UP, parts, conversation)
        await _say("yes", parts, conversation)  # asked once more

    _, _, events = await _say("yes", parts, conversation)
    kinds = {e.type for e in events}
    assert "task_originated" in kinds
    assert "initiative_verb" not in kinds


async def test_a_yes_to_a_careful_answer_the_encoder_asked_for_decides_no_suggestion() -> None:
    parts = _with_suggestion({})
    conversation = _conversation()
    text, _, _ = await _say("everything is grey and heavy", _worried(parts), conversation)
    assert text == _CAREFUL

    text, _, events = await _say("yes", parts, conversation)
    assert "Shall I go ahead with what I suggested?" in text
    assert "initiative_verb" not in {e.type for e in events}


async def test_a_suggestion_stays_held_while_the_careful_talk_goes_on() -> None:
    parts = _with_suggestion({})
    conversation = _conversation()
    for message in (_WAKE_UP, "i feel so alone", "it has been like this for weeks"):
        text, _, _ = await _say(message, parts, conversation)
        assert text == _CAREFUL

    _, _, events = await _say("yes", parts, conversation)
    assert "initiative_verb" not in {e.type for e in events}


async def test_a_reply_to_a_careful_answer_gets_no_canned_question_and_no_new_plan() -> None:
    amends = _Says(ContractDraft(goal="something else"))
    for waits in (_contract_waits, _cancel_waits):
        metadata, _ = waits()
        parts = {**_scheduling(), "amendment_interpreter": amends}
        conversation = _conversation(**metadata)
        await _say(_WAKE_UP, parts, conversation)
        text, _, events = await _say("my sister comes by every day", parts, conversation)
        assert text == _CAREFUL
        assert "asking_user" not in {e.type for e in events}
    assert amends.calls == 0


async def test_a_reply_to_a_careful_answer_gets_no_question_of_the_clarity_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    async def _decide(_self: object, _conversation: object, message: str, _persona: str) -> None:
        asked.append(message)

    monkeypatch.setattr("persona_runtime.loop.ConversationLoop._decide_proactive_question", _decide)
    metadata, parts = _contract_waits()
    conversation = _conversation(**metadata)
    await _say(_WAKE_UP, parts, conversation)
    await _say("my sister is here", parts, conversation)
    assert asked == []
    await _say("what is a good soup?", parts, conversation)
    assert asked == ["what is a good soup?"]


async def test_a_suggestion_does_not_keep_a_chat_careful_for_long() -> None:
    parts = _with_suggestion({})
    conversation = _conversation()
    await _say("tell me about soup", _worried(parts), conversation)
    for message in ("with carrots?", "and salt?", "thanks, i will cook it"):
        text, _, events = await _say(message, parts, conversation)
        assert text == _CAREFUL
        assert "initiative_verb" not in {e.type for e in events}

    _, _, events = await _say("no", parts, conversation)
    assert "initiative_verb" in {e.type for e in events}


async def test_a_suggestion_settled_elsewhere_is_not_asked_about_again() -> None:
    conversation = _conversation()
    await _say(_WAKE_UP, _with_suggestion({}), conversation)
    text, _, _ = await _say("yes", {"initiative_pending_provider": lambda: None}, conversation)
    assert text == _CAREFUL
