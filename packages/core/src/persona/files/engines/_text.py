"""Shared text handling for the text-family engines: bytes, lines and their endings.

Fidelity is the point (FV0 T3): every byte an edit did not touch stays as it was. So a file
is held as its lines, each with the exact ending it had (``\\r\\n``, ``\\r``, ``\\n``, or none
for a last line without one), plus whether it began with a UTF-8 byte order mark. Only the
lines an operation names are changed; the rest are joined back unchanged.

Only ``\\r\\n``, ``\\r`` and ``\\n`` end a line here, never the other characters Python's
``splitlines`` also splits on (form feed, ``\\u2028`` and the rest), which a text file holds
as ordinary characters.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Literal

from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_READ_JSON_BYTES, MAX_RENDER_BYTES, MAX_VALUE_CHARS

__all__ = [
    "BOM",
    "TextFile",
    "cut",
    "line_ending_name",
    "render_numbered",
    "within_read_budget",
]

BOM = b"\xef\xbb\xbf"
_LINE = re.compile(r"([^\r\n]*)(\r\n|\r|\n|$)")
_BREAK = re.compile(r"\r\n|\r|\n")

LineEnding = Literal["lf", "crlf", "cr", "mixed", "none"]


def cut(value: str) -> tuple[str, bool]:
    """``value`` within the per-value bound, and whether it was cut."""
    if len(value) <= MAX_VALUE_CHARS:
        return value, False
    return value[:MAX_VALUE_CHARS], True


def within_read_budget(spent: int, value: str, share: float = 0.85) -> tuple[int, bool]:
    """Add ``value``'s JSON size to ``spent``; False once ``share`` of the read bound is used.

    ``json.dumps`` escapes every non-ASCII character as six bytes, so this over-counts and
    a read built within it always fits the bound.
    """
    spent += len(json.dumps(value)) + 48
    return spent, spent <= int(MAX_READ_JSON_BYTES * share)


def line_ending_name(endings: list[str]) -> LineEnding:
    kinds = {e for e in endings if e}
    if not kinds:
        return "none"
    if len(kinds) > 1:
        return "mixed"
    return {"\n": "lf", "\r\n": "crlf", "\r": "cr"}[kinds.pop()]  # type: ignore[return-value]


def render_numbered(numbers_and_texts: list[tuple[int, str]], header: str = "") -> tuple[str, int]:
    """``N| text`` lines within the render bound; returns the text and how many lines fit."""
    parts = [header] if header else []
    size = len(header.encode("utf-8"))
    used = 0
    for number, text in numbers_and_texts:
        shown, was_cut = cut(text)
        line = f"{number:>6}| {shown}{' [cut]' if was_cut else ''}\n"
        size += len(line.encode("utf-8"))
        if size > MAX_RENDER_BYTES:
            break
        parts.append(line)
        used += 1
    return "".join(parts), used


@dataclass
class TextFile:
    """A text file as lines with their exact endings, and its byte order mark."""

    kind: str
    bom: bool
    lines: list[str] = field(default_factory=list)
    endings: list[str] = field(default_factory=list)
    decodable: bool = True

    # ----- reading ----------------------------------------------------------------------

    @classmethod
    def parse(cls, data: bytes, *, kind: str) -> TextFile:
        """Split ``data`` into lines; a file that is not UTF-8 is held decoded with
        replacement characters, for reading only (``decodable`` false)."""
        bom = data.startswith(BOM)
        body = data[len(BOM) :] if bom else data
        try:
            text = body.decode("utf-8")
            decodable = True
        except UnicodeDecodeError:
            text = body.decode("utf-8", errors="replace")
            decodable = False
        lines, endings = _split(text)
        return cls(kind=kind, bom=bom, lines=lines, endings=endings, decodable=decodable)

    @property
    def encoding(self) -> Literal["utf-8", "utf-8-sig", "undecodable"]:
        if not self.decodable:
            return "undecodable"
        return "utf-8-sig" if self.bom else "utf-8"

    @property
    def line_ending(self) -> LineEnding:
        return line_ending_name(self.endings)

    def to_bytes(self) -> bytes:
        text = "".join(c + e for c, e in zip(self.lines, self.endings, strict=True))
        return (BOM if self.bom else b"") + text.encode("utf-8")

    # ----- editing ----------------------------------------------------------------------

    def require_editable(self) -> None:
        if not self.decodable:
            raise FileEditWouldDamageError(kind=self.kind, reason="not_utf8")

    def _ending_near(self, index: int) -> str:
        """The ending a new line placed at ``index`` (0-based) takes: its neighbour's."""
        for probe in (index - 1, index, *range(len(self.endings) - 1, -1, -1)):
            if 0 <= probe < len(self.endings) and self.endings[probe]:
                return str(self.endings[probe])
        return "\n"

    def _out_of_range(self, op: str, number: int, detail: str) -> UnsupportedFileOperationError:
        return UnsupportedFileOperationError(
            kind=self.kind, reason="out_of_range", op=op, operation_number=number, detail=detail
        )

    def replace_lines(self, start: int, end: int, new: tuple[str, ...], *, number: int) -> None:
        """Replace lines ``start`` to ``end`` (1-based, inclusive) with ``new``."""
        if end > len(self.lines):
            raise self._out_of_range(
                "replace_lines", number, f"the file has {len(self.lines)} lines"
            )
        first, last = start - 1, end - 1
        tail_ending = self.endings[last]  # the replaced block's last ending, kept
        ending = self._ending_near(first)
        new_endings = [ending] * len(new)
        if new_endings:
            new_endings[-1] = tail_ending
        # Deleting removes exactly the named lines' bytes: the line before keeps its own
        # ending, so deleting a last line that had none leaves the file ending in one.
        self.lines[first : last + 1] = list(new)
        self.endings[first : last + 1] = new_endings
        self._settle(first, first + len(new))

    def insert_lines(self, before: int, new: tuple[str, ...], *, number: int) -> None:
        """Insert ``new`` before line ``before`` (1-based; one past the last appends)."""
        if before > len(self.lines) + 1:
            raise self._out_of_range(
                "insert_lines", number, f"the file has {len(self.lines)} lines"
            )
        index = before - 1
        ending = self._ending_near(index)
        new_endings = [ending] * len(new)
        if index == len(self.lines) and self.lines:
            # Appending after a last line: it needs an ending now, and the file's final
            # line keeps the one it had (or none).
            final = self.endings[-1]
            if not final:
                self.endings[-1] = ending
                new_endings[-1] = ""
        self.lines[index:index] = list(new)
        self.endings[index:index] = new_endings
        self._settle(index, index + len(new))

    def _settle(self, lo: int, hi: int) -> None:
        """Keep the lines readable back as they are after new lines ``lo`` to ``hi`` (0-based,
        exclusive) went in, or lines were deleted at ``lo``.

        Two arrangements would not read back as the same lines, and only an edit can make
        them, at its own edges:

        - a line ending in ``\\r`` followed by an empty line ending in ``\\n``: the two
          endings read back as one ``\\r\\n``, and the empty line is lost. A new line's
          ending becomes ``\\r\\n`` (the new one of the two, or the earlier one when a
          deletion brought two old lines together; that one byte is the only change).
        - an empty last line with no ending: it reads back as no line at all. It takes the
          ending of the line beside it.
        """
        for i in range(max(0, lo - 1), min(len(self.lines) - 1, hi + 1)):
            if self.endings[i] == "\r" and not self.lines[i + 1] and self.endings[i + 1] == "\n":
                new_second = lo <= i + 1 < hi
                self.endings[i + 1 if new_second else i] = "\r\n"
        if self.lines and not self.lines[-1] and not self.endings[-1]:
            self.endings[-1] = self._ending_near(len(self.lines) - 1)

    def append_text(self, text: str) -> None:
        """Append ``text`` at the end; its line breaks become the file's line ending.

        Text appended to a last line without an ending continues that line. Only that line
        is read again with the new text: a line that has an ending cannot join it (when it
        ends in ``\\r``, the appended breaks are ``\\r`` too, so no ``\\r\\n`` forms).
        """
        ending = self._ending_near(len(self.lines))
        normalised = _BREAK.sub(lambda _m: ending, text)
        start = len(self.lines) - 1 if self.lines and not self.endings[-1] else len(self.lines)
        tail = "".join(c + e for c, e in zip(self.lines[start:], self.endings[start:], strict=True))
        lines, endings = _split(tail + normalised)
        self.lines[start:] = lines
        self.endings[start:] = endings


def _split(text: str) -> tuple[list[str], list[str]]:
    """``text``'s lines and their exact endings."""
    lines: list[str] = []
    endings: list[str] = []
    for match in _LINE.finditer(text):
        content, ending = match.group(1), match.group(2)
        if not ending and not content and match.end() == len(text):
            break  # the empty tail after a final line ending, or an empty file
        lines.append(content)
        endings.append(ending)
        if not ending:
            break
    return lines, endings
