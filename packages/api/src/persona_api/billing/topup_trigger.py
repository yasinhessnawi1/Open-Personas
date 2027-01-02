"""Reports a charge that took a balance below the auto-top-up line (Spec M5, R9-418).

Nothing here decides or charges. A reporter queues the durable ``auto_topup_trigger`` job with
the two balances, the way a voice call does, and the api worker's handler decides.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Protocol

from persona.jobs import (
    AUTO_TOPUP_JOB_TYPE,
    auto_topup_idempotency_key,
    make_auto_topup_payload,
)

from persona_api.billing.autotopup import AUTO_TOPUP_THRESHOLD_CREDITS

if TYPE_CHECKING:
    from persona_api.jobs.queue import JobQueue

__all__ = [
    "ASKED_FOR_SOURCE",
    "BACKGROUND_SOURCE",
    "DELEGATED_TURN_SOURCE",
    "TopupTrigger",
    "crosses_auto_topup_line",
    "queue_topup_trigger",
]

#: What a trigger's ``source`` says about the charge behind it.
DELEGATED_TURN_SOURCE: Final = "delegated_turn"
#: A charge of the worker for something the person asked for, such as a step of their own task.
ASKED_FOR_SOURCE: Final = "asked_for"
#: A charge for background work. The one source the handler treats differently: it buys no
#: credits for somebody who lifted their limit for background work.
BACKGROUND_SOURCE: Final = "background"


class TopupTrigger(Protocol):
    """Enqueues the auto-top-up evaluation for a balance crossing (Spec M5)."""

    def __call__(self, *, owner_id: str, job_id: str, old_balance: int, new_balance: int) -> None:
        """Enqueue one trigger for this crossing. ``job_id`` names the charge behind it."""
        ...


def crosses_auto_topup_line(old_balance: int, new_balance: int) -> bool:
    """Whether a charge took the balance across the auto-top-up line (``maybe_auto_topup``'s)."""
    return old_balance >= AUTO_TOPUP_THRESHOLD_CREDITS > new_balance


def queue_topup_trigger(queue: JobQueue, *, source: str = DELEGATED_TURN_SOURCE) -> TopupTrigger:
    """The auto-top-up enqueue of the api side: voice's job, with the same payload and key.

    ``job_id`` stands in for voice's call id, with turn 0, so one charge enqueues one trigger
    however often it is reported. This never calls Stripe.
    """

    def _trigger(*, owner_id: str, job_id: str, old_balance: int, new_balance: int) -> None:
        trigger = make_auto_topup_payload(
            old_balance=old_balance,
            new_balance=new_balance,
            source=source,
            call_id=job_id,
            turn_seq=0,
        )
        queue.enqueue(
            type=AUTO_TOPUP_JOB_TYPE,
            owner_id=owner_id,
            payload=trigger.model_dump(),
            idempotency_key=auto_topup_idempotency_key(trigger),
        )

    return _trigger
