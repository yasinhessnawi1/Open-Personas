"""What may be written into a workbook's cells, and as what.

:func:`check_cells` refuses a write the workbook's own structure rules out (an array formula,
a table's header, a pivot table, a locked or a hidden cell); :func:`with_dates` turns a date
written into a date cell into the number the file stores.
"""

from __future__ import annotations

import bisect
from typing import TYPE_CHECKING

from persona.files.engines._celldates import date_readings, looks_like_a_date
from persona.files.engines._ooxml import a1, local, parse_part, parse_range
from persona.files.engines._sheetxml import NewValue
from persona.files.errors import UnsupportedFileOperationError

if TYPE_CHECKING:
    from persona.files.engines._sheetxml import SheetXml
    from persona.files.engines.xlsxfile import Workbook
    from persona.files.refusals import UnsupportedReason

__all__ = ["check_cells", "range_ref", "unsupported", "with_dates"]


def unsupported(
    reason: UnsupportedReason, op: str, number: int, detail: str = ""
) -> UnsupportedFileOperationError:
    return UnsupportedFileOperationError(
        kind="xlsx", reason=reason, op=op, operation_number=number or None, detail=detail
    )


def check_cells(
    workbook: Workbook,
    part: str,
    sheet: SheetXml,
    targets: dict[tuple[int, int], tuple[NewValue, int]],
) -> None:
    arrays, masters = sheet.protected()
    headers: list[tuple[int, int, int, int]] = []
    for table in workbook.related(part, "table"):
        root = parse_part(table, workbook.package.read(table))
        box = parse_range(root.get("ref", ""))
        count = root.get("headerRowCount", "1")
        if box is not None and count.isdigit() and int(count) > 0:
            headers.append((box[0], box[1], box[0] + int(count) - 1, box[3]))
    pivots: list[tuple[int, int, int, int]] = []
    for pivot in workbook.related(part, "pivotTable"):
        root = parse_part(pivot, workbook.package.read(pivot))
        location = next((c for c in root if local(c.tag) == "location"), None)
        box = parse_range(location.get("ref", "")) if location is not None else None
        if box is None:
            continue
        pages = location.get("rowPageCount", "0") if location is not None else "0"
        top = box[0] - (int(pages) + 1 if pages.isdigit() and int(pages) > 0 else 0)
        pivots.append((max(top, 1), box[1], box[2], box[3]))
    covered = _covered(sheet, targets)
    styles = workbook.styles() if sheet.sheet_protected() else None
    rows = {row for row, _ in targets} if styles is not None else ()
    cell_styles = {row: sheet.styles_in(row) for row in rows}
    for (row, column), (_, number) in sorted(targets.items(), key=lambda t: t[1][1]):
        reason: UnsupportedReason | None = None
        if styles is not None:
            # A protected sheet: only the cells its author unlocked may change. A new cell
            # has no style, so it is locked, as in Excel.
            style = cell_styles[row].get(column)
            if style is None or styles.is_locked(style):
                reason = "sheet_protected"
        if reason is not None:
            pass
        elif any(_inside(row, column, box) for box in arrays):
            reason = "in_array_formula"
        elif (row, column) in masters:
            reason = "shared_formula_master"
        elif any(_inside(row, column, box) for box in headers):
            reason = "table_header"
        elif any(_inside(row, column, box) for box in pivots):
            reason = "in_pivot_table"
        elif (row, column) in covered:
            box = covered[row, column]
            raise unsupported(
                "merged_cell",
                "set_cells",
                number,
                f"{a1(row, column)} is hidden under the merged range {range_ref(box)}; "
                f"write {a1(box[0], box[1])} instead",
            )
        if reason is not None:
            raise UnsupportedFileOperationError(
                kind="xlsx",
                reason=reason,
                op="set_cells",
                operation_number=number,
                detail=a1(row, column),
            )


def _covered(
    sheet: SheetXml, targets: dict[tuple[int, int], tuple[NewValue, int]]
) -> dict[tuple[int, int], tuple[int, int, int, int]]:
    """The targets that would put something under a merged range's top left cell, where no
    one sees it, each with its range. Emptying such a cell is fine."""
    filled = sorted(
        position
        for position, (new, _) in targets.items()
        if new.value is not None or new.formula is not None
    )
    found: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    for box in sheet.merged() if filled else ():
        for position in filled[bisect.bisect_left(filled, (box[0], 0)) :]:
            if position[0] > box[2]:
                break
            if _inside(*position, box) and position != box[:2]:
                found[position] = box
    return found


def with_dates(
    workbook: Workbook, sheet: SheetXml, targets: dict[tuple[int, int], tuple[NewValue, int]]
) -> dict[tuple[int, int], NewValue]:
    """The values of ``targets``, each date or time meant for a cell with a date format as
    the number that format shows.

    That is text written as a read shows it, or as people write dates when it has only one
    reading. With two (``05.01.2026``) it is refused, naming both: a wrong month would look
    right. Text that names no real day stays text, which a read then points out.
    """
    values = {position: new for position, (new, _) in targets.items()}
    texts = {
        position: new.value
        for position, new in values.items()
        if isinstance(new.value, str) and (looks_like_a_date(new.value) or date_readings(new.value))
    }
    if not texts:
        return values
    dates = workbook.dates()
    styles = {row: sheet.styles_in(row) for row in {row for row, _ in texts}}
    for (row, column), text in texts.items():
        style = styles[row].get(column, 0)
        if not dates.is_date(style):
            continue
        readings = date_readings(text)
        if len(readings) > 1:
            raise unsupported(
                "ambiguous_date",
                "set_cells",
                targets[row, column][1],
                f"{text} in {a1(row, column)} can be {readings[0]} or {readings[1]}",
            )
        serial = dates.serial(readings[0] if readings else text, style)
        if serial is not None:
            values[row, column] = NewValue(serial)
    return values


def _inside(row: int, column: int, box: tuple[int, int, int, int]) -> bool:
    return box[0] <= row <= box[2] and box[1] <= column <= box[3]


def range_ref(box: tuple[int, int, int, int]) -> str:
    start, end = a1(box[0], box[1]), a1(box[2], box[3])
    return start if start == end else f"{start}:{end}"
