"""The docx engine (FV0 T5a): reads, run edits, refusals, and what fidelity means here.

Every part but the main document part keeps its bytes. The main part is serialized again,
so it is held to C14N equality outside the edited paragraph (and inside it, outside the
edited run); its XML declaration is kept byte for byte.
"""

from __future__ import annotations

import ast
import copy
import io
import random
import re
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from lxml import etree
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import docxfile, engine_for
from persona.files.engines.docxfile import LIMITS
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_READ_JSON_BYTES, MAX_RENDER_BYTES, MAX_VALUE_CHARS
from persona.files.reads import DocxRead
from persona.files.windows import ParagraphWindow

from ._docx import DECLARATION, STRICT_W, Docx, W, paragraph
from ._helpers import edit, no_ops

if TYPE_CHECKING:
    from collections.abc import Callable

DOCX = engine_for("docx")
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "docx"
DOCUMENT = "word/document.xml"
_PLAIN = etree.XMLParser(resolve_entities=False, no_network=True)


def _run_op(p: int, r: int, text: str) -> dict[str, Any]:
    return {"op": "replace_run_text", "paragraph": p, "run": r, "text": text}


def _find_op(p: int, find: str, replace: str) -> dict[str, Any]:
    return {"op": "replace_text", "paragraph": p, "find": find, "replace": replace}


def _apply(data: bytes, *ops: dict[str, Any]) -> bytes:
    return bytes(DOCX.apply(data, edit("docx", *ops)).data)


def _read(data: bytes, window: ParagraphWindow | None = None) -> DocxRead:
    read = DOCX.inspect(data, window)
    assert isinstance(read, DocxRead)
    return read


def _texts(data: bytes) -> list[list[str]]:
    return [[r.text for r in p.runs] for p in _read(data, ParagraphWindow(count=1000)).paragraphs]


def _parts(data: bytes) -> dict[str, bytes]:
    archive = zipfile.ZipFile(io.BytesIO(data))
    return {i.filename: archive.read(i.filename) for i in archive.infolist()}


def _entries(data: bytes) -> list[tuple[str, int]]:
    return [(i.filename, i.compress_type) for i in zipfile.ZipFile(io.BytesIO(data)).infolist()]


def _c14n(element: Any) -> bytes:  # noqa: ANN401
    return bytes(etree.tostring(element, method="c14n"))


def _body_paragraphs(root: Any) -> tuple[Any, list[Any]]:  # noqa: ANN401
    body = root.find(f"{{{W}}}body")
    return body, [c for c in body if c.tag == f"{{{W}}}p"]


def _assert_only_the_edit_changed(before: bytes, after: bytes, edited: dict[int, set[int]]) -> None:
    """Every other part byte-identical; the main part C14N-equal outside the edited runs.

    ``edited`` maps a paragraph number to the numbers of its edited direct-child runs.
    """
    old, new = _parts(before), _parts(after)
    assert _entries(after) == _entries(before)  # order and compression kept
    assert {n for n in new if old[n] != new[n]} <= {DOCUMENT}
    head = old[DOCUMENT][: old[DOCUMENT].index(b"<w:document")]
    assert new[DOCUMENT].startswith(head)  # the declaration (and any BOM) kept as it was
    a, b = etree.fromstring(old[DOCUMENT], _PLAIN), etree.fromstring(new[DOCUMENT], _PLAIN)
    for root in (a, b):
        _, paragraphs = _body_paragraphs(root)
        for number in sorted(edited, reverse=True):
            target = paragraphs[number - 1]
            runs = [c for c in target if c.tag == f"{{{W}}}r"]
            for run_number in edited[number]:
                runs[run_number - 1].getparent().replace(
                    runs[run_number - 1], etree.Element("edited")
                )
    assert _c14n(a) == _c14n(b)


# ----- the parser is the only door --------------------------------------------------------


def test_the_engine_never_uses_python_docx_document_or_save_or_the_paragraph_setter() -> None:
    """python-docx's ``Document`` would parse with ``remove_blank_text`` and its save would
    rewrite every part; ``paragraph.text =`` drops run formatting and comment anchors."""
    tree = ast.parse(Path(docxfile.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("Document", "save", "api"), ast.unparse(node)
        if isinstance(node, ast.Name):
            assert node.id != "Document", ast.unparse(node)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == "text":
                    # a run's text (the run setter), or one w:t's (replace_text, B-1)
                    held = ast.unparse(target.value)
                    assert "run" in held or held == "t_node", ast.unparse(target)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("docx"):
            assert node.module == "docx.oxml.parser", node.module
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    parsers = [c for c in calls if ast.unparse(c.func).endswith("XMLParser")]
    assert len(parsers) == 1  # one parser, built in one place


def test_the_parser_keeps_blank_text_and_refuses_entities_and_networks() -> None:
    hardened = docxfile.parser()
    root = etree.fromstring(b"<a>\n  <b/>\n</a>", hardened)
    assert root.text == "\n  "


def test_a_doctype_is_refused_before_parsing() -> None:
    data = Docx(
        paragraph("x"), declaration='<?xml version="1.0"?><!DOCTYPE d [<!ENTITY e "x">]>'
    ).build()
    with pytest.raises(CorruptDocumentError) as caught:
        DOCX.inspect(data, None)
    assert caught.value.context["reason"] == "xml_doctype"


def test_nesting_past_the_parsers_limit_is_corrupt_not_a_raw_error() -> None:
    deep = "<w:sdt><w:sdtContent>" * 300 + paragraph("x") + "</w:sdtContent></w:sdt>" * 300
    data = Docx(deep).build()
    for call in (
        lambda: DOCX.inspect(data, None),
        lambda: DOCX.apply(data, edit("docx", _run_op(1, 1, "y"))),
    ):
        with pytest.raises(CorruptDocumentError) as caught:
            call()
        assert caught.value.context["reason"] == "malformed_xml"


# ----- fidelity -------------------------------------------------------------------------


def test_a_run_edit_changes_only_that_run_and_keeps_the_declaration() -> None:
    data = Docx(paragraph("Hello ", "world", style="Heading1") + paragraph("next")).build()
    out = _apply(data, _run_op(1, 2, "there"))
    _assert_only_the_edit_changed(data, out, {1: {2}})
    assert _texts(out)[:2] == [["Hello ", "there"], ["next"]]
    assert _parts(out)[DOCUMENT].startswith(DECLARATION.encode())


def test_a_byte_order_mark_and_the_declaration_are_kept() -> None:
    declaration = "\ufeff" + DECLARATION
    data = Docx(paragraph("x"), declaration=declaration).build()
    out = _parts(_apply(data, _run_op(1, 1, "y")))[DOCUMENT]
    assert out.startswith(declaration.encode())
    assert b"<w:t>y</w:t>" in out


def test_a_byte_order_mark_without_a_declaration_is_kept() -> None:
    data = Docx(paragraph("x"), declaration="\ufeff").build()
    out = _parts(_apply(data, _run_op(1, 1, "y")))[DOCUMENT]
    assert out.startswith(b"\xef\xbb\xbf<w:document")


@pytest.mark.parametrize(
    ("text", "xml"),
    [
        ("plain", b"<w:t>plain</w:t>"),
        (" lead", b'<w:t xml:space="preserve"> lead</w:t>'),
        ("trail ", b'<w:t xml:space="preserve">trail </w:t>'),
        ("a\tb", b"<w:t>a</w:t><w:tab/><w:t>b</w:t>"),
        ("", b""),
    ],
)
def test_new_text_keeps_spaces_and_tabs_as_word_needs_them(text: str, xml: bytes) -> None:
    data = Docx(
        paragraph('<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve"> old </w:t></w:r>')
    ).build()
    out = _parts(_apply(data, _run_op(1, 1, text)))[DOCUMENT]
    assert b"<w:r><w:rPr><w:b/></w:rPr>" + xml + b"</w:r>" in out  # formatting kept
    assert _texts(_apply(data, _run_op(1, 1, text)))[0] == [text]


def test_a_line_break_never_reaches_a_run() -> None:
    with pytest.raises(Exception, match="line break"):
        edit("docx", _run_op(1, 1, "two\nlines"))


@pytest.mark.parametrize(
    "fixture",
    [
        "libreoffice_plain.docx",
        "libreoffice_combined.docx",
        "libreoffice_lists.docx",
        "libreoffice_table.docx",
        "libreoffice_embedded.docx",
        "libreoffice_equation.docx",
        "libreoffice_textbox.docx",
        "libreoffice_headers.docx",
        "python_docx_features.docx",
        "handmade_custom_xml.docx",
    ],
)
def test_an_edit_of_a_real_file_changes_only_the_edited_run(fixture: str) -> None:
    data = (FIXTURES / fixture).read_bytes()
    root = etree.fromstring(_parts(data)[DOCUMENT], _PLAIN)
    _, paragraphs = _body_paragraphs(root)
    number, run_number = next(
        (n, k)
        for n, p in enumerate(paragraphs, start=1)
        for k, r in enumerate([c for c in p if c.tag == f"{{{W}}}r"], start=1)
        if "".join(t.text or "" for t in r.iter(f"{{{W}}}t")).strip()
        and all(c.tag in (f"{{{W}}}rPr", f"{{{W}}}t") for c in r)
    )
    # the engine's numbering counts runs in reading order; map the direct child to it
    engine_number = _read(data).paragraphs[number - 1].runs
    target = next(
        r.number
        for r in engine_number
        if r.text
        == "".join(
            t.text or ""
            for t in [c for c in paragraphs[number - 1] if c.tag == f"{{{W}}}r"][
                run_number - 1
            ].iter(f"{{{W}}}t")
        )
    )
    out = _apply(data, _run_op(number, target, "  edited  "))
    _assert_only_the_edit_changed(data, out, {number: {run_number}})


# ----- one numbering ----------------------------------------------------------------------


HYPERLINKED = paragraph(
    "Before ",
    '<w:hyperlink r:id="rIdH"><w:r><w:t>link text</w:t></w:r></w:hyperlink>',
    "<w:sdt><w:sdtPr/><w:sdtContent><w:r><w:t>in a control</w:t></w:r></w:sdtContent></w:sdt>",
    " after",
)


def test_a_reads_run_number_edits_the_same_run_through_hyperlinks_and_controls() -> None:
    data = Docx(HYPERLINKED).build()
    assert _texts(data)[0] == ["Before ", "link text", "in a control", " after"]
    out = _apply(data, _run_op(1, 2, "new link"), _run_op(1, 3, "new control"))
    assert _texts(out)[0] == ["Before ", "new link", "new control", " after"]
    xml = _parts(out)[DOCUMENT]
    assert b'<w:hyperlink r:id="rIdH"><w:r><w:t>new link</w:t></w:r></w:hyperlink>' in xml
    assert b"<w:sdtContent><w:r><w:t>new control</w:t></w:r></w:sdtContent>" in xml


def test_deleted_runs_and_containers_of_other_namespaces_are_not_counted() -> None:
    data = Docx(
        paragraph(
            "kept",
            '<w:del w:id="1" w:author="A"><w:r><w:delText>gone</w:delText></w:r></w:del>',
            '<x:hyperlink xmlns:x="urn:other"><w:r><w:t>foreign</w:t></w:r></x:hyperlink>',
            " end",
        )
    ).build()
    assert _texts(data)[0] == ["kept", " end"]


def test_real_hyperlinks_and_content_controls_are_counted_and_edited() -> None:
    for fixture, words in (
        ("libreoffice_hyperlinks.docx", "more words"),
        ("libreoffice_content_control.docx", "more words"),
    ):
        data = (FIXTURES / fixture).read_bytes()
        runs = _read(data).paragraphs[0].runs
        number = next(r.number for r in runs if r.text == words)
        out = _apply(data, _run_op(1, number, "changed"))
        assert [r.text for r in _read(out).paragraphs[0].runs][number - 1] == "changed"


# ----- replace_text -----------------------------------------------------------------------


def test_replace_text_replaces_every_match_inside_one_run() -> None:
    data = Docx(paragraph("a cat and a cat", " and a dog")).build()
    out = _apply(data, _find_op(1, "cat", "bird"))
    assert _texts(out)[0] == ["a bird and a bird", " and a dog"]


@pytest.mark.parametrize(
    ("find", "reason"),
    [
        ("cat and", "match_spans_runs"),  # "cat" ends run 1, " and" starts run 2
        ("horse", "out_of_range"),
    ],
)
def test_replace_text_refuses_what_it_cannot_do_in_one_run(find: str, reason: str) -> None:
    data = Docx(paragraph("a cat", " and a dog")).build()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        DOCX.apply(data, edit("docx", _find_op(1, find, "x")))
    assert caught.value.reason == reason


# ----- fields, and runs that hold more than text ------------------------------------------

FIELD = paragraph(
    "Page ",
    '<w:r><w:fldChar w:fldCharType="begin"/></w:r>',
    '<w:r><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>',
    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>',
    "<w:r><w:t>7</w:t></w:r>",
    '<w:r><w:fldChar w:fldCharType="end"/></w:r>',
    " of ",
    '<w:fldSimple w:instr=" NUMPAGES "><w:r><w:t>9</w:t></w:r></w:fldSimple>',
)


@pytest.mark.parametrize("run", [2, 3, 4, 5, 6, 8])
def test_every_run_of_a_field_is_refused(run: int) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        DOCX.apply(Docx(FIELD).build(), edit("docx", _run_op(1, run, "x")))
    assert caught.value.reason == "in_field"


def test_the_runs_around_a_field_can_be_edited() -> None:
    out = _apply(Docx(FIELD).build(), _run_op(1, 1, "Sheet "), _run_op(1, 7, " out of "))
    assert _texts(out)[0][0] == "Sheet "
    assert _texts(out)[0][6] == " out of "


def test_a_real_field_result_is_refused() -> None:
    data = (FIXTURES / "libreoffice_fields.docx").read_bytes()
    root = etree.fromstring(_parts(data)[DOCUMENT], _PLAIN)
    _, paragraphs = _body_paragraphs(root)
    number = next(
        n for n, p in enumerate(paragraphs, start=1) if p.find(f".//{{{W}}}fldChar") is not None
    )
    runs = _read(data).paragraphs[number - 1].runs
    reasons = []
    for run in runs:
        try:
            DOCX.apply(data, edit("docx", _run_op(number, run.number, "x")))
            reasons.append(None)
        except UnsupportedFileOperationError as caught:
            reasons.append(caught.reason)
    assert set(reasons) <= {None, "in_field"}
    assert reasons.count("in_field") >= 4  # a field's begin, code, separate, result and end


@pytest.mark.parametrize(
    "run_xml",
    [
        '<w:r><w:footnoteReference w:id="1"/></w:r>',
        '<w:r><w:commentReference w:id="0"/></w:r>',
        '<w:r><w:br w:type="page"/></w:r>',
        "<w:r><w:drawing/></w:r>",
        '<w:r><w:t>text</w:t><w:sym w:font="Wingdings" w:char="F04A"/></w:r>',
    ],
)
def test_a_run_that_holds_more_than_text_is_refused(run_xml: str) -> None:
    data = Docx(paragraph("a", run_xml)).build()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        DOCX.apply(data, edit("docx", _run_op(1, 2, "x")))
    assert caught.value.reason == "unsupported_layout"


@pytest.mark.parametrize(
    ("body", "find", "reason"),
    [
        (FIELD, "7", "in_field"),
        (FIELD, "9", "in_field"),
        (paragraph("a", "<w:r><w:t>pic</w:t><w:drawing/></w:r>"), "pic", "unsupported_layout"),
    ],
)
def test_replace_text_refuses_a_field_and_a_run_that_holds_more_than_text(
    body: str, find: str, reason: str
) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        DOCX.apply(Docx(body).build(), edit("docx", _find_op(1, find, "x")))
    assert caught.value.reason == reason


# ----- comments and bookmarks stay where they are -----------------------------------------


def test_an_edited_run_inside_a_comment_and_a_bookmark_keeps_both_anchored() -> None:
    body = paragraph(
        "Before ",
        '<w:bookmarkStart w:id="5" w:name="mark"/><w:commentRangeStart w:id="0"/>',
        "commented",
        '<w:commentRangeEnd w:id="0"/><w:bookmarkEnd w:id="5"/>',
        '<w:r><w:commentReference w:id="0"/></w:r>',
    )
    comments = (
        '<w:comment w:id="0" w:author="Ada"><w:p><w:r><w:t>check this</w:t></w:r></w:p></w:comment>'
    )
    data = Docx(body, comments=comments).build()
    out = _apply(data, _run_op(1, 2, "reviewed"))
    assert re.search(
        rb'<w:bookmarkStart w:id="5" w:name="mark"/><w:commentRangeStart w:id="0"/>'
        rb"<w:r><w:t>reviewed</w:t></w:r>"
        rb'<w:commentRangeEnd w:id="0"/><w:bookmarkEnd w:id="5"/>',
        _parts(out)[DOCUMENT],
    )
    assert [(c.comment_id, c.paragraph, c.author, c.text) for c in _read(out).comments] == [
        (0, 1, "Ada", "check this")
    ]
    _assert_only_the_edit_changed(data, out, {1: {2}})


def test_a_comment_across_paragraphs_is_anchored_where_it_starts() -> None:
    body = paragraph('<w:commentRangeStart w:id="3"/>', "first") + paragraph(
        "second", '<w:commentRangeEnd w:id="3"/>', '<w:r><w:commentReference w:id="3"/></w:r>'
    )
    comments = '<w:comment w:id="3"><w:p><w:r><w:t>both</w:t></w:r></w:p></w:comment>'
    read = _read(Docx(body, comments=comments).build())
    assert [(c.comment_id, c.paragraph) for c in read.comments] == [(3, 1)]


def test_a_real_commented_run_keeps_its_comment() -> None:
    data = (FIXTURES / "libreoffice_comments.docx").read_bytes()
    runs = _read(data).paragraphs[0].runs
    number = next(r.number for r in runs if r.text == "bold")
    out = _apply(data, _run_op(1, number, "strong"))
    assert [(c.comment_id, c.paragraph) for c in _read(out).comments] == [(0, 1)]
    xml = _parts(out)[DOCUMENT]
    assert xml.index(b"commentRangeStart") < xml.index(b">strong<") < xml.index(b"commentRangeEnd")


# ----- refusals for the whole document ----------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("handmade_macros.docm", "has_macros"),
        ("handmade_signed.docx", "signed"),
        ("handmade_signed_parts_only.docx", "signed"),  # no origin relationship
        ("handmade_signed_origin_only.docx", "signed"),  # no _xmlsignatures parts
        ("libreoffice_tracked.docx", "tracked_changes"),
        ("handmade_track_revisions.docx", "tracked_changes"),
        ("handmade_protection.docx", "document_protected"),
    ],
)
def test_a_document_that_must_not_change_is_read_but_never_edited(
    fixture: str, reason: str
) -> None:
    data = (FIXTURES / fixture).read_bytes()
    read = _read(data)
    assert (read.editable, read.not_editable_reason) == (False, reason)
    assert read.paragraphs
    with pytest.raises(FileEditWouldDamageError) as caught:
        DOCX.apply(data, edit("docx", _run_op(1, 1, "x")))
    assert caught.value.reason == reason


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        (
            Docx(paragraph("x", '<w:ins w:id="1" w:author="A"><w:r><w:t>y</w:t></w:r></w:ins>')),
            "tracked_changes",
        ),
        (
            Docx(
                paragraph("x"), main_type="application/vnd.ms-word.document.macroEnabled.main+xml"
            ),
            "has_macros",
        ),
        (Docx(paragraph("x"), parts={"word/vbaProject.bin": (None, b"\0" * 8)}), "has_macros"),
    ],
)
def test_one_sign_alone_is_enough_to_refuse_the_document(document: Docx, reason: str) -> None:
    data = document.build()
    assert _read(data).not_editable_reason == reason
    with pytest.raises(FileEditWouldDamageError) as caught:
        DOCX.apply(data, edit("docx", _run_op(1, 1, "z")))
    assert caught.value.reason == reason


def test_tracked_changes_are_reported() -> None:
    assert _read((FIXTURES / "libreoffice_tracked.docx").read_bytes()).has_tracked_changes
    assert not _read((FIXTURES / "libreoffice_plain.docx").read_bytes()).has_tracked_changes


@pytest.mark.parametrize(
    ("settings", "editable"),
    [
        ('<w:documentProtection w:edit="readOnly" w:enforcement="1"/>', False),
        ('<w:documentProtection w:edit="comments" w:enforcement="true"/>', False),
        ('<w:documentProtection w:edit="readOnly" w:enforcement="0"/>', True),
        ('<w:documentProtection w:edit="none" w:enforcement="1"/>', True),
        ('<w:trackRevisions w:val="false"/>', True),
        (  # a password to modify (Word's "Restrict editing" password on save)
            '<w:writeProtection w:cryptProviderType="rsaAES" w:cryptAlgorithmClass="hash" '
            'w:cryptAlgorithmType="typeAny" w:cryptAlgorithmSid="14" w:cryptSpinCount="100000" '
            'w:hash="AAAA" w:salt="AAAA"/>',
            False,
        ),
        ('<w:writeProtection w:algorithmName="SHA-512" w:hashValue="AA" w:saltValue="AA"/>', False),
        ('<w:writeProtection w:recommended="1"/>', True),  # only a suggestion
        ("<w:trackRevisions/>", False),
    ],
)
def test_protection_and_revision_tracking_follow_their_settings(
    settings: str, editable: bool
) -> None:
    assert _read(Docx(paragraph("x"), settings=settings).build()).editable is editable


def test_a_password_protected_document_is_encrypted() -> None:
    data = (FIXTURES / "libreoffice_password.docx").read_bytes()
    with pytest.raises(FileEditWouldDamageError) as caught:
        DOCX.inspect(data, None)
    assert caught.value.reason == "encrypted"


def test_strict_open_xml_is_read_but_not_edited() -> None:
    data = Docx(paragraph("strict text"), namespace=STRICT_W).build()
    read = _read(data)
    assert (read.editable, read.not_editable_reason) == (False, "strict_ooxml")
    assert [r.text for r in read.paragraphs[0].runs] == ["strict text"]


def test_a_position_past_the_document_is_out_of_range() -> None:
    data = Docx(paragraph("one", "two")).build()
    for op in (_run_op(2, 1, "x"), _run_op(1, 3, "x")):
        with pytest.raises(UnsupportedFileOperationError) as caught:
            DOCX.apply(data, edit("docx", _run_op(1, 1, "ok"), op))
        assert (caught.value.reason, caught.value.operation_number) == ("out_of_range", 2)


def test_no_operations_leave_the_bytes_identical() -> None:
    data = Docx(paragraph("x")).build()
    assert DOCX.apply(data, no_ops("docx")).data == data


# ----- reading ----------------------------------------------------------------------------


def test_a_read_counts_paragraphs_and_tables_from_1_and_states_its_limits() -> None:
    table = (
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>b</w:t></w:r></w:p><w:p><w:r><w:t>c</w:t></w:r></w:p></w:tc>"
        "</w:tr></w:tbl>"
    )
    data = Docx(
        paragraph("one", style="Title") + table + paragraph("two") + paragraph("three")
    ).build()
    read = _read(data, ParagraphWindow(start=2, count=1))
    assert (read.total_paragraphs, [p.number for p in read.paragraphs]) == (3, [2])
    assert read.paragraphs[0].runs[0].text == "two"
    assert [(t.number, t.rows) for t in read.tables] == [(1, (("a", "b\nc"),))]
    assert read.truncated
    assert _read(data).paragraphs[0].style == "Title"
    assert read.limits == LIMITS


def test_a_long_run_is_cut_and_a_large_window_stays_bounded() -> None:
    long = "y" * (MAX_VALUE_CHARS + 5)
    read = _read(Docx(paragraph(long)).build())
    assert (len(read.paragraphs[0].runs[0].text), read.paragraphs[0].runs[0].truncated) == (
        MAX_VALUE_CHARS,
        True,
    )
    text = "\x01" * MAX_VALUE_CHARS
    many = "".join(paragraph(text.replace("\x01", "z")) for _ in range(400))
    read = _read(Docx(many).build(), ParagraphWindow(count=400))
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES
    assert read.truncated


def test_a_render_is_bounded_and_says_where_to_go_on() -> None:
    data = Docx("".join(paragraph("w" * 300) for _ in range(600))).build()
    rendered = DOCX.render(data, ParagraphWindow(count=600))
    assert len(rendered.text.encode()) <= MAX_RENDER_BYTES
    assert rendered.truncated
    assert isinstance(rendered.next_window, ParagraphWindow)
    assert rendered.next_window.start > 1


# ----- fuzz: random run edits match a model of paragraphs and runs -----------------------


def _random_document(rng: random.Random) -> tuple[bytes, list[list[tuple[str, bool]]]]:
    """A body and its model: each run's text, and whether it can be edited."""
    model: list[list[tuple[str, bool]]] = []
    body = []
    for _ in range(rng.randint(1, 5)):
        runs, xml = [], []
        for _ in range(rng.randint(1, 5)):
            text = rng.choice(["a", "word", " sp ", "tab\there", "", "x y"])
            roll = rng.random()
            pieces = text.split("\t")
            content = "<w:tab/>".join(
                f'<w:t xml:space="preserve">{piece}</w:t>' if piece else "" for piece in pieces
            )
            run = f"<w:r><w:rPr><w:i/></w:rPr>{content}</w:r>"
            if roll < 0.15:
                xml.append(f'<w:hyperlink r:id="rIdH">{run}</w:hyperlink>')
            elif roll < 0.25:
                xml.append(f"<w:sdt><w:sdtContent>{run}</w:sdtContent></w:sdt>")
            elif roll < 0.33:
                xml.append(f'<w:fldSimple w:instr=" PAGE ">{run}</w:fldSimple>')
                runs.append((text, False))
                continue
            elif roll < 0.4:
                xml.append(
                    '<w:bookmarkStart w:id="9" w:name="b"/>' + run + '<w:bookmarkEnd w:id="9"/>'
                )
            else:
                xml.append(run)
            runs.append((text, True))
        model.append(runs)
        body.append("<w:p>" + "".join(xml) + "</w:p>")
    return Docx("".join(body)).build(), model


def test_random_run_edits_match_a_model_of_paragraphs_and_runs() -> None:
    rng = random.Random(8)
    for _ in range(250):
        data, model = _random_document(rng)
        assert [[t for t, _ in p] for p in model] == _texts(data)
        ops, refused_at = [], None
        for number in range(1, rng.randint(2, 5)):
            p = rng.randint(1, len(model))
            r = rng.randint(1, len(model[p - 1]))
            new = rng.choice(["new", " pad ", "t\tb", "", "é"])
            ops.append(_run_op(p, r, new))
            if not model[p - 1][r - 1][1]:
                refused_at = refused_at or number
                break
            model[p - 1][r - 1] = (new, True)
        if refused_at is not None:
            with pytest.raises(UnsupportedFileOperationError) as caught:
                DOCX.apply(data, edit("docx", *ops))
            assert (caught.value.reason, caught.value.operation_number) == ("in_field", refused_at)
            continue
        out = _apply(data, *ops)
        assert _texts(out) == [[t for t, _ in p] for p in model], ops
        old, new = _parts(data), _parts(out)
        assert {n for n in new if old[n] != new[n]} <= {DOCUMENT}


def test_a_nested_tables_rows_belong_to_its_cell_not_to_the_outer_table() -> None:
    inner = "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>inner</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    outer = (
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>outer</w:t></w:r></w:p></w:tc>"
        f"<w:tc>{inner}<w:p/></w:tc></w:tr></w:tbl>"
    )
    read = _read(Docx(paragraph("x") + outer).build())
    assert [(t.number, t.rows) for t in read.tables] == [(1, (("outer", ""),))]


def test_a_malformed_main_part_is_refused_never_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last check before bytes leave the engine: the changed part is parsed again."""
    monkeypatch.setattr(docxfile, "serialize", lambda *_: b"<w:document><broken>")
    with pytest.raises(CorruptDocumentError):
        DOCX.apply(Docx(paragraph("x")).build(), edit("docx", _run_op(1, 1, "y")))


# ----- Review A, A-1: a part in another encoding --------------------------------------------


def _c14n_without_first_run(data: bytes) -> bytes:
    """The main part's C14N, read with its own declaration, its first run marked."""
    root = etree.fromstring(_parts(data)[DOCUMENT], _PLAIN)
    _, paragraphs = _body_paragraphs(root)
    run = paragraphs[0].find(f"{{{W}}}r")
    run.getparent().replace(run, etree.Element("edited"))
    return _c14n(root)


@pytest.mark.parametrize("fixture", ["handmade_iso_8859_1.docx", "handmade_utf_16.docx"])
def test_a_part_in_another_encoding_is_written_as_utf8_with_every_character_kept(
    fixture: str,
) -> None:
    data = (FIXTURES / fixture).read_bytes()
    before = _texts(data)
    out = _apply(data, _run_op(1, 1, "edited"))
    after = _texts(out)
    assert after[0] == ["edited"]
    assert after[1:] == before[1:]  # every other paragraph, heavy non-ASCII included
    part = _parts(out)[DOCUMENT]
    assert part.startswith(b'<?xml version="1.0" encoding="UTF-8"')  # the one byte change
    part.decode("utf-8")
    assert _c14n_without_first_run(out) == _c14n_without_first_run(data)
    old, new = _parts(data), _parts(out)
    assert {n for n in new if old[n] != new[n]} == {DOCUMENT}


@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
def test_a_utf16_part_without_a_byte_order_mark_is_written_as_utf8_too(codec: str) -> None:
    """UTF-16 is recognised by the shape of its first characters when it has no mark."""
    source = (FIXTURES / "handmade_utf_16.docx").read_bytes()
    unmarked = _parts(source)[DOCUMENT].decode("utf-16").encode(codec)
    archive, out = zipfile.ZipFile(io.BytesIO(source)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for name in archive.namelist():
            target.writestr(name, unmarked if name == DOCUMENT else archive.read(name))
    data = out.getvalue()
    before = _texts(data)
    written = _apply(data, _run_op(1, 1, "edited"))
    assert _texts(written) == [["edited"], *before[1:]]
    assert _parts(written)[DOCUMENT].startswith(b'<?xml version="1.0" encoding="UTF-8"')


def test_structural_edits_keep_another_encodings_text() -> None:
    data = (FIXTURES / "handmade_iso_8859_1.docx").read_bytes()
    before = _texts(data)
    out = _apply(data, {"op": "insert_paragraph_after", "paragraph": 1, "text": "Ünïcödé"})
    assert _texts(out) == [before[0], ["Ünïcödé"], *before[1:]]


def test_a_utf8_part_keeps_its_declaration_byte_for_byte() -> None:
    data = Docx(paragraph("x"), declaration="<?xml version='1.0' encoding='utf-8'?>\n").build()
    out = _parts(_apply(data, _run_op(1, 1, "y")))[DOCUMENT]
    assert out.startswith(b"<?xml version='1.0' encoding='utf-8'?>\n<w:document")


def _old_serialize(root: Any, original: bytes) -> bytes:  # noqa: ANN401
    """The serializer Review A found: the original declaration over a UTF-8 body."""
    body = etree.tostring(root.getroottree(), encoding="UTF-8", xml_declaration=False)
    end = original.index(b"?>") + 2
    return original[:end] + b"\n" + body


def test_a_part_that_would_not_read_back_as_edited_is_never_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The safety net catches A-1 itself, should the serializer ever regress."""
    monkeypatch.setattr(docxfile, "serialize", _old_serialize)
    data = (FIXTURES / "handmade_iso_8859_1.docx").read_bytes()
    with pytest.raises(CorruptDocumentError) as caught:
        DOCX.apply(data, edit("docx", _run_op(1, 1, "edited")))
    assert caught.value.context["reason"] == "written_text_changed"


def _change_text(runs: list[Any]) -> None:
    runs[0].text = "collateral"


def _remove_run(runs: list[Any]) -> None:
    runs[1].getparent().remove(runs[1])


def _add_run(runs: list[Any]) -> None:
    runs[1].addnext(copy.deepcopy(runs[1]))


@pytest.mark.parametrize("collateral", [_change_text, _remove_run, _add_run])
def test_text_the_edit_did_not_name_must_read_as_before(
    monkeypatch: pytest.MonkeyPatch, collateral: Callable[[list[Any]], None]
) -> None:
    """An edit that changed another paragraph in memory (a run's text, a run removed or a
    run added) is refused before anything is written."""
    original = docxfile._replace_text  # noqa: SLF001

    def _also_elsewhere(doc: Any, op: Any, fields: Any, operation: int) -> None:  # noqa: ANN401
        original(doc, op, fields, operation)
        collateral(doc.runs(doc.paragraphs()[1]))

    monkeypatch.setattr(docxfile, "_replace_text", _also_elsewhere)
    data = Docx(paragraph("one") + paragraph("two", "three")).build()
    with pytest.raises(CorruptDocumentError) as caught:
        DOCX.apply(data, edit("docx", _find_op(1, "one", "uno")))
    assert caught.value.context["reason"] == "untouched_text_changed"


# ----- Review A, B-1: replace_text changes only the w:t holding the match --------------------

SPECIAL = (
    "<w:r><w:rPr><w:b/></w:rPr><w:t>co</w:t><w:noBreakHyphen/><w:t>op hy</w:t><w:softHyphen/>"
    '<w:t>phen</w:t><w:ptab w:relativeTo="margin" w:alignment="right" w:leader="dot"/>'
    "<w:t>DRAFT</w:t></w:r>"
)


def _first_run(data: bytes) -> str:
    root = etree.fromstring(_parts(data)[DOCUMENT], _PLAIN)
    run = root.find(f".//{{{W}}}r")
    return re.sub(r' xmlns:\w+="[^"]*"', "", etree.tostring(run).decode())


@pytest.mark.parametrize(
    ("find", "replace", "expected"),
    [
        ("DRAFT", "FINAL", SPECIAL.replace("DRAFT", "FINAL")),  # Review A's case
        ("op", "co", SPECIAL.replace("<w:t>op hy</w:t>", "<w:t>co hy</w:t>")),
        ("hy", "", SPECIAL.replace("<w:t>op hy</w:t>", '<w:t xml:space="preserve">op </w:t>')),
        ("co", "", SPECIAL.replace("<w:t>co</w:t>", "<w:t/>")),
        (
            "AF",
            "a\tb",
            SPECIAL.replace(
                "<w:t>DRAFT</w:t>", "<w:t>DRa</w:t><w:tab/><w:t>bT</w:t>"
            ),  # a tab in the replacement becomes w:tab, as the run setter writes it
        ),
        ("T", "\t", SPECIAL.replace("<w:t>DRAFT</w:t>", "<w:t>DRAF</w:t><w:tab/>")),
    ],
)
def test_replace_text_keeps_the_runs_other_children(find: str, replace: str, expected: str) -> None:
    """A non-breaking hyphen, a soft hyphen, a positional tab and the formatting stay."""
    out = _apply(Docx(paragraph(SPECIAL)).build(), _find_op(1, find, replace))
    assert _first_run(out) == expected


@pytest.mark.parametrize(
    "find",
    [
        "co-op",  # takes in the non-breaking hyphen
        "-",  # is the non-breaking hyphen
        "hyphen",  # crosses the soft hyphen, from one w:t into the next
        "phen\tDR",  # takes in the positional tab
        "\t",
    ],
)
def test_a_match_that_takes_in_a_special_child_is_refused(find: str) -> None:
    data = Docx(paragraph(SPECIAL)).build()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        DOCX.apply(data, edit("docx", _find_op(1, find, "x")))
    assert (caught.value.reason, caught.value.operation_number) == ("unsupported_layout", 1)


def test_a_match_across_two_text_elements_of_one_run_is_refused() -> None:
    data = Docx(paragraph("<w:r><w:t>ab</w:t><w:t>cd</w:t></w:r>")).build()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        DOCX.apply(data, edit("docx", _find_op(1, "bc", "x")))
    assert caught.value.reason == "unsupported_layout"
    kept = _first_run(_apply(data, _find_op(1, "cd", "x")))
    assert kept == "<w:r><w:t>ab</w:t><w:t>x</w:t></w:r>"


def test_a_carriage_return_counts_as_one_character_of_the_run() -> None:
    data = Docx(paragraph("<w:r><w:t>ab</w:t><w:cr/><w:t>cd</w:t></w:r>")).build()
    out = _first_run(_apply(data, _find_op(1, "cd", "x")))
    assert out == "<w:r><w:t>ab</w:t><w:cr/><w:t>x</w:t></w:r>"


def test_every_match_in_a_run_is_replaced_right_to_left() -> None:
    run = "<w:r><w:t>a DRAFT b DRAFT</w:t><w:tab/><w:t>DRAFT c</w:t></w:r>"
    out = _apply(Docx(paragraph(run)).build(), _find_op(1, "DRAFT", "FINAL\tX"))
    assert _first_run(out) == (
        "<w:r><w:t>a FINAL</w:t><w:tab/><w:t>X b FINAL</w:t><w:tab/><w:t>X</w:t><w:tab/>"
        "<w:t>FINAL</w:t><w:tab/><w:t>X c</w:t></w:r>"
    )
    assert _texts(out) == [["a FINAL\tX b FINAL\tX\tFINAL\tX c"]]


def test_one_refused_match_refuses_the_whole_operation() -> None:
    """The first run's match is fine, the second run's takes in a non-breaking hyphen."""
    data = Docx(paragraph("<w:r><w:t>so o-o</w:t></w:r>", SPECIAL)).build()
    with pytest.raises(UnsupportedFileOperationError) as caught:
        DOCX.apply(data, edit("docx", _find_op(1, "o-o", "x")))
    assert caught.value.reason == "unsupported_layout"


def test_replace_run_text_replaces_the_whole_run_as_limits_says() -> None:
    """The run setter writes plain text: the stated behaviour of replace_run_text."""
    out = _apply(Docx(paragraph(SPECIAL)).build(), _run_op(1, 1, "co-op\tFINAL"))
    assert _first_run(out) == (
        "<w:r><w:rPr><w:b/></w:rPr><w:t>co-op</w:t><w:tab/><w:t>FINAL</w:t></w:r>"
    )
    read = DOCX.inspect(Docx(paragraph(SPECIAL)).build(), None)
    assert any("non-breaking hyphen" in line for line in read.limits)


# ----- Review A, B-2: a declaration longer than 4,096 bytes ---------------------------------

LONG = " " * 5000


@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_long_utf8_declaration_is_kept_byte_for_byte(quote: str) -> None:
    declaration = f"<?xml version={quote}1.0{quote}{LONG}encoding={quote}UTF-8{quote}?>\r\n"
    data = Docx(paragraph("x"), declaration=declaration).build()
    out = _parts(_apply(data, _run_op(1, 1, "y")))[DOCUMENT]
    assert out.startswith(declaration.encode() + b"<w:document")
    assert _texts(_apply(data, _run_op(1, 1, "y"))) == [["y"]]


@pytest.mark.parametrize("codec", ["latin-1", "utf-16", "utf-16-le"])
def test_a_long_declaration_in_another_encoding_is_rewritten(codec: str) -> None:
    declared = "ISO-8859-1" if codec == "latin-1" else "UTF-16"
    declaration = f'<?xml version="1.0"{LONG}encoding="{declared}"?>'
    data = Docx(paragraph("x", "Straße"), declaration=declaration).build()
    archive, out = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for name in archive.namelist():
            body = archive.read(name)
            target.writestr(name, body.decode().encode(codec) if name == DOCUMENT else body)
    written = _apply(out.getvalue(), _run_op(1, 1, "y"))
    assert _texts(written) == [["y", "Straße"]]
    assert _parts(written)[DOCUMENT].startswith(
        f'<?xml version="1.0"{LONG}encoding="UTF-8"?>'.encode()
    )


def test_a_declaration_that_never_ends_is_corrupt_not_a_raw_error() -> None:
    """Unreachable through a parse (it would not parse), but the serializer never raises
    anything else."""
    from persona.files.engines._ooxml import serialize_tree  # noqa: PLC0415

    root = etree.fromstring(b"<a/>")
    with pytest.raises(CorruptDocumentError) as caught:
        serialize_tree(root, b'<?xml version="1.0"' + LONG.encode() + b"<a/>", kind="pptx")
    assert caught.value.context == {"format": "pptx", "reason": "malformed_xml"}
