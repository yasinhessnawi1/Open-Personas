"""run_long_poll — the dev inbound transport (Spec C2 T7, D-C2-1).

Offline: a fake client serves canned batches; the loop must advance the offset
(ack), put every update into the queue of its chat, and stop on should_continue.

R9-065 additions: a failing ``get_updates`` must be caught + logged (WARNING) and
the loop must continue (never propagate, never kill the service); a normal
shutdown (``asyncio.CancelledError``) must still propagate untouched.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from loguru import logger as _loguru_logger
from persona_connectors.domain.chat_queue import ChatQueue
from persona_connectors.domain.system_replies import RESTARTED_MESSAGE
from persona_connectors.errors import TelegramApiError
from persona_connectors.telegram import longpoll
from persona_connectors.telegram.longpoll import run_long_poll

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator


class _Flow:
    """The inbound flow as a queue sees it: every update is answered in the chat it names."""

    def __init__(self, handle: Callable[[dict[str, object]], Awaitable[None]]) -> None:
        self._handle = handle
        self.told: list[tuple[str, str]] = []

    def chat_of(self, update: dict[str, object]) -> str:
        return str(update.get("chat", "one chat"))

    async def handle(self, update: dict[str, object]) -> None:
        await self._handle(update)

    async def tell(self, update: dict[str, object], text: str) -> None:
        self.told.append((self.chat_of(update), text))


def _queue(
    handle: Callable[[dict[str, object]], Awaitable[None]],
) -> ChatQueue[dict[str, object]]:
    return ChatQueue(_Flow(handle), platform="telegram", grace_seconds=0)


@pytest.fixture
def loguru_warning_capture() -> Iterator[list[str]]:
    """Loguru sink capturing WARNING+ lines — ``persona.logging`` wraps loguru, so
    stdlib ``caplog`` sees nothing (the established repo idiom, e.g.
    ``test_api_app_factory.py``'s ``loguru_info_capture``)."""
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


class _FakeClient:
    """Serves a fixed sequence of getUpdates batches, recording the offsets it saw."""

    def __init__(self, batches: list[list[dict[str, object]]]) -> None:
        self._batches = batches
        self.offsets_seen: list[int | None] = []
        self._i = 0

    async def get_updates(
        self,
        *,
        offset: int | None,
        timeout: int,  # noqa: ARG002 — matches the client signature (the loop passes it)
        allowed_updates: list[str],  # noqa: ARG002 — matches the client signature
    ) -> list[dict[str, object]]:
        self.offsets_seen.append(offset)
        if self._i >= len(self._batches):
            return []
        batch = self._batches[self._i]
        self._i += 1
        return batch


@pytest.mark.asyncio
async def test_dispatches_updates_and_advances_offset() -> None:
    """Each update reaches the flow; offset advances to last_update_id + 1 (ack)."""
    client = _FakeClient(
        [
            [
                {"update_id": 10, "message": {"text": "a"}},
                {"update_id": 11, "message": {"text": "b"}},
            ],
            [{"update_id": 12, "message": {"text": "c"}}],
        ]
    )
    seen: list[dict[str, object]] = []
    calls = {"n": 0}

    async def on_update(update: dict[str, object]) -> None:
        seen.append(update)

    def should_continue() -> bool:
        calls["n"] += 1
        return calls["n"] <= 2  # two polling iterations, then stop

    await run_long_poll(client=client, queue=_queue(on_update), should_continue=should_continue)  # type: ignore[arg-type]

    assert [u["update_id"] for u in seen] == [10, 11, 12]
    # First poll starts with no offset; second poll acks past update 11.
    assert client.offsets_seen == [None, 12]


@pytest.mark.asyncio
async def test_stops_immediately_when_should_continue_is_false() -> None:
    client = _FakeClient([[{"update_id": 1}]])
    seen: list[dict[str, object]] = []

    async def on_update(update: dict[str, object]) -> None:
        seen.append(update)

    await run_long_poll(client=client, queue=_queue(on_update), should_continue=lambda: False)  # type: ignore[arg-type]
    assert seen == []
    assert client.offsets_seen == []


class _FlakyClient:
    """Raises on the first ``fail_first`` calls, then serves ``batches`` in order."""

    def __init__(self, batches: list[list[dict[str, object]]], *, fail_first: int = 1) -> None:
        self._batches = batches
        self._fail_first = fail_first
        self._calls = 0
        self.offsets_seen: list[int | None] = []

    async def get_updates(
        self,
        *,
        offset: int | None,
        timeout: int,  # noqa: ARG002 — matches the client signature
        allowed_updates: list[str],  # noqa: ARG002 — matches the client signature
    ) -> list[dict[str, object]]:
        self._calls += 1
        if self._calls <= self._fail_first:
            raise RuntimeError("simulated network blip")
        self.offsets_seen.append(offset)
        idx = self._calls - self._fail_first - 1
        if idx >= len(self._batches):
            return []
        return self._batches[idx]


class _CancellingClient:
    """Raises CancelledError from get_updates (simulates a normal shutdown mid-poll)."""

    async def get_updates(
        self,
        *,
        offset: int | None,  # noqa: ARG002
        timeout: int,  # noqa: ARG002
        allowed_updates: list[str],  # noqa: ARG002
    ) -> list[dict[str, object]]:
        raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_get_updates_failure_is_caught_logged_and_the_loop_continues(
    loguru_warning_capture: list[str],
) -> None:
    """A get_updates that raises once then succeeds: the loop CONTINUES (no
    propagation), logs a WARNING, and a subsequent update is still processed."""
    client = _FlakyClient([[{"update_id": 5, "message": {"text": "x"}}]], fail_first=1)
    seen: list[dict[str, object]] = []

    async def on_update(update: dict[str, object]) -> None:
        seen.append(update)

    calls = {"n": 0}

    def should_continue() -> bool:
        calls["n"] += 1
        return calls["n"] <= 2  # the failing iteration + the succeeding iteration

    await run_long_poll(
        client=client,  # type: ignore[arg-type]
        queue=_queue(on_update),
        should_continue=should_continue,
        error_backoff_seconds=0,  # no real delay in tests
    )

    assert [u["update_id"] for u in seen] == [5]
    assert any("get_updates failed" in line for line in loguru_warning_capture), (
        loguru_warning_capture
    )


@pytest.mark.asyncio
async def test_cancelled_error_from_get_updates_propagates() -> None:
    """A normal shutdown (CancelledError) is re-raised, never swallowed as a poll failure."""

    async def on_update(
        update: dict[str, object],  # noqa: ARG001 — never reached; matches on_update's signature
    ) -> None:
        raise AssertionError("on_update should not be called")

    with pytest.raises(asyncio.CancelledError):
        await run_long_poll(
            client=_CancellingClient(),  # type: ignore[arg-type]
            queue=_queue(on_update),
            error_backoff_seconds=0,
        )


# --- the one fault retrying cannot fix: a second consumer on the same bot token ---


class _ConflictingClient:
    """Telegram's 409 on every poll — what a second consumer looks like from in here."""

    def __init__(self, *, conflicts: int) -> None:
        self._left = conflicts
        self.calls = 0

    async def get_updates(
        self,
        *,
        offset: int | None,  # noqa: ARG002 — matches the client signature
        timeout: int,  # noqa: ARG002 — matches the client signature
        allowed_updates: list[str],  # noqa: ARG002 — matches the client signature
    ) -> list[dict[str, object]]:
        self.calls += 1
        if self._left > 0:
            self._left -= 1
            raise RuntimeError(
                "telegram API error: Conflict: terminated by other getUpdates request; "
                "make sure that only one bot instance is running "
                "[method=getUpdates error_code=409]"
            )
        return []


async def _poll(client: object, *, iterations: int) -> None:
    budget = {"n": iterations}

    def should_continue() -> bool:
        budget["n"] -= 1
        return budget["n"] >= 0

    await run_long_poll(
        client=client,  # type: ignore[arg-type]
        queue=_queue(lambda _u: asyncio.sleep(0)),
        should_continue=should_continue,
        error_backoff_seconds=0.0,
    )


@pytest.fixture
def loguru_error_capture() -> Iterator[list[str]]:
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="ERROR")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


@pytest.mark.asyncio
async def test_a_sustained_conflict_is_escalated_and_names_the_remedy(
    loguru_error_capture: list[str],
) -> None:
    """A second consumer ran for forty hours logged only as a repeating WARNING, and was
    found by a person saying the bot felt "glitchy". Retrying cannot fix this one: the other
    consumer is not going away, so the loop has to say what is wrong in words someone can
    act on."""
    await _poll(_ConflictingClient(conflicts=20), iterations=20)

    assert loguru_error_capture, "a sustained 409 must escalate past WARNING"
    said = " ".join(loguru_error_capture)
    assert "TWO consumers" in said
    assert "PERSONA_API_EMBED_CONNECTORS" in said, "the error must name the usual cause"
    assert "connectors_fold_cutover" in said, "and where the remedy is written down"


@pytest.mark.asyncio
async def test_a_brief_conflict_stays_a_warning(loguru_error_capture: list[str]) -> None:
    """A deploy overlaps two consumers by design for a few seconds. Escalating on that
    would train everyone to ignore the error, which is how the real one got missed."""
    await _poll(_ConflictingClient(conflicts=2), iterations=6)

    assert loguru_error_capture == []


@pytest.mark.asyncio
async def test_the_conflict_run_resets_once_polling_recovers(
    loguru_error_capture: list[str],
) -> None:
    """Consecutive, not cumulative. Occasional conflicts spread over days are a different
    thing from two consumers running right now, and only the second is worth an ERROR."""
    client = _ConflictingClient(conflicts=4)  # under the bar, then succeeds
    await _poll(client, iterations=12)

    assert loguru_error_capture == []
    assert client.calls > 4, "the loop must keep polling after the conflicts clear"


# --- R9-409: a fault while one update is handled stays with that update ---


def _stop_after(polls: int) -> object:
    """A ``should_continue`` that allows ``polls`` polling iterations."""
    left = {"n": polls}

    def should_continue() -> bool:
        left["n"] -= 1
        return left["n"] >= 0

    return should_continue


@pytest.mark.asyncio
async def test_an_error_in_one_update_does_not_stop_the_next_one(
    loguru_warning_capture: list[str],
) -> None:
    """The second update of the batch is handled, the loop keeps polling, and the next poll
    confirms both: the update that failed counts as received and is not asked for again."""
    client = _FakeClient(
        [
            [
                {"update_id": 20, "message": {"text": "my private words"}},
                {"update_id": 21, "message": {"text": "b"}},
            ],
            [{"update_id": 22, "message": {"text": "c"}}],
        ]
    )
    handled: list[object] = []

    async def on_update(update: dict[str, object]) -> None:
        if update["update_id"] == 20:
            raise TelegramApiError(
                "telegram API error: my private words",
                context={"method": "sendMessage", "error_code": "403"},
            )
        handled.append(update["update_id"])

    await run_long_poll(
        client=client,  # type: ignore[arg-type]
        queue=_queue(on_update),
        should_continue=_stop_after(3),  # type: ignore[arg-type]
    )

    assert handled == [21, 22]
    assert client.offsets_seen == [None, 22, 23]
    # Said once, with the update's id and the error's class and code, and none of its text.
    said = [line for line in loguru_warning_capture if "TelegramApiError" in line]
    assert len(said) == 1, loguru_warning_capture
    assert "20" in said[0]
    assert "error_code=403" in said[0]
    assert "my private words" not in "".join(loguru_warning_capture)


@pytest.mark.asyncio
async def test_a_cancel_while_an_update_is_handled_still_ends_the_loop() -> None:
    """The guard is for faults. A shutdown that arrives in the middle of a message must pass."""
    started = asyncio.Event()

    async def on_update(update: dict[str, object]) -> None:  # noqa: ARG001 - the loop's signature
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        run_long_poll(client=_FakeClient([[{"update_id": 1}]]), queue=_queue(on_update))  # type: ignore[arg-type]
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# --- R9-412: a long answer holds up no other chat, and Telegram keeps what is not answered ---


class _Telegram:
    """Keeps every update until a poll asks for a later one, and hands over at most a hundred
    at a time, the oldest first, as Telegram does."""

    def __init__(self, *updates: dict[str, object]) -> None:
        self.held = list(updates)
        self._more = asyncio.Event()

    def deliver(self, update: dict[str, object]) -> None:
        self.held.append(update)
        self._more.set()

    async def get_updates(
        self,
        *,
        offset: int | None,
        timeout: int,
        allowed_updates: list[str],  # noqa: ARG002 - the client's signature
    ) -> list[dict[str, object]]:
        if offset is not None:
            self.held = [update for update in self.held if int(str(update["update_id"])) >= offset]
        while timeout and not self.held:
            self._more.clear()
            await self._more.wait()
        return self.held[:100]


class _Bot:
    """One process that answers what a :class:`_Telegram` hands over."""

    def __init__(self, telegram: _Telegram, *, grace_seconds: float = 0) -> None:
        self.answered: list[object] = []
        self.started: list[object] = []
        self.release = asyncio.Event()  # lets the answers in the chat "slow" finish
        self.flow = _Flow(self._answer)
        queue = ChatQueue(self.flow, platform="telegram", grace_seconds=grace_seconds)
        self._loop = asyncio.create_task(run_long_poll(client=telegram, queue=queue))  # type: ignore[arg-type]

    async def _answer(self, update: dict[str, object]) -> None:
        self.started.append(update["update_id"])
        if update["chat"] == "slow":
            await self.release.wait()
        self.answered.append(update["update_id"])

    async def wait_for(self, seen: list[object], count: int) -> None:
        for _ in range(1000):
            if len(seen) >= count:
                return
            await asyncio.sleep(0.001)
        pytest.fail(f"only {seen} so far")

    async def stop(self) -> None:
        self._loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await self._loop


@pytest.fixture
def quick_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real pause between the polls while an update is being answered."""
    monkeypatch.setattr(longpoll, "_BUSY_POLL_SECONDS", 0.001)


@pytest.mark.usefixtures("quick_polls")
@pytest.mark.asyncio
async def test_an_update_that_arrives_during_a_long_answer_is_answered() -> None:
    """And the long one is started once, however often Telegram repeats it meanwhile."""
    telegram = _Telegram({"update_id": 1, "chat": "slow"})
    bot = _Bot(telegram)
    await bot.wait_for(bot.started, 1)
    for _ in range(20):
        await asyncio.sleep(0.001)

    telegram.deliver({"update_id": 2, "chat": "quick"})
    await bot.wait_for(bot.answered, 1)
    assert bot.answered == [2]

    bot.release.set()
    await bot.wait_for(bot.answered, 2)
    await bot.stop()
    assert bot.started == [1, 2]
    assert bot.flow.told == []


@pytest.mark.usefixtures("quick_polls")
@pytest.mark.asyncio
async def test_the_many_messages_of_one_person_do_not_hide_somebody_elses() -> None:
    """Far more messages than Telegram hands over at once, all behind one long answer."""
    many = [{"update_id": number, "chat": "slow"} for number in range(1, 251)]
    bot = _Bot(_Telegram(*many, {"update_id": 251, "chat": "quick"}))

    await bot.wait_for(bot.answered, 1)

    assert bot.answered == [251]
    assert bot.started == [1, 251]
    await bot.stop()


@pytest.mark.usefixtures("quick_polls")
@pytest.mark.asyncio
async def test_an_update_whose_handling_was_cancelled_from_within_counts_as_received() -> None:
    """Only a stop of the service gives an update back. Anything else would bring the same
    update again and again."""
    telegram = _Telegram({"update_id": 1, "chat": "one"})
    handled: list[object] = []

    async def handle(update: dict[str, object]) -> None:
        handled.append(update["update_id"])
        raise asyncio.CancelledError

    loop = asyncio.create_task(run_long_poll(client=telegram, queue=_queue(handle)))  # type: ignore[arg-type]
    for _ in range(50):
        await asyncio.sleep(0.001)

    assert handled == [1]
    assert telegram.held == []
    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop


@pytest.mark.usefixtures("quick_polls")
@pytest.mark.asyncio
async def test_an_update_whose_answer_a_stop_cut_short_is_answered_after_the_restart() -> None:
    """Telegram still has it, so nobody is asked to send anything again."""
    telegram = _Telegram({"update_id": 1, "chat": "slow"}, {"update_id": 2, "chat": "slow"})
    bot = _Bot(telegram)
    await bot.wait_for(bot.started, 1)
    await bot.stop()
    assert bot.answered == []
    assert bot.flow.told == []

    after = _Bot(telegram)
    after.release.set()
    await after.wait_for(after.answered, 2)
    await after.stop()
    assert after.answered == [1, 2]


@pytest.mark.usefixtures("quick_polls")
@pytest.mark.asyncio
async def test_an_answer_that_a_stop_let_finish_is_not_made_again_after_the_restart() -> None:
    telegram = _Telegram({"update_id": 1, "chat": "slow"})
    bot = _Bot(telegram, grace_seconds=30)
    await bot.wait_for(bot.started, 1)
    stopping = asyncio.create_task(bot.stop())
    await asyncio.sleep(0)
    bot.release.set()
    await stopping

    assert bot.answered == [1]
    assert telegram.held == []


@pytest.mark.usefixtures("quick_polls")
@pytest.mark.asyncio
async def test_no_answer_comes_twice_and_the_message_out_of_reach_is_asked_for() -> None:
    """Telegram can only go on from one place. Bob's later message has its answer, so Ada's
    older one cannot be given back: she is asked to send it again."""
    telegram = _Telegram({"update_id": 1, "chat": "slow"}, {"update_id": 2, "chat": "quick"})
    bot = _Bot(telegram)
    await bot.wait_for(bot.answered, 1)
    await bot.stop()

    assert bot.answered == [2]
    assert telegram.held == []
    assert bot.flow.told == [("slow", RESTARTED_MESSAGE)]


@pytest.mark.usefixtures("quick_polls")
@pytest.mark.asyncio
async def test_a_stop_goes_on_when_telegram_does_not_answer_the_last_call(
    loguru_warning_capture: list[str],
) -> None:
    class Unreachable(_Telegram):
        async def get_updates(
            self, *, offset: int | None, timeout: int, allowed_updates: list[str]
        ) -> list[dict[str, object]]:
            if timeout == 0:
                raise TelegramApiError("telegram request failed", context={"method": "getUpdates"})
            return await super().get_updates(
                offset=offset, timeout=timeout, allowed_updates=allowed_updates
            )

    bot = _Bot(Unreachable({"update_id": 1, "chat": "quick"}))
    await bot.wait_for(bot.answered, 1)
    await bot.stop()

    said = [line for line in loguru_warning_capture if "may send some again" in line]
    assert len(said) == 1, loguru_warning_capture
    assert "TelegramApiError method=getUpdates" in said[0]
