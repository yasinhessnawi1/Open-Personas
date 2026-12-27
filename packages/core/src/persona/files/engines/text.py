"""The txt engine: plain text and the plain-text family (D-FV0-13, D-FV0-28).

yaml, toml, ini, log and code files are this kind too: they are edited line by line and
nothing in them is parsed, so comments and order cannot be lost.

- **Read:** numbered lines in a window, the encoding (``utf-8`` or ``utf-8-sig``, or
  ``undecodable`` for a file that is not UTF-8) and the line ending.
- **Edit:** ``replace_lines``, ``insert_lines``, ``append_text``, applied in order; each
  operation's line numbers are those of the file as the operations before it left it.
  Every line the operations did not touch keeps its exact bytes, ending included; new lines
  take the ending of the line beside them; a file without a final line ending keeps
  having none; a byte order mark is kept.
- **Refused:** a file that is not UTF-8 is never edited (``not_utf8``): decoding it with
  replacement characters would change it. A line number past the file is ``out_of_range``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from persona.files.engines._text import TextFile, cut, render_numbered, within_read_budget
from persona.files.operations import AppendText, InsertLines, ReplaceLines
from persona.files.ports import EngineOutput
from persona.files.reads import NumberedLine, RenderedText, TextRead
from persona.files.windows import LineWindow

if TYPE_CHECKING:
    from persona.files.operations import FileEdit
    from persona.files.reads import FileRead
    from persona.files.windows import ReadWindow

__all__ = ["ENGINE", "LineEngine", "TextEngine"]

_PLAIN_TEXT_LIMIT = (
    "Nothing in a plain-text file is parsed, so its structure (yaml, toml, code) is not "
    "checked; an edit changes only the lines it names."
)


def _window(window: ReadWindow | None) -> LineWindow:
    return window if isinstance(window, LineWindow) else LineWindow()


class LineEngine:
    """The line-based engine shared by txt and md."""

    kind: Literal["txt", "md"] = "txt"

    #: The share of the read bound the window's lines may fill.
    line_share: float = 0.85

    # ----- reading ----------------------------------------------------------------------

    def _lines(self, text: TextFile, window: LineWindow) -> tuple[tuple[NumberedLine, ...], bool]:
        first = window.start_line - 1
        picked = text.lines[first : first + window.line_count]
        lines: list[NumberedLine] = []
        spent, truncated = 0, first + len(picked) < len(text.lines)
        for offset, content in enumerate(picked):
            shown, was_cut = cut(content)
            spent, fits = within_read_budget(spent, shown, self.line_share)
            if not fits:
                truncated = True
                break
            lines.append(NumberedLine(number=first + offset + 1, text=shown, truncated=was_cut))
            truncated = truncated or was_cut
        return tuple(lines), truncated

    def _read_fields(self, data: bytes, window: ReadWindow | None) -> dict[str, Any]:
        text = TextFile.parse(data, kind=self.kind)
        chosen = _window(window)
        lines, truncated = self._lines(text, chosen)
        fields: dict[str, Any] = {
            "encoding": text.encoding,
            "line_ending": text.line_ending,
            "total_lines": len(text.lines),
            "window": chosen,
            "lines": lines,
            "truncated": truncated,
            "limits": (_PLAIN_TEXT_LIMIT,),
        }
        if not text.decodable:
            fields.update(editable=False, not_editable_reason="not_utf8")
        return fields

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        return TextRead(**self._read_fields(data, window))

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        text = TextFile.parse(data, kind=self.kind)
        chosen = _window(window)
        first = chosen.start_line - 1
        picked = text.lines[first : first + chosen.line_count]
        header = f"{len(text.lines)} lines, {text.encoding}, {text.line_ending} endings\n"
        body, used = render_numbered(
            [(first + n + 1, line) for n, line in enumerate(picked)], header=header
        )
        shown_to = first + used
        more = shown_to < len(text.lines)
        return RenderedText(
            kind=self.kind,
            text=body,
            truncated=more,
            next_window=LineWindow(start_line=shown_to + 1, line_count=chosen.line_count)
            if more
            else None,
        )

    # ----- editing ----------------------------------------------------------------------

    def apply(self, data: bytes, edit: FileEdit) -> EngineOutput:
        text = TextFile.parse(data, kind=self.kind)
        operations = getattr(edit, "operations", ())
        if not operations:
            return EngineOutput(data=data, changed=False)
        text.require_editable()
        for number, op in enumerate(operations, start=1):
            if isinstance(op, ReplaceLines):
                text.replace_lines(op.start_line, op.end_line, op.lines, number=number)
            elif isinstance(op, InsertLines):
                text.insert_lines(op.before_line, op.lines, number=number)
            elif isinstance(op, AppendText):
                text.append_text(op.text)
            else:  # pragma: no cover - the edit's union admits nothing else
                msg = f"not a {self.kind} operation"
                raise TypeError(msg)
        out = text.to_bytes()
        return EngineOutput(data=out, changed=out != data)


class TextEngine(LineEngine):
    kind: Literal["txt", "md"] = "txt"


ENGINE = TextEngine()
