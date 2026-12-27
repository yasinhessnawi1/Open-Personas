"""What a persona picture costs its owner, shared by the request path and the durable queue.

Spec M3 (T3b, D-M3-11) made the owner pay for a persona picture at its real image cost. The
two paths that make one (``routes/personas.py`` and the queue's generator) both hand an
:class:`AvatarPayment` to :func:`persona_api.imagegen.service.generate_avatar`, so this module
is the ONE place that money moves and the two cannot drift.

* **Hold, before the provider.** The estimate is taken with ``deduct_idempotent``, which checks
  the balance and books the daily limit in one step. A refusal means no picture. A check of the
  balance alone was not enough: two personas could both pass it on credits for one picture.
* **Settle, once the persona shows the picture.** Whoever writes ``avatar_url`` settles right
  after it. The hold is trued up to the real price; what is above it is taken as far as the
  balance and the daily limit go, because the person has the picture.
* **Release, when the persona did not get it.** The whole hold goes back, to where it came
  from (R9-487).

**Tries and crashes.** A job runs at least once, so one ``billing_key`` can see several tries.
The ledger ignores a key it has seen, so each try holds under a key of its own
(``<billing_key>:hold:<n>``); otherwise a try after a release would hold nothing and be free.
Settling and releasing a hold use the same second key (``<hold>:close``), so only one of them
ever counts. A try first gives back what a crashed one left held, and takes nothing when an
earlier one was already paid for. A hold nobody comes back for is given back by
:class:`AvatarHoldSweep`.

**Free by choice.** In three rare cases a picture the person did get ends up free, because the
other way out would be to charge for one they may not have: the process died between the write
of ``avatar_url`` and the settlement; a job lost its lease, so a second try gave back the first
one's hold; or the settlement failed twice, so its hold stays open until the sweep returns it.

The ledger calls here are plain synchronous ones on purpose: with no await between them, a
cancel cannot land halfway.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from persona.billing import BillingConfig, credits_charged
from persona.errors import CreditsExhaustedError, DailySpendCapExceededError
from persona.logging import get_logger
from pydantic import BaseModel, ConfigDict
from sqlalchemy import exists, select

from persona_api.db.models import credit_transactions
from persona_api.middleware.rls_context import current_user_id
from persona_api.services.image_cost import estimated_images_charge, generation_cost_cents

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.imagegen import GenerationResult, ImageBackend
    from persona_runtime.cost import CostSource
    from sqlalchemy import Engine

    from persona_api.editions.credits_policy import CreditsPolicy

__all__ = ["AvatarCharge", "AvatarHoldSweep", "AvatarPayment", "require_avatar_credits"]

_LOG = get_logger("api.avatar_billing")

#: Ledger micros per cent (``persona.tasks.MICROS_PER_DOLLAR`` is 10 000 per dollar).
_MICROS_PER_CENT = 100

_HOLD_REASON: Final = "avatar_gen_pre"
_RELEASE_REASON: Final = "avatar_gen_refund"
_HOLD: Final = ":hold:"
_CLOSE: Final = ":close"

#: How many times a settlement is written: one retry, safe because it is keyed.
_WRITE_ATTEMPTS: Final = 2


class AvatarCharge(BaseModel):
    """What one avatar generation cost and what the owner was charged for it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    credits: int
    cost_cents: float
    cost_basis: str


def _price_before(backend: ImageBackend, *, image_credit_floor: int) -> int:
    """What one picture should cost. A model that tells its price only afterwards: the floor."""
    return estimated_images_charge(
        1,
        provider=backend.provider_name,
        model=backend.model_name,
        markup=BillingConfig().credit_markup,
        floor=image_credit_floor,
    )


def require_avatar_credits(
    *,
    credits_policy: CreditsPolicy | None,
    rls_engine: Engine,
    backend: ImageBackend,
    image_credit_floor: int,
    owner_id: str,
) -> None:
    """Refuse a press its owner cannot pay for, before a job starts.

    This only looks, so the person gets the answer at once. What keeps a picture from being
    made for free is the hold :class:`AvatarPayment` takes right before the provider call.

    Raises:
        CreditsExhaustedError: The balance does not cover one picture (402, as in chat).
    """
    if credits_policy is None:
        return
    price = _price_before(backend, image_credit_floor=image_credit_floor)
    balance = credits_policy.require_credits(rls_engine=rls_engine, user_id=owner_id)
    if balance < price:
        raise CreditsExhaustedError(context={"amount": str(price), "spendable": str(balance)})


class AvatarPayment:
    """The money of one try at one picture: ``hold``, then ``settle`` or ``release``.

    Args:
        credits_policy: The edition's credits policy, or ``None`` when the caller has no
            billing seam composed: nothing is held or charged then.
        rls_engine: The owner-scoped engine the ledger writes run on.
        cost_source: Pricing metadata for the estimate fallback; ``None`` means only a
            response-side actual can price the call.
        image_credit_floor: The minimum credits any image costs.
        owner_id: The persona owner, who pays.
        billing_key: What the picture is charged under; the same for every try at it.
    """

    def __init__(
        self,
        *,
        credits_policy: CreditsPolicy | None,
        rls_engine: Engine,
        cost_source: CostSource | None,
        image_credit_floor: int,
        owner_id: str,
        billing_key: str,
    ) -> None:
        self._policy = credits_policy
        self._engine = rls_engine
        self._cost_source = cost_source
        self._floor = image_credit_floor
        self._owner_id = owner_id
        self._key = billing_key
        self._hold_key: str | None = None
        self._held = 0
        #: What the picture was charged; ``None`` until it is settled.
        self.charge: AvatarCharge | None = None

    def hold(self, backend: ImageBackend) -> None:
        """Take the estimate, or refuse the picture.

        Raises:
            CreditsExhaustedError: The balance does not cover one picture.
            DailySpendCapExceededError: It would go past the owner's daily limit.
        """
        if self._policy is None:
            return
        entries = self._entries(self._policy)
        for key, delta in entries.items():
            if _is_hold(key) and f"{key}{_CLOSE}" not in entries:
                _give_back(self._policy, self._engine, self._owner_id, key, -delta)
        # Read again: a try still running elsewhere may have settled instead.
        entries = self._entries(self._policy)
        if sum(entries.values()) < 0:
            return  # paid for by a try that stopped before the persona got its picture
        amount = _price_before(backend, image_credit_floor=self._floor)
        key = f"{self._key}{_HOLD}{sum(map(_is_hold, entries)) + 1}"
        self._policy.deduct_idempotent(
            rls_engine=self._engine,
            user_id=self._owner_id,
            amount=amount,
            reason=_HOLD_REASON,
            billing_key=key,
        )
        self._hold_key, self._held = key, amount

    def settle(self, result: GenerationResult) -> None:
        """True the hold up to what the picture cost. Never raises: the person has it."""
        if self._policy is None:
            return
        try:
            self._settle(self._policy, result)
        except Exception as exc:  # noqa: BLE001 - logged; the person keeps the picture
            _LOG.warning(
                "avatar charge could not be settled key={key} error={error}",
                key=self._hold_key,
                error=type(exc).__name__,
            )

    def cost_micros(self, result: GenerationResult) -> int:
        """What the picture cost us, for the job's meter, whether or not anybody pays for it."""
        if self._policy is None:
            return 0
        try:
            cents, _ = generation_cost_cents(result, cost_source=self._cost_source)
        except Exception as exc:  # noqa: BLE001 - logged; a meter must not cost the picture
            _LOG.warning("avatar cost could not be read error={error}", error=type(exc).__name__)
            return 0
        return round(cents * _MICROS_PER_CENT)

    def _settle(self, policy: CreditsPolicy, result: GenerationResult) -> None:
        # Priced exactly as the request path's true-up prices an image: the call's own cost
        # when it has one, else the registry's per-image price times the images returned.
        # The avatar asks for one image, so today that is one image's price (R9-198).
        cost_cents, basis = generation_cost_cents(result, cost_source=self._cost_source)
        if basis == "unpriced":
            _LOG.warning(
                "avatar billed at the floor: no provider cost and no pricing row "
                "provider={provider} model={model}",
                provider=result.provider,
                model=result.model,
            )
        real = credits_charged(
            provider_cents=cost_cents,
            infra_flat_cents=0.0,
            markup=BillingConfig().credit_markup,
            floor=self._floor,
        )
        hold_key = self._hold_key
        if hold_key is None:  # an earlier try was paid for
            self.charge = AvatarCharge(credits=0, cost_cents=cost_cents, cost_basis=str(basis))
            return
        above = real - self._held

        def write(amount: int) -> None:
            key = f"{hold_key}{_CLOSE}"
            if amount < 0:
                _twice(
                    lambda: policy.refund(
                        rls_engine=self._engine,
                        user_id=self._owner_id,
                        amount=-amount,
                        reason=f"avatar_gen_trueup:{basis}",
                        hold_key=hold_key,
                        billing_key=key,
                        cost_cents=cost_cents,
                        cost_basis=basis,
                    )
                )
                return
            _twice(
                lambda: policy.capture_up_to_idempotent(
                    rls_engine=self._engine,
                    user_id=self._owner_id,
                    amount=amount,
                    reason=f"avatar_gen:{basis}",
                    billing_key=key,
                    cost_cents=cost_cents,
                    cost_basis=basis,
                )
            )

        try:
            write(above)
        except DailySpendCapExceededError:
            # The hold was inside the limit and only the rest is past it. The hold must still
            # be closed: left open, the sweep would give it back and the picture be free.
            write(0)
            real = self._held
        self.charge = AvatarCharge(credits=real, cost_cents=cost_cents, cost_basis=str(basis))

    def release(self) -> None:
        """Give the hold back: the persona got no picture. Never raises; the sweep tries again."""
        if self._policy is None or self._hold_key is None:
            return
        try:
            _give_back(self._policy, self._engine, self._owner_id, self._hold_key, self._held)
            self._hold_key = None
        except Exception as exc:  # noqa: BLE001 - logged; must not hide why there is no picture
            _LOG.warning(
                "avatar hold could not be given back yet key={key} error={error}",
                key=self._hold_key,
                error=type(exc).__name__,
            )

    def _entries(self, policy: CreditsPolicy) -> dict[str, int]:
        """The ledger rows of this picture. The bare key is how a picture was charged before."""
        rows = policy.keyed_entries(
            rls_engine=self._engine, user_id=self._owner_id, key_prefix=self._key
        )
        return {
            key: delta
            for key, delta in rows.items()
            if key == self._key or key.startswith(f"{self._key}{_HOLD}")
        }


class AvatarHoldSweep:
    """Gives back the holds of pictures nobody came back for. A worker maintenance hook.

    That is a process that died while it drew a picture in the request path, which has no
    second try, or a job that ran out of tries by crashing. A live try takes seconds, so a hold
    older than ``GRACE`` has none. The worker calls this every few seconds and it looks once an
    hour, the first time at the start.

    ``platform_engine`` sees every owner's rows; the credits go back on ``rls_engine`` in the
    owner's own scope, as every other return does.
    """

    GRACE = timedelta(hours=1)
    EVERY = timedelta(hours=1)

    def __init__(
        self,
        *,
        platform_engine: Engine,
        rls_engine: Engine,
        credits_policy: CreditsPolicy,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._platform_engine = platform_engine
        self._rls_engine = rls_engine
        self._policy = credits_policy
        self._clock = clock
        self._last: datetime | None = None

    def __call__(self) -> int:
        now = self._clock()
        if self._last is not None and now - self._last < self.EVERY:
            return 0
        self._last = now
        hold, close = credit_transactions.alias(), credit_transactions.alias()
        with self._platform_engine.connect() as conn:
            stranded = conn.execute(
                select(hold.c.user_id, hold.c.billing_key, hold.c.delta).where(
                    hold.c.reason == _HOLD_REASON,
                    hold.c.created_at < now - self.GRACE,
                    ~exists().where(close.c.billing_key == hold.c.billing_key + _CLOSE),
                )
            ).all()
        given_back = 0
        for owner_id, key, delta in stranded:
            token = current_user_id.set(owner_id)
            try:
                _give_back(self._policy, self._rls_engine, owner_id, key, -delta)
                given_back += 1
            except Exception as exc:  # noqa: BLE001 - per hold: the next is still tried
                _LOG.warning(
                    "stranded avatar hold could not be given back key={key} error={error}",
                    key=key,
                    error=type(exc).__name__,
                )
            finally:
                current_user_id.reset(token)
        if given_back:
            _LOG.info("stranded avatar holds given back count={count}", count=given_back)
        return given_back


def _is_hold(key: str) -> bool:
    return _HOLD in key and not key.endswith(_CLOSE)


def _give_back(
    policy: CreditsPolicy, engine: Engine, owner_id: str, hold_key: str, amount: int
) -> None:
    _twice(
        lambda: policy.refund(
            rls_engine=engine,
            user_id=owner_id,
            amount=amount,
            reason=_RELEASE_REASON,
            hold_key=hold_key,
            billing_key=f"{hold_key}{_CLOSE}",
        )
    )


def _twice(write: Callable[[], object]) -> None:
    """Run a keyed ledger write, again if it failed. A refusal is an answer, not a failure."""
    for attempt in range(1, _WRITE_ATTEMPTS + 1):
        try:
            write()
        except DailySpendCapExceededError:
            raise
        except Exception:
            if attempt == _WRITE_ATTEMPTS:
                raise
        else:
            return
