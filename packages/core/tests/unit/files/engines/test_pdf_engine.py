"""The pdf engine (FV0 T7): reads, form filling saved incrementally, and refusals.

The fidelity rule: an edit's output starts with the input's exact bytes, and only an
appended incremental update follows. Every edit here asserts it.
"""

from __future__ import annotations

import ast
import io
import random
import re
from pathlib import Path
from typing import Any

import pypdf
import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for, pdffile
from persona.files.engines.pdffile import LIMITS
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_READ_JSON_BYTES, MAX_RENDER_BYTES
from persona.files.reads import PdfRead
from persona.files.windows import PageWindow

from . import _pdf
from ._helpers import edit, no_ops

PDF = engine_for("pdf")
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "pdf"


def _data(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _fill(**values: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"op": "fill_fields", "fields": [{"name": k, "value": v} for k, v in values.items()]}


def _apply(data: bytes, *ops: dict[str, Any]) -> bytes:
    out = bytes(PDF.apply(data, edit("pdf", *ops)).data)
    assert out[: len(data)] == data  # the fidelity rule
    return out


def _refusal(data: bytes, *ops: dict[str, Any]) -> tuple[str, int | None, str]:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        PDF.apply(data, edit("pdf", *ops))
    return caught.value.reason, caught.value.operation_number, caught.value.context["detail"]


def _read(data: bytes, window: PageWindow | None = None) -> PdfRead:
    read = PDF.inspect(data, window)
    assert isinstance(read, PdfRead)
    return read


def _values(data: bytes) -> dict[str, Any]:
    return {f.name: f.value for f in _read(data).fields}


def _widgets(data: bytes, name: str) -> list[Any]:
    """Every widget of the field whose last name part is ``name``, as pypdf reads them."""
    reader = pypdf.PdfReader(io.BytesIO(data))
    found = []
    for page in reader.pages:
        for ref in page.get("/Annots") or []:
            annotation = ref.get_object()
            if annotation.get("/Subtype") != "/Widget":
                continue
            title = annotation.get("/T")
            if title is None and "/Parent" in annotation:
                title = annotation["/Parent"].get_object().get("/T")
            if title == name:
                found.append(annotation)
    return found


def _appearance(widget: Any) -> bytes:  # noqa: ANN401
    return bytes(widget["/AP"]["/N"].get_object().get_data())


# ----- the door ---------------------------------------------------------------------------


def test_every_write_is_incremental_and_no_flag_is_forced() -> None:
    """The engine builds its writer only with ``incremental=True``, never asks pypdf to set
    ``/NeedAppearances``, and never runs pypdf's page-wide field update (which matches
    fields by partial name and would set the flag)."""
    tree = ast.parse(Path(pdffile.__file__).read_text(encoding="utf-8"))
    writers = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and ast.unparse(n.func).endswith("PdfWriter")
    ]
    assert writers
    for call in writers:
        keywords = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert keywords.get("incremental") == "True", ast.unparse(call)
    source = Path(pdffile.__file__).read_text(encoding="utf-8")
    for forbidden in ("update_page_form_field_values", "set_need_appearances", 'NeedAppearances"]'):
        assert forbidden not in source


# ----- the read ---------------------------------------------------------------------------


def test_a_read_shows_a_window_of_page_text() -> None:
    data = _data("reportlab_text.pdf")
    read = _read(data, PageWindow(start_page=2, page_count=2))
    assert read.page_count == 5
    assert [p.number for p in read.pages] == [2, 3]
    assert read.pages[0].text.startswith("Page 2 line 1: the lease runs")
    assert read.truncated
    assert read.limits == LIMITS
    assert (read.fields, read.annotation_count, read.encrypted, read.signed, read.xfa) == (
        (),
        0,
        False,
        False,
        "none",
    )


def test_fields_are_read_by_qualified_name_type_value_and_flags() -> None:
    fields = {f.name: f for f in _read(_data("reportlab_fields.pdf")).fields}
    assert set(fields) == {"name", "notes", "code", "fixed", "agree", "colour", "size", "city"}
    assert (fields["notes"].field_type, fields["notes"].multiline) == ("text", True)
    assert fields["code"].max_length == 5
    assert (fields["fixed"].value, fields["fixed"].read_only) == ("set by issuer", True)
    assert (fields["agree"].field_type, fields["agree"].value) == ("checkbox", False)
    assert (fields["colour"].field_type, fields["colour"].value, fields["colour"].options) == (
        "radio",
        "red",
        ("red", "green"),
    )
    assert (fields["size"].field_type, fields["size"].options) == ("choice", ("S", "M", "L"))
    assert all(f.page == 1 for f in fields.values())
    nested = {f.name for f in _read(_data("handmade_nested_fields.pdf")).fields}
    assert "person.first" in nested


def test_a_real_libreoffice_form_is_read() -> None:
    fields = {f.name: f for f in _read(_data("libreoffice_form.pdf")).fields}
    assert fields["code"].max_length == 5
    assert fields["notes"].multiline
    assert fields["fixed"].read_only
    assert {fields["agree"].field_type, fields["newsletter"].field_type} == {"checkbox"}


def test_annotations_are_counted_and_widgets_are_not() -> None:
    assert _read(_data("handmade_comment.pdf")).annotation_count == 1
    assert _read(_data("reportlab_fields.pdf")).annotation_count == 0


def test_a_render_is_bounded_and_says_where_to_go_on() -> None:
    rendered = PDF.render(_data("reportlab_text.pdf"), PageWindow(page_count=2))
    assert rendered.text.startswith("5 pages, 0 form fields\n")
    assert "--- page 2 ---" in rendered.text
    assert "--- page 3 ---" not in rendered.text
    assert rendered.next_window == PageWindow(start_page=3, page_count=2)
    assert len(rendered.text.encode()) <= MAX_RENDER_BYTES
    form = PDF.render(_data("reportlab_fields.pdf"), None).text
    assert "field fixed (text) = 'set by issuer'" in form


def test_many_fields_keep_a_read_within_its_bound() -> None:
    data = _data("reportlab_two_pages.pdf")
    read = _read(data)
    assert len(read.fields) == 40
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES


# ----- refusals for the whole file ----------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "reason", "flags"),
    [
        ("handmade_encrypted_owner_password.pdf", "encrypted", {"encrypted": True}),
        ("handmade_signed.pdf", "signed", {"signed": True}),
        ("handmade_perms_docmdp.pdf", "signed", {"signed": True}),
        ("handmade_perms_ur3.pdf", "signed", {"signed": True}),
        ("handmade_xfa_hybrid.pdf", "xfa_form", {"xfa": "hybrid"}),
        ("handmade_xfa_pure.pdf", "xfa_form", {"xfa": "full"}),
        ("handmade_broken_xref.pdf", "broken_structure", {}),
    ],
)
def test_a_pdf_that_must_not_change_is_read_but_never_edited(
    fixture: str, reason: str, flags: dict[str, Any]
) -> None:
    data = _data(fixture)
    read = _read(data)
    assert (read.editable, read.not_editable_reason) == (False, reason)
    for key, value in flags.items():
        assert getattr(read, key) == value
    assert read.pages
    with pytest.raises(FileEditWouldDamageError) as caught:
        PDF.apply(data, edit("pdf", _fill(name="x")))
    assert caught.value.reason == reason


def test_a_pdf_that_needs_a_password_to_open_is_not_read() -> None:
    with pytest.raises(FileEditWouldDamageError) as caught:
        PDF.inspect(_data("handmade_encrypted_user_password.pdf"), None)
    assert caught.value.reason == "encrypted"


def test_an_unsigned_signature_field_does_not_make_the_file_signed() -> None:
    data = _data("handmade_signature_field_unsigned.pdf")
    read = _read(data)
    assert (read.editable, read.signed) == (True, False)
    assert {f.name: f.field_type for f in read.fields}["signature"] == "signature"
    assert _refusal(data, _fill(signature="x"))[:2] == ("field_not_fillable", 1)


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("handmade_deep_value.pdf", "too_deep"),
        ("handmade_page_tree_loop.pdf", "loop"),
        ("handmade_field_loop.pdf", "loop"),
    ],
)
def test_hostile_structure_is_corrupt_never_a_raw_error(fixture: str, reason: str) -> None:
    data = _data(fixture)
    for call in (
        lambda: PDF.inspect(data, None),
        lambda: PDF.render(data, None),
        lambda: PDF.apply(data, edit("pdf", _fill(deep="x"))),
    ):
        with pytest.raises(CorruptDocumentError) as caught:
            call()
        assert caught.value.context["reason"] == reason


@pytest.mark.parametrize(
    "data",
    [b"not a pdf at all", b"%PDF-1.7\n", b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\ntrailer"],
)
def test_what_is_not_a_readable_pdf_is_corrupt(data: bytes) -> None:
    with pytest.raises(CorruptDocumentError):
        PDF.inspect(data, None)


def test_a_page_count_past_the_bound_is_refused_before_the_pages_are_read() -> None:
    data = _data("reportlab_text.pdf")
    count = re.search(rb"/Count (\d+)", data)
    assert count is not None
    huge = data.replace(count.group(0), b"/Count 99999" + b" " * (len(count.group(1)) - 5), 1)
    with pytest.raises(CorruptDocumentError) as caught:
        PDF.inspect(huge, None)
    assert caught.value.context["reason"] == "too_many_pages"


# ----- filling text fields ------------------------------------------------------------------


def test_a_filled_text_field_reads_back_and_its_appearance_shows_it() -> None:
    data = _data("reportlab_fields.pdf")
    out = _apply(data, _fill(name="Ada Lovelace"))
    assert _values(out)["name"] == "Ada Lovelace"
    (widget,) = _widgets(out, "name")
    assert b"(Ada Lovelace) Tj" in _appearance(widget)
    root = pypdf.PdfReader(io.BytesIO(out)).trailer["/Root"]
    assert "/NeedAppearances" not in root["/AcroForm"]  # left as the file had it


def test_need_appearances_stays_as_the_file_had_it() -> None:
    data = _data("libreoffice_form.pdf")
    out = _apply(data, _fill(name="Ada"))
    form = pypdf.PdfReader(io.BytesIO(out)).trailer["/Root"]["/AcroForm"]
    assert bool(form["/NeedAppearances"])
    (widget,) = _widgets(out, "name")
    assert b"(Ada) Tj" in _appearance(widget)


@pytest.mark.parametrize("text", ["plain", " spaced ", "(brackets) and \\ slash", "naïve café", ""])
def test_text_is_kept_exactly(text: str) -> None:
    out = _apply(_data("reportlab_fields.pdf"), _fill(name=text))
    assert _values(out)["name"] == text


def test_a_line_break_needs_a_multiline_field() -> None:
    data = _data("reportlab_fields.pdf")
    out = _apply(data, _fill(notes="line one\nline two"))
    assert _values(out)["notes"] == "line one\nline two"
    appearance = _appearance(_widgets(out, "notes")[0])
    assert b"(line one) Tj" in appearance
    assert b"(line two) Tj" in appearance
    assert _refusal(data, _fill(name="one\ntwo")) == ("single_line_field", 1, "name")
    assert _refusal(data, _fill(name="one\rtwo"))[0] == "single_line_field"


def test_max_length_is_honoured() -> None:
    data = _data("reportlab_fields.pdf")
    assert _values(_apply(data, _fill(code="12345")))["code"] == "12345"
    reason, number, detail = _refusal(data, _fill(code="123456"))
    assert (reason, number) == ("out_of_range", 1)
    assert "at most 5" in detail


def test_a_read_only_field_is_refused() -> None:
    for fixture in ("reportlab_fields.pdf", "libreoffice_form.pdf"):
        assert _refusal(_data(fixture), _fill(fixed="x"))[:2] == ("field_read_only", 1)


def test_characters_the_fields_font_cannot_show_are_refused() -> None:
    assert _refusal(_data("reportlab_fields.pdf"), _fill(name="tick ✓"))[:2] == (
        "unsupported_characters",
        1,
    )


def test_every_widget_of_a_field_gets_the_value() -> None:
    data = _data("handmade_two_widgets.pdf")
    out = _apply(data, _fill(copy="Shared value"))
    widgets = _widgets(out, "copy")
    assert len(widgets) == 2
    assert all(b"(Shared value) Tj" in _appearance(w) for w in widgets)
    assert _values(out)["copy"] == "Shared value"


def test_a_nested_field_is_filled_by_its_qualified_name() -> None:
    data = _data("handmade_nested_fields.pdf")
    out = _apply(data, _fill(**{"person.first": "Grace"}))
    assert _values(out)["person.first"] == "Grace"
    assert _refusal(data, _fill(first="Grace"))[:2] == ("no_such_field", 1)


def test_a_field_without_an_appearance_gets_one() -> None:
    data = _data("handmade_no_appearance.pdf")
    out = _apply(data, _fill(name="Now shown"))
    assert b"(Now shown) Tj" in _appearance(_widgets(out, "name")[0])


# ----- filling checkboxes -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "name", "state"),
    [
        ("reportlab_fields.pdf", "agree", "/Yes"),
        ("handmade_checkbox_on_state.pdf", "agree", "/Ja"),
        ("libreoffice_form.pdf", "newsletter", "/subscribe"),
    ],
)
def test_a_checkbox_takes_its_own_on_state(fixture: str, name: str, state: str) -> None:
    data = _data(fixture)
    on = _apply(data, _fill(**{name: True}))
    (widget,) = _widgets(on, name)
    assert (widget["/V"], widget["/AS"]) == (state, state)
    assert _values(on)[name] is True
    off = _apply(on, _fill(**{name: False}))
    assert off[: len(on)] == on
    (widget,) = _widgets(off, name)
    assert (widget["/V"], widget["/AS"]) == ("/Off", "/Off")
    assert _values(off)[name] is False


def test_every_widget_of_a_checkbox_agrees() -> None:
    out = _apply(_data("handmade_two_widgets.pdf"), _fill(copied_box=True))
    widgets = _widgets(out, "copied_box")
    assert len(widgets) == 2
    assert {w["/AS"] for w in widgets} == {"/Yes"}
    parent = widgets[0]["/Parent"].get_object()
    assert parent["/V"] == "/Yes"


# ----- refusals for a field -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "values", "reason"),
    [
        ("reportlab_fields.pdf", {"colour": "green"}, "radio_field"),
        ("libreoffice_form.pdf", {"colour": True}, "radio_field"),
        ("handmade_checkbox_mixed_on_states.pdf", {"either": True}, "radio_field"),
        ("reportlab_fields.pdf", {"size": "L"}, "field_not_fillable"),
        ("reportlab_fields.pdf", {"city": "Bergen"}, "field_not_fillable"),
        ("reportlab_fields.pdf", {"agree": "yes"}, "wrong_value_type"),
        ("reportlab_fields.pdf", {"name": True}, "wrong_value_type"),
        ("reportlab_fields.pdf", {"nobody": "x"}, "no_such_field"),
    ],
)
def test_what_is_not_filled_is_refused_with_its_reason(
    fixture: str, values: dict[str, Any], reason: str
) -> None:
    assert _refusal(_data(fixture), _fill(**values))[:2] == (reason, 1)


def test_an_unknown_name_is_named_in_the_refusal() -> None:
    assert _refusal(_data("reportlab_fields.pdf"), _fill(nobody="x"))[2] == "nobody"


def test_a_refusal_names_its_operation_and_nothing_is_written() -> None:
    data = _data("reportlab_fields.pdf")
    assert _refusal(data, _fill(name="ok"), _fill(code="too long"))[:2] == ("out_of_range", 2)


def test_operations_apply_in_order() -> None:
    out = _apply(_data("reportlab_fields.pdf"), _fill(name="first"), _fill(name="second"))
    assert _values(out)["name"] == "second"


def test_no_operations_leave_the_bytes_identical() -> None:
    data = _data("reportlab_fields.pdf")
    assert PDF.apply(data, no_ops("pdf")).data == data


def test_javascript_is_never_run_and_stays_in_the_file() -> None:
    data = _data("handmade_javascript_calculate.pdf")
    out = _apply(data, _fill(code="7"))
    (widget,) = _widgets(out, "code")
    assert widget["/AA"]["/C"]["/JS"] == "event.value = 1 + 1;"
    assert _values(out)["code"] == "7"
    assert any("JavaScript" in sentence for sentence in LIMITS)


def test_a_fill_that_does_not_read_back_is_refused_never_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last check before bytes leave the engine: the output is opened again."""
    data = _data("reportlab_fields.pdf")
    monkeypatch.setattr(pdffile, "_fill", lambda d, _ops: (d + b"\n", {"name": "lost"}))
    with pytest.raises(CorruptDocumentError) as caught:
        PDF.apply(data, edit("pdf", _fill(name="lost")))
    assert caught.value.context["reason"] == "fill_not_kept"


# ----- a fuzz of fills against a field model -----------------------------------------------


def test_random_fills_match_a_model_and_keep_every_earlier_byte() -> None:
    rng = random.Random(9)
    data = _data("reportlab_two_pages.pdf")
    fields = {f.name: f.field_type for f in _read(data).fields}
    model = _values(data)
    for _ in range(30):
        names = rng.sample(sorted(fields), rng.randint(1, 6))
        values: dict[str, Any] = {}
        for name in names:
            if fields[name] == "checkbox":
                values[name] = rng.choice([True, False])
            else:
                values[name] = rng.choice(["", "word", "two words", "x" * 40, "(p) \\ q"])
        out = _apply(data, _fill(**values))
        model.update(values)
        assert _values(out) == model
        data = out  # the next fill is an update on top of this one


# ----- hand-built structure ---------------------------------------------------------------


def test_a_field_tree_past_its_depth_bound_is_corrupt() -> None:
    """Acyclic, but 100 levels deep: refused before any walk could run away."""
    depth = 100
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /AcroForm << /Fields [5 0 R] >> >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        _pdf.FONT,
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Annots [%d 0 R] >>" % (4 + depth),
    ]
    for level in range(depth - 1):
        objects.append(b"<< /T (n%d) /Kids [%d 0 R] >>" % (level, 6 + level))
    objects.append(_pdf.text_field(b"leaf", 4))
    data = _pdf.build(objects)
    with pytest.raises(CorruptDocumentError) as caught:
        PDF.inspect(data, None)
    assert caught.value.context["reason"] == "too_deep"


def test_fields_that_share_a_name_are_one_field() -> None:
    first = _pdf.text_field(b"dup", 4)
    second = _pdf.text_field(b"dup", 4).replace(b"[50 50 250 70]", b"[50 90 250 110]")
    data = _pdf.form([first, second])
    fields = _read(data).fields
    assert [f.name for f in fields] == ["dup"]
    out = _apply(data, _fill(dup="Both"))
    reader = pypdf.PdfReader(io.BytesIO(out))
    widgets = [ref.get_object() for ref in reader.pages[0]["/Annots"]]
    assert [w["/V"] for w in widgets] == ["Both", "Both"]
    assert all(b"(Both) Tj" in _appearance(w) for w in widgets)


def test_very_many_fields_keep_a_read_within_its_bound() -> None:
    fields = [_pdf.text_field(b"f%04d_" % n + b"x" * 1000, 4) for n in range(600)]
    read = _read(_pdf.form(fields))
    assert read.truncated
    assert 0 < len(read.fields) < 600
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES


def test_a_render_of_long_pages_stays_within_its_bound() -> None:
    data = _pdf.form([_pdf.text_field(b"name", 4)], pages_text=[b"w " * 500] * 200)
    rendered = PDF.render(data, PageWindow(page_count=500))
    assert len(rendered.text.encode()) <= MAX_RENDER_BYTES
    assert rendered.truncated
    assert rendered.next_window is not None


@pytest.mark.parametrize(
    ("error", "reason"), [(RecursionError(), "too_deep"), (KeyError("/Kids"), "malformed_pdf")]
)
def test_a_failure_deep_inside_is_corrupt_never_raw(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, reason: str
) -> None:
    def _fails(_form: Any) -> Any:  # noqa: ANN401
        raise error

    monkeypatch.setattr(pdffile, "_walk_fields", _fails)
    with pytest.raises(CorruptDocumentError) as caught:
        PDF.inspect(_data("reportlab_fields.pdf"), None)
    assert caught.value.context["reason"] == reason
