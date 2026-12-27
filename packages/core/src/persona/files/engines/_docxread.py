"""What a document read shows beside its paragraphs: every table and every comment."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from persona.files.engines._text import cut, within_read_budget
from persona.files.limits import MAX_VALUE_CHARS
from persona.files.reads import CommentAnchor, TableRead

if TYPE_CHECKING:
    from persona.files.engines.docxfile import _Doc

__all__ = ["read_comments", "read_tables"]

#: The share of a read that table text may take.
_TABLES_SHARE = 0.25


def read_tables(doc: _Doc) -> tuple[tuple[TableRead, ...], tuple[str, ...], bool]:
    """The body's tables, a sentence for each thing left out of them, and whether any is.

    A document with more table text than one read holds keeps whole rows from the start.
    """
    tables: list[TableRead] = []
    notes: list[str] = []
    cut_cells: list[str] = []
    found = doc.tables()
    spent = 0
    for number, table in enumerate(found, start=1):
        rows: list[tuple[str, ...]] = []
        every_row = list(doc.rows(table))  # a nested table's rows belong to its cell
        fits = True
        for row in every_row:
            cells: list[str] = []
            for cell in doc.cells(row):
                text, was_cut = cut(_cell_text(doc, cell))
                if was_cut:
                    cut_cells.append(f"table {number} row {len(rows) + 1} cell {len(cells) + 1}")
                cells.append(text)
            spent, fits = within_read_budget(spent, repr(cells), _TABLES_SHARE)
            if not fits:
                break
            rows.append(tuple(cells))
        tables.append(TableRead(number=number, rows=tuple(rows)))
        if not fits:
            later = len(found) - number
            notes.append(
                f"The tables hold more text than a read takes: of table {number} only the "
                f"first {len(rows)} of its {len(every_row)} rows are here"
                + (f", and none of the {later} tables after it." if later else ".")
            )
            break
    if cut_cells:
        more = len(cut_cells) - 1
        notes.append(
            f"A table cell shows its first {MAX_VALUE_CHARS} characters; the text goes on in "
            f"{cut_cells[0]}" + (f" and {more} more." if more else ".")
        )
    return tuple(tables), tuple(notes), bool(notes)


def _cell_text(doc: _Doc, cell: Any) -> str:  # noqa: ANN401
    return "\n".join(
        "".join(doc.run_text(r) for r in doc.runs(p)) for p in cell if p.tag == doc.q("p")
    )


def read_comments(doc: _Doc, numbers: dict[Any, int]) -> list[CommentAnchor]:
    """Every comment, with the body paragraph it is anchored in."""
    part = doc.related("comments")
    if part is None:
        return []
    anchors: dict[str, int] = {}
    for paragraph, number in numbers.items():
        for element in paragraph.iter(doc.q("commentRangeStart"), doc.q("commentReference")):
            anchors.setdefault(str(element.get(doc.q("id"))), number)
    found = []
    for comment in part.iter(doc.q("comment")):
        identifier = str(comment.get(doc.q("id"), ""))
        if not identifier.isascii() or not identifier.isdigit():
            continue
        text = "".join(t.text or "" for t in comment.iter(doc.q("t")))
        found.append(
            CommentAnchor(
                comment_id=int(identifier),
                paragraph=anchors.get(identifier),
                author=comment.get(doc.q("author")),
                text=cut(text)[0],
            )
        )
    return found
