"""The docx engine's structural edits (FV0 T5b): new paragraphs, table cells and rows.

Every other part keeps its bytes; the main part is C14N-equal to the original once the new
paragraph or row is taken out again (or, for a cell, outside the edited cell).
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
from persona.files.reads import DocxRead
from persona.files.windows import ParagraphWindow

from ._docx import Docx, W, paragraph
from ._helpers import edit

DOCX = engine_for("docx")
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "docx"
DOCUMENT = "word/document.xml"
_PLAIN = etree.XMLParser(resolve_entities=False, no_network=True)


def q(name: str) -> str:
    return f"{{{W}}}{name}"


def _insert(p: int, text: str) -> dict[str, Any]:
    return {"op": "insert_paragraph_after", "paragraph": p, "text": text}


def _cell(t: int, r: int, c: int, text: str) -> dict[str, Any]:
    return {"op": "set_table_cell", "table": t, "row": r, "column": c, "text": text}


def _row(t: int, *cells: str) -> dict[str, Any]:
    return {"op": "add_table_row", "table": t, "cells": list(cells)}


def _apply(data: bytes, *ops: dict[str, Any]) -> bytes:
    return bytes(DOCX.apply(data, edit("docx", *ops)).data)


def _refusal(data: bytes, *ops: dict[str, Any]) -> tuple[str, int | None]:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        DOCX.apply(data, edit("docx", *ops))
    return caught.value.reason, caught.value.operation_number


def _read(data: bytes) -> DocxRead:
    read = DOCX.inspect(data, ParagraphWindow(count=1000))
    assert isinstance(read, DocxRead)
    return read


def _texts(data: bytes) -> list[str]:
    return ["".join(r.text for r in p.runs) for p in _read(data).paragraphs]


def _parts(data: bytes) -> dict[str, bytes]:
    archive = zipfile.ZipFile(io.BytesIO(data))
    return {i.filename: archive.read(i.filename) for i in archive.infolist()}


def _root(data: bytes) -> Any:  # noqa: ANN401
    return etree.fromstring(_parts(data)[DOCUMENT], _PLAIN)


def _xml(element: Any) -> bytes:  # noqa: ANN401
    """``element`` serialized, without the namespace declarations it inherits."""
    return re.sub(rb' xmlns:\w+="[^"]*"', b"", etree.tostring(element))


def _c14n(element: Any) -> bytes:  # noqa: ANN401
    return bytes(etree.tostring(element, method="c14n"))


def _only_document_changed(before: bytes, after: bytes) -> None:
    old, new = _parts(before), _parts(after)
    assert [
        (i.filename, i.compress_type) for i in zipfile.ZipFile(io.BytesIO(after)).infolist()
    ] == [(i.filename, i.compress_type) for i in zipfile.ZipFile(io.BytesIO(before)).infolist()]
    assert {n for n in new if old[n] != new[n]} == {DOCUMENT}


def _without(data: bytes, xpath: str) -> bytes:
    """The main part's C14N with the elements ``xpath`` selects removed."""
    root = _root(data)
    for element in root.xpath(xpath, namespaces={"w": W}):
        element.getparent().remove(element)
    return _c14n(root)


# ----- insert_paragraph_after ------------------------------------------------------------

LIST_ITEM = (
    '<w:p><w:pPr><w:pStyle w:val="ListParagraph"/><w:numPr><w:ilvl w:val="0"/>'
    '<w:numId w:val="3"/></w:numPr><w:rPr><w:i/></w:rPr></w:pPr>'
    "<w:r><w:rPr><w:b/></w:rPr><w:t>item</w:t></w:r></w:p>"
)


def test_a_new_paragraph_takes_the_style_numbering_and_last_runs_formatting() -> None:
    data = Docx(paragraph("intro") + LIST_ITEM + paragraph("outro")).build()
    out = _apply(data, _insert(2, "next item"))
    _only_document_changed(data, out)
    new = _root(out).find(q("body"))[2]
    assert _xml(new) == (
        b'<w:p><w:pPr><w:pStyle w:val="ListParagraph"/><w:numPr>'
        b'<w:ilvl w:val="0"/><w:numId w:val="3"/></w:numPr><w:rPr><w:i/></w:rPr></w:pPr>'
        b"<w:r><w:rPr><w:b/></w:rPr><w:t>next item</w:t></w:r></w:p>"
    )
    assert _texts(out) == ["intro", "item", "next item", "outro"]
    assert _read(out).paragraphs[2].style == "ListParagraph"
    assert _without(out, "/*/w:body/w:p[3]") == _c14n(_root(data))  # nothing else moved


def test_a_new_paragraph_never_takes_a_section_break() -> None:
    sectioned = (
        '<w:p><w:pPr><w:jc w:val="center"/><w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        "</w:sectPr></w:pPr><w:r><w:t>end of section 1</w:t></w:r></w:p>"
    )
    data = Docx(sectioned + paragraph("section 2")).build()
    out = _apply(data, _insert(1, "first of section 2"))
    body = _root(out).find(q("body"))
    assert len(body.findall(f".//{q('sectPr')}")) == 2  # the paragraph's and the body's
    assert _xml(body[1].find(q("pPr"))) == (b'<w:pPr><w:jc w:val="center"/></w:pPr>')
    assert body[0].find(f"{q('pPr')}/{q('sectPr')}") is not None  # the original kept


@pytest.mark.parametrize(
    "last",
    [
        '<w:hyperlink r:id="rIdH"><w:r><w:rPr><w:rStyle w:val="Hyperlink"/></w:rPr>'
        "<w:t>link</w:t></w:r></w:hyperlink>",
        '<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr>'
        '<w:footnoteReference w:id="1"/></w:r>',
        '<w:fldSimple w:instr=" PAGE "><w:r><w:rPr><w:u w:val="single"/></w:rPr>'
        "<w:t>3</w:t></w:r></w:fldSimple>",
    ],
)
def test_new_text_never_takes_a_links_a_notes_or_a_fields_formatting(last: str) -> None:
    data = Docx(paragraph("<w:r><w:rPr><w:b/></w:rPr><w:t>plain</w:t></w:r>", last)).build()
    out = _apply(data, _insert(1, "new"))
    new = _root(out).find(q("body"))[1]
    assert _xml(new.find(q("r"))) == (b"<w:r><w:rPr><w:b/></w:rPr><w:t>new</w:t></w:r>")


def test_with_no_plain_run_new_text_takes_the_paragraph_marks_formatting() -> None:
    data = Docx('<w:p><w:pPr><w:rPr><w:sz w:val="40"/></w:rPr></w:pPr></w:p>').build()
    out = _apply(data, _insert(1, "big"))
    run = _root(out).find(q("body"))[1].find(q("r"))
    assert _xml(run) == (b'<w:r><w:rPr><w:sz w:val="40"/></w:rPr><w:t>big</w:t></w:r>')


@pytest.mark.parametrize(
    ("text", "xml"),
    [
        ("", None),
        (" lead and trail ", b'<w:t xml:space="preserve"> lead and trail </w:t>'),
        ("a\tb", b"<w:t>a</w:t><w:tab/><w:t>b</w:t>"),
        ("<&>\"'", b"<w:t>&lt;&amp;&gt;\"'</w:t>"),
    ],
)
def test_a_new_paragraphs_text_is_kept_exactly(text: str, xml: bytes | None) -> None:
    data = Docx(paragraph("x")).build()
    out = _apply(data, _insert(1, text))
    new = _root(out).find(q("body"))[1]
    if xml is None:
        assert new.find(q("r")) is None
    else:
        assert xml in etree.tostring(new)
    assert _texts(out) == ["x", text]


def test_later_operations_see_the_new_paragraph() -> None:
    data = Docx(paragraph("one") + paragraph("two")).build()
    out = _apply(
        data,
        _insert(1, "new"),
        {"op": "replace_run_text", "paragraph": 2, "run": 1, "text": "edited new"},
        _insert(3, "after two"),
    )
    assert _texts(out) == ["one", "edited new", "two", "after two"]


TOC = (
    paragraph(
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>',
        '<w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" </w:instrText></w:r>',
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>',
        "<w:r><w:t>Heading one</w:t></w:r>",
    )
    + paragraph("Heading two")
    + paragraph('<w:r><w:fldChar w:fldCharType="end"/></w:r>')
    + paragraph("body text")
)


def test_a_paragraph_is_never_inserted_inside_a_field_that_spans_paragraphs() -> None:
    data = Docx(TOC).build()
    assert _refusal(data, _insert(1, "x")) == ("in_field", 1)
    assert _refusal(data, _insert(2, "x")) == ("in_field", 1)
    assert _texts(_apply(data, _insert(3, "after the field")))[3] == "after the field"
    assert _refusal(data, {"op": "replace_run_text", "paragraph": 2, "run": 1, "text": "x"}) == (
        "in_field",
        1,
    )


def test_a_paragraph_past_the_end_is_out_of_range() -> None:
    assert _refusal(Docx(paragraph("x")).build(), _insert(2, "y")) == ("out_of_range", 1)


def test_a_new_paragraph_in_a_real_list_is_the_next_item() -> None:
    data = (FIXTURES / "libreoffice_lists.docx").read_bytes()
    number = _texts(data).index("item 1") + 1
    out = _apply(data, _insert(number, "item 1b"))
    _only_document_changed(data, out)
    assert _texts(out)[number : number + 2] == ["item 1b", "item 2"]
    new = _root(out).find(q("body")).findall(q("p"))[number]
    assert new.find(f"{q('pPr')}/{q('numPr')}/{q('numId')}").get(q("val")) == "1"
    assert _without(out, f"/*/w:body/w:p[{number + 1}]") == _c14n(_root(data))


# ----- set_table_cell --------------------------------------------------------------------


def _table(*rows: str, properties: str = "") -> str:
    return f"<w:tbl><w:tblPr/>{properties}<w:tblGrid/>{''.join(rows)}</w:tbl>"


def _tr(*cells: str, properties: str = "") -> str:
    return f"<w:tr>{properties}{''.join(cells)}</w:tr>"


def _tc(*content: str, properties: str = "") -> str:
    inner = "".join(c if c.startswith("<") else paragraph(c) for c in content) or "<w:p/>"
    return f"<w:tc>{properties}{inner}</w:tc>"


def test_a_cells_first_run_takes_the_text_and_later_runs_are_emptied() -> None:
    cell = _tc(
        paragraph(
            "<w:r><w:rPr><w:b/></w:rPr><w:t>old </w:t></w:r>",
            '<w:hyperlink r:id="rIdH"><w:r><w:t>link</w:t></w:r></w:hyperlink>',
        )
    )
    data = Docx(paragraph("x") + _table(_tr(cell, _tc("b")))).build()
    out = _apply(data, _cell(1, 1, 1, "new"))
    _only_document_changed(data, out)
    assert _read(out).tables[0].rows == (("new", "b"),)
    tc = _root(out).find(f".//{q('tc')}")
    assert _xml(tc.find(q("p"))) == (
        b"<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>new</w:t></w:r>"
        b'<w:hyperlink r:id="rIdH"><w:r/></w:hyperlink></w:p>'
    )


def test_an_empty_cell_gets_a_run_with_its_paragraph_marks_formatting() -> None:
    empty = '<w:tc><w:p><w:pPr><w:jc w:val="right"/><w:rPr><w:i/></w:rPr></w:pPr></w:p></w:tc>'
    data = Docx(_table(_tr(empty))).build()
    out = _apply(data, _cell(1, 1, 1, "7"))
    assert _xml(_root(out).find(f".//{q('r')}")) == (
        b"<w:r><w:rPr><w:i/></w:rPr><w:t>7</w:t></w:r>"
    )
    assert _read(out).tables[0].rows == (("7",),)


@pytest.mark.parametrize(
    "cell",
    [
        _tc("one", "two"),  # two paragraphs
        _tc(_table(_tr(_tc("inner"))), "<w:p/>"),  # a nested table
        _tc(
            "<w:sdt><w:sdtContent>" + paragraph("controlled") + "</w:sdtContent></w:sdt>"
        ),  # a block content control
        _tc("hidden", properties="<w:tcPr><w:vMerge/></w:tcPr>"),
        _tc("hidden", properties='<w:tcPr><w:vMerge w:val="continue"/></w:tcPr>'),
        _tc("hidden", properties="<w:tcPr><w:hMerge/></w:tcPr>"),
    ],
)
def test_a_cell_that_is_not_one_plain_paragraph_is_refused(cell: str) -> None:
    data = Docx(_table(_tr(_tc("a"), cell))).build()
    assert _refusal(data, _cell(1, 1, 2, "x")) == ("unsupported_layout", 1)


def test_the_first_cell_of_a_merge_can_be_set() -> None:
    restart = _tc("top", properties='<w:tcPr><w:vMerge w:val="restart"/></w:tcPr>')
    data = Docx(
        _table(_tr(restart), _tr(_tc("", properties="<w:tcPr><w:vMerge/></w:tcPr>")))
    ).build()
    out = _apply(data, _cell(1, 1, 1, "merged"))
    assert _read(out).tables[0].rows[0] == ("merged",)
    assert _refusal(data, _cell(1, 2, 1, "x")) == ("unsupported_layout", 1)


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        ('<w:fldSimple w:instr=" PAGE "><w:r><w:t>2</w:t></w:r></w:fldSimple>', "in_field"),
        ("<w:r><w:drawing/></w:r>", "unsupported_layout"),
    ],
)
def test_a_cell_whose_runs_hold_a_field_or_more_than_text_is_refused(run: str, reason: str) -> None:
    data = Docx(_table(_tr(_tc(paragraph("page ", run))))).build()
    assert _refusal(data, _cell(1, 1, 1, "x")) == (reason, 1)


@pytest.mark.parametrize("op", [_cell(2, 1, 1, "x"), _cell(1, 3, 1, "x"), _cell(1, 1, 3, "x")])
def test_a_cell_past_the_table_is_out_of_range(op: dict[str, Any]) -> None:
    data = Docx(_table(_tr(_tc("a"), _tc("b")), _tr(_tc("c"), _tc("d")))).build()
    assert _refusal(data, op) == ("out_of_range", 1)


def test_rows_and_cells_in_content_controls_are_counted_by_the_read_and_the_edit() -> None:
    wrapped_row = "<w:sdt><w:sdtPr/><w:sdtContent>" + _tr(_tc("r2")) + "</w:sdtContent></w:sdt>"
    wrapped_cell = '<w:customXml w:element="c">' + _tc("c2") + "</w:customXml>"
    data = Docx(_table(_tr(_tc("r1"), wrapped_cell), wrapped_row)).build()
    assert _read(data).tables[0].rows == (("r1", "c2"), ("r2",))
    out = _apply(data, _cell(1, 1, 2, "C2"), _cell(1, 2, 1, "R2"))
    assert _read(out).tables[0].rows == (("r1", "C2"), ("R2",))


def test_a_real_table_cell_is_set_and_nothing_else_changes() -> None:
    data = (FIXTURES / "libreoffice_table.docx").read_bytes()
    before = _read(data).tables[0].rows
    out = _apply(data, _cell(1, 2, 2, "changed"))
    _only_document_changed(data, out)
    after = _read(out).tables[0].rows
    assert after[1][1] == "changed"
    assert [list(r) for r in after] == [
        ["changed" if (i, j) == (1, 1) else v for j, v in enumerate(r)]
        for i, r in enumerate(before)
    ]
    path = "/*/w:body/w:tbl[1]/w:tr[2]/w:tc[2]/w:p"
    assert _without(out, path) == _without(data, path)


# ----- add_table_row ---------------------------------------------------------------------

HEADER_ROW = _tr(
    '<w:tc><w:tcPr><w:tcW w:w="2000" w:type="dxa"/><w:gridSpan w:val="2"/>'
    '<w:vMerge w:val="restart"/></w:tcPr><w:p w14:paraId="1A2B3C4D" '
    'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" w:rsidR="00AB12CD">'
    '<w:pPr><w:pStyle w:val="TableHeading"/></w:pPr>'
    "<w:r><w:rPr><w:b/></w:rPr><w:t>Name</w:t></w:r></w:p></w:tc>",
    _tc("Amount", properties="<w:tcPr><w:hMerge/></w:tcPr>"),
    properties='<w:trPr><w:cantSplit/><w:tblHeader/><w:trHeight w:val="400"/></w:trPr>',
)


def test_a_new_row_is_shaped_like_the_last_without_merges_or_a_repeating_header() -> None:
    data = Docx(paragraph("x") + _table(HEADER_ROW)).build()
    out = _apply(data, _row(1, "Ada", "12"))
    _only_document_changed(data, out)
    rows = _root(out).findall(f".//{q('tr')}")
    assert len(rows) == 2
    assert _xml(rows[1]) == (
        b'<w:tr><w:trPr><w:cantSplit/><w:trHeight w:val="400"/></w:trPr>'
        b'<w:tc><w:tcPr><w:tcW w:w="2000" w:type="dxa"/><w:gridSpan w:val="2"/></w:tcPr>'
        b'<w:p><w:pPr><w:pStyle w:val="TableHeading"/></w:pPr>'
        b"<w:r><w:rPr><w:b/></w:rPr><w:t>Ada</w:t></w:r></w:p></w:tc>"
        b"<w:tc><w:tcPr/><w:p><w:r><w:t>12</w:t></w:r></w:p></w:tc></w:tr>"
    )
    assert rows[0].find(f"{q('trPr')}/{q('tblHeader')}") is not None  # the header kept
    assert _read(out).tables[0].rows == (("Name", "Amount"), ("Ada", "12"))
    assert _without(out, "//w:tr[2]") == _c14n(_root(data))


def test_fewer_texts_leave_the_rest_empty_and_more_are_out_of_range() -> None:
    data = Docx(_table(_tr(_tc("a"), _tc("b"), _tc("c")))).build()
    out = _apply(data, _row(1, "1"))
    assert _read(out).tables[0].rows[1] == ("1", "", "")
    assert _refusal(data, _row(1, "1", "2", "3", "4")) == ("out_of_range", 1)
    assert _refusal(data, _row(2, "1")) == ("out_of_range", 1)


def test_a_new_row_after_a_wrapped_row_follows_the_wrapper() -> None:
    wrapped = "<w:sdt><w:sdtPr/><w:sdtContent>" + _tr(_tc("in control")) + "</w:sdtContent></w:sdt>"
    data = Docx(_table(_tr(_tc("first")), wrapped)).build()
    out = _apply(data, _row(1, "new"))
    table = _root(out).find(f"{q('body')}/{q('tbl')}")
    assert table[-1].tag == q("tr")
    assert table[-2].tag == q("sdt")
    assert _read(out).tables[0].rows == (("first",), ("in control",), ("new",))


def test_a_new_row_holds_one_paragraph_even_under_a_nested_table() -> None:
    data = Docx(_table(_tr(_tc(_table(_tr(_tc("inner"))), "outer")))).build()
    out = _apply(data, _row(1, "added"))
    new = _root(out).find(f"{q('body')}/{q('tbl')}").findall(q("tr"))[-1]
    cell = new.find(q("tc"))
    assert [c.tag for c in cell] == [q("p")]
    assert _read(out).tables[0].rows == (("outer",), ("added",))  # a cell's own paragraphs


def test_rows_added_in_one_edit_follow_one_another() -> None:
    data = Docx(_table(_tr(_tc("a")))).build()
    out = _apply(data, _row(1, "b"), _row(1, "c"), _cell(1, 2, 1, "B"))
    assert _read(out).tables[0].rows == (("a",), ("B",), ("c",))


def test_a_real_table_gets_a_row_and_nothing_else_changes() -> None:
    for fixture in ("libreoffice_table.docx", "python_docx_features.docx"):
        data = (FIXTURES / fixture).read_bytes()
        before = _read(data).tables[0].rows
        width = len(before[-1])
        out = _apply(data, _row(1, *[f"n{i}" for i in range(width)]))
        _only_document_changed(data, out)
        assert _read(out).tables[0].rows == (*before, tuple(f"n{i}" for i in range(width)))
        assert _without(out, "/*/w:body/w:tbl[1]/w:tr[last()]") == _c14n(_root(data))
        assert not _root(out).xpath(
            "/*/w:body/w:tbl[1]/w:tr[last()]//w:vMerge", namespaces={"w": W}
        )


# ----- a fuzz of paragraphs and tables against a model ------------------------------------


def _random_body(rng: random.Random) -> tuple[str, list[str], list[list[list[str]]]]:
    paragraphs: list[str] = []
    tables: list[list[list[str]]] = []
    xml = []
    for _ in range(rng.randint(1, 4)):
        text = rng.choice(["p", "words here", " sp ", "a\tb"])
        paragraphs.append(text)
        xml.append(paragraph(text, style=rng.choice([None, "Heading1"])))
        if rng.random() < 0.6:
            width = rng.randint(1, 3)
            rows = [
                [rng.choice(["c", "", "two words"]) for _ in range(width)]
                for _ in range(rng.randint(1, 3))
            ]
            tables.append(rows)
            xml.append(_table(*(_tr(*(_tc(v) if v else _tc() for v in row)) for row in rows)))
    return "".join(xml), paragraphs, tables


def test_random_structural_edits_match_a_model() -> None:
    rng = random.Random(5)
    for _ in range(200):
        body, paragraphs, tables = _random_body(rng)
        data = Docx(body).build()
        ops: list[dict[str, Any]] = []
        for _ in range(rng.randint(1, 5)):
            kind = rng.choice(["insert", "cell", "row", "run"])
            text = rng.choice(["new", "", " pad ", "t\tb", "é"])
            if kind == "insert":
                n = rng.randint(1, len(paragraphs))
                ops.append(_insert(n, text))
                paragraphs.insert(n, text)
            elif kind == "run":
                n = rng.randint(1, len(paragraphs))
                if paragraphs[n - 1] == "":
                    continue  # an empty new paragraph has no run
                ops.append(
                    {"op": "replace_run_text", "paragraph": n, "run": 1, "text": text or "x"}
                )
                paragraphs[n - 1] = text or "x"
            elif tables and kind == "cell":
                t = rng.randint(1, len(tables))
                r = rng.randint(1, len(tables[t - 1]))
                c = rng.randint(1, len(tables[t - 1][r - 1]))
                ops.append(_cell(t, r, c, text))
                tables[t - 1][r - 1][c - 1] = text
            elif tables:
                t = rng.randint(1, len(tables))
                width = len(tables[t - 1][-1])
                cells = [rng.choice(["x", "", "y z"]) for _ in range(rng.randint(1, width))]
                ops.append(_row(t, *cells))
                tables[t - 1].append(cells + [""] * (width - len(cells)))
        if not ops:
            continue
        out = _apply(data, *ops)
        assert _texts(out) == paragraphs, ops
        assert [[list(r) for r in t.rows] for t in _read(out).tables] == tables, ops
        old, new = _parts(data), _parts(out)
        assert {n for n in new if old[n] != new[n]} <= {DOCUMENT}
