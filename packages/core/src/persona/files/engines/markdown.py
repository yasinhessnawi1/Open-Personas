"""The md engine: Markdown as lines, plus its heading outline (D-FV0-13).

Reading and editing are exactly the txt engine's (:mod:`persona.files.engines.text`); the
read adds the outline of the whole file: every ``#`` heading outside a fenced code block,
with its level, text and line number. Setext headings (a line underlined with ``===`` or
``---``) are not outlined, and the read says so.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

from persona.files.engines._text import TextFile, cut, within_read_budget
from persona.files.engines.text import LineEngine
from persona.files.limits import MAX_WINDOW_ITEMS
from persona.files.reads import Heading, MarkdownRead

if TYPE_CHECKING:
    from persona.files.reads import FileRead
    from persona.files.windows import ReadWindow

__all__ = ["ENGINE", "MarkdownEngine", "outline"]

_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")

_OUTLINE_LIMIT = (
    "The outline lists # headings outside code blocks; headings underlined with === or --- "
    "are not listed."
)


def outline(lines: list[str]) -> tuple[tuple[Heading, ...], bool]:
    """The ``#`` headings outside fenced code, and whether the outline was cut."""
    headings: list[Heading] = []
    fence: str | None = None
    spent = 0
    for number, line in enumerate(lines, start=1):
        opened = _FENCE.match(line)
        if fence is not None:
            if opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= len(fence):
                fence = None
            continue
        if opened:
            fence = opened.group(1)
            continue
        match = _HEADING.match(line)
        if match is None:
            continue
        text, _ = cut((match.group(2) or "").strip())
        spent, fits = within_read_budget(spent, text, 0.2)
        if not fits or len(headings) >= MAX_WINDOW_ITEMS:
            return tuple(headings), True
        headings.append(Heading(level=len(match.group(1)), text=text, line=number))
    return tuple(headings), False


class MarkdownEngine(LineEngine):
    kind: Literal["txt", "md"] = "md"
    line_share: float = 0.6

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        fields = self._read_fields(data, window)
        headings, outline_cut = outline(TextFile.parse(data, kind="md").lines)
        fields["outline"] = headings
        fields["truncated"] = fields["truncated"] or outline_cut
        fields["limits"] = (*fields["limits"], _OUTLINE_LIMIT)
        return MarkdownRead(**fields)


ENGINE = MarkdownEngine()
