"""Each chat has its own queue (R9-412).

A platform hands over the messages of all people in one stream, and an answer can take
minutes. So the loop that reads the stream never waits for an answer: it puts each message in
the queue of its chat and reads on. The messages of one chat are handled one after the other,
in the order they came; different chats are handled side by side.

A webhook does the same through :meth:`ChatQueue.receive`: it confirms the message at once. A
platform that waits too long for that sends the message again, and a copy is left alone.

Two limits protect the process that all of this runs in: :data:`MAX_RUNNING` messages of one
platform are handled at the same time, and :data:`MAX_WAITING` may wait in one chat. A message
that finds its queue full is not taken, and the person is told.

When the process stops, nothing new starts and what is running gets
:data:`SHUTDOWN_GRACE_SECONDS` to finish. What is left then is not lost in silence: Telegram
sends it again after the restart where it can (``telegram/longpoll.py``), and everywhere else
the person is asked to send it again.

Owned surface, api-free.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Generic, Protocol, TypeVar

from persona.logging import get_logger

from persona_connectors.domain.isolation import handle_one, log_fault
from persona_connectors.domain.system_replies import QUEUE_FULL_MESSAGE, RESTARTED_MESSAGE

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable

__all__ = [
    "LAST_WORDS_SECONDS",
    "MAX_REMEMBERED",
    "MAX_RUNNING",
    "MAX_WAITING",
    "SHUTDOWN_GRACE_SECONDS",
    "ChatFlow",
    "ChatQueue",
    "Queued",
]

_log = get_logger("connectors.chat_queue")

#: How many messages of one platform are handled at the same time. Each one can be a whole turn,
#: in the process and on the database pool that the web app uses too.
MAX_RUNNING = 10
#: How many messages may wait in one chat behind the one that is being handled.
MAX_WAITING = 20
#: How many webhook messages are remembered, to know a copy. Slack sends its last one about six
#: minutes after the first.
MAX_REMEMBERED = 1000
#: How long a running answer gets to finish when the process stops. The api gives its slow
#: closers 14 seconds in all (``persona_api.background.shutdown``); this, the cancel after it
#: and :data:`LAST_WORDS_SECONDS` stay under that.
SHUTDOWN_GRACE_SECONDS = 8.0
#: How long the last calls to a platform may take, all together, when the process stops.
LAST_WORDS_SECONDS = 3.0
#: How long what was cancelled gets to end. An answer that was still being sent tells the person
#: where it is first (``domain.flow.LAST_LINE_SECONDS``).
_CANCEL_SECONDS = 2.0

_MessageT = TypeVar("_MessageT")
_MessageT_contra = TypeVar("_MessageT_contra", contravariant=True)


class ChatFlow(Protocol[_MessageT_contra]):
    """What a queue needs from the inbound flow of its platform."""

    def chat_of(self, message: _MessageT_contra, /) -> str | None:
        """The chat this message is answered in, or ``None`` when nobody answers it."""
        ...

    async def handle(self, message: _MessageT_contra, /) -> None:
        """Handle one message from beginning to end."""
        ...

    async def tell(self, message: _MessageT_contra, text: str, /) -> None:
        """Send one short line to the chat of this message in the bot's own voice."""
        ...


@dataclass(eq=False)
class Queued(Generic[_MessageT]):
    """One message that a queue has taken and not finished yet."""

    message: _MessageT
    chat: str
    running: bool = False


@dataclass(eq=False)
class _Chat:
    """The queue of one chat. It exists only while there is something in it."""

    size: int = 0
    last: asyncio.Task[None] | None = None
    told_full: bool = False


class ChatQueue(Generic[_MessageT]):
    """Handles the messages of one platform: in order within a chat, side by side across chats.

    Args:
        flow: The platform's inbound flow.
        platform: The channel key, for the log.
        id_of: The id of a message on its platform, for a queue that webhooks fill.
        grace_seconds: How long a running answer gets to finish at a stop (injected, so that a
            test does not have to wait).
    """

    def __init__(
        self,
        flow: ChatFlow[_MessageT],
        *,
        platform: str,
        id_of: Callable[[_MessageT], object] | None = None,
        grace_seconds: float = SHUTDOWN_GRACE_SECONDS,
    ) -> None:
        self._flow = flow
        self._platform = platform
        self._id_of = id_of
        self._received: deque[object] = deque(maxlen=MAX_REMEMBERED)
        self._grace_seconds = grace_seconds
        self._slots = asyncio.Semaphore(MAX_RUNNING)
        self._chats: dict[str, _Chat] = {}
        self._queued: dict[asyncio.Task[None], Queued[_MessageT]] = {}
        self._errands: set[asyncio.Task[None]] = set()

    def put(self, message: _MessageT, *, ref: object = None) -> asyncio.Task[None] | None:
        """Take one message and return at once; it is handled when its turn comes.

        A fault while it is handled is logged and stays with it (R9-409).

        Args:
            message: The message as the platform sent it.
            ref: The message's id on the platform, for the log.

        Returns:
            A task that is done when the message has been handled. ``None`` when no answer will
            follow: nobody answers this kind of message, or the queue of its chat is full.
        """
        try:
            key = self._flow.chat_of(message)
        except Exception as exc:  # noqa: BLE001 - one message's fault never costs the next one
            log_fault(exc, platform=self._platform, ref=ref)
            return None
        if key is None:
            # The bot's own message, an edit, a service message. The flow says so in the log.
            # It takes no place in the queue: that belongs to the person's messages.
            self._run_errand(
                handle_one(self._flow.handle, message, platform=self._platform, ref=ref)
            )
            return None
        chat = self._chats.setdefault(key, _Chat())
        if chat.size > MAX_WAITING:
            self._refuse(message, chat, ref=ref)
            return None
        queued = Queued(message, key)
        task = asyncio.create_task(self._run(queued, before=chat.last, ref=ref))
        chat.last = task
        chat.size += 1
        chat.told_full = False
        self._queued[task] = queued
        task.add_done_callback(self._forget)
        return task

    async def receive(self, message: _MessageT) -> None:
        """Take one message from a webhook; a copy of a message taken before is left alone."""
        ref = self._id_of(message) if self._id_of is not None else None
        if ref is not None:
            if ref in self._received:
                _log.info(
                    "a message came a second time and is left alone "
                    "(platform={platform} message={ref})",
                    platform=self._platform,
                    ref=ref,
                )
                return
            self._received.append(ref)
        self.put(message, ref=ref)

    async def run(self) -> None:
        """The runner of a queue that webhooks fill: it only waits for the stop."""
        await self.serve(asyncio.Event().wait)

    async def serve(self, read: Callable[[], Awaitable[object]]) -> None:
        """Run the loop that fills this queue; when it is stopped, finish first what it took.

        This is for messages that do not come a second time: Discord, Slack and every webhook
        that has confirmed them.
        A loop that fails is not a stop: its supervisor starts it again, and the messages it
        took are handled in the meantime.
        """
        try:
            await read()
            await self.join()
        except asyncio.CancelledError:
            await self.ask_again(await self.close())
            raise

    async def join(self) -> None:
        """Wait until everything that was taken has been handled."""
        while pending := [*self._queued, *self._errands]:
            await asyncio.wait(pending)

    async def close(self) -> list[Queued[_MessageT]]:
        """Start nothing new, and give what is running its time to finish.

        Returns:
            The messages that were not finished, in the order they came.
        """
        taken = dict(self._queued)
        running = [task for task, queued in taken.items() if queued.running]
        for task, queued in taken.items():
            if not queued.running:
                task.cancel()
        if running:
            _log.info(
                "stopping: {count} message(s) get {grace}s to finish (platform={platform})",
                count=len(running),
                grace=self._grace_seconds,
                platform=self._platform,
            )
            _, late = await asyncio.wait(running, timeout=self._grace_seconds)
            for task in late:
                task.cancel()
        if taken:
            await asyncio.wait(taken, timeout=_CANCEL_SECONDS)
        return [queued for task, queued in taken.items() if task.cancelled() or not task.done()]

    async def ask_again(self, unfinished: Iterable[Queued[_MessageT]]) -> None:
        """Ask for messages that were not finished: one line for each chat."""
        chats: dict[str, _MessageT] = {}
        for queued in unfinished:
            chats.setdefault(queued.chat, queued.message)
        if not chats:
            return
        _log.warning(
            "stopped before every message was answered: {count} chat(s) are asked to send "
            "theirs again (platform={platform})",
            count=len(chats),
            platform=self._platform,
        )
        lines = [
            asyncio.create_task(self._flow.tell(message, RESTARTED_MESSAGE))
            for message in chats.values()
        ]
        _, late = await asyncio.wait(lines, timeout=LAST_WORDS_SECONDS)
        for line in late:
            line.cancel()

    async def _run(
        self, queued: Queued[_MessageT], *, before: asyncio.Task[None] | None, ref: object
    ) -> None:
        if before is not None:
            # However the message before this one ended, this one is next.
            await asyncio.wait({before})
        async with self._slots:
            queued.running = True
            await handle_one(self._flow.handle, queued.message, platform=self._platform, ref=ref)

    def _forget(self, task: asyncio.Task[None]) -> None:
        key = self._queued.pop(task).chat
        chat = self._chats[key]
        chat.size -= 1
        if chat.size == 0:
            del self._chats[key]

    def _refuse(self, message: _MessageT, chat: _Chat, *, ref: object) -> None:
        if chat.told_full:
            return  # said once, until this chat has room again
        chat.told_full = True
        _log.warning(
            "the queue of a chat is full: its new messages are not taken "
            "(platform={platform} message={ref} waiting={waiting})",
            platform=self._platform,
            ref=ref,
            waiting=MAX_WAITING,
        )
        self._run_errand(self._flow.tell(message, QUEUE_FULL_MESSAGE))

    def _run_errand(self, errand: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(errand)
        self._errands.add(task)
        task.add_done_callback(self._errands.discard)
