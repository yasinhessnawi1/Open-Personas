"""Long-poll inbound transport (Spec C2 T7, D-C2-1) — the dev receive path.

The zero-infra alternative to the webhook: pull updates with ``getUpdates`` in a
loop (no public HTTPS endpoint needed). Mutually exclusive with the webhook per
bot: the composition root picks one by config. Each update goes into the queue of its
chat (R9-412), which gives it to the same inbound flow the webhook uses. The loop does
not wait for the answer: it polls on, so a long answer in one chat holds up nobody else.

**What Telegram may send again (R9-412).** Telegram keeps an update until a poll asks for
a later one. The ``offset`` of the next poll therefore stays at the first update that is
not answered yet: when the process stops in the middle of an answer, Telegram sends that
update again after the restart. It moves on once a later update has been answered, because
no answer may come twice, and it never stays so far behind that new updates cannot come
through. :class:`ReceivedUpdates` keeps this position. At a stop, an update that can no longer be
given back this way is answered with one line that asks for it again.

api-free: a loop over the injected client + queue; ``should_continue`` is
injected so a test can stop it deterministically.

**Observability + fault-tolerance (R9-065):** the loop logs once at INFO on start
(so "is the poller alive?" is answerable) and at DEBUG per non-empty batch (never
per empty poll — long-poll returns constantly and that would flood). A failed
``get_updates`` (network blip, Telegram 5xx) is caught, logged at WARNING, and
retried after a short backoff — one bad poll must never kill the loop or take the
whole service down with it (previously an uncaught exception here propagated into
``asyncio.gather`` in ``__main__._amain`` unlogged). The same holds for a fault while one
update is HANDLED (R9-409): it is logged with the update's id, the update counts as
received, and the next one of the batch goes on. A normal shutdown
(``asyncio.CancelledError``) is re-raised once the running answers had their time.

**The one fault this loop cannot recover from, and says so (2026-09-15):** Telegram allows a
single ``getUpdates`` consumer per bot token and terminates the previous caller on every new
one. Two deployments polling the same bot therefore evict each other indefinitely, and the
user sees a persona that answers, apologises, and answers again at random. Retrying cannot
help, because the other consumer is not going away. A SUSTAINED run of 409s is escalated to
``ERROR`` naming the cause and the remedy; a one-off stays a warning, since a deploy overlaps
consumers briefly by design. No lock and no self-shutdown: D-I1-7 ruled that a stale advisory
lock silently keeping a platform DOWN is worse than a loud, bounded hazard. This is the part
that makes it loud, which it was not when it happened.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from persona.logging import get_logger

from persona_connectors.domain.chat_queue import LAST_WORDS_SECONDS
from persona_connectors.domain.isolation import error_label

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from persona_connectors.domain.chat_queue import ChatQueue
    from persona_connectors.telegram.client import TelegramClient

__all__ = ["ReceivedUpdates", "run_long_poll"]

_log = get_logger("connectors.telegram_longpoll")

_DEFAULT_ALLOWED = ("message",)
_DEFAULT_ERROR_BACKOFF_SECONDS = 2.0

#: The pause between two polls while an update is being answered. Telegram holds that update,
#: so it answers each poll at once instead of waiting for something new.
_BUSY_POLL_SECONDS = 1.0

#: How many updates may stay at Telegram until they are answered. One poll returns at most a
#: hundred, the oldest first, so at least half of them are always new ones: the many messages of
#: one person never keep the loop from seeing somebody else's.
_MAX_HELD = 50

#: Telegram's "only one bot instance" error. One consumer per bot token, full stop: each new
#: ``getUpdates`` terminates the one before it, so two consumers evict each other forever and
#: an update lands on whichever won the race at that instant. To a user that is a persona
#: that answers, then apologises, then answers, at random.
_CONFLICT_MARKER = "error_code=409"

#: How many CONSECUTIVE conflicts mean a second consumer is really running, rather than the
#: brief overlap of a deploy where the old machine has not stopped yet. At a couple of seconds
#: of backoff each, five is roughly ten seconds: far longer than a handover, far shorter than
#: a person noticing their bot is "glitchy".
_CONFLICT_ESCALATE_AFTER = 5

#: Re-state the ERROR every N conflicts after that, so it stays visible in a busy log without
#: becoming the log.
_CONFLICT_REPEAT_EVERY = 100


def _always() -> bool:
    return True


class ReceivedUpdates:
    """The updates that Telegram still holds for us, in the order they came.

    Asking for update N lets Telegram forget everything before N. So :attr:`offset`, where the
    next poll starts, is the first update without an answer. An answered update is never asked
    for again, even when an older one is still being answered; that older one is then out of
    reach, and so is the oldest one when there are more than :data:`_MAX_HELD`.

    This must outlive a loop that ends and is started again (R9-408): a loop that starts without
    it gets every update again that Telegram still holds, the ones being answered included.
    """

    def __init__(self) -> None:
        self.offset: int | None = None
        self._held: list[tuple[int, asyncio.Task[None] | None]] = []

    def __contains__(self, update_id: object) -> bool:
        return any(held == update_id for held, _ in self._held)

    def add(self, update_id: int, answer: asyncio.Task[None] | None) -> None:
        """Note an update with its answer (``None`` when no answer will follow)."""
        self._held.append((update_id, answer))

    def running(self) -> list[asyncio.Task[None]]:
        """The answers that are not finished yet."""
        return [answer for _, answer in self._held if answer is not None and not answer.done()]

    def settle(self, *, unfinished: Collection[object] = ()) -> None:
        """Move on past every update that Telegram need not send again.

        Args:
            unfinished: The updates whose handling a stop cut short.
        """
        settled = max(0, len(self._held) - _MAX_HELD)
        for place, (update_id, answer) in enumerate(self._held):
            answered = answer is not None and answer.done() and update_id not in unfinished
            if answered or (answer is None and settled == place):
                settled = max(settled, place + 1)
        if settled:
            self.offset = self._held[settled - 1][0] + 1
            del self._held[:settled]
        if self._held:
            self.offset = self._held[0][0]

    def give_back(self) -> None:
        """Forget what is still held: after a stop, Telegram sends it again."""
        self._held.clear()


async def _confirm(client: TelegramClient, *, offset: int | None, allowed: list[str]) -> None:
    """Tell Telegram where to go on after a restart, so that no answered update comes again."""
    if offset is None:
        return
    try:
        async with asyncio.timeout(LAST_WORDS_SECONDS):
            await client.get_updates(offset=offset, timeout=0, allowed_updates=allowed)
    except Exception as exc:  # noqa: BLE001 - the stop goes on; at worst an update comes twice
        _log.warning(
            "telegram was not told which updates are done and may send some again: {error}",
            error=error_label(exc),
        )


async def _stop(
    client: TelegramClient,
    queue: ChatQueue[dict[str, object]],
    received: ReceivedUpdates,
    *,
    allowed: list[str],
) -> None:
    """Let running answers finish. What is left goes back to Telegram, or to the person."""
    unfinished = await queue.close()
    received.settle(unfinished={queued.message.get("update_id") for queued in unfinished})
    out_of_reach = [
        queued for queued in unfinished if queued.message.get("update_id") not in received
    ]
    received.give_back()
    await asyncio.gather(
        queue.ask_again(out_of_reach), _confirm(client, offset=received.offset, allowed=allowed)
    )


async def run_long_poll(
    *,
    client: TelegramClient,
    queue: ChatQueue[dict[str, object]],
    timeout: int = 30,
    allowed_updates: list[str] | None = None,
    should_continue: Callable[[], bool] = _always,
    error_backoff_seconds: float = _DEFAULT_ERROR_BACKOFF_SECONDS,
    received: ReceivedUpdates | None = None,
) -> None:
    """Poll Telegram for updates and put each one into the queue of its chat (D-C2-1).

    Args:
        client: The Bot API client.
        queue: The queues of the chats, in front of the SAME flow the webhook calls, so the
            flow never knows which transport delivered the update.
        timeout: The long-poll wait (seconds) passed to ``getUpdates``.
        allowed_updates: Update types to receive (defaults to ``["message"]`` —
            text-message-only v1).
        should_continue: Polled each iteration; return ``False`` to stop the loop
            (a shutdown hook / a test bound).
        error_backoff_seconds: Delay before retrying after a failed ``get_updates``
            call (a couple of seconds by default) — stops a persistently failing
            API from hot-spinning the loop; injectable so tests run fast.
        received: Where an earlier run of this loop got to. Whoever starts the loop again after
            it ended hands the same object to every run.
    """
    allowed = list(allowed_updates) if allowed_updates is not None else list(_DEFAULT_ALLOWED)
    received = received if received is not None else ReceivedUpdates()
    conflicts = 0
    _log.info("telegram long-poll loop starting")
    try:
        while should_continue():
            received.settle()
            try:
                updates = await client.get_updates(
                    offset=received.offset, timeout=timeout, allowed_updates=allowed
                )
            except asyncio.CancelledError:
                raise  # normal shutdown: never swallow cancellation
            except Exception as exc:  # noqa: BLE001 - one bad poll never kills the loop/service
                conflicts = _note_failed_poll(exc, conflicts)
                await asyncio.sleep(error_backoff_seconds)
                continue
            conflicts = 0
            # Telegram repeats an update for as long as it is not confirmed.
            new = [update for update in updates if update.get("update_id") not in received]
            if new:
                _log.debug("telegram long-poll received {count} update(s)", count=len(new))
            for update in new:
                update_id = update.get("update_id")
                answer = queue.put(update, ref=update_id)
                if isinstance(update_id, int) and not isinstance(update_id, bool):
                    received.add(update_id, answer)
            if running := received.running():
                await asyncio.wait(running, timeout=_BUSY_POLL_SECONDS)
        await queue.join()
    except asyncio.CancelledError:
        await _stop(client, queue, received, allowed=allowed)
        raise


def _note_failed_poll(exc: Exception, conflicts: int) -> int:
    """Log a poll that failed; returns how many conflicts there have been in a row."""
    _log.warning("telegram get_updates failed: {error}", error=str(exc))
    conflicts = conflicts + 1 if _CONFLICT_MARKER in str(exc) else 0
    if conflicts == _CONFLICT_ESCALATE_AFTER or (
        conflicts > _CONFLICT_ESCALATE_AFTER and conflicts % _CONFLICT_REPEAT_EVERY == 0
    ):
        # Not another warning. A sustained 409 is not a blip, it is a second
        # deployment polling this same bot token, and it makes every conversation
        # unreliable for as long as it lasts. It ran for forty hours once, logged
        # only as a repeating WARNING among thousands of lines, and was found by a
        # person saying the bot felt "glitchy" (I1 cutover, step 2 skipped).
        _log.error(
            "telegram has TWO consumers on this bot token ({count} conflicts in a "
            "row). Only one process may long-poll a bot: every getUpdates "
            "terminates the previous one, so messages are delivered to whichever "
            "wins the race and the rest fail. Stop the other one. If the api runs "
            "embedded connectors (PERSONA_API_EMBED_CONNECTORS), the standalone "
            "connectors app must be scaled to zero, and it must run ONE machine "
            "even alone. See docs/ops/connectors_fold_cutover.md.",
            count=conflicts,
        )
    return conflicts
