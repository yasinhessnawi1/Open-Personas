"""The pptx engine (FV0 T6a): reads, run edits, refusals, and what fidelity means here.

Every part but the edited slide parts keeps its bytes. An edited slide part is serialized
again, so it is held to C14N equality outside the edited run; its XML declaration is kept
byte for byte.
"""

from __future__ import annotations

import ast
import copy
import io
import random
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from lxml import etree
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for, pptxfile
from persona.files.engines.pptxfile import LIMITS
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_READ_JSON_BYTES, MAX_RENDER_BYTES, MAX_VALUE_CHARS
from persona.files.reads import PptxRead
from persona.files.windows import SlideWindow

from ._helpers import edit, no_ops
from ._pptx import P14, A, Deck, P, group, para, run, sp, table

if TYPE_CHECKING:
    from collections.abc import Callable

PPTX = engine_for("pptx")
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "pptx"
_PLAIN = etree.XMLParser(resolve_entities=False, no_network=True)
SLIDE1 = "ppt/slides/slide1.xml"


def _op(slide: int, shape: int, p: int, r: int, text: str) -> dict[str, Any]:
    return {
        "op": "replace_run_text",
        "slide": slide,
        "shape_id": shape,
        "paragraph": p,
        "run": r,
        "text": text,
    }


def _apply(data: bytes, *ops: dict[str, Any]) -> bytes:
    return bytes(PPTX.apply(data, edit("pptx", *ops)).data)


def _read(data: bytes, window: SlideWindow | None = None) -> PptxRead:
    read = PPTX.inspect(data, window or SlideWindow(count=1000))
    assert isinstance(read, PptxRead)
    return read


def _refusal(data: bytes, *ops: dict[str, Any]) -> tuple[str, int | None]:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        PPTX.apply(data, edit("pptx", *ops))
    return caught.value.reason, caught.value.operation_number


def _texts(data: bytes) -> list[dict[int, list[list[str]]]]:
    """Per slide: each text shape's id to its paragraphs' run texts."""
    return [
        {
            shape.shape_id: [[r.text for r in p.runs] for p in shape.paragraphs]
            for shape in slide.shapes
            if shape.table is None
        }
        for slide in _read(data).slides
    ]


def _parts(data: bytes) -> dict[str, bytes]:
    archive = zipfile.ZipFile(io.BytesIO(data))
    return {i.filename: archive.read(i.filename) for i in archive.infolist()}


def _entries(data: bytes) -> list[tuple[str, int]]:
    return [(i.filename, i.compress_type) for i in zipfile.ZipFile(io.BytesIO(data)).infolist()]


def _c14n(element: Any) -> bytes:  # noqa: ANN401
    return bytes(etree.tostring(element, method="c14n"))


def _without_runs(data: bytes, part: str, runs: list[tuple[int, int, int]]) -> bytes:
    """``part``'s C14N with the runs at (shape id, paragraph, run) replaced by a marker."""
    root = etree.fromstring(_parts(data)[part], _PLAIN)
    targets = []
    for shape_id, p, r in runs:
        shape = next(
            s
            for s in root.iter(f"{{{P}}}sp")
            if s.find(f".//{{{P}}}cNvPr").get("id") == str(shape_id)
        )
        paragraph = shape.findall(f"{{{P}}}txBody/{{{A}}}p")[p - 1]
        found = [c for c in paragraph if c.tag in (f"{{{A}}}r", f"{{{A}}}fld")]
        targets.append(found[r - 1])
    for target in targets:
        target.getparent().replace(target, etree.Element("edited"))
    return _c14n(root)


def _only_these_changed(before: bytes, after: bytes, parts: set[str]) -> None:
    old, new = _parts(before), _parts(after)
    assert _entries(after) == _entries(before)  # order and compression kept
    assert {n for n in new if old[n] != new[n]} == parts


PLAIN = Deck(
    [
        sp(2, "Title 1", para("Hello ", "world")),
        sp(2, "Title 1", para("Second")) + sp(5, "Body", para("a", "b"), para("c")),
    ]
)


# ----- the parser is the only door --------------------------------------------------------


def test_the_engine_never_uses_python_pptx_presentation_or_save() -> None:
    """``Presentation`` parses with ``remove_blank_text`` and its save rewrites every part;
    ``notes_slide`` would make a notes slide where there was none."""
    tree = ast.parse(Path(pptxfile.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("Presentation", "save", "notes_slide", "api"), ast.unparse(
                node
            )
        if isinstance(node, ast.Name):
            assert node.id != "Presentation", ast.unparse(node)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == "text":
                    assert ast.unparse(target.value) == "run", ast.unparse(target)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("pptx"):
            assert node.module == "pptx.oxml", node.module
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert len([c for c in calls if ast.unparse(c.func).endswith("XMLParser")]) == 1


def test_the_parser_keeps_blank_text() -> None:
    root = etree.fromstring(b"<a>\n  <b/>\n</a>", pptxfile.parser())
    assert root.text == "\n  "


def test_a_doctype_is_refused_before_parsing() -> None:
    data = Deck(
        [sp(2, "T", para("x"))], declaration='<?xml version="1.0"?><!DOCTYPE d [<!ENTITY e "x">]>'
    ).build()
    with pytest.raises(CorruptDocumentError) as caught:
        PPTX.inspect(data, None)
    assert caught.value.context["reason"] == "xml_doctype"


def test_nesting_past_the_parsers_limit_is_corrupt_not_a_raw_error() -> None:
    deep = sp(2, "T", para("x"))
    for n in range(300):
        deep = group(100 + n, deep)
    data = Deck([deep]).build()
    for call in (
        lambda: PPTX.inspect(data, None),
        lambda: PPTX.apply(data, edit("pptx", _op(1, 2, 1, 1, "y"))),
    ):
        with pytest.raises(CorruptDocumentError) as caught:
            call()
        assert caught.value.context["reason"] == "malformed_xml"


def test_a_malformed_slide_is_refused_never_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last check before bytes leave the engine: the changed part is parsed again."""
    monkeypatch.setattr(pptxfile, "serialize_tree", lambda *_, **__: b"<p:sld><broken>")
    with pytest.raises(CorruptDocumentError):
        PPTX.apply(PLAIN.build(), edit("pptx", _op(1, 2, 1, 1, "y")))


# ----- fidelity ---------------------------------------------------------------------------


def test_a_run_edit_changes_only_that_run_and_keeps_the_declaration() -> None:
    data = PLAIN.build()
    out = _apply(data, _op(2, 5, 1, 2, "B"))
    _only_these_changed(data, out, {"ppt/slides/slide2.xml"})
    assert _texts(out)[1] == {2: [["Second"]], 5: [["a", "B"], ["c"]]}
    part = "ppt/slides/slide2.xml"
    assert _without_runs(out, part, [(5, 1, 2)]) == _without_runs(data, part, [(5, 1, 2)])
    assert _parts(out)[part].startswith(
        b"<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\n"
    )


def test_the_run_keeps_its_formatting() -> None:
    data = Deck([sp(2, "T", para(run("bold", bold=True)))]).build()
    out = _parts(_apply(data, _op(1, 2, 1, 1, "strong")))[SLIDE1]
    assert b'<a:r><a:rPr lang="en-US" b="1"/><a:t>strong</a:t></a:r>' in out


@pytest.mark.parametrize("text", ["plain", " lead and trail ", "a\tb", "<&>\"'", "", "é ✓"])
def test_new_text_is_kept_exactly(text: str) -> None:
    out = _apply(PLAIN.build(), _op(1, 2, 1, 2, text))
    assert _texts(out)[0] == {2: [["Hello ", text]]}


def test_a_line_break_never_reaches_a_run() -> None:
    with pytest.raises(Exception, match="line break"):
        edit("pptx", _op(1, 2, 1, 1, "two\nlines"))


def _editable_fixtures() -> list[str]:
    return sorted(
        p.name
        for p in FIXTURES.glob("*.pptx")
        if p.name.startswith(("libreoffice_", "python_pptx_", "handmade_"))
        and p.name
        not in (
            "libreoffice_password.pptx",
            "handmade_signed.pptx",
            "handmade_strict.pptx",
            "handmade_modify_verifier.pptx",
        )
    )


@pytest.mark.parametrize("fixture", _editable_fixtures())
def test_an_edit_of_a_real_deck_changes_only_the_edited_run(fixture: str) -> None:
    data = (FIXTURES / fixture).read_bytes()
    read = _read(data)
    assert read.editable, fixture
    slide, shape, paragraph, number = next(
        (s.number, sh.shape_id, p.number, r.number)
        for s in read.slides
        for sh in s.shapes
        if sh.editable
        for p in sh.paragraphs
        for r in p.runs
        if r.text.strip()
    )
    out = _apply(data, _op(slide, shape, paragraph, number, "changed"))
    part = f"ppt/slides/slide{slide}.xml"
    _only_these_changed(data, out, {part})
    edited = [sh for s in _read(out).slides if s.number == slide for sh in s.shapes]
    target = next(sh for sh in edited if sh.shape_id == shape)
    assert target.paragraphs[paragraph - 1].runs[number - 1].text == "changed"
    marker = [(shape, paragraph, number)]
    assert _without_runs(out, part, marker) == _without_runs(data, part, marker)


# ----- numbering ------------------------------------------------------------------------

FIELDS = Deck(
    [
        sp(
            4,
            "Footer",
            para(
                "Slide ",
                '<a:fld id="{11111111-0000-4000-8000-000000000001}" type="slidenum">'
                '<a:rPr lang="en-US"/><a:t>3</a:t></a:fld>',
                " of the deck",
                "<a:br/>",
                "after a break",
            ),
        )
    ]
)


def test_a_field_is_a_run_and_is_refused_and_a_break_is_not_a_run() -> None:
    data = FIELDS.build()
    assert _texts(data)[0] == {4: [["Slide ", "3", " of the deck", "after a break"]]}
    assert _refusal(data, _op(1, 4, 1, 2, "x")) == ("in_field", 1)
    out = _apply(data, _op(1, 4, 1, 4, "past the break"), _op(1, 4, 1, 3, " in all"))
    assert _texts(out)[0] == {4: [["Slide ", "3", " in all", "past the break"]]}


def test_shapes_in_groups_are_listed_by_their_own_id_and_edited_by_it() -> None:
    data = Deck(
        [
            sp(2, "Title", para("t"))
            + group(10, sp(11, "Inner", para("inner")), group(12, sp(13, "Deep", para("deep"))))
        ]
    ).build()
    read = _read(data)
    assert [(s.shape_id, s.name) for s in read.slides[0].shapes] == [
        (2, "Title"),
        (11, "Inner"),
        (13, "Deep"),
    ]
    out = _apply(data, _op(1, 13, 1, 1, "changed deep"))
    assert _texts(out)[0][13] == [["changed deep"]]


def test_shapes_in_alternate_content_are_neither_shown_nor_edited() -> None:
    choice = (
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        f'<mc:Choice Requires="p14" xmlns:p14="{P14}">{sp(7, "Choice", para("c"))}</mc:Choice>'
        f"<mc:Fallback>{sp(7, 'Fallback', para('f'))}</mc:Fallback></mc:AlternateContent>"
    )
    data = Deck([sp(2, "T", para("t")) + choice]).build()
    assert [s.shape_id for s in _read(data).slides[0].shapes] == [2]
    assert _refusal(data, _op(1, 7, 1, 1, "x")) == ("out_of_range", 1)


def test_a_table_is_read_but_not_edited() -> None:
    data = Deck([sp(2, "T", para("t")) + table(8, ("a", "b"), ("c", "d"))]).build()
    shape = _read(data).slides[0].shapes[1]
    assert (shape.shape_id, shape.table, shape.editable, shape.paragraphs) == (
        8,
        (("a", "b"), ("c", "d")),
        False,
        (),
    )
    assert _refusal(data, _op(1, 8, 1, 1, "x")) == ("unsupported_layout", 1)


def test_two_shapes_with_one_id_are_never_guessed_between() -> None:
    data = Deck([sp(3, "One", para("1")) + sp(3, "Two", para("2"))]).build()
    assert _refusal(data, _op(1, 3, 1, 1, "x")) == ("unsupported_layout", 1)


@pytest.mark.parametrize(
    "op",
    [_op(3, 2, 1, 1, "x"), _op(1, 9, 1, 1, "x"), _op(1, 2, 2, 1, "x"), _op(1, 2, 1, 3, "x")],
)
def test_a_position_past_the_deck_is_out_of_range(op: dict[str, Any]) -> None:
    assert _refusal(PLAIN.build(), op) == ("out_of_range", 1)


def test_a_reads_numbers_edit_the_same_run_on_a_real_deck() -> None:
    data = (FIXTURES / "libreoffice_group.pptx").read_bytes()
    slide = _read(data).slides[1]
    grouped = next(
        s for s in slide.shapes if s.paragraphs and s.paragraphs[0].runs[0].text == "grouped 1"
    )
    out = _apply(data, _op(2, grouped.shape_id, 1, 1, "regrouped"))
    after = next(s for s in _read(out).slides[1].shapes if s.shape_id == grouped.shape_id)
    assert after.paragraphs[0].runs[0].text == "regrouped"


def test_a_real_field_is_refused() -> None:
    data = (FIXTURES / "libreoffice_fields.pptx").read_bytes()
    shape = next(
        s
        for s in _read(data).slides[0].shapes
        if s.paragraphs and s.paragraphs[0].runs and s.paragraphs[0].runs[0].text == "Slide "
    )
    assert _refusal(data, _op(1, shape.shape_id, 1, 2, "x")) == ("in_field", 1)
    assert _refusal(data, _op(1, shape.shape_id, 1, 4, "x")) == ("in_field", 1)
    out = _apply(data, _op(1, shape.shape_id, 1, 3, " on "))
    assert _texts(out)[0][shape.shape_id][0][2] == " on "


# ----- the read ---------------------------------------------------------------------------


def test_a_read_lists_slides_layouts_hidden_slides_and_notes() -> None:
    data = Deck(
        [sp(2, "T", para("one")), sp(2, "T", para("two")), sp(2, "T", para("three"))],
        hidden={2},
        notes={3: "Say three"},
    ).build()
    read = _read(data)
    assert read.total_slides == 3
    assert [(s.number, s.hidden, s.notes, s.layout) for s in read.slides] == [
        (1, False, None, "Title and Content"),
        (2, True, None, "Title and Content"),
        (3, False, "Say three", "Title and Content"),
    ]
    assert [(lay.number, lay.name, lay.has_title) for lay in read.layouts][:2] == [
        (1, "Title Slide", True),
        (2, "Title and Content", True),
    ]
    assert len(read.layouts) == 11
    assert [lay.name for lay in read.layouts if not lay.has_title] == ["Blank"]
    assert read.limits == LIMITS
    assert not read.has_sections


def test_notes_are_the_notes_placeholder_only() -> None:
    number = sp(5, "Slide Number", para("7"), placeholder='<p:ph type="sldNum" idx="2"/>')
    data = Deck([sp(2, "T", para("x"))], notes={1: "Say it"}, notes_extra=number).build()
    assert _read(data).slides[0].notes == "Say it"


def test_a_window_says_whether_slides_follow() -> None:
    data = Deck([sp(2, "T", para(str(n))) for n in range(3)]).build()
    part = _read(data, SlideWindow(start=2, count=1))
    assert ([s.number for s in part.slides], part.truncated) == ([2], True)
    whole = _read(data, SlideWindow(count=3))
    assert ([s.number for s in whole.slides], whole.truncated) == ([1, 2, 3], False)


def test_one_slide_too_large_for_a_read_is_shown_in_part() -> None:
    data = Deck(["".join(sp(n, f"S{n}", para("x" * 3000)) for n in range(2, 402))]).build()
    read = _read(data)
    assert read.truncated
    assert 0 < len(read.slides[0].shapes) < 400
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES


def test_reading_never_makes_notes_and_an_edit_adds_none() -> None:
    data = PLAIN.build()
    before = bytes(data)
    assert all(s.notes is None for s in _read(data).slides)
    PPTX.render(data, None)
    assert data == before
    out = _apply(data, _op(1, 2, 1, 1, "x"))
    assert not [n for n in _parts(out) if "notes" in n]
    assert set(_parts(out)) == set(_parts(data))


def test_real_notes_hidden_slides_and_sections() -> None:
    notes = _read((FIXTURES / "libreoffice_notes.pptx").read_bytes())
    assert [s.notes for s in notes.slides] == ["Speaker notes for slide one", None]
    features = _read((FIXTURES / "python_pptx_features.pptx").read_bytes())
    assert [s.number for s in features.slides if s.hidden] == [3]
    assert features.slides[1].notes == "Speaker notes on the content slide"
    assert _read((FIXTURES / "handmade_sections.pptx").read_bytes()).has_sections


def test_a_long_run_is_cut_and_a_large_window_stays_bounded() -> None:
    long = "w" * (MAX_VALUE_CHARS + 10)
    data = Deck(
        [sp(2, "T", para(long))] + [sp(2, "T", para("x" * 3000)) for _ in range(500)]
    ).build()
    read = _read(data)
    first = read.slides[0].shapes[0].paragraphs[0].runs[0]
    assert (len(first.text), first.truncated) == (MAX_VALUE_CHARS, True)
    assert read.truncated
    assert len(read.slides) < 500
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES


@pytest.mark.parametrize(
    "shapes",
    [
        sp(2, "Many runs", "<a:p>" + "".join(run(f"w{n} ") for n in range(30_000)) + "</a:p>"),
        sp(2, "Many paragraphs", *(para(f"p{n}") for n in range(30_000))),
        table(9, *((f"row {n}", "a cell") for n in range(60_000))),
    ],
    ids=["runs", "paragraphs", "table"],  # the shapes are too long for a Windows test id
)
def test_one_shape_too_large_for_a_read_is_shown_in_part(shapes: str) -> None:
    """Small values, very many of them: the structure around each one is counted too."""
    read = _read(Deck([shapes, sp(2, "T", para("next"))]).build())
    assert read.truncated
    assert [s.number for s in read.slides] == [1]
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES


def test_a_render_is_bounded_and_says_where_to_go_on() -> None:
    data = Deck([sp(2, "T", para("w" * 300)) for _ in range(600)]).build()
    rendered = PPTX.render(data, SlideWindow(count=2000))
    assert len(rendered.text.encode()) <= MAX_RENDER_BYTES
    assert rendered.truncated
    assert rendered.next_window is not None
    assert rendered.text.startswith("600 slides\n")


# ----- refusals for the whole deck --------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("handmade_macros.pptm", "has_macros"),
        ("handmade_signed.pptx", "signed"),
        ("handmade_strict.pptx", "strict_ooxml"),
        ("handmade_modify_verifier.pptx", "document_protected"),
    ],
)
def test_a_deck_that_must_not_change_is_read_but_never_edited(fixture: str, reason: str) -> None:
    data = (FIXTURES / fixture).read_bytes()
    read = _read(data)
    assert (read.editable, read.not_editable_reason) == (False, reason)
    assert read.slides[0].shapes
    with pytest.raises(FileEditWouldDamageError) as caught:
        PPTX.apply(data, edit("pptx", _op(1, 2, 1, 1, "x")))
    assert caught.value.reason == reason


_VBA = "http://schemas.microsoft.com/office/2006/relationships/vbaProject"
_ORIGIN = "http://schemas.openxmlformats.org/package/2006/relationships/digital-signature/origin"


@pytest.mark.parametrize(
    ("deck", "reason"),
    [
        (
            Deck(
                [sp(2, "T", para("x"))],
                main_type="application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml",
            ),
            "has_macros",
        ),
        (
            Deck([sp(2, "T", para("x"))], parts={"ppt/vbaProject.bin": (None, b"\0" * 8)}),
            "has_macros",
        ),
        (
            Deck(
                [sp(2, "T", para("x"))],
                presentation_rels=f'<Relationship Id="rIdV" Type="{_VBA}" Target="nothing.bin"/>',
            ),
            "has_macros",
        ),
        (
            Deck(
                [sp(2, "T", para("x"))], parts={"_xmlsignatures/sig1.xml": (None, b"<Signature/>")}
            ),
            "signed",
        ),
        (
            Deck(
                [sp(2, "T", para("x"))],
                package_rels=(
                    f'<Relationship Id="rIdO" Type="{_ORIGIN}" Target="signatures/origin.sigs"/>'
                ),
            ),
            "signed",
        ),
        (
            Deck(
                [sp(2, "T", para("x"))],
                after_default_text_style=(
                    '<p:modifyVerifier cryptProviderType="rsaAES" hashData="AA==" '
                    'saltData="AA==" spinCount="1"/>'
                ),
            ),
            "document_protected",
        ),
    ],
)
def test_one_sign_alone_is_enough_to_refuse_the_deck(deck: Deck, reason: str) -> None:
    data = deck.build()
    assert _read(data).not_editable_reason == reason
    with pytest.raises(FileEditWouldDamageError) as caught:
        PPTX.apply(data, edit("pptx", _op(1, 2, 1, 1, "z")))
    assert caught.value.reason == reason


def test_a_password_protected_deck_is_encrypted() -> None:
    data = (FIXTURES / "libreoffice_password.pptx").read_bytes()
    with pytest.raises(FileEditWouldDamageError) as caught:
        PPTX.inspect(data, None)
    assert caught.value.reason == "encrypted"


def test_no_operations_leave_the_bytes_identical() -> None:
    data = PLAIN.build()
    assert PPTX.apply(data, no_ops("pptx")).data == data


def test_sections_are_stated() -> None:
    tail = (
        f'<p:extLst><p:ext uri="{{521415D9-36F7-43E2-AB2F-B90AF26B5E84}}"><p14:sectionLst '
        f'xmlns:p14="{P14}"><p14:section name="S" id="{{1B1E5F2A-0000-4000-8000-000000000001}}">'
        '<p14:sldIdLst><p14:sldId id="256"/></p14:sldIdLst></p14:section></p14:sectionLst>'
        "</p:ext></p:extLst>"
    )
    assert _read(Deck([sp(2, "T", para("x"))], presentation_tail=tail).build()).has_sections


# ----- a fuzz of slides, shapes and runs against a model ----------------------------------


def _random_deck(rng: random.Random) -> tuple[bytes, list[dict[int, list[list[tuple[str, bool]]]]]]:
    """A deck and its model: per slide, shape id to paragraphs of (text, editable) runs."""
    model: list[dict[int, list[list[tuple[str, bool]]]]] = []
    slides = []
    for _ in range(rng.randint(1, 4)):
        shapes: dict[int, list[list[tuple[str, bool]]]] = {}
        xml = []
        next_id = 2
        for _ in range(rng.randint(1, 4)):
            paragraphs, para_xml = [], []
            for _ in range(rng.randint(1, 3)):
                runs, run_xml = [], []
                for _ in range(rng.randint(0, 4)):
                    text = rng.choice(["a", "word", " sp ", "t\tb", "", "x y"])
                    if rng.random() < 0.15:
                        guid = f"{{11111111-0000-4000-8000-0000000000{rng.randint(10, 99)}}}"
                        run_xml.append(
                            f'<a:fld id="{guid}" type="slidenum"><a:t>{text}</a:t></a:fld>'
                        )
                        runs.append((text, False))
                    else:
                        run_xml.append(run(text))
                        runs.append((text, True))
                    if rng.random() < 0.2:
                        run_xml.append("<a:br/>")
                paragraphs.append(runs)
                para_xml.append(para(*run_xml) if run_xml else "<a:p/>")
            shape = sp(next_id, f"S{next_id}", *para_xml)
            if rng.random() < 0.3:
                shape = group(next_id + 100, shape)
            shapes[next_id] = paragraphs
            xml.append(shape)
            next_id += 1
        model.append(shapes)
        slides.append("".join(xml))
    return Deck(slides).build(), model


def test_random_run_edits_match_a_model_of_slides_shapes_and_runs() -> None:
    rng = random.Random(6)
    for _ in range(250):
        data, model = _random_deck(rng)
        assert _texts(data) == [
            {k: [[t for t, _ in p] for p in v] for k, v in s.items()} for s in model
        ]
        ops, refused_at = [], None
        for _ in range(1, rng.randint(2, 5)):
            slide = rng.randint(1, len(model))
            shape = rng.choice(list(model[slide - 1]))
            paragraphs = model[slide - 1][shape]
            p = rng.randint(1, len(paragraphs))
            if not paragraphs[p - 1]:
                continue
            r = rng.randint(1, len(paragraphs[p - 1]))
            new = rng.choice(["new", " pad ", "t\tb", "", "é"])
            ops.append(_op(slide, shape, p, r, new))
            if not paragraphs[p - 1][r - 1][1]:
                refused_at = len(ops)
                break
            paragraphs[p - 1][r - 1] = (new, True)
        if not ops:
            continue
        if refused_at is not None:
            assert _refusal(data, *ops) == ("in_field", refused_at)
            continue
        out = _apply(data, *ops)
        assert _texts(out) == [
            {k: [[t for t, _ in p] for p in v] for k, v in s.items()} for s in model
        ], ops
        old, new_parts = _parts(data), _parts(out)
        changed = {n for n in new_parts if old[n] != new_parts[n]}
        assert changed <= {f"ppt/slides/slide{n}.xml" for n in range(1, len(model) + 1)}


# ----- Review A, A-1: a part in another encoding --------------------------------------------


@pytest.mark.parametrize("fixture", ["handmade_iso_8859_1.pptx", "handmade_utf_16.pptx"])
def test_a_slide_in_another_encoding_is_written_as_utf8_with_every_character_kept(
    fixture: str,
) -> None:
    data = (FIXTURES / fixture).read_bytes()
    before = _texts(data)
    shape = next(iter(before[0]))
    out = _apply(data, _op(1, shape, 1, 1, "edited"))
    after = _texts(out)
    assert after[0][shape][0][0] == "edited"
    assert after[0][shape][1:] == before[0][shape][1:]  # the heavy non-ASCII paragraph
    assert after[1:] == before[1:]
    part = _parts(out)[SLIDE1]
    assert part.startswith(b'<?xml version="1.0" encoding="UTF-8"')
    part.decode("utf-8")
    marker = [(shape, 1, 1)]
    assert _without_runs(out, SLIDE1, marker) == _without_runs(data, SLIDE1, marker)


def test_a_presentation_part_in_another_encoding_is_never_spliced() -> None:
    """add_slide and move_slide splice presentation.xml's bytes, which needs UTF-8."""
    source = zipfile.ZipFile(io.BytesIO(PLAIN.build()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == "ppt/presentation.xml":
                body = body.replace(b"encoding='UTF-8'", b"encoding='ISO-8859-1'")
            archive.writestr(name, body)
    data = out.getvalue()
    for op in (
        {"op": "add_slide", "layout": 1},
        {"op": "move_slide", "slide": 2, "to_position": 1},
    ):
        assert _refusal(data, op) == ("unsupported_layout", 1)


def test_a_slide_that_would_not_read_back_as_edited_is_never_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _old(root: Any, original: bytes, **_: str) -> bytes:  # noqa: ANN401
        body = etree.tostring(root.getroottree(), encoding="UTF-8", xml_declaration=False)
        return original[: original.index(b"?>") + 2] + b"\n" + body

    monkeypatch.setattr(pptxfile, "serialize_tree", _old)
    data = (FIXTURES / "handmade_iso_8859_1.pptx").read_bytes()
    shape = next(iter(_texts(data)[0]))
    with pytest.raises(CorruptDocumentError) as caught:
        PPTX.apply(data, edit("pptx", _op(1, shape, 1, 1, "edited")))
    assert caught.value.context["reason"] == "written_text_changed"


def _change_text(run: Any) -> None:  # noqa: ANN401
    run.text = "collateral"


def _remove_run(run: Any) -> None:  # noqa: ANN401
    run.getparent().remove(run)


def _add_run(run: Any) -> None:  # noqa: ANN401
    run.addnext(copy.deepcopy(run))


@pytest.mark.parametrize("collateral", [_change_text, _remove_run, _add_run])
def test_slide_text_the_edit_did_not_name_must_read_as_before(
    monkeypatch: pytest.MonkeyPatch, collateral: Callable[[Any], None]
) -> None:
    original = pptxfile._replace_run_text  # noqa: SLF001

    def _also_elsewhere(deck: Any, op: Any, operation: int) -> str:  # noqa: ANN401
        part = original(deck, op, operation)
        other = deck.paragraphs(deck.shapes(deck.tree(part))[1])[0]
        collateral(deck.runs(other)[0])
        return part

    monkeypatch.setattr(pptxfile, "_replace_run_text", _also_elsewhere)
    data = PLAIN.build()
    with pytest.raises(CorruptDocumentError) as caught:
        PPTX.apply(data, edit("pptx", _op(2, 2, 1, 1, "x")))
    assert caught.value.context["reason"] == "untouched_text_changed"


# ----- Review A, B-2: a declaration longer than 4,096 bytes ---------------------------------


@pytest.mark.parametrize("codec", ["utf-8", "latin-1", "utf-16"])
def test_a_slide_with_a_long_declaration_is_edited(codec: str) -> None:
    source = zipfile.ZipFile(io.BytesIO(PLAIN.build()))
    declared = {"utf-8": "UTF-8", "latin-1": "ISO-8859-1", "utf-16": "UTF-16"}[codec]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == SLIDE1:
                text = body.decode()
                text = (
                    f'<?xml version="1.0"{" " * 5000}encoding="{declared}"?>'
                    + text[text.index("?>") + 2 :]
                )
                body = text.encode(codec)
            archive.writestr(name, body)
    data = out.getvalue()
    before = _texts(data)
    shape = next(iter(before[0]))
    written = _apply(data, _op(1, shape, 1, 1, "edited"))
    assert _texts(written)[0][shape][0][0] == "edited"
    assert _parts(written)[SLIDE1].startswith(b'<?xml version="1.0"' + b" " * 5000)
    assert b'encoding="UTF-8"?>' in _parts(written)[SLIDE1][:5100]
