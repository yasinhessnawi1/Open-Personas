"""What one image generation call cost us, and what the person pays for it (R9-198, R9-310).

There are two ways to know, and they are priced on different bases:

* **The whole call.** ``compute_turn_cost`` prices the result's own reported cost (the
  OpenRouter ``usage.cost`` actual) or, failing that, its token usage. Either figure already
  covers every image the call produced, so it is used as is.
* **One image.** A backend that reports neither (openai, fal, cloudflare, nvidia) is priced
  from its registry row, and a row's price is for ONE image. That price is multiplied by the
  number of images the provider actually RETURNED, which is what it billed us for. The count
  requested is deliberately not used: a provider may send back fewer than were asked for,
  and a person should not pay for an image that never arrived.

The multiplication lives here, at the charge site, and not in the price table: the table
states a unit price, and how many units a call produced is a fact about the call. Before
this, the per-image price went straight into the charge, so a two-image request paid for
one. The request path's true-up and the avatar charge both price through this one function
so the rule cannot drift between them again.

What the person pays follows from it in :func:`saved_images_charge`: only the images that
were saved, because an image nobody can open is worth nothing to them. The cost itself is
recorded whole either way, since the provider billed us for every image it made.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona.billing import credits_charged
from persona.billing.image_pricing import image_cents
from persona_runtime.cost import CENTS_ROUND_DECIMALS, compute_turn_cost

if TYPE_CHECKING:
    from persona.billing.basis import CostBasis
    from persona.imagegen import GenerationResult
    from persona_runtime.cost import CostSource

__all__ = ["estimated_images_charge", "generation_cost_cents", "saved_images_charge"]


def generation_cost_cents(
    result: GenerationResult, *, cost_source: CostSource | None
) -> tuple[float, CostBasis]:
    """The provider cost in cents of the whole generation call, and its basis.

    A cost the call reported or that its token usage prices is returned unchanged. Only
    the per-image registry fallback is scaled, by ``len(result.images)``. ``unpriced``
    comes back as ``(0.0, "unpriced")`` and the caller keeps its floor.

    The per-token leg runs with its unpriced warning off (R9-351). A miss there is not an
    unpriced charge: the per-image row prices it next, and when that misses too every
    caller logs its own "billed at the floor" warning naming the provider and model. Left
    on, a priced Cloudflare avatar logged "turn recorded unpriced" in the same second its
    ledger row recorded the price. The price itself is unchanged.
    """
    cost_cents, basis = compute_turn_cost(
        provider=result.provider,
        model=result.model,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        actual_cost_usd=result.cost_usd,
        source=cost_source,
        warn_unpriced=False,
    )
    if basis != "unpriced":
        return cost_cents, basis
    per_image_cents, basis = image_cents(result.provider, model=result.model)
    # Rounded the way every other cents figure is, so a count above two cannot leave a
    # float noise bit that the credit ceil would turn into an extra credit.
    return round(per_image_cents * len(result.images), CENTS_ROUND_DECIMALS), basis


def estimated_images_charge(
    count: int, *, provider: str, model: str, markup: float, floor: int
) -> int:
    """What ``count`` images should cost a person, in credits, before any exist.

    The registry's per-image price times the count asked for, floored. A backend with
    no row (OpenRouter reports its actual only afterwards) comes out at the floor, which
    is all that can be said before the call without guessing a price.
    """
    per_image_cents, _ = image_cents(provider, model=model)
    return credits_charged(
        provider_cents=per_image_cents * count,
        infra_flat_cents=0.0,
        markup=markup,
        floor=floor,
    )


def saved_images_charge(
    result: GenerationResult, *, cost_cents: float, saved: int, markup: float, floor: int
) -> int:
    """The credits a person pays for the ``saved`` images of one call; nothing for none.

    ``cost_cents`` is what the whole call cost us. The images of one call have the same size
    and quality, so each stands for an equal part of it, and the person pays the saved parts
    through the credit formula. ``floor`` is the minimum for a call that left them an image.
    """
    if saved == 0:
        return 0
    return credits_charged(
        provider_cents=round(cost_cents * saved / len(result.images), CENTS_ROUND_DECIMALS),
        infra_flat_cents=0.0,  # infra via the credit floor (D-M3-4 amendment)
        markup=markup,
        floor=floor,
    )
