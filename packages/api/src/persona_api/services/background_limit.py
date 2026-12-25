"""What background work costs a person in a month (R9-094).

Background work is work nobody asked for at that moment: a persona that speaks first, memory
building, renaming a chat, and the steps of routines, event watches and tasks a persona
started by itself. This module is the one place that says

* which group every ledger reason belongs to (:data:`LEDGER_GROUPS`),
* when a person's month begins (:func:`month_window`),
* what was spent in it, and how much of that was background work (:func:`month_usage`),
* whether a task step is background work (:func:`is_background_step`).

The sums are read from the ledger every time. There is no counter that could drift from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from dateutil.relativedelta import relativedelta
from persona.billing.plans import Plan, default_plan, entitled_plan_code, get_plan
from persona.errors import ScheduleNotFoundError
from persona.tasks import Revived, TaskKind, UserDispatch, UserReply
from sqlalchemy import func, select

from persona_api.db.engine import aware_utc, rls_connection
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import subscription as subscription_t

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from persona.tasks import ResumeTrigger, Task
    from sqlalchemy import Engine

    from persona_api.schedules.store import ScheduleStore

__all__ = [
    "BACKGROUND_STEP_REASON",
    "LEDGER_GROUPS",
    "PERSONA_STARTED_PREFIX",
    "STEP_REASON",
    "LedgerGroup",
    "Month",
    "MonthUsage",
    "SourceSpend",
    "is_background_step",
    "month_usage",
    "month_window",
    "unmetered_month",
]

#: The ledger reason of a task step the person asked for, and of one that ran by itself.
STEP_REASON: Final = "task_leg"
BACKGROUND_STEP_REASON: Final = "task_leg_background"

#: How the id of a task begins that came from a persona's own suggestion. Such a task is booked
#: for one time too, so only its id tells it from a booking the person made.
PERSONA_STARTED_PREFIX: Final = "itask_"

#: What :attr:`SourceSpend.cost_basis` says when the rows of one source were priced differently.
_MIXED_BASIS: Final = "mixed"


class LedgerGroup(StrEnum):
    """What a ledger row is, seen from the person who pays."""

    BACKGROUND = "background"
    ASKED_FOR = "asked_for"
    #: Credits that came in. Never part of what was spent.
    NOT_SPENDING = "not_spending"


#: Every reason the code writes to the ledger, by the part before its first colon. A reason
#: that is missing here fails ``test_every_ledger_reason_has_a_group``.
LEDGER_GROUPS: Final[Mapping[str, LedgerGroup]] = MappingProxyType(
    {
        reason: group
        for group, reasons in {
            LedgerGroup.BACKGROUND: (
                "episodic_consolidation",
                "initiative_deferred_flush",
                "initiative_event_candidate",
                "initiative_scan",
                "synthesis",
                BACKGROUND_STEP_REASON,
                "title_refresh",
            ),
            LedgerGroup.ASKED_FOR: (
                "agentic_run",
                "avatar_gen",
                "chat_turn",
                "chat_turn_delegated",
                "file_extract",
                "file_extract_sandbox",
                "image_chat",
                "image_chat_pre",
                "image_chat_refund",
                "image_chat_trueup",
                "image_gen",
                "image_gen_pre",
                "image_gen_refund",
                "image_gen_trueup",
                "persona_authoring",
                "persona_authoring_refine",
                "persona_capability_recommend",
                "persona_tool_recommend",
                "sandbox",
                "sms_segments",
                STEP_REASON,
                "voice",
                "voice_pick",
            ),
            LedgerGroup.NOT_SPENDING: ("auto_topup", "payg_topup", "subscription_renewal"),
        }.items()
        for reason in reasons
    }
)


@dataclass(frozen=True, slots=True)
class Month:
    """A person's month: ``start`` belongs to it, ``end`` is the start of the next one."""

    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class SourceSpend:
    """What one source cost in the month.

    Attributes:
        source: The ledger reason without its price basis, such as ``chat_turn``.
        credits: Credits spent. A refund has a source of its own and counts below zero.
        events: How many ledger rows that is.
        cost_cents: What the providers charged, or ``None`` when no row recorded it.
        cost_basis: How it was priced: the one basis of all rows, ``"mixed"``, or ``None``.
    """

    source: str
    credits: int
    events: int
    cost_cents: float | None
    cost_basis: str | None


@dataclass(frozen=True, slots=True)
class MonthUsage:
    """One person's month. ``month_credits`` is ``None`` where nothing is metered."""

    month: Month
    month_credits: int | None
    spent: tuple[SourceSpend, ...]
    background_used: int


def month_window(period_start: datetime | None, *, now: datetime) -> Month:
    """The month ``now`` falls in.

    Without ``period_start`` (Free) it is the calendar month in UTC, like the free credits.
    With one it runs from the last monthly return of that day. The returns are counted from
    ``period_start`` itself, so a plan bought on the 31st comes back to the 31st after a short
    month, and a renewal event that never arrived does not stretch the month.
    """
    now = now.astimezone(UTC)
    if period_start is None:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return Month(start=start, end=start + relativedelta(months=1))
    anchor = period_start.astimezone(UTC)
    months = (now.year - anchor.year) * 12 + now.month - anchor.month
    if anchor + relativedelta(months=months) > now:
        months -= 1
    return Month(
        start=anchor + relativedelta(months=months),
        end=anchor + relativedelta(months=months + 1),
    )


def unmetered_month(*, now: datetime) -> MonthUsage:
    """The answer where nothing is metered (self-hosted): no credits, no spending, no query."""
    return MonthUsage(
        month=month_window(None, now=now), month_credits=None, spent=(), background_used=0
    )


def month_usage(rls_engine: Engine, *, user_id: str, now: datetime) -> MonthUsage:
    """What ``user_id`` spent since their month began, by source.

    The month and its credits follow the plan the person is entitled to now: after a failed
    payment that is Free, whatever the subscription row still names.
    """
    with rls_connection(rls_engine, user_id) as conn:
        subscription = conn.execute(
            select(
                subscription_t.c.plan_code,
                subscription_t.c.status,
                subscription_t.c.current_period_start,
            ).where(subscription_t.c.user_id == user_id)
        ).first()
        plan_code, status, period_start = subscription or (None, None, None)
        plan = _entitled_plan(plan_code, status)
        month = month_window(None if plan.is_default else aware_utc(period_start), now=now)
        rows = conn.execute(
            select(
                credit_transactions_t.c.reason,
                credit_transactions_t.c.cost_basis,
                func.sum(credit_transactions_t.c.delta),
                func.count(),
                func.sum(credit_transactions_t.c.cost_cents),
            )
            .where(
                credit_transactions_t.c.user_id == user_id,
                credit_transactions_t.c.created_at >= month.start,
            )
            .group_by(credit_transactions_t.c.reason, credit_transactions_t.c.cost_basis)
        ).all()
    spent = _by_source(
        SourceSpend(
            source=_source(reason),
            credits=-int(delta),
            events=int(events),
            cost_cents=None if cost is None else float(cost),
            cost_basis=basis,
        )
        for reason, basis, delta, events, cost in rows
    )
    return MonthUsage(
        month=month,
        month_credits=plan.included_allowance_credits,
        spent=spent,
        background_used=sum(
            s.credits for s in spent if LEDGER_GROUPS.get(s.source) is LedgerGroup.BACKGROUND
        ),
    )


def is_background_step(
    task: Task, trigger: ResumeTrigger, *, schedules: ScheduleStore | None
) -> bool:
    """Whether this step of ``task`` is work nobody asked for at that moment.

    A step the person set going (their answer, their dispatch, Resume) never is. For any other
    the schedule decides, since an edit in the calendar changes that and not the task's kind,
    and a booking made before kinds were told apart is standing: a routine is background work,
    a booking for one time is not. The kind decides where there is no schedule (a watch), and
    for a task a persona started by itself, which runs once like a booking.
    """
    if isinstance(trigger, (UserReply, UserDispatch, Revived)):
        return False
    standing = task.kind is TaskKind.STANDING
    if standing and task.id.startswith(PERSONA_STARTED_PREFIX):
        return True
    if task.schedule_id is None or schedules is None:
        return standing
    try:
        schedule = schedules.get(task.owner_id, task.schedule_id)
    except ScheduleNotFoundError:
        return standing
    return schedule.recurrence is not None


def _source(reason: str) -> str:
    """``task_leg:estimate_static:shortfall`` is ``task_leg``: the part before the first colon."""
    return reason.split(":", 1)[0]


def _entitled_plan(plan_code: str | None, status: str | None) -> Plan:
    """The plan the person may use now; Free without a row, a payment or a known plan."""
    try:
        return get_plan(entitled_plan_code(plan_code, status))
    except (KeyError, ValueError):
        return default_plan()


def _by_source(sums: Iterable[SourceSpend]) -> tuple[SourceSpend, ...]:
    """Add the sums up per source, by name, without the credits that came in.

    A source with no group is shown only when it took credits. Hiding a charge would make the
    total untrue, and an unknown row that gave credits is not spending.
    """
    totals: dict[str, SourceSpend] = {}
    for row in sums:
        if LEDGER_GROUPS.get(row.source) is LedgerGroup.NOT_SPENDING:
            continue
        seen = totals.get(row.source)
        totals[row.source] = row if seen is None else _add(seen, row)
    return tuple(
        total
        for source, total in sorted(totals.items())
        if source in LEDGER_GROUPS or total.credits > 0
    )


def _add(a: SourceSpend, b: SourceSpend) -> SourceSpend:
    costs = [cost for cost in (a.cost_cents, b.cost_cents) if cost is not None]
    bases = {basis for basis in (a.cost_basis, b.cost_basis) if basis is not None}
    return SourceSpend(
        source=a.source,
        credits=a.credits + b.credits,
        events=a.events + b.events,
        cost_cents=sum(costs) if costs else None,
        cost_basis=_MIXED_BASIS if len(bases) > 1 else next(iter(bases), None),
    )
