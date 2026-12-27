"""Dates and times in cells: serial numbers in the file, ISO 8601 text in a read.

A spreadsheet stores a date as a number of days from the workbook's epoch and shows it as a
date only through the cell's number format. :class:`CellDates` turns such a number into the
text a read shows, and that exact text back into the number, so a date written the way it
was read stays a date.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = ["CellDates", "date_readings", "looks_like_a_date"]

_DAY_MS = 86_400_000
#: Quoted text and bracketed sections of a number format: not date or time tokens.
_QUOTED = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
_TIME = r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?"
_ISO_LIKE = re.compile(rf"[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}(?:[T ]{_TIME})?|{_TIME}")
#: A date as people write one: day and month either way round and a year of four or two
#: digits, or the year first, between points, slashes or dashes, and maybe a time.
_WRITTEN = re.compile(
    r"(?:(?P<first>[0-9]{4})(?P<a>[./-])(?P<month>[0-9]{1,2})(?P=a)(?P<day>[0-9]{1,2})"
    r"|(?P<one>[0-9]{1,2})(?P<b>[./-])(?P<two>[0-9]{1,2})(?P=b)(?P<year>[0-9]{4}|[0-9]{2}))"
    r"(?:,? (?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2})(?::(?P<second>[0-9]{2}))?"
    r"(?: ?(?P<half>[AaPp])[Mm])?)?"
)
#: Day 0 by calendar: 1904, 1900 from March on, 1900 before Excel's fictitious 29 February.
_EPOCH_1904 = dt.datetime(1904, 1, 1)
_EPOCH_1900 = dt.datetime(1899, 12, 30)
_EPOCH_EARLY_1900 = dt.datetime(1899, 12, 31)


def looks_like_a_date(text: str) -> bool:
    """Whether a person or a persona could take ``text`` for a date or time in a read."""
    if _ISO_LIKE.fullmatch(text) is not None:
        return True
    written = _WRITTEN.fullmatch(text)
    # With a year of two digits it may as well be a version or a section number.
    return written is not None and len(written["first"] or written["year"]) == 4  # noqa: PLR2004


def date_readings(text: str) -> tuple[str, ...]:
    """Every date ``text`` can mean, each as a read shows it, when it is written the way
    people write dates (``31.1.2026``, ``1/31/2026``, ``31.1.26``); empty when it is not, or
    names no real day. ISO 8601 text has no other reading and is not looked at here."""
    written = _WRITTEN.fullmatch(text)
    if written is None or _ISO_LIKE.fullmatch(text) is not None:
        return ()
    if written["first"] is not None:
        days = [(written["first"], written["month"], written["day"])]
    else:
        one, two, year = written["one"], written["two"], written["year"]
        years = [year] if len(year) == 4 else ["20" + year, "19" + year]  # noqa: PLR2004
        days = [(each, *pair) for each in years for pair in ((two, one), (one, two))]
    hour = int(written["hour"] or 0)
    if written["half"] is not None:
        if not 1 <= hour <= 12:  # noqa: PLR2004
            return ()
        hour = hour % 12 + (12 if written["half"] in "Pp" else 0)
    clock = (hour, int(written["minute"] or 0), int(written["second"] or 0))
    found: dict[str, None] = {}  # in order, each once
    for numbers in days:
        try:
            day = dt.date(*(int(number) for number in numbers))
            moment = dt.datetime.combine(day, dt.time(*clock))
        except ValueError:
            continue
        found[_iso(moment)] = None
    return tuple(found)


def _iso(moment: dt.datetime) -> str:
    """The text a read shows for ``moment``: no time at midnight."""
    return (moment.date() if moment.time() == dt.time(0, 0) else moment).isoformat()


class CellDates:
    """The date formats of one workbook, by cell style, and its epoch."""

    def __init__(self, formats: Sequence[int], codes: Mapping[int, str], *, date1904: bool) -> None:
        from openpyxl.styles.numbers import (  # noqa: PLC0415 - read-only helpers, in the worker
            BUILTIN_FORMATS,
            is_date_format,
            is_timedelta_format,
        )

        self._date1904 = date1904
        self._dates: set[int] = set()
        self._times: set[int] = set()  # a time with no date part (hh:mm:ss)
        for index, number in enumerate(formats):
            code = codes.get(number, BUILTIN_FORMATS.get(number, "General"))
            if not is_date_format(code) or is_timedelta_format(code):
                continue
            self._dates.add(index)
            bare = _QUOTED.sub("", code).lower()
            if "y" not in bare and "d" not in bare:
                self._times.add(index)

    def is_date(self, style: int) -> bool:
        """Whether a cell of ``style`` shows its number as a date or time."""
        return style in self._dates

    def shown(self, number: float, style: int) -> str | None:
        """The ISO text of ``number`` in a cell of ``style``; None when it is no date there.

        A cell formatted as a time shows the time alone only when its number holds no day.
        """
        if style not in self._dates:
            return None
        moment = _moment(number, date1904=self._date1904)
        if moment is None:
            return None
        if style in self._times and number < 1:
            return moment.time().isoformat()
        return _iso(moment)

    def serial(self, text: str, style: int) -> float | None:
        """The number a read shows as exactly ``text`` in a cell of ``style``, if any."""
        if style not in self._dates or not looks_like_a_date(text):
            return None
        epochs = (_EPOCH_1904,) if self._date1904 else (_EPOCH_1900, _EPOCH_EARLY_1900)
        try:
            if text[2] == ":":
                moments = [dt.datetime.combine(epochs[0], dt.time.fromisoformat(text))]
            else:
                moments = [dt.datetime.fromisoformat(text)] * len(epochs)
        except ValueError:
            return None
        for moment, epoch in zip(moments, epochs, strict=False):
            milliseconds = round((moment - epoch) / dt.timedelta(milliseconds=1))
            days, rest = divmod(milliseconds, _DAY_MS)
            number = days + rest / _DAY_MS if rest else days
            if self.shown(number, style) == text:
                return number
        return None


def _moment(number: float, *, date1904: bool) -> dt.datetime | None:
    """A serial date as a moment: days from 1904-01-01, or from 1900 with Excel's fictitious
    29 February 1900 (serial 60, which has no moment)."""
    if date1904:
        base = _EPOCH_1904
    elif number >= 61 or 0 <= number < 1:
        base = _EPOCH_1900
    elif 1 <= number < 60:
        base = _EPOCH_EARLY_1900
    else:
        return None
    try:
        return base + dt.timedelta(milliseconds=round(number * _DAY_MS))
    except OverflowError:
        return None
