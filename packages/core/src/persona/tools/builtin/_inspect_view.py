"""What one ``file_inspect`` puts into the turn: a bounded part, and where the rest is.

A tool's result stays in the conversation and is sent to the model again on every later
round, so the whole read a window allows (up to 1 MiB of JSON) is far too much for it. This
module cuts a read to a number of characters:

- without a window, :data:`DEFAULT_INSPECT_CHARS` and at most :data:`DEFAULT_INSPECT_CELLS`
  cells, enough to see what the file is;
- with a window, :data:`MAX_INSPECT_CHARS`.

What is left out is always named: a sentence per list says what is shown of how much and
gives the exact argument for the next call. Whole entries are kept where they fit. One entry
too long for any call is cut inside and marked ``truncated``, so each call gets further.

The user's own read, through the files routes, is not cut here.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from persona.files.reads import FileRead

__all__ = [
    "DEFAULT_INSPECT_CELLS",
    "DEFAULT_INSPECT_CHARS",
    "MAX_INSPECT_CHARS",
    "SIDE_LISTS",
    "compact",
    "fit_inspection",
]

#: The longest result of an inspect with no window: about 4,000 tokens.
DEFAULT_INSPECT_CHARS: int = 12_000

#: The longest result of an inspect with a window: about 10,000 tokens.
MAX_INSPECT_CHARS: int = 32_000

#: The most cells an inspect with no window shows.
DEFAULT_INSPECT_CELLS: int = 200

#: The longest single entry (a table, a slide, a row): under half of what a call with a
#: window has room for, so the entry a sentence names always fits in the call it asks for.
_MAX_ENTRY_CHARS: int = 12_000

#: Kept free for the sentences about what is left out.
_NOTES_CHARS: int = 1_500

#: The list a window moves over, per kind.
_WINDOWED: dict[str, str] = {
    "txt": "lines",
    "md": "lines",
    "csv": "rows",
    "json": "nodes",
    "xlsx": "cells",
    "docx": "paragraphs",
    "pptx": "slides",
    "pdf": "pages",
}

#: The lists a read returns whatever its window; ``skip`` moves over these.
SIDE_LISTS: dict[str, tuple[str, ...]] = {
    "md": ("outline",),
    "csv": ("header",),
    "xlsx": ("sheets",),
    "docx": ("tables", "comments"),
    "pptx": ("layouts",),
    "pdf": ("fields",),
}

#: Where a numbered list's length is, and its window's two fields.
_NUMBERED: dict[str, tuple[str, str, str]] = {
    "lines": ("total_lines", "start_line", "line_count"),
    "rows": ("total_rows", "start_row", "row_count"),
    "paragraphs": ("total_paragraphs", "start", "count"),
    "slides": ("total_slides", "start", "count"),
    "pages": ("page_count", "start_page", "page_count"),
}

_CELL = re.compile(r"^([A-Z]+)([0-9]+)$")

#: The longest JSON pointer a sentence repeats.
_MAX_POINTER_CHARS: int = 300


def compact(value: object) -> str:
    """``value`` as JSON without spaces."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def fit_inspection(
    payload: Mapping[str, Any],
    read: FileRead,
    *,
    windowed: bool,
    skip: Mapping[str, int],
) -> dict[str, Any]:
    """``payload`` with ``read`` cut to size, and ``more``: how to read what is left out.

    Args:
        payload: The rest of the result; its size counts.
        read: The gateway's read.
        windowed: Whether the caller named a window (:data:`MAX_INSPECT_CHARS`, else
            :data:`DEFAULT_INSPECT_CHARS`).
        skip: Per side list, how many of its first entries to leave out.
    """
    shown = read.model_dump(mode="json")
    main = _WINDOWED.get(read.kind)
    if main is None:
        return {**payload, "read": shown}
    entries = [_shorten(_bare(entry), _MAX_ENTRY_CHARS) for entry in shown[main]]
    sides = {
        name: [_shorten(entry, _MAX_ENTRY_CHARS) for entry in shown[name]]
        for name in SIDE_LISTS.get(read.kind, ())
        if shown[name]
    }
    empty: dict[str, Any] = {**shown, main: [], **{name: [] for name in sides}}
    limit = MAX_INSPECT_CHARS if windowed else DEFAULT_INSPECT_CHARS
    room = limit - len(compact({**payload, "read": empty})) - _NOTES_CHARS

    offered = entries
    if read.kind == "xlsx" and not windowed:
        offered = entries[:DEFAULT_INSPECT_CELLS]
    waiting = {name: rows[max(0, skip.get(name, 0)) :] for name, rows in sides.items()}
    # The window's list gets at least half, and all that the side lists leave.
    for_main = max(room // 2, room - sum(_size(rows) for rows in waiting.values()))
    kept = _first(offered, for_main)
    notes: list[str] = []
    if main == "cells":
        kept, note = _cells_left(shown, entries, kept)
    elif main == "nodes":
        note = _nodes_left(shown, len(kept))
    else:
        note = _numbered_left(shown, main, entries, kept)
    if note:
        notes.append(note)

    left = room - _size(kept)
    cut: dict[str, Any] = {main: kept}
    for name, rows in waiting.items():
        cut[name] = _first(rows, left)
        left -= _size(cut[name])
        start = len(sides[name]) - len(rows)
        end = start + len(cut[name])
        if end < len(sides[name]):
            notes.append(
                f"{end - start} of the {len(sides[name])} {name} are shown. For the next, call "
                f"file_inspect with skip {compact({name: end})} and a small window."
            )
    truncated = bool(shown["truncated"] or notes)
    result = {**payload, "read": {**shown, **cut, "truncated": truncated}}
    return {**result, "more": " ".join(notes)} if notes else result


def _size(entries: Sequence[object]) -> int:
    return sum(len(compact(entry)) + 1 for entry in entries)


def _first(entries: list[Any], room: int) -> list[Any]:
    """The first entries that fit in ``room`` characters."""
    for count, entry in enumerate(entries):
        room -= len(compact(entry)) + 1
        if room < 0:
            return entries[:count]
    return entries


def _bare(value: Any) -> Any:  # noqa: ANN401 (a JSON value)
    """``value`` without the fields that say nothing: a null, and ``truncated`` false."""
    if isinstance(value, dict):
        return {
            key: _bare(item)
            for key, item in value.items()
            if item is not None and not (key == "truncated" and item is False)
        }
    return [_bare(item) for item in value] if isinstance(value, list) else value


def _shorten(entry: Any, room: int) -> Any:  # noqa: ANN401 (a JSON value)
    """``entry`` cut inside to at most ``room`` characters and marked, if it is longer.

    Its longest list keeps its first items and says how many there were; where a text is the
    longest, the text is cut.
    """
    size = len(compact(entry))
    if size <= room:
        return entry
    if isinstance(entry, str):
        return entry[: len(entry) * room // size]
    if not isinstance(entry, dict):
        return entry
    key = max(entry, key=lambda name: len(compact(entry[name])))
    value = entry[key]
    if isinstance(value, str):
        # Two long texts (a formula and its cached value) take two passes.
        shorter = {**entry, key: value[: len(value) * room // (2 * size)], "truncated": True}
        return _shorten(shorter, room) if len(compact(shorter)) < size else shorter
    if not isinstance(value, list):
        return entry
    marked = {**entry, key: [], f"{key}_total": len(value), "truncated": True}
    inner = room - len(compact(marked))
    kept = _first(value, inner)
    if not kept and isinstance(value[0], dict):
        kept = [_shorten(value[0], inner)]
    return {**marked, key: kept}


def _numbered_left(
    shown: Mapping[str, Any], main: str, entries: list[Any], kept: list[Any]
) -> str | None:
    total_field, start_field, count_field = _NUMBERED[main]
    total = shown[total_field]
    if not entries:
        return None
    first = entries[0]["number"]
    after = kept[-1]["number"] + 1 if kept else first
    if after > total:
        return None
    count = shown["window"][count_field] if len(kept) == len(entries) else max(1, len(kept))
    window = compact({start_field: after, count_field: count})
    what = f"{main.capitalize()} {first} to {after - 1} of {total}" if kept else f"No {main}"
    return f"{what} are shown. To read on, call file_inspect with window {window}."


def _nodes_left(shown: Mapping[str, Any], kept: int) -> str | None:
    nodes = shown["nodes"]
    cut_by_window = shown["truncated"] and len(nodes) == shown["window"]["max_nodes"]
    if kept == len(nodes) and not cut_by_window:
        return None
    pointer = nodes[kept]["pointer"] if kept < len(nodes) else None
    example = ""
    if pointer is not None and len(pointer) <= _MAX_POINTER_CHARS:
        example = f" The first one left out is window {compact({'pointer': pointer})}."
    return (
        f"The first {kept} nodes are shown. To read another part, call file_inspect with a "
        f"window that has its pointer, or file_render for more at once.{example}"
    )


def _cells_left(
    shown: Mapping[str, Any], entries: list[Any], kept: list[Any]
) -> tuple[list[Any], str | None]:
    """The cells to show, in whole rows where more than one fits, and the next range."""
    if len(kept) == len(entries):
        return kept, None
    column, row = _cell(entries[len(kept)]["ref"])
    start, _, end = (shown["window"]["cell_range"] or "A1").partition(":")
    left, _ = _cell(start)
    right, bottom = _cell(end or start)
    whole = [entry for entry in kept if _cell(entry["ref"])[1] < row]
    if whole:
        ranges = [f"{left}{row}:{right}{bottom}"]
    else:  # the first row alone is too long: the rest of it, then the rows below
        whole = kept
        ranges = [f"{column}{row}:{right}{row}"]
        if row < bottom:
            ranges.append(f"{left}{row + 1}:{right}{bottom}")
    windows = " and then ".join(
        compact({"sheet": shown["sheet"], "cell_range": cells}) for cells in ranges
    )
    return whole, (
        f"The first {len(whole)} cells are shown. To read on, call file_inspect with window "
        f"{windows}, or with the range you need."
    )


def _cell(ref: str) -> tuple[str, int]:
    found = _CELL.match(ref)
    return (found[1], int(found[2])) if found else ("A", 1)
