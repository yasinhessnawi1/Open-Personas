"""The rules the file contract enforces by itself, before any engine runs.

Each bound and each refusal the contract owns is crossed here, and the valid side of each
is shown to pass.
"""

from __future__ import annotations

from typing import Any

import pytest
from persona.errors import PersonaError
from persona.files import (
    FILE_EDIT_UPLOADS_CAPABILITY,
    FileEditConsentRequiredError,
    FileEditWouldDamageError,
    FileTooLargeError,
    StaleFileVersionError,
    UnsupportedFileOperationError,
    jobs,
    kind_for_name,
    limits,
    model,
    operations,
    reads,
    refusals,
    windows,
)
from pydantic import TypeAdapter, ValidationError

from . import _examples as ex

EDIT = TypeAdapter(operations.FileEdit)
REPLY = TypeAdapter(jobs.WorkerReply)
JOB = TypeAdapter(jobs.WorkerJob)


def _edit(kind: str, *ops: dict[str, Any], base: int = 1) -> Any:  # noqa: ANN401
    return EDIT.validate_python({"kind": kind, "base_version": base, "operations": list(ops)})


# ----- kinds ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Budget.XLSX", "xlsx"),
        ("notes.md", "md"),
        ("data.csv", "csv"),
        ("config.json", "json"),
        ("deck.pptx", "pptx"),
        ("letter.docx", "docx"),
        ("form.pdf", "pdf"),
        ("plain.txt", "txt"),
        ("compose.yaml", "txt"),
        ("pyproject.toml", "txt"),
        ("setup.ini", "txt"),
        ("server.log", "txt"),
        ("main.py", "txt"),
        ("macro.xlsm", "other"),
        ("old.doc", "other"),
        ("photo.png", "other"),
        ("README", "other"),
    ],
)
def test_a_files_kind_comes_from_its_name(name: str, kind: str) -> None:
    assert kind_for_name(name) == kind


def test_the_edit_caps_per_kind() -> None:
    assert limits.edit_byte_cap("json") == 5 * 1024 * 1024
    assert limits.edit_byte_cap("pdf") == 25 * 1024 * 1024


# ----- identity -------------------------------------------------------------------------


def test_only_a_document_in_a_conversation_has_a_document_ref() -> None:
    """Uploaded or made for the conversation (Turn-into-file, ruling U3)."""
    data = ex.FILE.model_dump()
    with pytest.raises(ValidationError, match="document_ref"):
        model.FileRef.model_validate({**data, "conversation_id": None})
    model.FileRef.model_validate({**data, "origin": "produced"})
    model.FileRef.model_validate({**data, "origin": "produced", "document_ref": None})


def test_a_version_restores_only_an_earlier_one() -> None:
    data = ex.VERSION.model_dump()
    with pytest.raises(ValidationError, match="earlier"):
        model.FileVersion.model_validate({**data, "restored_from": 2})
    assert model.FileVersion.model_validate({**data, "restored_from": 1}).restored_from == 1


def test_a_content_hash_is_32_lowercase_hex() -> None:
    data = ex.VERSION.model_dump()
    with pytest.raises(ValidationError):
        model.FileVersion.model_validate({**data, "content_hash": "ABC"})


def test_an_edit_result_carries_the_head() -> None:
    with pytest.raises(ValidationError, match="head"):
        model.EditResult(
            file=ex.FILE, version=ex.VERSION.model_copy(update={"version": 1}), changed=True
        )


def test_a_ref_never_names_a_version_past_the_head() -> None:
    with pytest.raises(ValidationError, match="newer"):
        model.ResolvedRef(file=ex.FILE, version=3)


def test_a_listing_holds_at_most_fifty_files() -> None:
    with pytest.raises(ValidationError):
        model.FileListing(files=(ex.FILE,) * 51)


def test_the_consent_capability_name() -> None:
    assert FILE_EDIT_UPLOADS_CAPABILITY == "file_edit_uploads"


# ----- windows --------------------------------------------------------------------------


@pytest.mark.parametrize("pointer", ["a", "/a~2b", "/~"])
def test_a_json_pointer_is_rfc_6901(pointer: str) -> None:
    with pytest.raises(ValidationError):
        windows.JsonWindow(pointer=pointer)


def test_valid_pointers_pass() -> None:
    for pointer in ("", "/", "/a~0b/c~1d/0"):
        assert windows.JsonWindow(pointer=pointer).pointer == pointer


@pytest.mark.parametrize("cell_range", ["A0", "a1", "A1:", "AAAA1", "1A"])
def test_a_cell_range_is_a1(cell_range: str) -> None:
    with pytest.raises(ValidationError):
        windows.CellWindow(cell_range=cell_range)


def test_a_window_is_at_most_two_thousand_items() -> None:
    with pytest.raises(ValidationError):
        windows.LineWindow(line_count=limits.MAX_WINDOW_ITEMS + 1)
    windows.LineWindow(line_count=limits.MAX_WINDOW_ITEMS)


# ----- reads ----------------------------------------------------------------------------


def test_a_read_gives_a_reason_exactly_when_not_editable() -> None:
    data = ex.READS[reads.TextRead].model_dump()
    with pytest.raises(ValidationError, match="reason"):
        reads.TextRead.model_validate({**data, "editable": False})
    with pytest.raises(ValidationError, match="reason"):
        reads.TextRead.model_validate({**data, "not_editable_reason": "not_utf8"})
    reads.TextRead.model_validate({**data, "editable": False, "not_editable_reason": "not_utf8"})


def test_a_read_takes_its_kinds_window() -> None:
    data = ex.READS[reads.TextRead].model_dump()
    with pytest.raises(ValidationError, match="lines window"):
        reads.TextRead.model_validate({**data, "window": {"type": "rows"}})


def test_another_kind_is_never_editable() -> None:
    other = reads.OtherRead(media_type="image/png", size_bytes=1)
    assert (other.editable, other.not_editable_reason) == (False, "not_editable_kind")
    with pytest.raises(ValidationError):
        reads.OtherRead(media_type="image/png", size_bytes=1, editable=True)


def test_one_value_is_cut_to_the_value_bound() -> None:
    with pytest.raises(ValidationError):
        reads.NumberedLine(number=1, text="x" * (limits.MAX_VALUE_CHARS + 1))
    with pytest.raises(ValidationError, match="value bound"):
        reads.CellRead(ref="A1", value="x" * (limits.MAX_VALUE_CHARS + 1))


def test_a_whole_read_is_at_most_one_mebibyte() -> None:
    line = "x" * limits.MAX_VALUE_CHARS
    lines = tuple(reads.NumberedLine(number=n, text=line) for n in range(1, 300))
    with pytest.raises(ValidationError, match="larger than the contract allows"):
        reads.TextRead(
            encoding="utf-8",
            line_ending="lf",
            total_lines=300,
            window=windows.LineWindow(),
            lines=lines,
        )
    reads.TextRead(
        encoding="utf-8",
        line_ending="lf",
        total_lines=200,
        window=windows.LineWindow(),
        lines=lines[:200],
    )


def test_a_formula_cell_shows_its_formula_not_a_value() -> None:
    with pytest.raises(ValidationError, match="formula"):
        reads.CellRead(ref="A1", value=1, formula="=1")


def test_a_json_node_has_a_literal_or_a_size() -> None:
    with pytest.raises(ValidationError):
        reads.JsonNode(pointer="/a", type="object", literal="{}")
    with pytest.raises(ValidationError):
        reads.JsonNode(pointer="/a", type="number", size=1)


def test_a_render_is_at_most_64_kib() -> None:
    with pytest.raises(ValidationError, match="64 KiB"):
        reads.RenderedText(kind="txt", text="é" * (limits.MAX_RENDER_BYTES // 2 + 1))
    reads.RenderedText(kind="txt", text="x" * limits.MAX_RENDER_BYTES)


# ----- operations -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "injection"),
    [
        ("=SUM(A1)", True),
        ("+1+1", True),
        ("-2+3", True),
        ("@cmd", True),
        ("\tx", True),
        ("\rx", True),
        ("-12.5", False),
        ("+3", False),
        ("1e5", False),
        ("-.5", False),
        ("-1", False),
        ("plain", False),
        ("", False),
        ("-1\n", True),  # a number is the whole value, with no line break after it
        ("-\u0661", True),  # ASCII digits only: an Arabic-Indic one is not a plain number
        ("-1 ", True),
        # Review A, A-2: every segment a reader might cut the value into is held to the rule
        ("10,=1+1", True),
        ("10;=1+1", True),
        ("10\t=1+1", True),
        ("10|=1+1", True),
        ("a\n=1", True),
        ("a\r\n@x", True),
        ("a\r=1", True),  # a carriage return alone cuts too
        ("x, =1", True),  # leading spaces dropped from a segment
        ("1;+A3|ok", True),
        ("1,-2", False),  # the plain-number exception holds per segment
        ("a; -12.5", False),
        ("a,b;c|d\te", False),
        ("x=1, y-2", False),
    ],
)
def test_the_csv_formula_injection_rule(value: str, injection: bool) -> None:
    assert operations.is_formula_injection(value) is injection


def test_there_is_no_annotation_operation() -> None:
    with pytest.raises(ValidationError):
        _edit("pdf", {"op": "add_annotation", "page": 1, "text": "x"})


def test_an_operation_of_another_kind_is_refused() -> None:
    with pytest.raises(ValidationError):
        _edit("csv", {"op": "set_cells", "sheet": "A", "cells": [{"ref": "A1", "value": 1}]})


def test_an_edit_holds_one_to_two_hundred_operations() -> None:
    op = {"op": "append_text", "text": "x"}
    with pytest.raises(ValidationError):
        _edit("txt")
    with pytest.raises(ValidationError):
        _edit("txt", *[op] * (limits.MAX_OPERATIONS + 1))
    assert len(_edit("txt", *[op] * limits.MAX_OPERATIONS).operations) == limits.MAX_OPERATIONS


def test_an_edit_writes_at_most_two_thousand_cells() -> None:
    cells = [{"ref": "A1", "value": n} for n in range(1_000)]
    one = {"op": "set_cells", "sheet": "S", "cells": cells}
    _edit("xlsx", one, one)
    with pytest.raises(ValidationError, match="2000 cells"):
        _edit("xlsx", one, one, {"op": "set_cells", "sheet": "S", "cells": cells[:1]})
    row = {"op": "append_row", "cells": ["x"] * 1_000}
    with pytest.raises(ValidationError, match="2000 cells"):
        _edit("csv", row, row, {"op": "set_cell", "row": 1, "column": 1, "value": "y"})
    fields = [{"name": f"f{n}", "value": "x"} for n in range(1_000)]
    fill = {"op": "fill_fields", "fields": fields}
    _edit("pdf", fill, fill)
    with pytest.raises(ValidationError, match="2000 cells"):
        _edit("pdf", fill, fill, {"op": "fill_fields", "fields": fields[:1]})


def test_a_line_holds_no_line_break() -> None:
    with pytest.raises(ValidationError, match="line break"):
        operations.InsertLines(before_line=1, lines=("a\nb",))
    with pytest.raises(ValidationError, match="line break"):
        operations.ReplaceLines(start_line=1, end_line=1, lines=("a\r",))


def test_replaced_lines_are_in_order() -> None:
    with pytest.raises(ValidationError):
        operations.ReplaceLines(start_line=3, end_line=2)


def test_text_inside_a_paragraph_holds_no_line_break() -> None:
    for build in (
        lambda: operations.DocxReplaceRunText(paragraph=1, run=1, text="a\nb"),
        lambda: operations.ReplaceText(paragraph=1, find="a", replace="b\vc"),
        lambda: operations.AddTableRow(table=1, cells=("a", "b\fc")),
        lambda: operations.PptxReplaceRunText(slide=1, shape_id=1, paragraph=1, run=1, text="\r"),
    ):
        with pytest.raises(ValidationError, match="line break"):
            build()


def test_a_json_value_is_json_text() -> None:
    with pytest.raises(ValidationError, match="JSON text"):
        operations.JsonSet(pointer="/a", value="not json")
    assert operations.JsonSet(pointer="/a", value="12.50").value == "12.50"


@pytest.mark.parametrize("value", ["NaN", "-Infinity", "[Infinity]", '{"a": NaN}'])
def test_nan_and_infinity_are_not_json_text(value: str) -> None:
    with pytest.raises(ValidationError, match="JSON text"):
        operations.JsonSet(pointer="/a", value=value)


def test_a_json_value_with_a_repeated_key_is_refused() -> None:
    """Writing it would put a repeated key in the file: one of its values would be lost."""
    with pytest.raises(ValidationError, match="repeats a key"):
        operations.JsonInsert(pointer="/a/-", value='[{"k": 1, "k": 2}]')


def test_a_json_integer_of_any_length_is_json_text() -> None:
    long = "9" * 5_000  # past Python's 4,300 digit limit for int(): never converted
    assert operations.JsonSet(pointer="/a", value=long).value == long


def test_the_root_cannot_be_deleted_and_an_insert_ends_in_an_index() -> None:
    with pytest.raises(ValidationError):
        operations.JsonDelete(pointer="")
    with pytest.raises(ValidationError, match="index"):
        operations.JsonInsert(pointer="/items/x", value="1")
    with pytest.raises(ValidationError, match="index"):
        operations.JsonInsert(pointer="/items/01", value="1")
    operations.JsonInsert(pointer="/items/0", value="1")


def test_a_cell_gets_a_value_or_a_formula() -> None:
    with pytest.raises(ValidationError, match="not both"):
        operations.CellWrite(ref="A1", value=1, formula="=1")
    with pytest.raises(ValidationError, match="starts with"):
        operations.CellWrite(ref="A1", formula="SUM(A1)")
    with pytest.raises(ValidationError):
        operations.CellWrite(ref="A0", value=1)


@pytest.mark.parametrize(
    "name",
    ["", "a" * 32, "Q3/Q4", "x[1]", "a:b", "what?", "*", "   ", "'Q3", "Q3'", "Q3\n", "a\tb"],
)
def test_a_sheet_name_is_excels(name: str) -> None:
    with pytest.raises(ValidationError, match="sheet name"):
        operations.AddSheet(name=name)
    with pytest.raises(ValidationError, match="sheet name"):
        operations.RenameSheet(sheet="Q3", new_name=name)


@pytest.mark.parametrize("name", ["a" * 31, "it's", "Q3 2026", "\u00e9t\u00e9"])
def test_a_sheet_name_excel_takes_is_taken(name: str) -> None:
    assert operations.AddSheet(name=name).name == name


@pytest.mark.parametrize("name", ["History", "history", "HISTORY"])
def test_history_is_excels_reserved_sheet_name(name: str) -> None:
    with pytest.raises(ValidationError, match="History"):
        operations.AddSheet(name=name)
    with pytest.raises(ValidationError, match="History"):
        operations.RenameSheet(sheet="Q3", new_name=name)
    assert operations.AddSheet(name="History 2026").name == "History 2026"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_cell_value_is_a_finite_number(value: float) -> None:
    with pytest.raises(ValidationError):
        operations.CellWrite(ref="A1", value=value)


def test_a_field_is_filled_once_per_operation() -> None:
    fill = operations.FieldFill(name="a", value="x")
    with pytest.raises(ValidationError, match="once"):
        operations.FillFields(fields=(fill, fill))


def test_a_write_is_at_most_excels_cell_limit() -> None:
    with pytest.raises(ValidationError):
        operations.SetCell(row=1, column=1, value="x" * (limits.MAX_WRITE_CHARS + 1))


def test_a_rollback_goes_back() -> None:
    with pytest.raises(ValidationError, match="earlier"):
        operations.Rollback(base_version=2, to_version=2)


def test_the_contract_is_frozen_and_closed() -> None:
    op = operations.SetCell(row=1, column=1, value="x")
    with pytest.raises(ValidationError):
        op.row = 2  # type: ignore[misc]
    with pytest.raises(ValidationError):
        operations.SetCell(row=1, column=1, value="x", formula="=1")  # type: ignore[call-arg]


# ----- errors ---------------------------------------------------------------------------


def test_stale_carries_the_head() -> None:
    err = StaleFileVersionError(file_id="f_1", base_version=2, head_version=3)
    assert isinstance(err, PersonaError)
    assert err.head_version == 3
    assert err.context == {"file_id": "f_1", "base_version": "2", "head_version": "3"}
    assert "read it again" in err.message


def test_a_refusal_carries_its_reason_and_sentence() -> None:
    err = UnsupportedFileOperationError(
        kind="docx", reason="match_spans_runs", op="replace_text", operation_number=1
    )
    assert err.message == refusals.REFUSAL_SENTENCES["match_spans_runs"]
    assert err.context["operation_number"] == "1"
    damage = FileEditWouldDamageError(kind="xlsx", reason="workbook_has_macros")
    assert damage.context == {"kind": "xlsx", "reason": "workbook_has_macros"}


def test_a_reason_of_the_wrong_family_is_a_bug() -> None:
    with pytest.raises(ValueError, match="damage"):
        FileEditWouldDamageError(kind="docx", reason="match_spans_runs")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unsupported"):
        UnsupportedFileOperationError(kind="xlsx", reason="signed")  # type: ignore[arg-type]


def test_every_reason_has_a_sentence_and_the_families_do_not_overlap() -> None:
    every = refusals.DAMAGE_REASONS | refusals.UNSUPPORTED_REASONS
    assert set(refusals.REFUSAL_SENTENCES) == every
    assert not refusals.DAMAGE_REASONS & refusals.UNSUPPORTED_REASONS
    assert all(s.endswith(".") for s in refusals.REFUSAL_SENTENCES.values())


def test_too_large_names_the_kinds_cap() -> None:
    err = FileTooLargeError(kind="csv", size_bytes=6 * 1024 * 1024)
    assert err.max_bytes == limits.MAX_EDIT_BYTES_TEXT
    assert "5 MB" in err.message


def test_consent_names_the_capability() -> None:
    err = FileEditConsentRequiredError(persona_id="astrid", file_id="f_1")
    assert err.context["capability"] == "file_edit_uploads"
    assert "file_edit_uploads" in err.message


# ----- worker jobs and replies -----------------------------------------------------------


@pytest.mark.parametrize("job_id", ["", "XYZ", "0" * 31, "0" * 33, "A" * 32])
def test_a_job_id_is_32_lowercase_hex(job_id: str) -> None:
    with pytest.raises(ValidationError):
        JOB.validate_python(
            {"type": "render", "job_id": job_id, "path": f"{ex.ROOT}a", "kind": "txt"}
        )
    with pytest.raises(ValidationError):
        REPLY.validate_python(
            {"kind": "error", "job_id": job_id, "error": "internal", "message": "x"}
        )


@pytest.mark.parametrize("path", ["relative/in.xlsx", f"{ex.ROOT}a\x00b", ""])
def test_a_worker_path_is_absolute(path: str) -> None:
    with pytest.raises(ValidationError):
        JOB.validate_python({"type": "inspect", "job_id": ex.JOB, "path": path, "kind": "csv"})


def test_a_job_takes_its_kinds_window() -> None:
    with pytest.raises(ValidationError, match="rows window"):
        JOB.validate_python(
            {
                "type": "inspect",
                "job_id": ex.JOB,
                "path": f"{ex.ROOT}a",
                "kind": "csv",
                "window": {"type": "lines"},
            }
        )


def test_an_edit_job_edits_the_files_own_kind() -> None:
    data = ex.JOBS[jobs.EditJob].model_dump(mode="json")
    with pytest.raises(ValidationError, match="kind"):
        JOB.validate_python({**data, "kind": "docx"})


def test_other_files_have_no_worker_job() -> None:
    with pytest.raises(ValidationError):
        JOB.validate_python(
            {"type": "inspect", "job_id": ex.JOB, "path": f"{ex.ROOT}a", "kind": "other"}
        )


def test_an_edit_reply_names_its_output_only_when_it_changed() -> None:
    data = ex.REPLIES[jobs.EditReply].model_dump(mode="json")
    with pytest.raises(ValidationError, match="output"):
        REPLY.validate_python({**data, "changed": False})
    REPLY.validate_python({**data, "changed": False, "output_path": None})


def test_a_parse_reply_without_its_type_is_not_a_reply() -> None:
    """T0's parse replies gain ``type`` with the job types (T2); this contract requires it."""
    data = ex.REPLIES[jobs.ParseReply].model_dump(mode="json")
    del data["type"]
    with pytest.raises(ValidationError):
        REPLY.validate_python(data)


def test_an_unknown_error_code_is_refused() -> None:
    with pytest.raises(ValidationError):
        REPLY.validate_python({"kind": "error", "job_id": ex.JOB, "error": "oops", "message": "x"})


def test_the_contract_imports_no_document_library() -> None:
    """Only the worker's engines may import them; the api imports the contract (re-plan 2(b))."""
    import subprocess
    import sys

    script = (
        "import sys\n"
        "import persona.files, persona.files.jobs\n"
        "libs = ('openpyxl', 'docx', 'pptx', 'pypdf', 'pypdfium2')\n"
        "print(sorted(m for m in libs if m in sys.modules))\n"
    )
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=True
    )
    assert done.stdout.strip() == "[]"


# ----- positions count from 1 (ruling, 2026-10-10) ----------------------------------------

#: Fields that hold an id read from the file, not a position: kept as the file has them.
_IDS_NOT_POSITIONS = {"shape_id", "comment_id"}

#: Read fields that are positions.
_READ_POSITIONS = {"number", "paragraph", "line"}


def _int_minimum(field: Any) -> int | None:  # noqa: ANN401
    for meta in field.metadata:
        ge = getattr(meta, "ge", None)
        if ge is not None:
            return int(ge)
    return None


def _all_models(module: Any, base: type) -> list[type]:  # noqa: ANN401
    return [
        obj
        for obj in vars(module).values()
        if isinstance(obj, type) and issubclass(obj, base) and obj.__module__ == module.__name__
    ]


def _is_int(field: Any) -> bool:  # noqa: ANN401
    annotation = field.annotation
    return annotation is int or (
        getattr(annotation, "__args__", None) is not None and int in annotation.__args__
    )


def test_every_window_and_operation_position_counts_from_1() -> None:
    """Every int field of a window or an operation is a position or a count: at least 1.

    The exceptions are ids read from the file (a pptx shape id). A JSON Pointer's array
    index is not an int field: it is text inside the pointer, 0-based by RFC 6901.
    """
    from pydantic import BaseModel

    checked = []
    for module in (windows, operations):
        for model_class in _all_models(module, BaseModel):
            for name, field in model_class.model_fields.items():
                if name in _IDS_NOT_POSITIONS or not _is_int(field):
                    continue
                checked.append(f"{model_class.__name__}.{name}")
                assert _int_minimum(field) == 1, f"{model_class.__name__}.{name} is not from 1"
    # the visible cases the ruling named are among them
    for named in (
        "ParagraphWindow.start",
        "SlideWindow.start",
        "DocxReplaceRunText.paragraph",
        "DocxReplaceRunText.run",
        "SetTableCell.table",
        "SetTableCell.row",
        "SetTableCell.column",
        "PptxReplaceRunText.slide",
        "MoveSlide.to_position",
        "AddSheet.position",
        "AddSlide.layout",
        "InsertLines.before_line",
    ):
        assert named in checked


def test_every_read_position_counts_from_1() -> None:
    from pydantic import BaseModel

    checked = []
    for model_class in _all_models(reads, BaseModel):
        for name, field in model_class.model_fields.items():
            if name in _READ_POSITIONS and _is_int(field):
                checked.append(f"{model_class.__name__}.{name}")
                assert _int_minimum(field) == 1, f"{model_class.__name__}.{name} is not from 1"
    for named in (
        "RunRead.number",
        "ParagraphRead.number",
        "TableRead.number",
        "SlideRead.number",
        "LayoutRead.number",
        "SheetInfo.number",
        "CommentAnchor.paragraph",
        "NumberedLine.number",
        "PageText.number",
        "CsvRow.number",
    ):
        assert named in checked


def test_a_json_pointer_index_counts_from_0_and_a_json_read_says_so() -> None:
    assert operations.JsonInsert(pointer="/items/0", value="1").pointer == "/items/0"
    read = ex.READS[reads.JsonRead]
    assert reads.JSON_POINTER_LIMIT in read.limits
    with pytest.raises(ValidationError, match="count from 0"):
        reads.JsonRead.model_validate({**read.model_dump(), "limits": ()})


def test_an_operation_number_counts_from_1() -> None:
    with pytest.raises(ValueError, match="from 1"):
        UnsupportedFileOperationError(kind="csv", reason="out_of_range", operation_number=0)
