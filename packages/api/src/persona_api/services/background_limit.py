"""What background work costs a person in a month (R9-094).

Background work is work nobody asked for at that moment: a persona that speaks first, memory
building, renaming a chat, and the steps of routines, event watches and tasks a persona
started by itself. This module is the one place that says

* which group every ledger reason belongs to (:data:`LEDGER_GROUPS`),
* when a person's month begins (:func:`month_window`),
* what was spent in it, and how much of that was background work (:func:`month_usage`),
* whether a task step is background work (:func:`is_background_step`),
* whether background work may still start this month, and when it goes on if it may not
  (:class:`BackgroundGate`),
* what the person decided about that limit (:func:`choose_background_limit`).

The sums are read from the ledger every time. There is no counter that could drift from it.
"""

from __future__ import annotations

import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from persona.billing.plans import Plan, default_plan, entitled_plan_code, get_plan
from persona.errors import ScheduleNotFoundError
from persona.logging import get_logger
from persona.tasks import Revived, TaskKind, UserDispatch, UserReply
from persona.timezone import resolve_timezone
from sqlalchemy import func, select, update

from persona_api.db.engine import aware_utc, rls_connection
from persona_api.db.models import credit_transactions as credit_transactions_t
from persona_api.db.models import subscription as subscription_t
from persona_api.jobs.queue import release_held_on
from persona_api.services.notifications_service import (
    create_notification,
    publish_notification_created,
)
from persona_api.services.subscription_service import ensure_subscription

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from persona.tasks import ResumeTrigger, Task
    from sqlalchemy import Connection, Engine

    from persona_api.approvals.kill_switch import AutonomyPauseCheck
    from persona_api.jobs.queue import JobQueue
    from persona_api.realtime.channel import UserEventChannel
    from persona_api.schedules.store import ScheduleStore

__all__ = [
    "BACKGROUND_LIMIT",
    "BACKGROUND_STEP_REASON",
    "CATCH_UP_WITHIN",
    "LEDGER_GROUPS",
    "MONTH_WAIT_REASON",
    "PERSONA_STARTED_PREFIX",
    "STEP_REASON",
    "STRANDED_REASON",
    "BackgroundGate",
    "HeldUntil",
    "LedgerGroup",
    "MayStart",
    "Month",
    "MonthUsage",
    "SourceSpend",
    "always_open",
    "catch_up_at",
    "choose_background_limit",
    "has_lifted_limit",
    "is_background_reason",
    "is_background_step",
    "month_usage",
    "month_window",
    "paused_or_at_limit",
    "release_if_lifted",
    "unmetered_month",
    "waiting_text",
]

_log = get_logger("api.background_limit")

#: The word for this limit wherever it leaves a trace: the bell's kind, and the reason in the
#: audit row of a routine that was skipped.
BACKGROUND_LIMIT: Final = "background_limit"

#: Asks whether background work may start for an owner now. ``False`` means the work is left out.
MayStart = Callable[[str], bool]

#: Asks, for an owner and the id of a task or a chat, when work that may not start now goes on.
#: ``None`` means that it may start now. For work that must not be left out.
HeldUntil = Callable[[str, str], datetime | None]

#: When work that waited goes on after the month turned: not at once, because the credits of a
#: paid month come with the invoice and not with the date, and not all together.
_CATCH_UP_AFTER: Final = timedelta(hours=2)
_SPREAD_OVER_PEOPLE: Final = timedelta(hours=6)
_SPREAD_OVER_WORK: Final = timedelta(hours=1)
#: By how long after the month turned everything that waited has come due.
CATCH_UP_WITHIN: Final = _CATCH_UP_AFTER + _SPREAD_OVER_PEOPLE + _SPREAD_OVER_WORK

#: The ledger reason of a task step the person asked for, and of one that ran by itself.
STEP_REASON: Final = "task_leg"
BACKGROUND_STEP_REASON: Final = "task_leg_background"

#: How the id of a task begins that came from a persona's own suggestion. Such a task is booked
#: for one time too, so only its id tells it from a booking the person made.
PERSONA_STARTED_PREFIX: Final = "itask_"

#: What a step is told that was put back because nothing was running it. The person's Resume
#: uses the same kind of trigger, so only this text tells the two apart.
STRANDED_REASON: Final = "nothing was running it, so it was put back where it stopped"

#: Why a step waits for the next month, as its job's row says it. The task page knows by this
#: text that the step waits for the month and not for credits or for the end of a pause.
MONTH_WAIT_REASON: Final = "background work used its credits for this month"

#: The longest a paid period of one month can be. A longer period holds several months.
_ONE_MONTH_AT_MOST: Final = timedelta(days=31)

#: What :attr:`SourceSpend.cost_basis` says when the rows of one source were priced differently.
_MIXED_BASIS: Final = "mixed"


class LedgerGroup(StrEnum):
    """What a ledger row is, seen from the person who pays."""

    BACKGROUND = "background"
    ASKED_FOR = "asked_for"
    #: Credits that came in, or that left with a purchase the person withdrew from. Never part
    #: of what was spent.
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
                "avatar_gen_pre",
                "avatar_gen_refund",
                "avatar_gen_trueup",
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
            LedgerGroup.NOT_SPENDING: (
                "auto_topup",
                "payg_topup",
                "purchase_withdrawal",
                "subscription_renewal",
            ),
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
    """One person's month. ``month_credits`` is ``None`` where nothing is metered.

    The last three are about the limit for background work, and ``None`` where there is none:
    the limit in credits, whether the person has it switched on, and when a pause ends.
    ``paused_until`` is ``None`` too while nothing is paused.
    """

    month: Month
    month_credits: int | None
    spent: tuple[SourceSpend, ...]
    background_used: int
    limit: int | None = None
    limit_enabled: bool | None = None
    paused_until: datetime | None = None


def month_window(
    period_start: datetime | None, *, now: datetime, period_end: datetime | None = None
) -> Month:
    """The month ``now`` falls in.

    Without ``period_start`` (Free) it is the calendar month in UTC, like the free credits.
    With one it is the paid period as it is stored, for as long as that period lasts. The end
    cannot be worked out from the start: a plan bought on the 31st has a period from 28
    February to 31 March, and one month after the 28th is three days too early.

    When the period is over and the renewal event has not arrived, or its end is not known,
    the month runs from the last monthly return of the day the period ended (or began). So a
    missing event does not stretch the month.
    """
    now = now.astimezone(UTC)
    if period_start is None:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return Month(start=start, end=start + relativedelta(months=1))
    anchor = period_start.astimezone(UTC)
    if period_end is not None and period_end - period_start <= _ONE_MONTH_AT_MOST:
        end = period_end.astimezone(UTC)
        if now < end:
            return Month(start=anchor, end=end)
        anchor = end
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


@dataclass(frozen=True, slots=True)
class _Account:
    """What the subscription row says about a person's month."""

    plan: Plan
    month: Month
    #: They switched the limit off, for good.
    limit_off: bool
    #: They let the work go on, in this month only.
    continued: bool

    @property
    def limit(self) -> int:
        """What background work may use in a month: half of the plan's credits."""
        return self.plan.included_allowance_credits // 2

    @property
    def limit_lifted(self) -> bool:
        """Whether background work may go on whatever it used."""
        return self.limit_off or self.continued


def always_open(_owner_id: str) -> bool:
    """The gate where there is no limit (self-hosted, flag off): it asks nothing."""
    return True


class BackgroundGate:
    """Lets background work start until it used half of the month's credits.

    Asked before a piece of work starts, never in the middle of one, so the last piece may end
    a little above the limit.
    """

    def __init__(
        self, rls_engine: Engine, *, event_channel: UserEventChannel | None = None
    ) -> None:
        """``event_channel`` shows a new line in the bell at once; without it, on the next poll."""
        self._engine = rls_engine
        self._event_channel = event_channel

    def may_start(self, owner_id: str) -> bool:
        """Whether background work may start for this owner now. Never raises."""
        return self._paused_month(owner_id) is None

    def held_until(self, owner_id: str, work_id: str) -> datetime | None:
        """When this work goes on, or ``None`` when it may start now. Never raises."""
        month = self._paused_month(owner_id)
        return None if month is None else catch_up_at(month.end, owner_id, work_id)

    def _paused_month(self, owner_id: str) -> Month | None:
        """The month in which background work is paused, or ``None`` when it is not.

        The person is told once a month before a limit (at 80 percent) and once when the work
        pauses. When the month cannot be read the work runs: a broken check must not silence
        every routine.
        """
        now = datetime.now(UTC)
        try:
            with rls_connection(self._engine, owner_id) as conn:
                account = _account(conn, user_id=owner_id, now=now)
                if account.limit_lifted:
                    return None
                used = _background_used(_spent(conn, user_id=owner_id, since=account.month.start))
        except Exception as exc:  # noqa: BLE001 - see above
            _log.warning(
                "background limit not checked, the work runs: {err}",
                err=str(exc),
                owner_id=owner_id,
            )
            return None
        limit = account.limit
        if used >= limit:
            _log.info("background work is paused for this month", owner_id=owner_id)
            self._tell(
                owner_id,
                "paused",
                "notifications.backgroundLimit.paused",
                account.month,
                used=used,
                limit=limit,
            )
            return account.month
        if used * 5 >= limit * 4:
            self._tell(
                owner_id,
                "warning",
                "notifications.backgroundLimit.warning",
                account.month,
                used=used,
                limit=limit,
            )
        return None

    def _tell(
        self, owner_id: str, what: str, message_key: str, month: Month, *, used: int, limit: int
    ) -> None:
        """Say it in the bell, once a month for each limit. Never raises.

        Both are in the key: after an upgrade the same month has a new limit, and reaching
        that one is news again.
        """
        ref_id = f"{what}:{month.start.isoformat()}:{limit}"
        try:
            with rls_connection(self._engine, owner_id) as conn:
                is_new = create_notification(
                    conn=conn,
                    owner_id=owner_id,
                    kind=BACKGROUND_LIMIT,
                    ref_id=ref_id,
                    level="warning",
                    message_key=message_key,
                    # Credits and an instant: the page writes them as dollars and a local date.
                    params={
                        "used": str(used),
                        "limit": str(limit),
                        "until": month.end.isoformat(),
                    },
                )
            if is_new:
                publish_notification_created(
                    self._event_channel, owner_id=owner_id, kind=BACKGROUND_LIMIT, ref_id=ref_id
                )
        except Exception as exc:  # noqa: BLE001 - the answer stands whether or not it was told
            _log.warning("could not tell the owner about their limit: {err}", err=str(exc))


def catch_up_at(month_end: datetime, owner_id: str, work_id: str) -> datetime:
    """When work that waited for ``month_end`` goes on. The same ids give the same time."""

    def share(of: timedelta, name: str) -> timedelta:
        return timedelta(seconds=zlib.crc32(name.encode()) % int(of.total_seconds()))

    return (
        month_end
        + _CATCH_UP_AFTER
        + share(_SPREAD_OVER_PEOPLE, owner_id)
        + share(_SPREAD_OVER_WORK, work_id)
    )


def waiting_text(until: datetime, *, timezone: str | None) -> str:
    """Why a task's next step waits, for its owner, with the date in their own time zone."""
    day = until.astimezone(ZoneInfo(resolve_timezone(timezone, default="UTC")))
    return f"Waiting until {day.day} {day:%B}. Background work used its credits for this month."


def paused_or_at_limit(pause_check: AutonomyPauseCheck, may_start: MayStart) -> AutonomyPauseCheck:
    """One pause check for a persona that speaks first: its owner paused it, or the limit did."""

    def check(owner_id: str) -> bool:
        return pause_check(owner_id) or not may_start(owner_id)

    return check


def month_usage(
    rls_engine: Engine, *, user_id: str, now: datetime, limited: bool = False
) -> MonthUsage:
    """What ``user_id`` spent since their month began, by source.

    The month and its credits follow the plan the person is entitled to now: after a failed
    payment that is Free, whatever the subscription row still names. ``limited`` says that
    this install limits background work, so that the answer tells where the person stands.
    """
    with rls_connection(rls_engine, user_id) as conn:
        account = _account(conn, user_id=user_id, now=now)
        spent = _spent(conn, user_id=user_id, since=account.month.start)
    used = _background_used(spent)
    paused = limited and not account.limit_lifted and used >= account.limit
    return MonthUsage(
        month=account.month,
        month_credits=account.plan.included_allowance_credits,
        spent=spent,
        background_used=used,
        limit=account.limit if limited else None,
        limit_enabled=not account.limit_off if limited else None,
        paused_until=account.month.end if paused else None,
    )


def choose_background_limit(
    rls_engine: Engine,
    *,
    user_id: str,
    now: datetime,
    enabled: bool | None = None,
    continue_month: datetime | None = None,
) -> None:
    """Store what the person decided about their limit, and start what waited if it is lifted.

    ``enabled`` switches the limit on or off until they change it again. ``continue_month``
    lets background work go on in the month that began then. It names the month the person
    was looking at: a page left open over the turn of the month must not lift the new month's
    limit too, so any other month changes nothing. ``None`` leaves a choice as it is.

    Both are written with the waiting jobs in one transaction, so a choice that is stored has
    also started them. Saying the same twice changes nothing more. Switching the limit on
    holds nothing back: work that was started keeps its time.

    ``updated_at`` stays: the billing webhook reads it to see whether another webhook changed
    the plan meanwhile, and nothing of the plan changes here.
    """
    ensure_subscription(rls_engine, user_id=user_id)
    with rls_connection(rls_engine, user_id) as conn:
        choice: dict[str, datetime | None] = {}
        if enabled is not None:
            choice["background_limit_off_at"] = None if enabled else now
        if (
            continue_month is not None
            and continue_month == _account(conn, user_id=user_id, now=now).month.start
        ):
            choice["background_continue_month"] = continue_month
        if not choice:
            return
        conn.execute(
            update(subscription_t).where(subscription_t.c.user_id == user_id).values(choice)
        )
        if _account(conn, user_id=user_id, now=now).limit_lifted:
            started = release_held_on(conn, user_id, now=now)
            _log.info("their background limit is lifted", owner_id=user_id, jobs=started)
    # A job can have been held after the look above and have asked before the choice was
    # stored. Now that it is stored, any later one sees it itself (``release_if_lifted``).
    with rls_connection(rls_engine, user_id) as conn:
        if _account(conn, user_id=user_id, now=now).limit_lifted:
            release_held_on(conn, user_id, now=now, due_after=now + CATCH_UP_WITHIN)


def is_background_reason(reason: str) -> bool:
    """Whether a ledger reason is one of background work."""
    return LEDGER_GROUPS.get(_source(reason)) is LedgerGroup.BACKGROUND


def has_lifted_limit(rls_engine: Engine, *, user_id: str, now: datetime) -> bool:
    """Whether the person lets background work go on whatever it used, now or this month."""
    with rls_connection(rls_engine, user_id) as conn:
        return _account(conn, user_id=user_id, now=now).limit_lifted


def is_background_step(
    task: Task, trigger: ResumeTrigger, *, schedules: ScheduleStore | None
) -> bool:
    """Whether this step of ``task`` is work nobody asked for at that moment.

    A step the person set going (their answer, their dispatch, Resume) never is. One the sweep
    put back is not theirs, though it carries the same trigger as Resume. For any other
    the schedule decides, since an edit in the calendar changes that and not the task's kind,
    and a booking made before kinds were told apart is standing: a routine is background work,
    a booking for one time is not. The kind decides where there is no schedule (a watch), and
    for a task a persona started by itself, which runs once like a booking.
    """
    if isinstance(trigger, (UserReply, UserDispatch)):
        return False
    if isinstance(trigger, Revived) and trigger.reason != STRANDED_REASON:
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


def release_if_lifted(
    queue: JobQueue, owner_id: str, *, held_until: HeldUntil, work_id: str = ""
) -> None:
    """Start an owner's held work if their background work may go on by now. Never raises.

    For after a plan changed, and for right after a job was held. The limit can be lifted
    between the moment the job asked and the moment it was held: the release has then already
    passed, and the job would wait for the next month with everything that waits behind it.

    What comes due within hours keeps its time: at a renewal the new month's credits only come
    with the paid invoice.
    """
    try:
        if held_until(owner_id, work_id) is not None:
            return
        now = datetime.now(UTC)
        released = queue.release_held(owner_id, now=now, due_after=now + CATCH_UP_WITHIN)
    except Exception as exc:  # noqa: BLE001 - the work is stored and goes on at its own time
        _log.warning("held background work was not released: {err}", err=str(exc), user_id=owner_id)
        return
    if released:
        _log.info("held background work goes on", user_id=owner_id, jobs=released)


def _account(conn: Connection, *, user_id: str, now: datetime) -> _Account:
    """The plan and the month of a person, and whether they lifted the limit."""
    row = conn.execute(
        select(
            subscription_t.c.plan_code,
            subscription_t.c.status,
            subscription_t.c.current_period_start,
            subscription_t.c.current_period_end,
            subscription_t.c.background_limit_off_at,
            subscription_t.c.background_continue_month,
        ).where(subscription_t.c.user_id == user_id)
    ).first()
    plan_code, status, period_start, period_end, off_at, continue_month = row or (None,) * 6
    plan = _entitled_plan(plan_code, status)
    month = (
        month_window(None, now=now)
        if plan.is_default
        else month_window(aware_utc(period_start), now=now, period_end=aware_utc(period_end))
    )
    return _Account(
        plan=plan,
        month=month,
        limit_off=off_at is not None,
        continued=aware_utc(continue_month) == month.start,
    )


def _spent(conn: Connection, *, user_id: str, since: datetime) -> tuple[SourceSpend, ...]:
    """What the ledger says was spent from ``since`` on, by source."""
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
            credit_transactions_t.c.created_at >= since,
        )
        .group_by(credit_transactions_t.c.reason, credit_transactions_t.c.cost_basis)
    ).all()
    return _by_source(
        SourceSpend(
            source=_source(reason),
            credits=-int(delta),
            events=int(events),
            cost_cents=None if cost is None else float(cost),
            cost_basis=basis,
        )
        for reason, basis, delta, events, cost in rows
    )


def _background_used(spent: Iterable[SourceSpend]) -> int:
    return sum(s.credits for s in spent if LEDGER_GROUPS.get(s.source) is LedgerGroup.BACKGROUND)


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
