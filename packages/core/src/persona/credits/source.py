"""Where held credits were taken from, so that what is not used can go back there (R9-487).

A hold draws on the monthly amount first and then on bought credits, the pack that runs out
first before the others. What it took is written on its ledger row as a :class:`HoldSource`.
Credits come back in the opposite order, so a hold of 11 of which 3 were used leaves the same
as a charge of 3.

No I/O here: :func:`persona.credits.refund` reads and writes the rows.
"""

from __future__ import annotations

from datetime import date  # noqa: TC003 (Pydantic needs the field type at runtime)

from pydantic import BaseModel, ConfigDict, NonNegativeInt, PositiveInt

__all__ = ["HoldSource", "LotShare"]


class LotShare(BaseModel):
    """Credits of one pack: ``lot`` is the id of its ``payg_grants`` row."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lot: str
    credits: PositiveInt


class HoldSource(BaseModel):
    """What one hold took.

    Attributes:
        monthly: Credits of the monthly amount.
        lots: Bought credits, in the order they were taken.
        day: The UTC day the hold counts toward the daily limit, or ``None`` when it was
            not counted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    monthly: NonNegativeInt
    lots: tuple[LotShare, ...] = ()
    day: date | None = None

    def part(self, amount: int, *, after: int) -> HoldSource:
        """The next ``amount`` credits to give back, when ``after`` came back before."""
        lots: list[LotShare] = []
        skip, left = after, amount
        for share in reversed(self.lots):
            back = min(max(share.credits - skip, 0), left)
            skip = max(skip - share.credits, 0)
            left -= back
            if back:
                lots.append(LotShare(lot=share.lot, credits=back))
        return HoldSource(
            monthly=min(max(self.monthly - skip, 0), left), lots=tuple(lots), day=self.day
        )
