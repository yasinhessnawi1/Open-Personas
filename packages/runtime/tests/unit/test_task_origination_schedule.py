"""Unit tests for schedule parsing + parse-honesty + human-terms (Spec A4, T2)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from persona.schedules import RecurrenceFreq, RecurrenceRule, Schedule, next_fire_after
from persona_runtime.errors import ScheduleParseError
from persona_runtime.task_origination import (
    parse_one_time,
    parse_recurrence,
    render_human_terms,
)


def test_parse_recurrence_valid_weekday_morning() -> None:
    parsed = parse_recurrence("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=7", "Europe/Oslo")
    assert parsed.recurrence is not None
    assert parsed.one_time_at is None
    assert parsed.timezone == "Europe/Oslo"
    assert parsed.human_terms == "every weekday at 07:00 your time"


def test_parse_recurrence_daily_at_nine() -> None:
    parsed = parse_recurrence("FREQ=DAILY;BYHOUR=9", "Europe/Oslo")
    assert parsed.human_terms == "every day at 09:00 your time"


def test_parse_recurrence_unrepresentable_declines_with_alternative() -> None:
    # An invalid / unsupported RRULE candidate must decline honestly, not approximate.
    with pytest.raises(ScheduleParseError) as exc:
        parse_recurrence("FREQ=WHENEVER", "Europe/Oslo", phrase="whenever the weather's nice")
    assert exc.value.context.get("phrase") == "whenever the weather's nice"
    assert "alternative" in exc.value.context


def test_parse_recurrence_unknown_timezone_declines() -> None:
    with pytest.raises(ScheduleParseError):
        parse_recurrence("FREQ=DAILY;BYHOUR=7", "Mars/Olympus_Mons")


def test_parse_one_time_renders_localized() -> None:
    parsed = parse_one_time(datetime(2026, 7, 1, 5, 0, tzinfo=UTC), "Europe/Oslo")
    assert parsed.one_time_at is not None
    assert parsed.recurrence is None
    # 05:00Z is 07:00 in Oslo (CEST, +02:00) in July.
    assert "07:00 your time" in parsed.human_terms
    assert "once," in parsed.human_terms


def test_parse_one_time_rejects_naive() -> None:
    with pytest.raises(ScheduleParseError):
        parse_one_time(datetime(2026, 7, 1, 9), "Europe/Oslo")  # noqa: DTZ001 — naive on purpose


def test_render_weekend_phrase() -> None:
    rule = RecurrenceRule(freq=RecurrenceFreq.WEEKLY, byday=("SA", "SU"), byhour=(10,))
    assert render_human_terms(recurrence=rule, timezone="Europe/Oslo") == (
        "every weekend at 10:00 your time"
    )


def test_render_specific_weekdays() -> None:
    rule = RecurrenceRule(freq=RecurrenceFreq.WEEKLY, byday=("MO", "WE"), byhour=(8,))
    assert render_human_terms(recurrence=rule, timezone="Europe/Oslo") == (
        "every Monday and Wednesday at 08:00 your time"
    )


def test_render_interval_stride() -> None:
    rule = RecurrenceRule(freq=RecurrenceFreq.DAILY, interval=3, byhour=(6,))
    assert render_human_terms(recurrence=rule, timezone="Europe/Oslo") == (
        "every 3 days at 06:00 your time"
    )


def test_render_multiple_times() -> None:
    rule = RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(7, 19))
    assert render_human_terms(recurrence=rule, timezone="Europe/Oslo") == (
        "every day at 07:00 and 19:00 your time"
    )


def test_render_count_bound() -> None:
    rule = RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(7,), count=5)
    rendered = render_human_terms(recurrence=rule, timezone="Europe/Oslo")
    assert rendered == "every day at 07:00 your time (5 times)"


def test_render_requires_exactly_one_kind() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        render_human_terms(timezone="Europe/Oslo")


# --- sub-daily divisor normalization (R4, BUG A): "every 15 min" is now expressible ------


def test_minutely_divisor_normalizes_to_the_pinned_daily_grid() -> None:
    """The transcript ask: FREQ=MINUTELY;INTERVAL=15 → BYHOUR=0..23 × BYMINUTE=0,15,30,45,
    rendered with the honest daily volume (informed consent — never a silent run-once)."""
    parsed = parse_recurrence("FREQ=MINUTELY;INTERVAL=15", "Europe/Oslo", phrase="every 15 min")
    assert parsed.recurrence is not None
    assert parsed.recurrence.freq is RecurrenceFreq.DAILY
    assert parsed.recurrence.byhour == tuple(range(24))
    assert parsed.recurrence.byminute == (0, 15, 30, 45)
    assert parsed.human_terms == ("every 15 minutes, around the clock, 96 times a day, your time")


def test_hourly_divisor_normalizes_to_pinned_hours() -> None:
    parsed = parse_recurrence("FREQ=HOURLY;INTERVAL=2", "Europe/Oslo", phrase="every 2 hours")
    assert parsed.recurrence is not None
    assert parsed.recurrence.byhour == tuple(range(0, 24, 2))
    # The RULE still pins the marks (that is what makes it wall-clock); the PHRASE no longer
    # recites them, because this branch only matches a set starting at 00:00 and stepping
    # evenly, so the list never said anything the interval had not.
    assert parsed.human_terms == "every 2 hours, around the clock, 12 times a day, your time"


def test_whole_hour_minutely_folds_to_hours_and_whole_day_hourly_to_daily() -> None:
    assert parse_recurrence("FREQ=MINUTELY;INTERVAL=120", "Europe/Oslo").human_terms.startswith(
        "every 2 hours"
    )
    daily = parse_recurrence("FREQ=HOURLY;INTERVAL=24", "Europe/Oslo")
    assert daily.recurrence is not None
    assert daily.recurrence.freq is RecurrenceFreq.DAILY
    assert daily.recurrence.interval == 1


def test_minutely_keeps_a_given_byhour_restriction() -> None:
    # "every 15 minutes during hour 9" — the hour restriction is faithful, keep it.
    parsed = parse_recurrence("FREQ=MINUTELY;INTERVAL=15;BYHOUR=9", "Europe/Oslo")
    assert parsed.recurrence is not None
    assert parsed.recurrence.byhour == (9,)
    assert parsed.recurrence.byminute == (0, 15, 30, 45)


def test_minutely_carries_a_count_bound_through_the_rewrite() -> None:
    parsed = parse_recurrence("FREQ=MINUTELY;INTERVAL=15;COUNT=8", "Europe/Oslo")
    assert parsed.recurrence is not None
    assert parsed.recurrence.count == 8
    assert "(8 times)" in parsed.human_terms


_WORKDAYS = ("MO", "TU", "WE", "TH", "FR")


@pytest.mark.parametrize(
    ("said", "days", "hours", "minutes", "words"),
    [
        (
            "FREQ=HOURLY;INTERVAL=2;BYDAY=MO,TU,WE,TH,FR",
            _WORKDAYS,
            tuple(range(0, 24, 2)),
            (0,),
            "every 2 hours on weekdays, around the clock, 12 times a day, your time",
        ),
        (
            "FREQ=HOURLY;INTERVAL=2;BYHOUR=9,10,11,12,13,14,15,16,17",
            (),
            (9, 11, 13, 15, 17),
            (0,),
            "every day at 09:00, 11:00, 13:00, 15:00 and 17:00 your time",
        ),
        (
            "FREQ=HOURLY;INTERVAL=3;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9,12,15",
            _WORKDAYS,
            (9, 12, 15),
            (0,),
            "every weekday at 09:00, 12:00 and 15:00 your time",
        ),
        (
            "FREQ=HOURLY;INTERVAL=2;BYHOUR=22,23,0,1,2",
            (),
            (0, 2, 22),
            (0,),
            "every day at 00:00, 02:00 and 22:00 your time",
        ),
        (
            "FREQ=MINUTELY;INTERVAL=30;BYDAY=SA,SU",
            ("SA", "SU"),
            tuple(range(24)),
            (0, 30),
            "every 30 minutes on weekends, around the clock, 48 times a day, your time",
        ),
        (
            "FREQ=MINUTELY;INTERVAL=120;BYDAY=MO,WE",
            ("MO", "WE"),
            tuple(range(0, 24, 2)),
            (0,),
            "every 2 hours on Monday and Wednesday, around the clock, 12 times a day, your time",
        ),
        (
            "FREQ=HOURLY;INTERVAL=24;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=30",
            _WORKDAYS,
            (8,),
            (30,),
            "every weekday at 08:30 your time",
        ),
        (
            "FREQ=MINUTELY;INTERVAL=30;BYMINUTE=0;BYHOUR=9",
            (),
            (9,),
            (0, 30),
            "every day at 09:00 and 09:30 your time",
        ),
    ],
)
def test_a_rhythm_below_a_day_keeps_the_days_and_hours_it_is_limited_to(
    said: str, days: tuple[str, ...], hours: tuple[int, ...], minutes: tuple[int, ...], words: str
) -> None:
    # "Every 2 hours on weekdays" ran round the clock on every day, and each run is paid.
    parsed = parse_recurrence(said, "Europe/Oslo")
    rule = parsed.recurrence
    assert rule is not None
    assert (rule.byday, rule.byhour, rule.byminute) == (days, hours, minutes)
    assert parsed.human_terms == words


def test_minutes_off_the_hour_are_all_in_the_words() -> None:
    parsed = parse_recurrence("FREQ=MINUTELY;INTERVAL=30;BYMINUTE=15,45", "Europe/Oslo")
    assert parsed.human_terms == (
        "every hour at 15 and 45 minutes past, around the clock, 48 times a day, your time"
    )


@pytest.mark.parametrize(
    ("said", "end"),
    [
        ("20260710T170000", datetime(2026, 7, 10, 21, 0, tzinfo=UTC)),
        ("20260710", datetime(2026, 7, 11, 3, 59, 59, tzinfo=UTC)),
        ("20260710T170000Z", datetime(2026, 7, 10, 17, 0, tzinfo=UTC)),
    ],
    ids=["a local time", "a day, to its end", "an instant"],
)
def test_an_end_without_a_zone_is_the_persons_own_time(said: str, end: datetime) -> None:
    # It raised a ValueError nobody caught, and the chat turn failed.
    parsed = parse_recurrence(f"FREQ=DAILY;BYHOUR=9;UNTIL={said}", "America/New_York")
    assert parsed.recurrence is not None
    assert parsed.recurrence.until == end
    assert parsed.human_terms.endswith("(until 10 July 2026)")


@pytest.mark.parametrize("said", ["20261340", "20260710T256000", "friday", "20260710T17"])
def test_an_end_that_is_no_date_is_declined(said: str) -> None:
    with pytest.raises(ScheduleParseError):
        parse_recurrence(f"FREQ=HOURLY;INTERVAL=2;UNTIL={said}", "Europe/Oslo")


def test_every_2_hours_on_weekdays_does_not_run_at_the_weekend() -> None:
    rule = parse_recurrence("FREQ=HOURLY;INTERVAL=2;BYDAY=MO,TU,WE,TH,FR", "UTC").recurrence
    friday_evening = datetime(2026, 7, 10, 21, 0, tzinfo=UTC)
    schedule = Schedule(
        id="s1",
        owner_id="u1",
        timezone="UTC",
        recurrence=rule,
        target_job_type="task_leg",
        created_at=friday_evening,
        updated_at=friday_evening,
    )
    last = next_fire_after(schedule, after=friday_evening)
    assert last is not None
    assert last == datetime(2026, 7, 10, 22, 0, tzinfo=UTC)
    assert next_fire_after(schedule, after=last) == datetime(2026, 7, 13, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "said",
    [
        "FREQ=HOURLY;INTERVAL=2;BYMONTH=6,7,8",
        "FREQ=HOURLY;INTERVAL=2;BYDAY=1MO",
        "FREQ=HOURLY;INTERVAL=2;BYDAY=MO;BYMONTHDAY=1",
        "FREQ=HOURLY;INTERVAL=2;BYSETPOS=1",
        "FREQ=HOURLY;INTERVAL=2;BYHOUR=9",
        "FREQ=HOURLY;INTERVAL=2;BYHOUR=9,14",
        "FREQ=HOURLY;INTERVAL=2;BYHOUR=nine,ten",
        "FREQ=HOURLY;INTERVAL=48;BYDAY=MO,TU,WE,TH,FR",
        "FREQ=MINUTELY;INTERVAL=15;BYMINUTE=0,20",
    ],
)
def test_a_limit_that_cannot_be_kept_is_declined_and_never_dropped(said: str) -> None:
    with pytest.raises(ScheduleParseError):
        parse_recurrence(said, "Europe/Oslo")


def test_non_divisor_minutes_decline_with_the_nearest_cadences() -> None:
    """NEVER a silent fallback: every-45-minutes cannot align to a wall-clock grid."""
    with pytest.raises(ScheduleParseError) as exc:
        parse_recurrence("FREQ=MINUTELY;INTERVAL=45", "Europe/Oslo", phrase="every 45 min")
    assert exc.value.context["alternative"] == "every 5, 10, 15, 20, 30 or 60 minutes"
    assert exc.value.context["phrase"] == "every 45 min"


def test_non_divisor_hours_decline_with_the_nearest_cadences() -> None:
    with pytest.raises(ScheduleParseError) as exc:
        parse_recurrence("FREQ=HOURLY;INTERVAL=7", "Europe/Oslo", phrase="every 7 hours")
    assert exc.value.context["alternative"] == "every 1, 2, 3, 4, 6, 8 or 12 hours"


def test_secondly_always_declines() -> None:
    with pytest.raises(ScheduleParseError):
        parse_recurrence("FREQ=SECONDLY;INTERVAL=30", "Europe/Oslo")
