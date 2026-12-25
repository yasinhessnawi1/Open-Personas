"""A8 T2 — the humane recurrence vocabulary + the lossless phrase↔rule↔picker mapping.

The gate bars: (1) the round-trip is lossless across the ENTIRE v1 set (picker-state ↔
rule, property-tested across the vocabulary, not spot-checked); (2) a rule outside the set
declines gracefully (``rule_to_pattern`` → ``None``) yet still renders a phrase; (3) no raw
RRULE reaches any rendered surface; (4) one renderer feeds echo + picker; (5) last-weekday
/ last-day-of-month are in; (6) "every N hours" reads as wall-clock (A8-D-8).
"""

from __future__ import annotations

import random
import re
from datetime import UTC, datetime, timedelta
from itertools import product

import pytest
from persona.schedules import (
    RecurrenceFreq,
    RecurrenceKind,
    RecurrencePattern,
    RecurrenceRule,
    Schedule,
    next_fire_after,
    occurrences_between,
    pattern_to_rule,
    render_human_terms,
    render_recurrence_terms,
    rule_to_pattern,
)

_UNTIL = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)

# One representative pattern per vocabulary kind, sans bound (bounds are crossed in below).
_BASE_PATTERNS: list[RecurrencePattern] = [
    RecurrencePattern(kind=RecurrenceKind.DAILY, hour=7, minute=0),
    RecurrencePattern(kind=RecurrenceKind.DAILY, interval=3, hour=9, minute=30),
    RecurrencePattern(kind=RecurrenceKind.WEEKLY, weekdays=("MO",), hour=8),
    RecurrencePattern(kind=RecurrenceKind.WEEKLY, weekdays=("MO", "TU", "WE", "TH", "FR"), hour=8),
    RecurrencePattern(kind=RecurrenceKind.WEEKLY, weekdays=("SA", "SU"), hour=10),
    RecurrencePattern(kind=RecurrenceKind.WEEKLY, weekdays=("MO", "WE", "FR"), interval=2, hour=18),
    RecurrencePattern(kind=RecurrenceKind.MONTHLY_DAY, month_day=1, hour=9),
    RecurrencePattern(kind=RecurrenceKind.MONTHLY_DAY, month_day=15, interval=2, hour=9),
    RecurrencePattern(kind=RecurrenceKind.MONTHLY_DAY, month_day=-1, hour=17),  # last day
    RecurrencePattern(kind=RecurrenceKind.MONTHLY_WEEKDAY, weekday="TU", ordinal=2, hour=8),
    RecurrencePattern(
        kind=RecurrenceKind.MONTHLY_WEEKDAY, weekday="FR", ordinal=-1, hour=16
    ),  # last
    RecurrencePattern(kind=RecurrenceKind.HOURLY, interval=2, minute=0),
    RecurrencePattern(kind=RecurrenceKind.HOURLY, interval=4, minute=30),
    RecurrencePattern(kind=RecurrenceKind.HOURLY, interval=6, minute=0),
    RecurrencePattern(kind=RecurrenceKind.HOURLY, interval=12, minute=0),
    RecurrencePattern(kind=RecurrenceKind.YEARLY, month=3, day_of_month=15, hour=9),
    RecurrencePattern(kind=RecurrenceKind.YEARLY, month=12, day_of_month=31, hour=0, minute=0),
]

# Cross every base pattern with each bound (none / count / until) — the full v1 surface.
_BOUNDS: list[dict[str, object]] = [{}, {"count": 5}, {"until": _UNTIL}]
_ALL_PATTERNS: list[RecurrencePattern] = [
    base.model_copy(update=bound) for base, bound in product(_BASE_PATTERNS, _BOUNDS)
]


def test_round_trip_surface_covers_every_recurrence_kind() -> None:
    """The lossless round-trip below is only a full proof if EVERY kind sits in the fixture.

    R9-178 leans on ``rule_to_pattern`` to repopulate the reschedule picker; a kind missing from
    ``_BASE_PATTERNS`` would pass the parametrised test and still open the picker on a guess.
    """
    covered = {p.kind for p in _BASE_PATTERNS}
    assert covered == set(RecurrenceKind)


@pytest.mark.parametrize("pattern", _ALL_PATTERNS, ids=lambda p: f"{p.kind}-{p.interval}")
def test_pattern_rule_round_trip_is_lossless(pattern: RecurrencePattern) -> None:
    """picker-state → rule → picker-state is the identity across the whole v1 vocabulary."""
    rule = pattern_to_rule(pattern)
    recovered = rule_to_pattern(rule)
    assert recovered == pattern


@pytest.mark.parametrize("pattern", _ALL_PATTERNS, ids=lambda p: f"{p.kind}-{p.interval}")
def test_every_pattern_renders_without_raw_rrule(pattern: RecurrencePattern) -> None:
    """No raw RRULE token ever appears in a rendered phrase (criterion 9)."""
    phrase = render_recurrence_terms(pattern_to_rule(pattern))
    for token in ("FREQ=", "BYDAY", "BYHOUR", "BYMONTHDAY", "BYMONTH", "RRULE", "INTERVAL="):
        assert token not in phrase


# --- graceful decline: rules outside the v1 vocabulary --------------------------------------

_OUT_OF_VOCAB: list[RecurrenceRule] = [
    # An irregular multi-hour list (not an even every-N-hours cadence).
    RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(1, 5, 9), byminute=(0,)),
    # Multiple minutes pinned — the picker holds exactly one.
    RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(9,), byminute=(0, 30)),
    # A monthly rule mixing day-of-month AND weekday — not a single picker shape.
    RecurrenceRule(freq=RecurrenceFreq.MONTHLY, bymonthday=(1,), byday=("MO",), byhour=(9,)),
    # A weekly rule with an ordinal weekday (that is a monthly shape, malformed as weekly).
    RecurrenceRule(freq=RecurrenceFreq.WEEKLY, byday=("2MO",), byhour=(9,)),
    # A 5th-weekday ordinal is outside the picker's {1,2,3,4,last} set.
    RecurrenceRule(freq=RecurrenceFreq.MONTHLY, byday=("5MO",), byhour=(9,)),
]


@pytest.mark.parametrize("rule", _OUT_OF_VOCAB)
def test_out_of_vocabulary_rule_declines_from_picker(rule: RecurrenceRule) -> None:
    """A rule outside v1 → no picker-state (declines), but it STILL renders a phrase."""
    assert rule_to_pattern(rule) is None
    phrase = render_recurrence_terms(rule)
    assert phrase  # non-empty — the calendar can show it read-only; chat still steers it
    assert "FREQ=" not in phrase


# --- rendering specifics (the humane vocabulary, A8-D-1/D-8) ---------------------------------


def test_last_day_of_month_renders_humanely() -> None:
    pattern = RecurrencePattern(kind=RecurrenceKind.MONTHLY_DAY, month_day=-1, hour=17)
    rule = pattern_to_rule(pattern)
    expected = "every month on the last day of the month at 17:00 your time"
    assert render_recurrence_terms(rule) == expected


def test_last_weekday_of_month_renders_humanely() -> None:
    rule = pattern_to_rule(
        RecurrencePattern(kind=RecurrenceKind.MONTHLY_WEEKDAY, weekday="FR", ordinal=-1, hour=16)
    )
    assert render_recurrence_terms(rule) == "every month on the last Friday at 16:00 your time"


def test_nth_weekday_renders_with_ordinal() -> None:
    rule = pattern_to_rule(
        RecurrencePattern(kind=RecurrenceKind.MONTHLY_WEEKDAY, weekday="TU", ordinal=2, hour=8)
    )
    assert render_recurrence_terms(rule) == "every month on the 2nd Tuesday at 08:00 your time"


def test_every_n_hours_reads_as_wall_clock_without_listing_marks() -> None:
    # A8-D-8 asks that the phrase can never read as an elapsed-time promise under DST.
    # "your time" is what carries that; the mark list never did, because the mark set this
    # branch matches always starts at 00:00 and steps evenly, so it only ever restated the
    # interval. It cost a twenty-four-item sentence per line of every agenda.
    rule = pattern_to_rule(RecurrencePattern(kind=RecurrenceKind.HOURLY, interval=6, minute=0))
    phrase = render_recurrence_terms(rule)
    assert phrase == "every 6 hours, around the clock, 4 times a day, your time"
    assert "your time" in phrase  # wall-clock-anchored, not elapsed
    assert "06:00" not in phrase, "the mark list must not come back; it is what bloated this"


def test_every_hour_says_every_hour() -> None:
    """The owner's complaint, in one assertion: an hourly rule reads as "every hour"."""
    rule = pattern_to_rule(RecurrencePattern(kind=RecurrenceKind.HOURLY, interval=1, minute=0))
    assert render_recurrence_terms(rule) == "every hour, around the clock, your time"


def test_an_off_the_hour_minute_is_still_stated() -> None:
    """Dropping the marks must not drop the phase: :30 is not :00."""
    rule = pattern_to_rule(RecurrencePattern(kind=RecurrenceKind.HOURLY, interval=1, minute=30))
    assert "30 minutes past" in render_recurrence_terms(rule)


def test_every_minute_of_an_hourly_rhythm_is_named_with_its_volume() -> None:
    # Only the first one was: "every hour at 15 minutes past" for a rule with 48 runs a day.
    hourly = RecurrenceRule(
        freq=RecurrenceFreq.DAILY, byhour=tuple(range(24)), byminute=(45, 15, 15)
    )
    assert render_recurrence_terms(hourly) == (
        "every hour at 15 and 45 minutes past, around the clock, 48 times a day, your time"
    )
    every_other = hourly.model_copy(update={"byhour": tuple(range(0, 24, 2))})
    assert render_recurrence_terms(every_other) == (
        "every 2 hours at 15 and 45 minutes past, around the clock, 24 times a day, your time"
    )


def _generated_rules() -> list[RecurrenceRule]:
    """Rules with hours, over every kind of day, stride and minute list, the same every time.

    ``byhour`` is always given: a rule without hours names no time and no number of runs.
    """
    rng = random.Random(422)  # noqa: S311 - test data, not a secret
    days: list[dict[str, object]] = [
        {"freq": RecurrenceFreq.DAILY},
        {"freq": RecurrenceFreq.WEEKLY, "byday": ("MO", "TU", "WE", "TH", "FR")},
        {"freq": RecurrenceFreq.WEEKLY, "byday": ("SA", "WE")},
        {"freq": RecurrenceFreq.MONTHLY, "bymonthday": (5,)},
    ]

    def marks(size: int) -> tuple[int, ...]:
        if rng.random() < 0.6:
            step = rng.choice([n for n in range(1, size) if size % n == 0 and size // n <= 24])
            return tuple(range(0, size, step))
        return tuple(rng.randrange(size) for _ in range(rng.randint(1, 4)))  # repeats too

    return [
        RecurrenceRule(
            **rng.choice(days),  # type: ignore[arg-type]
            interval=rng.choice((1, 1, 2, 3)),
            byhour=marks(24),
            byminute=marks(60),
        )
        for _ in range(150)
    ]


def _runs_a_day_in_words(phrase: str) -> int:
    volume = re.search(r"(\d+) times a day", phrase)
    if volume:
        return int(volume[1])
    return 24 if phrase.startswith("every hour") else len(re.findall(r"\d\d:\d\d", phrase))


def test_the_runs_a_day_the_words_name_are_the_runs_the_schedule_makes() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for rule in _generated_rules():
        schedule = Schedule(
            id="s1",
            owner_id="u1",
            timezone="UTC",
            recurrence=rule,
            target_job_type="task_leg",
            created_at=start,
            updated_at=start,
        )
        first = next_fire_after(schedule, after=start + timedelta(days=1))
        assert first is not None
        midnight = first.replace(hour=0, minute=0)
        runs = occurrences_between(
            schedule, midnight, midnight + timedelta(days=1, seconds=-1), cap=2000
        )
        phrase = render_recurrence_terms(rule)
        assert _runs_a_day_in_words(phrase) == len(runs), (phrase, rule.to_rrule_string())
        if rule.interval > 1:
            assert phrase.startswith(f"every {rule.interval} "), phrase
            assert "around the clock" not in phrase, phrase


def test_the_last_day_is_named_as_the_day_it_is_for_the_person() -> None:
    end = datetime(2026, 7, 11, 3, 59, 59, tzinfo=UTC)  # the end of the 10th in New York
    rule = RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(9,), until=end)
    phrase = render_human_terms(recurrence=rule, timezone="America/New_York")
    assert phrase.endswith("(until 10 July 2026)")


def test_yearly_on_date_renders() -> None:
    rule = pattern_to_rule(
        RecurrencePattern(kind=RecurrenceKind.YEARLY, month=3, day_of_month=15, hour=9)
    )
    assert render_recurrence_terms(rule) == "every year on 15 March at 09:00 your time"


def test_weekdays_preset_collapses_to_every_weekday() -> None:
    rule = pattern_to_rule(
        RecurrencePattern(
            kind=RecurrenceKind.WEEKLY, weekdays=("MO", "TU", "WE", "TH", "FR"), hour=7
        )
    )
    assert render_recurrence_terms(rule) == "every weekday at 07:00 your time"


def test_bound_renders_count_and_until() -> None:
    counted = pattern_to_rule(RecurrencePattern(kind=RecurrenceKind.DAILY, hour=7, count=5))
    assert render_recurrence_terms(counted) == "every day at 07:00 your time (5 times)"
    until = pattern_to_rule(RecurrencePattern(kind=RecurrenceKind.DAILY, hour=7, until=_UNTIL))
    assert render_recurrence_terms(until).endswith("(until 01 January 2027)")


def test_one_time_renders_in_local_terms() -> None:
    phrase = render_human_terms(
        one_time_at=datetime(2026, 7, 8, 5, 0, tzinfo=UTC), timezone="Europe/Oslo"
    )
    assert phrase == "once, on Wednesday 08 July at 07:00 your time"  # 05:00Z = 07:00 CEST


def test_hourly_interval_must_divide_24() -> None:
    with pytest.raises(ValueError, match="divide 24"):
        RecurrencePattern(kind=RecurrenceKind.HOURLY, interval=5, minute=0)


def test_every_n_minutes_reads_as_the_cadence_with_the_daily_volume() -> None:
    """R4 (BUG A): the pinned-DAILY minute grid ("every 15 minutes") renders as the cadence
    it is, WITH the daily fire volume — informed consent, never a 96-mark list."""
    rule = RecurrenceRule(
        freq=RecurrenceFreq.DAILY, byhour=tuple(range(24)), byminute=(0, 15, 30, 45)
    )
    assert render_recurrence_terms(rule) == (
        "every 15 minutes, around the clock, 96 times a day, your time"
    )


def test_minute_grid_restricted_to_hours_lists_the_real_marks() -> None:
    # A restricted minute grid (BYHOUR=9 × BYMINUTE=0,30) is NOT around-the-clock — it
    # renders the true hour×minute cross product (dateutil fires exactly these marks).
    rule = RecurrenceRule(freq=RecurrenceFreq.DAILY, byhour=(9,), byminute=(0, 30))
    assert render_recurrence_terms(rule) == "every day at 09:00 and 09:30 your time"
