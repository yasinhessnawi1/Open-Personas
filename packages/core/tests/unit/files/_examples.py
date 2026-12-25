"""One valid instance of every model in the file contract, for the round-trip test.

Each union member has an entry; the round-trip test fails if a member is added without one.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from typing import Any

from persona.documents.chunker import DocumentSection
from persona.documents.parsers import ParseResult
from persona.files import jobs, model, operations, reads, windows

NOW = datetime(2026, 10, 10, 9, 30, tzinfo=UTC)
HASH = "0123456789abcdef0123456789abcdef"
JOB = "fedcba9876543210fedcba9876543210"
#: The start of an absolute path here: Windows wants a drive, and "/tmp" has none.
ROOT = "C:/" if sys.platform == "win32" else "/"

FILE = model.FileRef(
    file_id="f_1",
    persona_id="astrid",
    conversation_id="conv_1",
    origin="uploaded",
    kind="xlsx",
    display_name="budget.xlsx",
    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    head_version=2,
    document_ref="budget-1a2b3c4d",
    created_at=NOW,
    updated_at=NOW,
)
VERSION = model.FileVersion(
    file_id="f_1",
    version=2,
    workspace_path=f"files/{HASH}/budget.xlsx",
    content_hash=HASH,
    size_bytes=4096,
    source="persona_self",
    actor="astrid",
    conversation_id="conv_1",
    operations=({"op": "set_cells", "sheet": "Q3", "cells": [{"ref": "B2", "value": 12}]},),
    created_at=NOW,
)

WINDOWS: dict[type, Any] = {
    windows.LineWindow: windows.LineWindow(start_line=10, line_count=20),
    windows.RowWindow: windows.RowWindow(start_row=2, row_count=5),
    windows.JsonWindow: windows.JsonWindow(pointer="/items/0", max_nodes=10),
    windows.CellWindow: windows.CellWindow(sheet="Q3", cell_range="A1:H20"),
    windows.ParagraphWindow: windows.ParagraphWindow(start=1, count=10),
    windows.SlideWindow: windows.SlideWindow(start=1, count=2),
    windows.PageWindow: windows.PageWindow(start_page=1, page_count=3),
}

_RUN = reads.RunRead(number=1, text="Quarterly")

READS: dict[type, Any] = {
    reads.TextRead: reads.TextRead(
        encoding="utf-8",
        line_ending="lf",
        total_lines=2,
        window=windows.LineWindow(),
        lines=(
            reads.NumberedLine(number=1, text="host: example"),
            reads.NumberedLine(number=2, text=""),
        ),
        limits=("Nothing in a plain-text file is parsed, so nothing is checked.",),
    ),
    reads.MarkdownRead: reads.MarkdownRead(
        encoding="utf-8-sig",
        line_ending="crlf",
        total_lines=1,
        window=windows.LineWindow(),
        lines=(reads.NumberedLine(number=1, text="# Plan"),),
        outline=(reads.Heading(level=1, text="Plan", line=1),),
    ),
    reads.CsvRead: reads.CsvRead(
        delimiter=";",
        quotechar='"',
        has_header=True,
        header=("name", "amount"),
        total_rows=3,
        window=windows.RowWindow(),
        rows=(reads.CsvRow(number=2, cells=("rent", "1200.50")),),
    ),
    reads.JsonRead: reads.JsonRead(
        indent="  ",
        window=windows.JsonWindow(),
        nodes=(
            reads.JsonNode(pointer="", type="object", size=1),
            reads.JsonNode(pointer="/price", type="number", literal="12.50"),
        ),
    ),
    reads.XlsxRead: reads.XlsxRead(
        sheets=(reads.SheetInfo(name="Q3", number=1, used_range="A1:B3"),),
        window=windows.CellWindow(sheet="Q3"),
        sheet="Q3",
        cells=(
            reads.CellRead(ref="A1", value="Item"),
            reads.CellRead(ref="B2", value=1200.5),
            reads.CellRead(ref="B3", formula="=SUM(B1:B2)", cached_value=1200.5),
            reads.CellRead(ref="C1", value=True),
            reads.CellRead(ref="C2", value=3),
        ),
        limits=(reads.XLSX_FORMULA_LIMIT,),
    ),
    reads.DocxRead: reads.DocxRead(
        total_paragraphs=1,
        window=windows.ParagraphWindow(),
        paragraphs=(reads.ParagraphRead(number=1, style="Heading 1", runs=(_RUN,)),),
        tables=(reads.TableRead(number=1, rows=(("a", "b"),)),),
        comments=(reads.CommentAnchor(comment_id=0, paragraph=1, author="Ann", text="ok"),),
        editable=False,
        not_editable_reason="tracked_changes",
        has_tracked_changes=True,
    ),
    reads.PptxRead: reads.PptxRead(
        total_slides=1,
        window=windows.SlideWindow(),
        slides=(
            reads.SlideRead(
                number=1,
                layout="Title Slide",
                shapes=(
                    reads.ShapeRead(
                        shape_id=2,
                        name="Title 1",
                        paragraphs=(reads.ShapeParagraph(number=1, runs=(_RUN,)),),
                    ),
                ),
                notes="Say hello",
            ),
        ),
        layouts=(reads.LayoutRead(number=1, name="Title Slide", has_title=True),),
    ),
    reads.PdfRead: reads.PdfRead(
        page_count=1,
        window=windows.PageWindow(),
        pages=(reads.PageText(number=1, text="Form"),),
        fields=(
            reads.FormField(name="name", field_type="text", value="Ann"),
            reads.FormField(name="agree", field_type="checkbox", value=True),
            reads.FormField(name="size", field_type="radio", options=("S", "M")),
        ),
        annotation_count=2,
    ),
    reads.OtherRead: reads.OtherRead(media_type="image/png", size_bytes=10),
}

RENDERED = reads.RenderedText(
    kind="csv",
    text="name | amount\nrent | 1200.50",
    truncated=True,
    next_window=windows.RowWindow(start_row=3),
)

OPERATIONS: dict[type, Any] = {
    operations.ReplaceLines: operations.ReplaceLines(start_line=2, end_line=3, lines=("a", "b")),
    operations.InsertLines: operations.InsertLines(before_line=1, lines=("top",)),
    operations.AppendText: operations.AppendText(text="tail\n"),
    operations.SetCell: operations.SetCell(row=2, column=2, value="1300"),
    operations.InsertRow: operations.InsertRow(before_row=2, cells=("a", "b")),
    operations.AppendRow: operations.AppendRow(cells=("c", "d")),
    operations.DeleteRow: operations.DeleteRow(row=3),
    operations.JsonSet: operations.JsonSet(pointer="/price", value="13.00"),
    operations.JsonDelete: operations.JsonDelete(pointer="/old"),
    operations.JsonInsert: operations.JsonInsert(pointer="/items/-", value='{"a": 1}'),
    operations.SetCells: operations.SetCells(
        sheet="Q3",
        cells=(
            operations.CellWrite(ref="B2", value=1300),
            operations.CellWrite(ref="B3", formula="=SUM(B1:B2)"),
            operations.CellWrite(ref="C1", value=None),
            operations.CellWrite(ref="C2", value=2.5),
            operations.CellWrite(ref="C3", value=False),
            operations.CellWrite(ref="C4", value="text"),
        ),
    ),
    operations.AddSheet: operations.AddSheet(name="Q4", position=2),
    operations.RenameSheet: operations.RenameSheet(sheet="Q3", new_name="Q3 final"),
    operations.DocxReplaceRunText: operations.DocxReplaceRunText(paragraph=1, run=1, text="Annual"),
    operations.ReplaceText: operations.ReplaceText(paragraph=1, find="draft", replace="final"),
    operations.InsertParagraphAfter: operations.InsertParagraphAfter(paragraph=1, text="New"),
    operations.SetTableCell: operations.SetTableCell(table=1, row=2, column=1, text="x"),
    operations.AddTableRow: operations.AddTableRow(table=1, cells=("a", "b")),
    operations.PptxReplaceRunText: operations.PptxReplaceRunText(
        slide=1, shape_id=2, paragraph=1, run=1, text="Hello"
    ),
    operations.AddSlide: operations.AddSlide(layout=2, title="Next"),
    operations.MoveSlide: operations.MoveSlide(slide=3, to_position=1),
    operations.FillFields: operations.FillFields(
        fields=(
            operations.FieldFill(name="name", value="Ann"),
            operations.FieldFill(name="agree", value=True),
        )
    ),
}

EDITS: dict[type, Any] = {
    operations.TextEdit: operations.TextEdit(
        base_version=1,
        operations=(OPERATIONS[operations.ReplaceLines], OPERATIONS[operations.AppendText]),
    ),
    operations.MarkdownEdit: operations.MarkdownEdit(
        base_version=3, operations=(OPERATIONS[operations.InsertLines],)
    ),
    operations.CsvEdit: operations.CsvEdit(
        base_version=1,
        operations=tuple(
            OPERATIONS[t]
            for t in (
                operations.SetCell,
                operations.InsertRow,
                operations.AppendRow,
                operations.DeleteRow,
            )
        ),
    ),
    operations.JsonEdit: operations.JsonEdit(
        base_version=1,
        operations=tuple(
            OPERATIONS[t]
            for t in (operations.JsonSet, operations.JsonDelete, operations.JsonInsert)
        ),
    ),
    operations.XlsxEdit: operations.XlsxEdit(
        base_version=2,
        operations=tuple(
            OPERATIONS[t]
            for t in (operations.SetCells, operations.AddSheet, operations.RenameSheet)
        ),
    ),
    operations.DocxEdit: operations.DocxEdit(
        base_version=1,
        operations=tuple(
            OPERATIONS[t]
            for t in (
                operations.DocxReplaceRunText,
                operations.ReplaceText,
                operations.InsertParagraphAfter,
                operations.SetTableCell,
                operations.AddTableRow,
            )
        ),
    ),
    operations.PptxEdit: operations.PptxEdit(
        base_version=1,
        operations=tuple(
            OPERATIONS[t]
            for t in (operations.PptxReplaceRunText, operations.AddSlide, operations.MoveSlide)
        ),
    ),
    operations.PdfEdit: operations.PdfEdit(
        base_version=1, operations=(OPERATIONS[operations.FillFields],)
    ),
}

_PARSED = ParseResult(
    sections=(DocumentSection(text="Item 1200.5", sheet="Q3"),), sheet_names=("Q3",)
)

JOBS: dict[type, Any] = {
    jobs.ParseJob: jobs.ParseJob(
        job_id=JOB, path=f"{ROOT}job/in.pdf", render_dir=f"{ROOT}job/pages", dpi=150
    ),
    jobs.InspectJob: jobs.InspectJob(
        job_id=JOB, path=f"{ROOT}job/in.xlsx", kind="xlsx", window=windows.CellWindow(sheet="Q3")
    ),
    jobs.RenderJob: jobs.RenderJob(job_id=JOB, path=f"{ROOT}job/in.csv", kind="csv"),
    jobs.EditJob: jobs.EditJob(
        job_id=JOB,
        path=f"{ROOT}job/in.xlsx",
        kind="xlsx",
        edit=EDITS[operations.XlsxEdit],
        output_dir=f"{ROOT}job/out",
    ),
}

REPLIES: dict[type, Any] = {
    jobs.ParseReply: jobs.ParseReply(
        job_id=JOB, parse_result=_PARSED, page_images=(f"{ROOT}job/pages/page-0001.png",)
    ),
    jobs.InspectReply: jobs.InspectReply(job_id=JOB, read=READS[reads.XlsxRead]),
    jobs.RenderReply: jobs.RenderReply(job_id=JOB, rendered=RENDERED, leaving=True),
    jobs.EditReply: jobs.EditReply(
        job_id=JOB,
        changed=True,
        output_path=f"{ROOT}job/out/out.xlsx",
        size_bytes=5000,
        content_hash=HASH,
        parse_result=_PARSED,
    ),
    jobs.WorkerError: jobs.WorkerError(
        job_id=JOB,
        error="would_damage",
        message="This workbook has macros, which editing would remove.",
        context={"kind": "xlsx", "reason": "workbook_has_macros"},
        exception="FileEditWouldDamageError",
    ),
}

IDENTITY: list[Any] = [
    FILE,
    VERSION,
    model.FileListing(files=(FILE,), truncated=False),
    model.ResolvedRef(file=FILE, version=1),
    model.EditResult(file=FILE, version=VERSION, changed=True),
    operations.Rollback(base_version=3, to_version=1),
]
