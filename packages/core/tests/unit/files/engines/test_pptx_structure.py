"""The pptx engine's structural edits (FV0 T6b): adding and moving slides.

Fidelity is asserted by equality, part by part: an add changes ``presentation.xml``, its
relationships and the content types by exactly the added elements (taking them out gives
the original bytes back) and adds the slide part and its relationships; a move changes
``presentation.xml`` by exactly the moved ``p:sldId``.
"""

from __future__ import annotations

import io
import random
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest
from lxml import etree
from persona.files.engines import engine_for
from persona.files.errors import UnsupportedFileOperationError
from persona.files.reads import PptxRead
from persona.files.windows import SlideWindow

from ._helpers import edit
from ._pptx import P14, Deck, para, sp

PPTX = engine_for("pptx")
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "pptx"
PRESENTATION = "ppt/presentation.xml"
PRESENTATION_RELS = "ppt/_rels/presentation.xml.rels"
TYPES = "[Content_Types].xml"
_LOOSE = etree.XMLParser(resolve_entities=False, no_network=True, remove_blank_text=True)


def _add(layout: int, title: str | None = None) -> dict[str, Any]:
    return {"op": "add_slide", "layout": layout, "title": title}


def _move(slide: int, to: int) -> dict[str, Any]:
    return {"op": "move_slide", "slide": slide, "to_position": to}


def _run_op(slide: int, shape: int, text: str) -> dict[str, Any]:
    return {
        "op": "replace_run_text",
        "slide": slide,
        "shape_id": shape,
        "paragraph": 1,
        "run": 1,
        "text": text,
    }


def _apply(data: bytes, *ops: dict[str, Any]) -> bytes:
    return bytes(PPTX.apply(data, edit("pptx", *ops)).data)


def _refusal(data: bytes, *ops: dict[str, Any]) -> tuple[str, int | None]:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        PPTX.apply(data, edit("pptx", *ops))
    return caught.value.reason, caught.value.operation_number


def _read(data: bytes) -> PptxRead:
    read = PPTX.inspect(data, SlideWindow(count=1000))
    assert isinstance(read, PptxRead)
    return read


def _parts(data: bytes) -> dict[str, bytes]:
    archive = zipfile.ZipFile(io.BytesIO(data))
    return {i.filename: archive.read(i.filename) for i in archive.infolist()}


def _names(data: bytes) -> list[str]:
    return [i.filename for i in zipfile.ZipFile(io.BytesIO(data)).infolist()]


def _titles(data: bytes) -> list[str]:
    """Each slide's first shape's text."""
    return [
        "".join(r.text for p in s.shapes[0].paragraphs for r in p.runs) if s.shapes else ""
        for s in _read(data).slides
    ]


def _one(pattern: bytes, data: bytes) -> bytes:
    found = re.findall(pattern, data)
    assert len(found) == 1, (pattern, found)
    return found[0]


PLAIN = Deck([sp(2, "T", para("one")), sp(2, "T", para("two")), sp(2, "T", para("three"))])


# ----- add_slide ----------------------------------------------------------------------


def test_an_add_changes_three_parts_by_exactly_the_added_elements() -> None:
    data = PLAIN.build()
    out = _apply(data, _add(2, "Fourth"))
    old, new = _parts(data), _parts(out)
    assert _names(out)[: len(old)] == _names(data)  # every part kept, in order
    assert set(new) - set(old) == {"ppt/slides/slide4.xml", "ppt/slides/_rels/slide4.xml.rels"}
    changed = {n for n in old if old[n] != new[n]}
    assert changed == {PRESENTATION, PRESENTATION_RELS, TYPES}
    entry = _one(rb'<p:sldId id="259" r:id="rId\d+"/>', new[PRESENTATION])
    assert new[PRESENTATION].replace(entry, b"") == old[PRESENTATION]
    rel_id = re.search(rb'r:id="(rId\d+)"', entry).group(1)
    relationship = _one(rb'<Relationship Id="' + rel_id + rb'"[^>]*/>', new[PRESENTATION_RELS])
    assert b'Target="slides/slide4.xml"' in relationship
    slide_type = b"http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
    assert relationship.endswith(b'Type="' + slide_type + b'" Target="slides/slide4.xml"/>')
    assert new[PRESENTATION_RELS].replace(relationship, b"") == old[PRESENTATION_RELS]
    override = _one(rb'<Override PartName="/ppt/slides/slide4.xml"[^>]*/>', new[TYPES])
    assert b"presentationml.slide+xml" in override
    assert new[TYPES].replace(override, b"") == old[TYPES]
    assert b'Target="../slideLayouts/slideLayout2.xml"' in new["ppt/slides/_rels/slide4.xml.rels"]


def test_a_new_slide_is_read_with_its_layout_title_and_placeholders() -> None:
    out = _apply(PLAIN.build(), _add(2, "Fourth <&>"))
    slide = _read(out).slides[3]
    assert (slide.number, slide.layout, slide.notes, slide.hidden) == (
        4,
        "Title and Content",
        None,
        False,
    )
    assert [(s.shape_id, s.name) for s in slide.shapes] == [
        (2, "Title 1"),
        (3, "Content Placeholder 2"),
    ]
    assert _titles(out)[3] == "Fourth <&>"
    assert [p.runs for p in slide.shapes[1].paragraphs] == [()]  # no copied text


def _python_pptx_slide(data: bytes, layout: int, title: str | None) -> bytes:
    from pptx import Presentation

    deck = Presentation(io.BytesIO(data))
    slide = deck.slides.add_slide(deck.slide_layouts[layout - 1])
    if title is not None:
        slide.shapes.title.text = title
    out = io.BytesIO()
    deck.save(out)
    return zipfile.ZipFile(out).read(f"ppt/slides/slide{len(deck.slides)}.xml")


@pytest.mark.parametrize(
    "fixture",
    [
        "python_pptx_minimal.pptx",
        "python_pptx_features.pptx",
        "libreoffice_plain.pptx",
        "libreoffice_combined.pptx",
    ],
)
def test_a_new_slide_is_the_slide_python_pptx_would_make(fixture: str) -> None:
    """Every layout of the deck: the same placeholders, names, ids and ``p:ph`` attributes."""
    data = (FIXTURES / fixture).read_bytes()
    read = _read(data)
    for layout in read.layouts:
        title = "A title" if layout.has_title else None
        out = _apply(data, _add(layout.number, title))
        ours = _parts(out)[f"ppt/slides/slide{_free_slide_number(data)}.xml"]
        theirs = _python_pptx_slide(data, layout.number, title)
        assert _c14n(ours) == _c14n(theirs), layout.name


def _free_slide_number(data: bytes) -> int:
    names = set(_names(data))
    number = 1
    while f"ppt/slides/slide{number}.xml" in names:
        number += 1
    return number


def _c14n(data: bytes) -> bytes:
    return bytes(etree.tostring(etree.fromstring(data, _LOOSE), method="c14n"))


def test_latent_placeholders_stay_on_the_layout() -> None:
    """Date, footer and slide number placeholders are not cloned, as in python-pptx."""
    data = (FIXTURES / "python_pptx_minimal.pptx").read_bytes()
    out = _apply(data, _add(1))
    slide = _parts(out)[f"ppt/slides/slide{_free_slide_number(data)}.xml"]
    assert re.findall(rb'<p:ph type="(\w+)"', slide) == [b"ctrTitle", b"subTitle"]


def test_a_title_on_a_layout_without_one_is_refused_and_none_is_fine() -> None:
    data = PLAIN.build()
    blank = next(lay.number for lay in _read(data).layouts if not lay.has_title)
    assert _refusal(data, _add(blank, "Title")) == ("layout_has_no_title", 1)
    out = _apply(data, _add(blank))
    assert _read(out).slides[3].shapes == ()


def test_a_layout_past_the_deck_is_out_of_range() -> None:
    assert _refusal(PLAIN.build(), _add(12)) == ("out_of_range", 1)


def test_ids_are_fresh_and_unique() -> None:
    data = PLAIN.build()
    out = _apply(data, _add(1, "a"), _add(2, "b"))
    presentation = _parts(out)[PRESENTATION]
    ids = [int(i) for i in re.findall(rb'<p:sldId id="(\d+)"', presentation)]
    assert ids == [256, 257, 258, 259, 260]
    rel_ids = re.findall(rb'r:id="(rId\d+)"', presentation)
    rels = _parts(out)[PRESENTATION_RELS]
    assert len(set(rel_ids)) == len(rel_ids)
    assert all(rels.count(b'Id="' + r + b'"') == 1 for r in rel_ids)
    assert _titles(out)[3:] == ["a", "b"]


def test_a_slide_id_past_the_largest_allowed_takes_the_lowest_free_one() -> None:
    data = _replaced(PLAIN.build(), PRESENTATION, b'<p:sldId id="258"', b'<p:sldId id="2147483647"')
    presentation = _parts(_apply(data, _add(2)))[PRESENTATION]
    assert b'<p:sldId id="258" r:id=' in presentation  # 256 and 257 are taken


def _replaced(data: bytes, part: str, old: bytes, new: bytes) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source.namelist():
            body = source.read(name)
            if name == part:
                assert body.count(old) == 1, old
                body = body.replace(old, new)
            archive.writestr(name, body)
    return out.getvalue()


def test_a_deck_with_no_slides_takes_one() -> None:
    empty = Deck([]).build()
    assert b"<p:sldIdLst></p:sldIdLst>" in _parts(empty)[PRESENTATION]
    out = _apply(empty, _add(1, "First"))
    assert _titles(out) == ["First"]
    without = _replaced(empty, PRESENTATION, b"<p:sldIdLst></p:sldIdLst>", b"")
    out = _apply(without, _add(1, "First"))
    presentation = _parts(out)[PRESENTATION]
    assert re.search(rb"</p:sldMasterIdLst><p:sldIdLst><p:sldId id=\"256\"", presentation)
    assert _titles(out) == ["First"]


def test_another_relationships_prefix_is_used_as_the_file_binds_it() -> None:
    data = PLAIN.build()
    for old, new in ((b"xmlns:r=", b"xmlns:rel="), (b" r:id=", b" rel:id=")):
        presentation = _parts(data)[PRESENTATION]
        data = _replaced(data, PRESENTATION, presentation, presentation.replace(old, new))
    out = _apply(data, _add(2, "x"))
    assert b'<p:sldId id="259" rel:id="' in _parts(out)[PRESENTATION]
    assert _titles(out)[3] == "x"


def test_a_new_slide_can_be_edited_in_the_same_edit() -> None:
    out = _apply(PLAIN.build(), _add(2, "draft"), _run_op(4, 2, "final"))
    assert _titles(out)[3] == "final"


def test_an_add_to_a_deck_with_sections_joins_the_last_section() -> None:
    data = (FIXTURES / "handmade_sections.pptx").read_bytes()
    out = _apply(data, _add(2, "Appendix"))
    old, new = _parts(data)[PRESENTATION], _parts(out)[PRESENTATION]
    entry = _one(rb'<p:sldId id="267" r:id="rId\d+"/>', new)
    section_entry = b'<p14:sldId id="267"/>'
    assert new.count(section_entry) == 1
    last = new[new.rindex(b"<p14:section ") :]
    assert section_entry in last
    assert new.replace(entry, b"").replace(section_entry, b"") == old
    assert _titles(out)[-1] == "Appendix"


# ----- move_slide ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slide", "to", "order"),
    [
        (1, 3, ["two", "three", "one"]),
        (3, 1, ["three", "one", "two"]),
        (1, 2, ["two", "one", "three"]),
        (2, 3, ["one", "three", "two"]),
    ],
)
def test_a_move_changes_only_the_order_of_p_sldid(slide: int, to: int, order: list[str]) -> None:
    data = PLAIN.build()
    out = _apply(data, _move(slide, to))
    old, new = _parts(data), _parts(out)
    assert _names(out) == _names(data)
    assert {n for n in old if old[n] != new[n]} == {PRESENTATION}
    assert _titles(out) == order
    before = re.findall(rb"<p:sldId [^>]*/>", old[PRESENTATION])
    after = re.findall(rb"<p:sldId [^>]*/>", new[PRESENTATION])
    assert sorted(before) == sorted(after)
    assert new[PRESENTATION].replace(b"".join(after), b"") == old[PRESENTATION].replace(
        b"".join(before), b""
    )


def test_a_move_to_the_same_place_changes_nothing() -> None:
    data = PLAIN.build()
    result = PPTX.apply(data, edit("pptx", _move(2, 2)))
    assert (result.changed, result.data) == (False, data)


@pytest.mark.parametrize("op", [_move(4, 1), _move(1, 4)])
def test_a_move_past_the_deck_is_out_of_range(op: dict[str, Any]) -> None:
    assert _refusal(PLAIN.build(), op) == ("out_of_range", 1)


def test_a_deck_with_sections_is_never_reordered() -> None:
    data = (FIXTURES / "handmade_sections.pptx").read_bytes()
    assert _refusal(data, _move(1, 2)) == ("deck_has_sections", 1)
    tail = (
        f'<p:extLst><p:ext uri="{{521415D9-36F7-43E2-AB2F-B90AF26B5E84}}"><p14:sectionLst '
        f'xmlns:p14="{P14}"><p14:section name="S" id="{{1B1E5F2A-0000-4000-8000-000000000001}}">'
        '<p14:sldIdLst><p14:sldId id="256"/></p14:sldIdLst></p14:section></p14:sectionLst>'
        "</p:ext></p:extLst>"
    )
    hand_built = Deck([sp(2, "T", para("a")), sp(2, "T", para("b"))], presentation_tail=tail)
    assert _refusal(hand_built.build(), _move(2, 1)) == ("deck_has_sections", 1)


def test_hidden_slides_and_custom_shows_still_resolve_after_a_move() -> None:
    data = (FIXTURES / "libreoffice_custom_show.pptx").read_bytes()
    hidden = (FIXTURES / "libreoffice_hidden.pptx").read_bytes()
    for deck in (data, hidden):
        before = _read(deck)
        out = _apply(deck, _move(2, 1))
        after = _read(out)
        assert [s.hidden for s in after.slides] == [s.hidden for s in reversed(before.slides)]
        assert [s.shapes for s in after.slides] == [s.shapes for s in reversed(before.slides)]
    out = _parts(_apply(data, _move(2, 1)))
    show = _one(rb"<p:custShowLst>.*</p:custShowLst>", out[PRESENTATION])
    assert show == _one(rb"<p:custShowLst>.*</p:custShowLst>", _parts(data)[PRESENTATION])
    for rel_id in re.findall(rb'<p:sld r:id="(rId\d+)"/>', show):
        target = _one(rb'<Relationship Id="' + rel_id + rb'"[^>]*/>', out[PRESENTATION_RELS])
        assert b'Target="slides/slide2.xml"' in target  # the custom show's slide, still
    second_title = "Second slide"
    shown = _read(_apply(data, _move(2, 1))).slides[0].shapes[0].paragraphs[0].runs[0].text
    assert shown == second_title


def test_operations_apply_in_order() -> None:
    out = _apply(PLAIN.build(), _add(2, "new"), _move(4, 1), _run_op(1, 2, "first"), _move(2, 4))
    assert _titles(out) == ["first", "two", "three", "one"]


# ----- a fuzz of adds, moves and edits against a model ------------------------------------


def test_random_adds_moves_and_edits_match_a_model() -> None:
    rng = random.Random(7)
    for _ in range(200):
        model = [f"s{n}" for n in range(rng.randint(1, 4))]
        data = Deck([sp(2, "T", para(t)) for t in model]).build()
        ops: list[dict[str, Any]] = []
        for _ in range(rng.randint(1, 6)):
            kind = rng.choice(["add", "move", "edit"])
            if kind == "add":
                title = rng.choice(["new", "x y", "<&>", " pad "])
                ops.append(_add(rng.choice([1, 2, 3, 6]), title))
                model.append(title)
            elif kind == "move":
                slide, to = rng.randint(1, len(model)), rng.randint(1, len(model))
                ops.append(_move(slide, to))
                model.insert(to - 1, model.pop(slide - 1))
            else:
                slide = rng.randint(1, len(model))
                text = rng.choice(["edited", "t\tb", "é"])
                ops.append(_run_op(slide, 2, text))
                model[slide - 1] = text
        out = _apply(data, *ops)
        assert _titles(out) == model, ops
        presentation = _parts(out)[PRESENTATION]
        ids = re.findall(rb'<p:sldId id="(\d+)"', presentation)
        assert len(set(ids)) == len(ids) == len(model)
        assert all(int(i) >= 256 for i in ids)
