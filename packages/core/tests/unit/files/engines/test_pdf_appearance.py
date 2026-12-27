"""Filling a text field keeps what its stored appearance draws around the text."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pypdf
import pytest
from persona.files.engines import engine_for
from persona.files.engines.pdffile import LIMITS
from persona.files.errors import UnsupportedFileOperationError

from . import _pdf
from ._helpers import edit

PDF = engine_for("pdf")
BOX = b"0.9 1 0.8 rg\n0 0 200 20 re\nf\n0 0 1 RG\n1 1 198 18 re\nS\n"
TEXT = b"/Tx BMC\nq\n2 2 196 16 re\nW\nn\nBT\n/Helv 10 Tf\n0 g\n2 6 Td\n(old) Tj\nET\nQ\nEMC\n"


def _data(
    stream: bytes,
    *,
    entries: bytes = b"/BBox [0 0 200 20]",
    resources: bytes = b"",
    extra: bytes = b"",
    more: tuple[bytes, ...] = (),
) -> bytes:
    """One text field, ``name``, whose stored appearance is ``stream``."""
    form = (
        b"<< /Type /XObject /Subtype /Form "
        + entries
        + b" /Resources << /Font << /Helv 3 0 R >> "
        + resources
        + b" >> /Length %d >>\nstream\n" % len(stream)
        + stream
        + b"\nendstream"
    )
    return _pdf.build(
        [
            b"<< /Type /Catalog /Pages 2 0 R /AcroForm << /Fields [5 0 R] "
            b"/DR << /Font << /Helv 3 0 R >> >> /DA (/Helv 10 Tf 0 g) >> >>",
            b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
            _pdf.FONT,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Annots [5 0 R] >>",
            _pdf.text_field(b"name", 4, extra=b"/AP << /N 6 0 R >> " + extra),
            form,
            *more,
        ]
    )


def _filled(data: bytes, *values: str) -> tuple[Any, list[tuple[Any, bytes]]]:
    for value in values:
        op = {"op": "fill_fields", "fields": [{"name": "name", "value": value}]}
        out = bytes(PDF.apply(data, edit("pdf", op)).data)
        assert out.startswith(data)
        data = out
    page = pypdf.PdfReader(io.BytesIO(data)).pages[0]
    stream = page["/Annots"][0].get_object()["/AP"]["/N"].get_object()
    return stream, pypdf.generic.ContentStream(stream, None).operations


def _operators(operations: list[tuple[Any, bytes]]) -> list[bytes]:
    return [operator for _, operator in operations]


@pytest.mark.parametrize("stream", [BOX + TEXT, TEXT + BOX, b"q\n" + BOX + TEXT + b"Q\n"])
def test_a_fields_background_and_border_stay_under_the_new_text(stream: bytes) -> None:
    _, operations = _filled(_data(stream), "Ada")
    operators = _operators(operations)
    assert operators.count(b"f") == 1
    assert operators.count(b"S") == 1
    assert operators.index(b"S") < operators.index(b"Tj")
    assert [float(v) for v in operations[operators.index(b"rg")][0]] == [0.9, 1.0, 0.8]
    assert operators.count(b"q") == operators.count(b"Q")
    shown = b"".join(bytes(o[0].original_bytes) for o, op in operations if op == b"Tj")
    assert shown == b"Ada"


def test_filling_again_keeps_one_box_and_only_the_last_text() -> None:
    _, operations = _filled(_data(BOX + TEXT), "one", "two", "three")
    operators = _operators(operations)
    assert (operators.count(b"f"), operators.count(b"S"), operators.count(b"Tj")) == (1, 1, 1)
    assert operators.count(b"W") == 1


def test_an_appearance_with_only_text_gets_nothing_added() -> None:
    _, operations = _filled(_data(TEXT), "Ada")
    assert not {b"f", b"S", b"s", b"cm"} & set(_operators(operations))


def test_a_stored_box_in_other_coordinates_lands_on_the_same_place() -> None:
    """The stored box is twice the field's size and offset: a viewer scales it into the
    field, so the kept drawing is scaled the same way."""
    entries = b"/BBox [10 10 410 50]"
    _, operations = _filled(_data(b"10 10 400 40 re\nf\n" + TEXT, entries=entries), "Ada")
    matrix = next(o for o, op in operations if op == b"cm")
    assert [float(v) for v in matrix] == pytest.approx([0.5, 0, 0, 0.5, -5, -5])


def test_a_picture_in_the_field_keeps_its_resource() -> None:
    image = (
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream"
    )
    data = _data(
        b"q\n20 0 0 20 0 0 cm\n/Logo Do\nQ\n" + TEXT,
        resources=b"/XObject << /Logo 7 0 R >>",
        more=(image,),
    )
    stream, operations = _filled(data, "Ada")
    assert b"Do" in _operators(operations)
    assert stream["/Resources"]["/XObject"]["/Logo"]["/Subtype"] == "/Image"
    assert "/Helv" in stream["/Resources"]["/Font"]


def test_text_held_in_a_nested_form_does_not_show_behind_the_new_text() -> None:
    old = b"BT /Helv 10 Tf (old) Tj ET"
    nested = (
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 200 20] /Length %d >>\nstream\n" % len(old)
        + old
        + b"\nendstream"
    )
    data = _data(BOX + b"/Old Do\n", resources=b"/XObject << /Old 7 0 R >>", more=(nested,))
    _, operations = _filled(data, "Ada")
    operators = _operators(operations)
    assert b"Do" not in operators
    assert b"f" in operators


def test_an_appearance_that_cannot_be_read_does_not_stop_the_fill() -> None:
    _, operations = _filled(_data(b"Q Q ( unclosed"), "Ada")
    assert b"Tj" in _operators(operations)


@pytest.mark.skipif(int(pypdf.__version__.split(".")[0]) < 7, reason="the project pins pypdf 7")
def test_a_field_without_a_drawn_box_gets_the_one_its_colours_name() -> None:
    data = _pdf.form(
        [_pdf.text_field(b"name", 4, extra=b"/MK << /BG [1 1 0] /BC [1 0 0] >> /BS << /W 2 >> ")]
    )
    _, operations = _filled(data, "Ada")
    operators = _operators(operations)
    assert b"f" in operators
    assert b"s" in operators


def test_the_read_says_what_a_fill_keeps() -> None:
    assert any("background and border" in limit for limit in LIMITS)


@pytest.mark.parametrize("fixture", ["reportlab_fields.pdf", "libreoffice_form.pdf"])
def test_a_field_filled_in_edit_after_edit_keeps_its_appearance(fixture: str) -> None:
    """Each edit is an update of its own, and its new objects take numbers no earlier
    update has used."""
    data = (Path(__file__).resolve().parents[3] / "fixtures" / "pdf" / fixture).read_bytes()
    for value in ("one", "two", "three"):
        op = {"op": "fill_fields", "fields": [{"name": "name", "value": value}]}
        data = bytes(PDF.apply(data, edit("pdf", op)).data)
        page = pypdf.PdfReader(io.BytesIO(data)).pages[0]
        widget = next(w for w in map(_object, page["/Annots"]) if w.get("/T") == "name")
        stream = widget["/AP"]["/N"].get_object()
        assert stream["/Type"] == "/XObject"
        assert f"({value}) Tj".encode() in stream.get_data()


def _object(reference: Any) -> Any:  # noqa: ANN401
    return reference.get_object()


@pytest.mark.parametrize(
    ("extra", "entries"),
    [
        (b"/MK << /R 90 >> ", b"/BBox [0 0 20 200] /Matrix [0 1 -1 0 200 0]"),
        (b"/MK << /R 270 >> ", b"/BBox [0 0 20 200] /Matrix [0 -1 1 0 0 20]"),
        (b"/MK << /R -90 >> ", b"/BBox [0 0 200 20]"),
        (b"", b"/BBox [0 0 20 200] /Matrix [0 1 -1 0 200 0]"),
    ],
)
def test_a_field_turned_on_its_side_is_refused_since_its_text_would_be_squashed(
    extra: bytes, entries: bytes
) -> None:
    op = {"op": "fill_fields", "fields": [{"name": "name", "value": "Ada"}]}
    with pytest.raises(UnsupportedFileOperationError) as caught:
        PDF.apply(_data(TEXT, entries=entries, extra=extra), edit("pdf", op))
    assert (caught.value.reason, caught.value.operation_number) == ("field_turned", 1)
    assert caught.value.context["detail"] == "name"


@pytest.mark.parametrize("turn", [b"0", b"180", b"360"])
def test_a_field_that_is_level_or_upside_down_is_filled(turn: bytes) -> None:
    _, operations = _filled(_data(TEXT, extra=b"/MK << /R " + turn + b" >> "), "Ada")
    assert b"Tj" in _operators(operations)


def test_an_empty_entry_means_the_same_as_none() -> None:
    op = {"op": "fill_fields", "fields": [{"name": "name", "value": "new"}]}
    assert PDF.apply(_data(TEXT, extra=b"/MK null"), edit("pdf", op)).data


@pytest.mark.parametrize(
    ("entries", "extra"),
    [
        (b"/BBox [0 0 200 20] /Matrix null", b""),
        (b"/BBox [0 0 200 20] /Matrix []", b""),
        (b"/BBox [0 0 200 20] /Matrix [1]", b""),
        (b"/BBox [0 0 200 20]", b"/MK << /R null >>"),
    ],
)
def test_an_entry_no_viewer_can_use_is_not_a_turn(entries: bytes, extra: bytes) -> None:
    from persona.files.engines._pdfbox import turned

    data = _data(TEXT, entries=entries, extra=extra)
    (widget,) = pypdf.PdfReader(io.BytesIO(data)).pages[0]["/Annots"]
    assert turned(widget.get_object()) is False
