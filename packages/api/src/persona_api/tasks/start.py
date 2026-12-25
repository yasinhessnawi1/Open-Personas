"""Whether a step of background work may start now, and what happens when it may not (R9-420).

A step that is due can still have to wait: the owner is out of credits. Waiting is neither
skipping nor failing. The step's own job stays in the queue and is tried again, so a routine
carries on after a top-up without anyone pressing anything, and a one-time task is not lost.

:meth:`StepStart.wait` is the ONE place that decides it. Another limit on background work is
another branch there: return a :class:`StepWait` saying until when, why, and what the person
is told. The rest follows from the answer: the step handler tells the person and raises
:class:`~persona.errors.JobPostponedError`, and the queue holds the job until then.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final

from persona.errors import CreditsExhaustedError
from persona.logging import get_logger
from sqlalchemy import select

from persona_api.db.engine import rls_connection
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import credits as credits_t
from persona_api.services.notifications_service import (
    create_notification,
    publish_notification_created,
)

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy import Engine

    from persona_api.editions.credits_policy import CreditsPolicy
    from persona_api.realtime.channel import UserEventChannel

__all__ = ["CREDITS_RECHECK", "PAUSE_RECHECK", "StepStart", "StepWait"]

_log = get_logger("api.tasks.start")

#: How soon a step that waits for credits looks again. Looking is cheap, and it covers every
#: way credits arrive (a top-up, a refund, the new month's allowance) without asking each one.
CREDITS_RECHECK: Final = timedelta(minutes=5)

#: How soon a step that a pause holds looks again. The three pauses (this task, everything, one
#: persona) are lifted in different places, and none of them has to know which steps wait.
PAUSE_RECHECK: Final = timedelta(minutes=5)

#: The bell's kind for a waiting step. ``notifications.kind`` is a closed list in the database,
#: and this is the one it has for credits; ``ref_id`` and ``message_key`` tell the rows apart.
_BELL_KIND: Final = "auto_topup"


@dataclass(frozen=True, slots=True)
class StepWait:
    """A due step cannot start now.

    Attributes:
        until: When it is tried again.
        reason: Why, in a few plain words, for the log and the job row.
        message_key: What the bell tells the person.
        spell: Names this stretch of waiting: the bell tells the person once per name.
    """

    until: datetime
    reason: str
    message_key: str
    spell: str


class StepStart:
    """Decides whether an owner's due step may start, and tells them when it has to wait."""

    def __init__(
        self,
        *,
        credits_policy: CreditsPolicy,
        rls_engine: Engine,
        event_channel: UserEventChannel | None = None,
    ) -> None:
        self._credits_policy = credits_policy
        self._engine = rls_engine
        self._event_channel = event_channel

    def wait(self, owner_id: str, *, now: datetime) -> StepWait | None:
        """Why this owner's due step cannot start now, or ``None`` when it can."""
        # R9-108: no credits, no step. Community's policy never refuses.
        try:
            self._credits_policy.require_credits(rls_engine=self._engine, user_id=owner_id)
        except CreditsExhaustedError:
            return StepWait(
                until=now + CREDITS_RECHECK,
                reason="out of credits",
                message_key="notifications.credits.paused",
                spell=self._dry_spell(owner_id),
            )
        return None

    def tell(self, owner_id: str, wait: StepWait) -> None:
        """Say it in the bell, once per spell. Never raises: the step waits either way."""
        try:
            with rls_connection(self._engine, owner_id) as conn:
                is_new = create_notification(
                    conn=conn,
                    owner_id=owner_id,
                    kind=_BELL_KIND,
                    ref_id=wait.spell,
                    level="warning",
                    message_key=wait.message_key,
                )
            if is_new:
                publish_notification_created(
                    self._event_channel, owner_id=owner_id, kind=_BELL_KIND, ref_id=wait.spell
                )
        except Exception as exc:  # noqa: BLE001 - additive; the wait is the durable part
            _log.warning("could not tell the owner their work waits: {err}", err=str(exc))

    def _dry_spell(self, owner_id: str) -> str:
        """Name a time without credits after the last thing that gave some.

        A balance never goes below zero, so whatever adds credits ends the spell and the next
        one gets a new name. The free monthly allowance is set without a transaction, hence
        its month beside the latest transaction that added credits.
        """
        with rls_connection(self._engine, owner_id) as conn:
            month = conn.execute(
                select(credits_t.c.allowance_period).where(credits_t.c.user_id == owner_id)
            ).scalar_one_or_none()
            last_added = conn.execute(
                select(credit_transactions_t.c.id)
                .where(
                    credit_transactions_t.c.user_id == owner_id,
                    credit_transactions_t.c.delta > 0,
                )
                .order_by(
                    credit_transactions_t.c.created_at.desc(), credit_transactions_t.c.id.desc()
                )
                .limit(1)
            ).scalar_one_or_none()
        return f"out_of_credits:{month or 'none'}:{last_added or 'none'}"
