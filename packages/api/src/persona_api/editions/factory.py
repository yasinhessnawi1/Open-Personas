"""Edition selection (Spec 33, D-33-1): build the seam impls from config.

A single ``PERSONA_EDITION`` switch picks the ``OwnerResolver`` and
``CreditsPolicy`` implementations at the app factory. Call sites consume the
selected interface from ``app.state`` — no scattered ``if edition`` checks.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from persona.logging import get_logger

from persona_api.config import Edition
from persona_api.editions.credits_policy import (
    CreditsPolicy,
    MeteredCreditsPolicy,
    ReportingCreditsPolicy,
    UnlimitedCreditsPolicy,
)
from persona_api.editions.owner_resolver import (
    CloudOwnerResolver,
    CommunityOwnerResolver,
    OwnerResolver,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy import Engine

    from persona_api.billing import StripeGateway
    from persona_api.config import APIConfig
    from persona_api.realtime.channel import UserEventChannel
    from persona_api.services.background_limit import BackgroundGate, HeldUntil, MayStart

__all__ = [
    "build_background_credits_policy",
    "build_background_gate",
    "build_background_hold",
    "build_credits_policy",
    "build_held_release",
    "build_owner_resolver",
    "build_stripe_gateway",
    "has_background_limit",
]

_log = get_logger("api.editions.factory")


def build_owner_resolver(config: APIConfig) -> OwnerResolver:
    """The edition's request-ownership resolver (§2.1)."""
    if config.edition is Edition.cloud:
        return CloudOwnerResolver()
    return CommunityOwnerResolver(
        owner_id=config.community_owner_id, email=config.community_owner_email
    )


def build_credits_policy(config: APIConfig) -> CreditsPolicy:
    """The edition's credits policy (§2.2).

    Spec R7 (R7-D-6): cloud's metered policy carries the per-UTC-day spend cap
    (``CREDITS_MAX_PER_DAY``); community's :class:`UnlimitedCreditsPolicy` no-ops, so
    the cap never applies to a self-host install.
    """
    if config.edition is Edition.cloud:
        return MeteredCreditsPolicy(
            daily_cap=config.credits_max_per_day, background_limit=has_background_limit(config)
        )
    return UnlimitedCreditsPolicy()


def build_background_credits_policy(config: APIConfig, *, rls_engine: Engine) -> CreditsPolicy:
    """The credits policy of work that no open chat or page waits for (R9-418).

    The same policy, and a charge that takes a balance below the auto-top-up line reports it.
    Only where payments are on, because without them no worker takes the reported job, and only
    where background work has a limit: the owner allowed it to start a purchase on that
    condition (D-OWNER-12-27-d).
    """
    if not (has_background_limit(config) and config.stripe_billing_active()):
        return build_credits_policy(config)
    # Here and not above: the queue and the billing package import this package.
    from persona_api.billing.topup_trigger import (  # noqa: PLC0415
        ASKED_FOR_SOURCE,
        BACKGROUND_SOURCE,
        crosses_auto_topup_line,
        queue_topup_trigger,
    )
    from persona_api.jobs.queue import JobQueue  # noqa: PLC0415
    from persona_api.services.background_limit import is_background_reason  # noqa: PLC0415

    queue = JobQueue(rls_engine)
    background = queue_topup_trigger(queue, source=BACKGROUND_SOURCE)
    asked_for = queue_topup_trigger(queue, source=ASKED_FOR_SOURCE)

    def report(
        *, user_id: str, reason: str, billing_key: str, old_balance: int, new_balance: int
    ) -> None:
        if crosses_auto_topup_line(old_balance, new_balance):
            trigger = background if is_background_reason(reason) else asked_for
            trigger(
                owner_id=user_id,
                job_id=billing_key,
                old_balance=old_balance,
                new_balance=new_balance,
            )

    return ReportingCreditsPolicy(
        daily_cap=config.credits_max_per_day, background_limit=True, report=report
    )


def has_background_limit(config: APIConfig) -> bool:
    """Whether this install limits background work: cloud, and switched on (R9-094)."""
    return config.edition is Edition.cloud and config.background_limit_enabled


def build_background_gate(
    config: APIConfig, *, rls_engine: Engine, event_channel: UserEventChannel | None = None
) -> MayStart:
    """What every start of background work asks first (R9-094).

    The limit exists in the cloud edition with ``PERSONA_BACKGROUND_LIMIT_ENABLED`` on.
    Anywhere else the answer is always yes, and nothing is read or written for it.
    """
    # Here and not above: the services import the credits policy of this package.
    from persona_api.services.background_limit import always_open  # noqa: PLC0415

    gate = _the_limit(config, rls_engine=rls_engine, event_channel=event_channel)
    return always_open if gate is None else gate.may_start


def build_background_hold(
    config: APIConfig, *, rls_engine: Engine, event_channel: UserEventChannel | None = None
) -> HeldUntil | None:
    """The same gate for work that waits instead of being left out: memory, a task's step.

    ``None`` where there is no limit, so that nothing is read to find out what is background.
    """
    gate = _the_limit(config, rls_engine=rls_engine, event_channel=event_channel)
    return None if gate is None else gate.held_until


def build_held_release(config: APIConfig, *, rls_engine: Engine) -> Callable[[str], None] | None:
    """What the worker does once it held an owner's job: look if the limit was lifted meanwhile.

    ``None`` where there is no limit, since nothing is held there.
    """
    from persona_api.jobs.queue import JobQueue  # noqa: PLC0415
    from persona_api.services.background_limit import release_if_lifted  # noqa: PLC0415

    held_until = build_background_hold(config, rls_engine=rls_engine)
    if held_until is None:
        return None
    return partial(release_if_lifted, JobQueue(rls_engine), held_until=held_until)


def _the_limit(
    config: APIConfig, *, rls_engine: Engine, event_channel: UserEventChannel | None
) -> BackgroundGate | None:
    if not has_background_limit(config):
        return None
    from persona_api.services.background_limit import BackgroundGate  # noqa: PLC0415

    return BackgroundGate(rls_engine, event_channel=event_channel)


def build_stripe_gateway(config: APIConfig) -> StripeGateway | None:
    """The Stripe gateway when billing is ACTIVE, else ``None`` (Spec M4, T2a).

    Mirrors :func:`build_credits_policy`'s edition seam: billing is constructed ONLY
    when ``config.stripe_billing_active()`` (cloud + ``PERSONA_BILLING_STRIPE_ENABLED``
    + a secret key). Community and flag-off return ``None`` — ZERO Stripe, and the
    ``stripe`` SDK is never imported (``StripeGateway`` lazy-imports it, and this
    factory only imports+constructs it on the active path). M4 ships dark until the
    owner supplies live keys and flips the flag.
    """
    if not config.stripe_billing_active():
        return None
    from persona_api.billing import StripeGateway  # noqa: PLC0415 — active path only
    from persona_api.billing.autotopup import AUTO_TOPUP_PACK_KEY  # noqa: PLC0415

    # R9-177 B9: the off-session auto top-up bills the SAME pack Price the Checkout path
    # sells, as a taxed invoice. Unset means the top-up refuses at the call, loudly, rather
    # than inventing an untaxed amount; say so once at boot instead of once per crossing.
    autotopup_price_id = config.stripe_price_for_pack(AUTO_TOPUP_PACK_KEY)
    if not autotopup_price_id:
        _log.warning(
            "billing is active but the auto top-up pack Price is not configured; "
            "auto top-ups will not charge until PERSONA_STRIPE_PRICE_PACK_{} is set",
            AUTO_TOPUP_PACK_KEY,
        )
    return StripeGateway(
        secret_key=config.stripe_secret_key,
        publishable_key=config.stripe_publishable_key,
        webhook_secret=config.stripe_webhook_secret,
        autotopup_price_id=autotopup_price_id,
    )
