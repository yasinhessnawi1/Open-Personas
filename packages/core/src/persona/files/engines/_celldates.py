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

__all__ = ["CellDates", "looks_like_a_date"]

_DAY_MS = 86_400_000
#: Quoted text and bracketed sections of a number format: not date or time tokens.
_QUOTED = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
_TIME = r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?"
_ISO_LIKE = re.compile(rf"[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}(?:[T ]{_TIME})?|{_TIME}")
#: Day 0 by calendar: 1904, 1900 from March on, 1900 before Excel's fictitious 29 February.
_EPOCH_1904 = dt.datetime(1904, 1, 1)
_EPOCH_1900 = dt.datetime(1899, 12, 30)
_EPOCH_EARLY_1900 = dt.datetime(1899, 12, 31)


def looks_like_a_date(text: str) -> bool:
    """Whether a person or a persona could take ``text`` for a date or time in a read."""
    return _ISO_LIKE.fullmatch(text) is not None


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
        if moment.time() == dt.time(0, 0):
            return moment.date().isoformat()
        return moment.isoformat()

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
