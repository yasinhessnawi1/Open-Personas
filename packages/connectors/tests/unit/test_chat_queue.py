"""Each chat has its own queue (R9-412).

The queue in front of a flow that only notes what reaches it. How the three receive loops use
it is in ``test_chats_side_by_side.py`` (through the service's own wiring) and in the tests of
each loop.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from loguru import logger as _loguru
from persona_connectors.domain.chat_queue import MAX_RUNNING, MAX_WAITING, ChatQueue
from persona_connectors.domain.system_replies import QUEUE_FULL_MESSAGE, RESTARTED_MESSAGE

if TYPE_CHECKING:
    from collections.abc import Iterator

_Message = tuple[str, str]  # the chat (empty: nobody answers it) and the text


class _Flow:
    """Notes what it handles. A text in ``holds`` is not finished before its event is set."""

    def __init__(self, *held: str) -> None:
        self.holds = {text: asyncio.Event() for text in held}
        self.faults: dict[str, BaseException] = {}
        self.started: list[str] = []
        self.finished: list[str] = []
        self.told: list[tuple[str, str]] = []

    def chat_of(self, message: _Message) -> str | None:
        if message[1] == "unreadable":
            raise ValueError("my private words")
        return message[0] or None

    async def handle(self, message: _Message) -> None:
        text = message[1]
        self.started.append(text)
        if text in self.faults:
            raise self.faults[text]
        if text in self.holds:
            await self.holds[text].wait()
        self.finished.append(text)

    async def tell(self, message: _Message, text: str) -> None:
        self.told.append((message[0], text))


async def _settle() -> None:
    """Let everything run that does not wait for something."""
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.fixture
def warnings_logged() -> Iterator[list[str]]:
    lines: list[str] = []
    sink_id = _loguru.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        yield lines
    finally:
        _loguru.remove(sink_id)


@pytest.mark.asyncio
async def test_a_long_answer_in_one_chat_holds_up_no_other_chat() -> None:
    flow = _Flow("long")
    queue = ChatQueue(flow, platform="test")

    queue.put(("ada", "long"))
    queue.put(("bob", "quick"))
    await _settle()

    assert flow.finished == ["quick"]
    flow.holds["long"].set()
    await queue.join()
    assert flow.finished == ["quick", "long"]


@pytest.mark.asyncio
async def test_the_messages_of_one_chat_are_handled_one_after_the_other() -> None:
    """The next one starts only when the one before it is finished, not merely started."""
    flow = _Flow("one", "two")
    queue = ChatQueue(flow, platform="test")
    for text in ("one", "two", "three"):
        queue.put(("ada", text))

    await _settle()
    assert flow.started == ["one"]
    flow.holds["one"].set()
    await _settle()
    assert flow.started == ["one", "two"]
    flow.holds["two"].set()
    await queue.join()

    assert flow.finished == ["one", "two", "three"]


@pytest.mark.asyncio
async def test_only_so_many_messages_are_handled_at_the_same_time() -> None:
    """The next chat gets the first free place, and in the end everybody is answered."""
    texts = [f"message {number}" for number in range(MAX_RUNNING + 2)]
    flow = _Flow(*texts)
    queue = ChatQueue(flow, platform="test")
    for text in texts:
        queue.put((f"chat of {text}", text))

    await _settle()
    assert flow.started == texts[:MAX_RUNNING]
    flow.holds[texts[3]].set()
    await _settle()
    assert flow.started == texts[: MAX_RUNNING + 1]

    for held in flow.holds.values():
        held.set()
    await queue.join()
    assert sorted(flow.finished) == sorted(texts)


@pytest.mark.asyncio
async def test_a_full_queue_takes_no_more_and_the_person_is_told_once(
    warnings_logged: list[str],
) -> None:
    """Other chats go on, and the same chat is served again as soon as there is room."""
    texts = [f"message {number}" for number in range(MAX_WAITING + 1)]
    flow = _Flow(texts[0], "next round")
    queue = ChatQueue(flow, platform="test")
    for text in texts:
        assert queue.put(("ada", text)) is not None

    assert queue.put(("ada", "one too many"), ref="m-21") is None
    assert queue.put(("ada", "two too many"), ref="m-22") is None
    assert queue.put(("bob", "hello")) is not None
    await _settle()

    assert flow.finished == ["hello"]
    assert flow.told == [("ada", QUEUE_FULL_MESSAGE)]
    assert len(warnings_logged) == 1, warnings_logged
    assert "platform=test message=m-21" in warnings_logged[0]
    assert "too many" not in warnings_logged[0]

    flow.holds[texts[0]].set()
    await queue.join()
    assert flow.finished == ["hello", *texts]

    for text in ("next round", *texts[1:]):
        assert queue.put(("ada", text)) is not None
    assert queue.put(("ada", "one too many")) is None
    await _settle()
    assert flow.told == [("ada", QUEUE_FULL_MESSAGE)] * 2
    flow.holds["next round"].set()
    await queue.join()


@pytest.mark.parametrize("fault", [RuntimeError("my private words"), asyncio.CancelledError()])
@pytest.mark.asyncio
async def test_a_message_that_goes_wrong_does_not_block_its_chat(fault: BaseException) -> None:
    flow = _Flow()
    flow.faults["one"] = fault
    queue = ChatQueue(flow, platform="test")

    queue.put(("ada", "one"))
    queue.put(("ada", "two"))
    await queue.join()

    assert flow.finished == ["two"]


@pytest.mark.asyncio
async def test_a_message_that_cannot_be_read_is_logged_and_the_next_one_goes_on(
    warnings_logged: list[str],
) -> None:
    flow = _Flow()
    queue = ChatQueue(flow, platform="test")

    assert queue.put(("ada", "unreadable"), ref="m-1") is None
    queue.put(("ada", "two"))
    await queue.join()

    assert flow.finished == ["two"]
    assert len(warnings_logged) == 1, warnings_logged
    assert "message=m-1 error=ValueError" in warnings_logged[0]
    assert "my private words" not in warnings_logged[0]


@pytest.mark.asyncio
async def test_a_message_that_nobody_answers_takes_no_place_in_the_queue() -> None:
    """The bot's own parts of a long answer come back to it on Discord and Slack, while that
    answer is still being sent. They must not use up the places of the person."""
    flow = _Flow("long")
    queue = ChatQueue(flow, platform="test")
    queue.put(("ada", "long"))
    for _ in range(MAX_WAITING + 1):
        assert queue.put(("", "own message")) is None

    assert queue.put(("ada", "next")) is not None
    await _settle()

    assert flow.told == []
    assert flow.finished == ["own message"] * (MAX_WAITING + 1)  # the flow logs why it ignores it
    flow.holds["long"].set()
    await queue.join()
    assert flow.finished[-2:] == ["long", "next"]


@pytest.mark.asyncio
async def test_a_stop_lets_a_running_answer_finish_and_starts_nothing_new() -> None:
    flow = _Flow("running")
    queue = ChatQueue(flow, platform="test", grace_seconds=30)

    async def read() -> None:
        queue.put(("ada", "running"))
        queue.put(("ada", "waiting"))
        await asyncio.Event().wait()

    serving = asyncio.create_task(queue.serve(read))
    await _settle()
    serving.cancel()
    await _settle()
    assert not serving.done()
    flow.holds["running"].set()
    with pytest.raises(asyncio.CancelledError):
        await serving

    assert flow.finished == ["running"]
    assert flow.started == ["running"]
    assert flow.told == [("ada", RESTARTED_MESSAGE)]  # for the one that was waiting


@pytest.mark.asyncio
async def test_what_a_stop_leaves_unfinished_is_asked_for_once_in_each_chat(
    warnings_logged: list[str],
) -> None:
    flow = _Flow("a1", "b1")
    queue = ChatQueue(flow, platform="test", grace_seconds=0)

    async def read() -> None:
        queue.put(("ada", "a1"))
        queue.put(("ada", "a2"))
        queue.put(("bob", "b1"))
        queue.put(("eve", "quick"))
        await asyncio.Event().wait()

    serving = asyncio.create_task(queue.serve(read))
    await _settle()
    serving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serving

    assert flow.finished == ["quick"]
    assert flow.told == [("ada", RESTARTED_MESSAGE), ("bob", RESTARTED_MESSAGE)]
    assert len(warnings_logged) == 1, warnings_logged


@pytest.mark.asyncio
async def test_a_loop_that_fails_leaves_the_messages_it_took_at_work() -> None:
    """Its supervisor starts the loop again. Nobody is asked to send anything a second time."""
    flow = _Flow("long")
    queue = ChatQueue(flow, platform="test", grace_seconds=0)

    async def read() -> None:
        queue.put(("ada", "long"))
        await _settle()
        raise RuntimeError("the socket could not be opened")

    with pytest.raises(RuntimeError):
        await queue.serve(read)
    flow.holds["long"].set()
    await queue.join()

    assert flow.finished == ["long"]
    assert flow.told == []
