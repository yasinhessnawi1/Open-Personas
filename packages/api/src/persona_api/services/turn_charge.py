"""The charge for one conversation-loop turn, shared by chat and the delegated voice turn.

The detached chat worker (``background/chat_turn_worker.py``) priced and charged its
turns inline. A delegated voice turn (``jobs/handlers/delegated_turn.py``, R9-315) runs
the SAME ``ConversationLoop`` and owes the same charge, so the rules live here once:

* **the amount** (:meth:`TurnCharger.price`): the ONE credit formula over the loop's
  priced turn (``last_turn_cost_cents`` / ``last_turn_cost_basis``), floored at
  ``credits_per_turn`` (chat; the delegated turn has no floor, D-ORCH-12-08-a) and
  clamped to ``max_turn_credits``; the flat floor for a turn
  with no priced record (a gate that ended the turn at an echo or a clarifying
  question, the R1 bypass, an ``unpriced`` basis) and when proportional billing is off;
* **the deduct** (:meth:`TurnCharger.charge`): plain or idempotent on a billing key,
  a floored capture of what is left when a PROPORTIONAL charge outruns the balance
  (the flat floor stays all-or-nothing), and an exhausted balance or the day cap logged
  and never raised, since the turn already ran.

Whether a turn is charged at all (clean completion, cancel, a failure after its answer
was served) stays with each caller, which knows what reached the user. Moving the code
here changed nothing a chat turn pays: the reasons, amounts and keys are the ones the
chat worker used.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from persona.billing import BillingConfig, credits_charged
from persona.logging import get_logger

from persona_api.errors import CreditsExhaustedError, DailySpendCapExceededError

if TYPE_CHECKING:
    from sqlalchemy import Engine

    from persona_api.config import APIConfig
    from persona_api.editions.credits_policy import CreditsPolicy

__all__ = [
    "CHAT_TURN_REASON",
    "DELEGATED_TURN_REASON",
    "TurnCharge",
    "TurnCharged",
    "TurnCharger",
    "build_turn_charger",
    "delegated_turn_billing_key",
]

_log = get_logger("api.turn_charge")

#: The ledger reason of a chat turn: bare for a flat-floor charge, ``chat_turn:<basis>``
#: for a proportional one.
CHAT_TURN_REASON = "chat_turn"

#: The ledger reason of a delegated voice turn (R9-315). It starts with ``chat`` so the
#: usage page files it under chat (``surfaceKey`` in ``web/src/lib/usage-surfaces.ts``),
#: and it is its own word so the ledger tells the two apart.
DELEGATED_TURN_REASON = "chat_turn_delegated"


def delegated_turn_billing_key(job_id: str) -> str:
    """The idempotency key of a delegated turn's charge (R9-315).

    Rooted on the durable job's id: every retry and lease reclaim of one job carries it
    unchanged, so the job's retries charge once, and every enqueue mints a new one, so
    the same ask made again later (a voice conversation spans calls, and the job's
    ``delegation_key`` is only the conversation plus a hash of the ask) is a new charge.
    Job ids are unique across the whole ledger (R9-196).
    """
    return f"{DELEGATED_TURN_REASON}:{job_id}"


@dataclass(frozen=True)
class TurnCharge:
    """What one turn costs the user, and the record the ledger row carries.

    Attributes:
        amount: Credits to charge.
        reason: The ledger reason (bare for the flat floor, ``<reason>:<basis>`` else).
        cost_cents: The loop's true, unclamped turn cost, or ``None`` (D-M3-12).
        cost_basis: The cost's provenance, or ``None``.
        proportional: Whether the amount came from the priced cost (only such a charge
            falls back to capturing what is left of a short balance).
    """

    amount: int
    reason: str
    cost_cents: float | None
    cost_basis: str | None
    proportional: bool


@dataclass(frozen=True)
class TurnCharged:
    """A full charge that went through: its amount and the balance after it."""

    amount: int
    new_balance: int


class TurnCharger:
    """Prices a finished loop turn and charges its owner (M2 D-M2-5, M3 T1b, R9-315).

    Args:
        credits_policy: The edition's credits policy; ``None`` charges nothing (the
            unit-test / community-unmetered shape).
        rls_engine: The owner-scoped engine the ledger writes go through; ``None``
            charges nothing.
        reason: The ledger reason prefix (:data:`CHAT_TURN_REASON` for chat).
        credits_per_turn: The floor of every charge.
        proportional_credits: ``False`` charges the flat floor (the rollback hatch).
        max_turn_credits: The ceiling on a proportional charge; ``<= 0`` disables it.
        billing_config: The shared credit-formula config (markup).
        floored: ``True`` (chat) charges at least ``credits_per_turn``. ``False`` (the
            delegated voice turn, D-ORCH-12-08-a: no new minimum charge) charges only the
            priced cost, rounded up and clamped: a zero-cost or unpriced turn, and every
            turn while proportional billing is off, charges nothing.
    """

    def __init__(
        self,
        *,
        credits_policy: CreditsPolicy | None,
        rls_engine: Engine | None,
        reason: str = CHAT_TURN_REASON,
        credits_per_turn: int = 1,
        proportional_credits: bool = True,
        max_turn_credits: int = 500,
        billing_config: BillingConfig | None = None,
        floored: bool = True,
    ) -> None:
        self._policy = credits_policy
        self._engine = rls_engine
        self._reason = reason
        self._credits_per_turn = credits_per_turn
        self._proportional_credits = proportional_credits
        self._max_turn_credits = max_turn_credits
        self._billing_config = billing_config or BillingConfig()
        self._floored = floored

    @property
    def credits_policy(self) -> CreditsPolicy | None:
        """The credits policy this charger charges through."""
        return self._policy

    @property
    def reason(self) -> str:
        """The ledger reason prefix of every charge."""
        return self._reason

    def require_credits(self, owner_id: str) -> None:
        """The pre-flight balance check chat runs before a turn (raises when empty).

        Raises :class:`CreditsExhaustedError` when the owner has nothing left. A no-op
        when nothing is billed. Self-heals a free user's monthly allowance first, as
        the chat route's check does (Spec M4 T6).
        """
        if self._policy is None or self._engine is None:
            return
        self._policy.require_credits(rls_engine=self._engine, user_id=owner_id)

    def price(self, loop: object) -> TurnCharge:
        """The charge for the turn ``loop`` just ran (Spec M2 D-M2-5, M3 T1b).

        The recorded ``cost_cents`` / ``cost_basis`` are the loop's TRUE turn cost
        (unclamped, D-M3-12) whenever it exposes a valid pair, whether the charge is
        proportional or the flat floor, so every charge is self-describing.

        PROPORTIONAL: ``credits_charged(provider_cents=cost, infra_flat_cents=0,
        markup, floor)``, byte-identical to the pre-M3 ``max(floor, ceil(cost))`` at
        markup 1.0. The ceil is ``Decimal(str(...))``-based, so float noise never adds a
        credit. The flat floor applies when proportional billing is off, when the loop
        recorded no valid cost (a gate-owned turn, the R1 bypass, a legacy loop; a
        non-finite number or a ``bool``, which would crash ``Decimal(str(True))``), and
        for an ``unpriced`` basis: a priceless turn is never guessed at.

        A proportional amount above ``max_turn_credits`` is clamped to it (a pricing
        bug must never bill thousands of credits) and a WARNING names both numbers.
        The clamp touches only the amount; the recorded cost stays the true one.
        """
        cost_raw = getattr(loop, "last_turn_cost_cents", None)
        basis_raw = getattr(loop, "last_turn_cost_basis", None)
        priced_cost: float | None = None
        priced_basis: str | None = None
        if (
            not isinstance(cost_raw, bool)
            and isinstance(cost_raw, (int, float))
            and math.isfinite(cost_raw)
            and isinstance(basis_raw, str)
        ):
            priced_cost = float(cost_raw)
            priced_basis = basis_raw
        floor = self._credits_per_turn if self._floored else 0
        if not self._proportional_credits or priced_cost is None or priced_basis == "unpriced":
            return TurnCharge(
                amount=floor,
                reason=self._reason,
                cost_cents=priced_cost,
                cost_basis=priced_basis,
                proportional=False,
            )
        charge = credits_charged(
            provider_cents=priced_cost,
            infra_flat_cents=0.0,
            markup=self._billing_config.credit_markup,
            floor=floor,
        )
        if self._max_turn_credits > 0 and charge > self._max_turn_credits:
            _log.warning(
                "turn charge clamped to the sanity ceiling: computed={computed} "
                "ceiling={ceiling} basis={basis}",
                computed=charge,
                ceiling=self._max_turn_credits,
                basis=priced_basis,
            )
            charge = self._max_turn_credits
        return TurnCharge(
            amount=charge,
            reason=f"{self._reason}:{priced_basis}",
            cost_cents=priced_cost,
            cost_basis=priced_basis,
            proportional=True,
        )

    def charge(
        self,
        loop: object,
        *,
        owner_id: str,
        conversation_id: str,
        billing_key: str | None = None,
    ) -> TurnCharged | None:
        """Charge the turn ``loop`` just ran; never raises for an empty balance.

        With ``billing_key`` the idempotent deduct runs (one ledger row per key, so a
        re-run charges nothing); without it the plain deduct. Returns the full charge
        and the new balance when it went through (the chat worker fires the Pro
        auto-top-up from it), else ``None``.

        The turn already ran, so a refusal never discards it (Spec R2 F-04). A rejected
        PROPORTIONAL charge captures whatever balance is left instead of nothing (Spec
        M2 review C1); the flat floor keeps the classic all-or-nothing reject. A day-cap
        refusal is already audited by the policy and is logged here (M2 review I3).
        """
        if self._policy is None or self._engine is None:
            return None
        policy = self._policy
        engine = self._engine
        priced = self.price(loop)
        if priced.amount <= 0 and not self._floored:
            return None  # nothing to charge (an unfloored zero-cost turn writes no row)
        try:
            if billing_key is None:
                new_balance = policy.deduct(
                    rls_engine=engine,
                    user_id=owner_id,
                    amount=priced.amount,
                    reason=priced.reason,
                    cost_cents=priced.cost_cents,
                    cost_basis=priced.cost_basis,
                )
            else:
                new_balance = policy.deduct_idempotent(
                    rls_engine=engine,
                    user_id=owner_id,
                    amount=priced.amount,
                    reason=priced.reason,
                    billing_key=billing_key,
                    cost_cents=priced.cost_cents,
                    cost_basis=priced.cost_basis,
                )
        except CreditsExhaustedError:
            if self._proportional_credits and priced.proportional:
                self._capture_shortfall(
                    priced,
                    owner_id=owner_id,
                    conversation_id=conversation_id,
                    billing_key=billing_key,
                )
            else:
                _log.warning(
                    "post-turn billing skipped: insufficient credits to bill the completed turn "
                    "(balance floored at 0); owner={owner} conversation={conv} amount={amount}",
                    owner=owner_id,
                    conv=conversation_id,
                    amount=priced.amount,
                )
            return None
        except DailySpendCapExceededError:
            _log.warning(
                "post-turn billing skipped: daily spend cap reached (refusal already "
                "audited); owner={owner} conversation={conv} amount={amount}",
                owner=owner_id,
                conv=conversation_id,
                amount=priced.amount,
            )
            return None
        return TurnCharged(amount=priced.amount, new_balance=new_balance)

    def _capture_shortfall(
        self,
        priced: TurnCharge,
        *,
        owner_id: str,
        conversation_id: str,
        billing_key: str | None,
    ) -> None:
        """Capture whatever balance remains instead of nothing (Spec M2 review C1).

        Called only after the full proportional charge was rejected. With
        ``billing_key`` the capture is the idempotent one under the same key (the
        rejected deduct rolled back, so the key is still free). A day-cap refusal here
        is caught too (I3), so the caller's work is never interrupted by it.
        """
        if self._policy is None or self._engine is None:
            return
        try:
            if billing_key is None:
                captured, _new_balance = self._policy.capture_up_to(
                    rls_engine=self._engine,
                    user_id=owner_id,
                    amount=priced.amount,
                    reason=priced.reason,
                    cost_cents=priced.cost_cents,
                    cost_basis=priced.cost_basis,
                )
            else:
                captured, _new_balance = self._policy.capture_up_to_idempotent(
                    rls_engine=self._engine,
                    user_id=owner_id,
                    amount=priced.amount,
                    reason=priced.reason,
                    billing_key=billing_key,
                    cost_cents=priced.cost_cents,
                    cost_basis=priced.cost_basis,
                )
        except DailySpendCapExceededError:
            _log.warning(
                "post-turn billing skipped: daily spend cap reached while capturing a "
                "shortfall (refusal already audited); owner={owner} conversation={conv} "
                "amount={amount}",
                owner=owner_id,
                conv=conversation_id,
                amount=priced.amount,
            )
            return
        _log.warning(
            "post-turn billing partially captured: balance exhausted mid-charge, "
            "{captured}/{amount} credits captured (floored at 0); owner={owner} "
            "conversation={conv} reason={reason}",
            captured=captured,
            amount=priced.amount,
            owner=owner_id,
            conv=conversation_id,
            reason=priced.reason,
        )


def build_turn_charger(
    *,
    config: APIConfig,
    credits_policy: CreditsPolicy | None,
    rls_engine: Engine | None,
    reason: str,
    floored: bool = True,
) -> TurnCharger:
    """A charger over the same ``APIConfig`` knobs the chat registry is built from.

    ``build_chat_turn_registry`` reads ``credits_per_turn``, ``proportional_credits``
    and ``max_turn_credits`` from the config and a default ``BillingConfig``; this
    reads the same four, so a delegated turn can never be priced by other knobs than
    the chat turn it is (the R9-079 lesson: one source for every billing input).
    """
    return TurnCharger(
        credits_policy=credits_policy,
        rls_engine=rls_engine,
        reason=reason,
        credits_per_turn=config.credits_per_turn,
        proportional_credits=config.proportional_credits,
        max_turn_credits=config.max_turn_credits,
        billing_config=BillingConfig(),
        floored=floored,
    )
