"""Schedule parsing + parse-honesty + human-terms rendering (Spec A4, T2).

A1 stores schedule *structure* only; A4 owns turning a schedule the conversation produced
into an A1-shaped :class:`ParsedSchedule` — and echoing it back in human terms ("every
weekday at 07:00 your time"). The **parse-honesty** boundary lives here (criterion 4): a
candidate that cannot form a valid :class:`persona.schedules.RecurrenceRule` / one-time
instant, or names an unknown timezone, raises :class:`ScheduleParseError` so the persona
declines plainly and offers an alternative — never a silent approximation.

The natural-language → candidate step is the model's (recognition, T4); this module is the
deterministic validator + renderer the model's candidate passes through, so the honesty gate
and the echo are both pure and testable.
"""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from persona.errors import InvalidRecurrenceRuleError
from persona.schedules import RecurrenceRule, render_human_terms
from persona.schedules.nextfire import localize_to_utc

from persona_runtime.errors import ScheduleParseError
from persona_runtime.task_origination.draft import ParsedSchedule

__all__ = [
    "parse_one_time",
    "parse_recurrence",
    "render_human_terms",
]


def validate_timezone(timezone: str, *, phrase: str) -> ZoneInfo:
    """Resolve an IANA timezone, or decline honestly (fail-fast, parse-honesty)."""
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ScheduleParseError(
            "unknown timezone",
            context={"timezone": timezone, "phrase": phrase},
        ) from exc


#: The honest sub-hourly alternative offer (divisors of 60 — the wall-clock minute grids A1
#: can hold). Named in the decline for a non-divisor interval ("every 45 minutes").
_MINUTE_ALTERNATIVE = "every 5, 10, 15, 20, 30 or 60 minutes"
#: The honest hourly alternative offer (divisors of 24 — the wall-clock hour grids).
_HOUR_ALTERNATIVE = "every 1, 2, 3, 4, 6, 8 or 12 hours"


def _unrepresentable(rrule: str, phrase: str, alternative: str | None = None) -> ScheduleParseError:
    context = {"phrase": phrase, "candidate": rrule}
    if alternative is not None:
        context["alternative"] = alternative
    else:
        context["alternative"] = "a fixed daily or weekly time"
    return ScheduleParseError("schedule cannot be represented faithfully", context=context)


def _rrule_fields(rrule: str, *, phrase: str) -> dict[str, str]:
    """Split an RRULE value into an upper-cased key→value map (malformed → parse-honesty)."""
    fields: dict[str, str] = {}
    for chunk in rrule.replace("RRULE:", "", 1).split(";"):
        if not chunk:
            continue
        key, sep, val = chunk.partition("=")
        if not sep:
            raise _unrepresentable(rrule, phrase)
        fields[key.strip().upper()] = val.strip()
    return fields


def _interval_of(fields: dict[str, str], *, rrule: str, phrase: str) -> int:
    try:
        value = int(fields.get("INTERVAL", "1"))
    except ValueError as exc:
        raise _unrepresentable(rrule, phrase) from exc
    if value < 1:
        raise _unrepresentable(rrule, phrase)
    return value


def _with_bound(fields: dict[str, str], base: str) -> str:
    """Re-attach a COUNT/UNTIL bound (occurrence-count semantics survive the rewrite)."""
    parts = [base]
    if fields.get("COUNT"):
        parts.append(f"COUNT={fields['COUNT']}")
    if fields.get("UNTIL"):
        parts.append(f"UNTIL={fields['UNTIL']}")
    return ";".join(parts)


#: What a sub-daily candidate may carry and still be held. ``BYSECOND`` and ``WKST`` change nothing
#: here: a run is on the minute, and no stride of weeks is made. ``BYMONTH`` and the rarer parts are
#: left out, so a rule with one is declined: without it, it would run more often than was asked.
_SUBDAILY_FIELDS = frozenset(
    {
        "FREQ", "INTERVAL", "COUNT", "UNTIL", "WKST",
        "BYDAY", "BYMONTHDAY", "BYHOUR", "BYMINUTE", "BYSECOND",
    }
)  # fmt: skip
_WEEKDAYS = frozenset({"MO", "TU", "WE", "TH", "FR", "SA", "SU"})


def _days_base(fields: dict[str, str], *, rrule: str, phrase: str) -> str:
    """The rule's days as the start of a pinned rule: every day, some weekdays or some dates."""
    byday, bymonthday = fields.get("BYDAY"), fields.get("BYMONTHDAY")
    if byday and bymonthday:
        raise _unrepresentable(rrule, phrase)
    if byday:
        if not {day.strip().upper() for day in byday.split(",")} <= _WEEKDAYS:
            raise _unrepresentable(rrule, phrase)  # "the first Monday" is no part of a day rhythm
        return f"FREQ=WEEKLY;BYDAY={byday.upper().replace(' ', '')}"
    if bymonthday:
        return f"FREQ=MONTHLY;BYMONTHDAY={bymonthday}"
    return "FREQ=DAILY"


def _marks(given: str | None, *, step: int, size: int, rrule: str, phrase: str) -> list[int]:
    """The hours of a day (or minutes of an hour) that "every ``step``" means within ``given``.

    Nothing given is the whole clock. A list already ``step`` apart is taken as it is, and a run
    without gaps ("from 9 to 17") is walked from its first mark. Anything else, also a single
    mark, does not say which rhythm is meant and is declined.
    """
    if not given:
        return list(range(0, size, step))
    try:
        marks = [int(mark) for mark in given.split(",")]
    except ValueError as exc:
        raise _unrepresentable(rrule, phrase) from exc
    first = marks[0]
    # Counted round the clock, so a night ("from 22 to 3") is a run as well.
    offsets = [(mark - first) % size for mark in marks]
    in_step = all(offset % step == 0 for offset in offsets)
    is_run = sorted(offsets) == list(range(len(offsets)))
    if len(marks) < 2 or not all(0 <= mark < size for mark in marks) or not (in_step or is_run):
        raise _unrepresentable(rrule, phrase)
    return sorted({(first + offset) % size for offset in offsets if offset % step == 0})


def _csv(marks: list[int]) -> str:
    return ",".join(str(mark) for mark in marks)


def _normalize_subdaily(rrule: str, *, phrase: str) -> str:
    """Rewrite a sub-daily candidate into the pinned-DAILY wall-clock grid (R4, BUG A).

    Models naturally emit ``FREQ=MINUTELY;INTERVAL=15`` for "every 15 minutes" — but A1's
    :class:`~persona.schedules.RecurrenceFreq` deliberately excludes sub-daily frequencies,
    and before this normalizer the judge silently degraded the ask to a run-once (the R4
    transcript's "once, at 09:19" echo for "every 15 min"). The equivalent wall-clock
    pattern IS A1-expressible whenever the interval divides the clock: every N minutes
    (``60 % N == 0``) becomes ``FREQ=DAILY;BYHOUR=0..23;BYMINUTE=0,N,…``; every N hours
    (``24 % N == 0``) becomes ``FREQ=DAILY;BYHOUR=0,N,…`` — deterministic, dateutil-
    constructible, and fired by the minute-level tick. A NON-divisor interval (every 45
    minutes, every 7 hours) cannot align to a fixed wall-clock grid and raises
    :class:`ScheduleParseError` naming the nearest cadences that CAN be held — never a
    silent fallback (parse-honesty). The days and hours it is limited to ("on weekdays",
    "from 9 to 17") are kept, on a weekly or monthly rule where there are days; what cannot
    be kept is declined, because each extra run is paid. A candidate whose ``FREQ`` is
    already daily-or-slower is returned unchanged.
    """
    fields = _rrule_fields(rrule, phrase=phrase)
    freq = fields.get("FREQ", "").upper()
    if freq not in {"SECONDLY", "MINUTELY", "HOURLY"}:
        return rrule
    if freq == "SECONDLY":
        raise _unrepresentable(rrule, phrase, _MINUTE_ALTERNATIVE)
    if not fields.keys() <= _SUBDAILY_FIELDS:
        raise _unrepresentable(rrule, phrase)
    interval = _interval_of(fields, rrule=rrule, phrase=phrase)
    days = _days_base(fields, rrule=rrule, phrase=phrase)
    byhour, byminute = fields.get("BYHOUR"), fields.get("BYMINUTE")
    if freq == "MINUTELY":
        if interval % 60 == 0:  # whole hours stated in minutes ("every 120 minutes")
            freq, interval = "HOURLY", interval // 60
        elif 60 % interval == 0:
            hours = byhour or _csv(list(range(24)))
            # "BYMINUTE=0" beside an interval names the start of the grid, not one run an hour.
            given = None if byminute == "0" else byminute
            minutes = _marks(given, step=interval, size=60, rrule=rrule, phrase=phrase)
            return _with_bound(fields, f"{days};BYHOUR={hours};BYMINUTE={_csv(minutes)}")
        else:
            raise _unrepresentable(rrule, phrase, _MINUTE_ALTERNATIVE)
    # HOURLY (possibly folded down from a whole-hour MINUTELY above).
    if interval % 24 == 0:  # whole days stated in hours ("every 24/48 hours")
        base = days
        if interval > 24:
            if days != "FREQ=DAILY":  # "every other day, on weekdays" has no such rule
                raise _unrepresentable(rrule, phrase)
            base += f";INTERVAL={interval // 24}"
        if byhour:
            base += f";BYHOUR={byhour}"
        if byminute:
            base += f";BYMINUTE={byminute}"
        return _with_bound(fields, base)
    if 24 % interval == 0:
        marks = _marks(byhour, step=interval, size=24, rrule=rrule, phrase=phrase)
        return _with_bound(fields, f"{days};BYHOUR={_csv(marks)};BYMINUTE={byminute or '0'}")
    raise _unrepresentable(rrule, phrase, _HOUR_ALTERNATIVE)


#: An end without a zone: a date with a time, or a date alone.
_LOCAL_UNTIL = re.compile(r"UNTIL=(\d{8})(T\d{6})?(?=;|$)", re.IGNORECASE)


def _until_in_utc(rrule: str, zone: ZoneInfo, *, phrase: str) -> str:
    """Write an end said without a zone as the instant it is in ``zone``.

    A stored end is in UTC. A model often leaves the zone out, and then means the person's own
    clock, as for every other time here. A date alone includes that whole day.
    """
    found = _LOCAL_UNTIL.search(rrule)
    if found is None:
        return rrule
    try:
        end = datetime.strptime(found[1] + (found[2] or "T235959").upper(), "%Y%m%dT%H%M%S")  # noqa: DTZ007 - localized below
    except ValueError as exc:
        raise _unrepresentable(rrule, phrase) from exc
    stored = f"UNTIL={localize_to_utc(end, zone):%Y%m%dT%H%M%SZ}"
    return rrule[: found.start()] + stored + rrule[found.end() :]


def parse_recurrence(rrule: str, timezone: str, *, phrase: str = "") -> ParsedSchedule:
    """Validate an RFC-5545 RRULE candidate into a :class:`ParsedSchedule`.

    Args:
        rrule: The candidate RRULE string (e.g. ``"FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=7"``).
        timezone: The IANA timezone the cadence is anchored in.
        phrase: The original user phrase, carried into the error context for the decline.

    Returns:
        The parsed, human-rendered schedule.

    Raises:
        ScheduleParseError: The candidate is not a representable rule, or the timezone is
            unknown — the persona declines and offers a fixed alternative (parse-honesty).
    """
    zone = validate_timezone(timezone, phrase=phrase)
    # R4 (BUG A): a sub-daily candidate ("every 15 minutes" → FREQ=MINUTELY;INTERVAL=15)
    # is normalized to its A1-expressible pinned-DAILY wall-clock grid when the interval
    # divides the clock; a non-divisor declines honestly with the nearest cadences.
    normalized = _until_in_utc(_normalize_subdaily(rrule, phrase=phrase), zone, phrase=phrase)
    try:
        rule = RecurrenceRule.from_rrule_string(normalized)
    except InvalidRecurrenceRuleError as exc:
        raise ScheduleParseError(
            "schedule cannot be represented faithfully",
            context={
                "phrase": phrase,
                "candidate": rrule,
                "alternative": "a fixed daily or weekly time",
            },
        ) from exc
    return ParsedSchedule(
        recurrence=rule,
        timezone=timezone,
        human_terms=render_human_terms(recurrence=rule, timezone=timezone),
    )


#: Goes with a moment the user named that is not ahead, so "right away" is never agreed to unaware.
_PASSED_NOTE = "The time I understood has already passed. If you meant a later one, tell me when."


def parse_one_time(
    at: datetime, timezone: str, *, phrase: str = "", now: datetime | None = None
) -> ParsedSchedule:
    """Validate a one-time future instant into a :class:`ParsedSchedule`.

    Args:
        at: The single tz-aware instant the task fires at.
        timezone: The IANA timezone the human-terms rendering localizes to.
        phrase: The original user phrase, carried into the error context.
        now: Given for a moment the user named. One that is not after it carries a note saying
            that it has passed (R9-425).

    Returns:
        The parsed, human-rendered one-time schedule.

    Raises:
        ScheduleParseError: ``at`` is naive, or the timezone is unknown.
    """
    if at.tzinfo is None:
        raise ScheduleParseError(
            "one-time schedule instant must be tz-aware",
            context={"phrase": phrase},
        )
    zone = validate_timezone(timezone, phrase=phrase)
    return ParsedSchedule(
        one_time_at=at,
        timezone=timezone,
        human_terms=render_human_terms(one_time_at=at, timezone=timezone, zone=zone),
        cadence_note=_PASSED_NOTE if now is not None and at <= now else "",
    )
