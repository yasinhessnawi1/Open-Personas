"""The docx engine (D-FV0-13, and the T5 ruling of 2026-10-10).

An edit changes the main document part and nothing else. Every other part of the package
keeps its uncompressed bytes (T4's package writer). The main part is parsed and serialized
with lxml, so it is held to **C14N equality** outside the edited elements, not to byte
identity: serializing it again can change attribute quoting, where namespace
declarations sit, the form of an empty element, and the bytes between elements that C14N
also ignores. Its original XML declaration (and any byte order mark) is kept.

- **The parser is the only door** (:func:`parser`): every docx part is read through one
  hardened lxml parser that keeps blank text (python-docx's own drops it, which changed
  VML in two files of the T5 inventory), resolves no entity, reaches no network, loads no
  DTD and has libxml2's size limits on. python-docx's element classes are attached, so a
  run's ``text`` setter is python-docx's own; ``docx.Document`` and python-docx's save
  are never used, so no other part is rewritten.
- **One numbering.** Paragraphs are the body's own ``w:p`` children; tables are the body's
  own ``w:tbl`` children; both count from 1. A paragraph's runs are its ``w:r`` elements
  in reading order, counting from 1, including the runs inside hyperlinks, inline content
  controls, smart tags and simple fields (never those inside a deletion, a drawing or a
  text box). The read and the edits use the same enumeration.
- **Edits.** ``replace_run_text`` sets a run's whole text with python-docx's setter: a tab
  becomes ``w:tab``, surrounding spaces get ``xml:space="preserve"``; a line break never
  arrives (the contract refuses one in a paragraph's text). Being the whole run, a
  non-breaking hyphen in it becomes a plain ``-``, a positional tab a plain tab, and a soft
  hyphen goes (``limits`` says so). ``replace_text`` changes only the ``w:t`` that holds
  each match (Review A, B-1): the run's other children stay as they are, and a match that
  takes in a tab, a positional tab, a break or a non-breaking hyphen, or crosses from one
  ``w:t`` into the next, is refused as ``unsupported_layout``. The run keeps its
  formatting; comment ranges and bookmarks are siblings of runs and stay where they are.
  Operations apply in order, and each one's numbers see what the earlier ones did.
- **New text in a new run** (``insert_paragraph_after``, an empty ``set_table_cell`` cell,
  ``add_table_row``) takes the formatting (``rPr``) of the source paragraph's last plain
  text run, never one inside a hyperlink or a field (whose formatting belongs to the link
  or the field), or else the paragraph mark's. No new element copies an ``rsid`` or a
  ``w14:paraId``: ids are never duplicated.
- **insert_paragraph_after** copies the paragraph's ``pPr`` without its ``w:sectPr`` (the
  new paragraph never ends a section) and with its ``w:numPr`` (after a list item, the
  new paragraph is the next item). It is refused as ``in_field`` after a paragraph that
  ends inside a field (a table of contents spans paragraphs).
- **set_table_cell** sets a cell that holds one paragraph: its first run takes the text and
  its other runs are emptied. A cell with more than one paragraph or any other block
  (a nested table, a content control) and the continuation of a merge are refused as
  ``unsupported_layout``.
- **add_table_row** adds a row after the last one, shaped like it: its ``tblPrEx`` and
  ``trPr`` without ``w:tblHeader`` (a new row never repeats as a header), and per cell its
  ``tcPr`` without ``w:vMerge`` or ``w:hMerge`` (``w:gridSpan`` kept) and one paragraph
  with the source cell's first ``pPr``. Fewer texts than cells leave the rest empty.
- **Rows and cells** are counted as written, through row- and cell-level content controls
  and custom XML, never into a nested table; the read and the edits count alike.
- **Refused for the file** (the read says ``editable`` false): macros (``has_macros``),
  a signed package (``signed``), Strict Open XML (``strict_ooxml``), tracked changes in
  the body or ``w:trackRevisions`` in the settings (``tracked_changes``), enforced
  document protection or a password to modify (``document_protected``); an encrypted
  file is ``encrypted``.
- **Refused for a run:** part of a field, complex or simple (``in_field``); a run that
  holds more than text, such as an image, a note or comment reference or a page break
  (``unsupported_layout``: setting its text would delete them).
"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any, Literal

from persona.documents.errors import CorruptDocumentError
from persona.files.engines._ooxml import Package, TextGuard, refuse_doctype
from persona.files.engines._ooxml import serialize_tree as serialize
from persona.files.engines._text import cut, within_read_budget
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_RENDER_BYTES
from persona.files.operations import (
    AddTableRow,
    DocxReplaceRunText,
    InsertParagraphAfter,
    ReplaceText,
    SetTableCell,
)
from persona.files.ports import EngineOutput
from persona.files.reads import (
    CommentAnchor,
    DocxRead,
    ParagraphRead,
    RenderedText,
    RunRead,
    TableRead,
)
from persona.files.windows import ParagraphWindow

if TYPE_CHECKING:
    from persona.files.operations import FileEdit
    from persona.files.reads import FileRead
    from persona.files.refusals import DamageReason, UnsupportedReason
    from persona.files.windows import ReadWindow

__all__ = ["ENGINE", "LIMITS", "DocxEngine", "parser"]

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
STRICT_W = "http://purl.oclc.org/ooxml/wordprocessingml/main"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

LIMITS: tuple[str, ...] = (
    "Paragraphs are the body's paragraphs in order, counting from 1; paragraphs inside "
    "tables are not counted, and tables are listed separately, counting from 1.",
    "A paragraph's runs count from 1 in reading order, including the runs inside "
    "hyperlinks and inline content controls.",
    "Only body paragraphs and body tables are edited. Headers, footers, footnotes, "
    "endnotes, comment text, text boxes and the content of block-level content controls "
    "are not shown and never edited.",
    "Text that is part of a field (a page number, a date, a table of contents) is not "
    "edited: the document fills it in itself.",
    "A tab in new text becomes a tab; a line break is not accepted in a paragraph's text "
    "(insert a paragraph instead).",
    "replace_run_text replaces the run's whole text: a non-breaking hyphen in that run "
    "becomes an ordinary hyphen, a right-aligned or leader tab an ordinary tab, and a soft "
    "hyphen is dropped. replace_text changes only the matched text and keeps those; it "
    "refuses a match that includes a tab, a break or a non-breaking hyphen, or that crosses "
    "a soft hyphen.",
    "Paragraph styles are shown by their style id. Table cells are listed as written: a "
    "cell merged across columns counts once.",
    "A new paragraph takes the paragraph before it's style and list numbering (after a list "
    "item it is the next item) and its last plain run's formatting; it never takes a "
    "section break.",
    "A table cell is set only when it holds one paragraph and is not the continued part of a "
    "merged cell; its first run takes the text and its other runs are emptied.",
    "A new table row is shaped like the last row, without merging down and without "
    "repeating as a header row.",
)

#: Containers a paragraph's own runs sit in (inline content): walked for runs.
_INLINE = frozenset(
    {
        "hyperlink",
        "sdt",
        "sdtContent",
        "smartTag",
        "customXml",
        "fldSimple",
        "ins",
        "moveTo",
        "dir",
        "bdo",
    }
)
#: What a run may hold for its text to be set: setting it removes everything but rPr.
_TEXT_ONLY = frozenset(
    {"rPr", "t", "tab", "ptab", "cr", "noBreakHyphen", "softHyphen", "lastRenderedPageBreak"}
)
#: Tracked-change markup in the body.
_TRACKED = frozenset(
    {
        "ins",
        "del",
        "moveFrom",
        "moveTo",
        "moveFromRangeStart",
        "moveToRangeStart",
        "cellIns",
        "cellDel",
        "cellMerge",
        "rPrChange",
        "pPrChange",
        "sectPrChange",
        "tblPrChange",
        "tblGridChange",
        "trPrChange",
        "tcPrChange",
        "numberingChange",
    }
)
_OFF = ("0", "false", "off")
#: Row- and cell-level wrappers walked when counting rows and cells.
_ROW_WRAPPERS = frozenset({"sdt", "sdtContent", "customXml"})
#: What a cell may hold besides its paragraph for ``set_table_cell``: ranges and marks.
_CELL_MARKS = frozenset(
    {
        "tcPr",
        "p",
        "bookmarkStart",
        "bookmarkEnd",
        "commentRangeStart",
        "commentRangeEnd",
        "permStart",
        "permEnd",
        "proofErr",
    }
)
#: Revision marks a paragraph mark's ``rPr`` may hold that a run's ``rPr`` may not.
_MARK_ONLY = frozenset({"ins", "del", "moveFrom", "moveTo", "rPrChange"})


def parser() -> Any:  # noqa: ANN401 - an lxml parser (no type stubs)
    """The one parser every docx part goes through (T5 ruling): blank text kept, no entity
    resolved, no network, no DTD, libxml2's size and depth limits on, python-docx's
    element classes attached."""
    from docx.oxml.parser import element_class_lookup  # noqa: PLC0415 - the worker only
    from lxml import etree  # noqa: PLC0415

    hardened = etree.XMLParser(
        remove_blank_text=False,
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
    )
    hardened.set_element_class_lookup(element_class_lookup)
    return hardened


def parse(name: str, data: bytes) -> Any:  # noqa: ANN401
    """``data`` parsed through :func:`parser`, after the DOCTYPE refusal. Anything libxml2
    refuses (malformed, nested too deep, a text node too large) is corrupt."""
    from lxml import etree  # noqa: PLC0415

    refuse_doctype(name, data, kind="docx")
    try:
        return etree.fromstring(data, parser())
    except etree.XMLSyntaxError as exc:
        raise CorruptDocumentError(
            "this docx file has an XML part the parser refuses",
            context={"format": "docx", "reason": "malformed_xml", "part": name},
        ) from exc


def _local(element: Any) -> str:  # noqa: ANN401
    tag = element.tag
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _namespace(element: Any) -> str:  # noqa: ANN401
    tag = element.tag
    return tag[1:].split("}", 1)[0] if isinstance(tag, str) and tag.startswith("{") else ""


class _Doc:
    """A docx package and its main document part, parsed through the one door."""

    def __init__(self, data: bytes, *, editing: bool = False) -> None:
        self.package = Package(data, kind="docx")
        office = next(
            (r for r in self.package.relationships("") if r.type_name == "officeDocument"),
            None,
        )
        part = self.package.find(office.target) if office is not None else None
        if part is None:
            raise CorruptDocumentError(
                "this docx file has no main document part",
                context={"format": "docx", "reason": "missing_part"},
            )
        self.part = part
        self.data = self.package.read(part)
        self.root = parse(part, self.data)
        self.w = _namespace(self.root) or W
        self.strict = self.w == STRICT_W
        body = self.root.find(self.q("body"))
        if body is None:
            raise CorruptDocumentError(
                "this docx file has no body", context={"format": "docx", "reason": "no_body"}
            )
        self.body = body
        self.relationships = self.package.relationships(part)
        self.guard = TextGuard("docx")
        if editing:  # only an edit needs the snapshot its last check compares against
            self.guard.snapshot(part, list(self.body.iter(self.q("p"))), self.runs, self.run_text)

    def q(self, name: str) -> str:
        return f"{{{self.w}}}{name}"

    # ----- structure ------------------------------------------------------------------

    def paragraphs(self) -> list[Any]:
        return [c for c in self.body if c.tag == self.q("p")]

    def tables(self) -> list[Any]:
        return [c for c in self.body if c.tag == self.q("tbl")]

    def runs(self, paragraph: Any) -> list[Any]:  # noqa: ANN401
        """The paragraph's runs in reading order (the one numbering, read and edit alike)."""
        found: list[Any] = []

        def walk(element: Any) -> None:  # noqa: ANN401
            for child in element:
                if child.tag == self.q("r"):
                    found.append(child)
                elif _namespace(child) == self.w and _local(child) in _INLINE:
                    walk(child)

        walk(paragraph)
        return found

    def run_text(self, run: Any) -> str:  # noqa: ANN401
        parts: list[str] = []
        for child in run:
            name = _local(child)
            if name == "t":
                parts.append(child.text or "")
            elif name in ("tab", "ptab"):
                parts.append("\t")
            elif name == "cr" or (
                name == "br" and child.get(self.q("type"), "textWrapping") == "textWrapping"
            ):
                parts.append("\n")
            elif name == "noBreakHyphen":
                parts.append("-")
        return "".join(parts)

    def fields(self) -> tuple[set[Any], set[Any]]:
        """Every run that is part of a field (between a complex field's begin and end, its
        code and its result, or inside a simple field), and every body paragraph that ends
        inside a complex field."""
        inside: set[Any] = set()
        open_after: set[Any] = set()
        depth = 0
        for block in self.body:
            for run in block.iter(self.q("r")):
                kinds = [c.get(self.q("fldCharType")) for c in run.iter(self.q("fldChar"))]
                if depth > 0 or kinds or run.find(self.q("instrText")) is not None:
                    inside.add(run)
                for kind in kinds:
                    if kind == "begin":
                        depth += 1
                    elif kind == "end":
                        depth = max(depth - 1, 0)
            if depth > 0 and block.tag == self.q("p"):
                open_after.add(block)
        for simple in self.body.iter(self.q("fldSimple")):
            inside.update(simple.iter(self.q("r")))
        return inside, open_after

    def _walk(self, element: Any, tag: str) -> list[Any]:  # noqa: ANN401
        found: list[Any] = []
        for child in element:
            if child.tag == self.q(tag):
                found.append(child)
            elif _namespace(child) == self.w and _local(child) in _ROW_WRAPPERS:
                found.extend(self._walk(child, tag))
        return found

    def rows(self, table: Any) -> list[Any]:  # noqa: ANN401
        """A table's own rows, through row-level wrappers, never a nested table's."""
        return self._walk(table, "tr")

    def cells(self, row: Any) -> list[Any]:  # noqa: ANN401
        """A row's own cells, through cell-level wrappers."""
        return self._walk(row, "tc")

    def text_only(self, run: Any) -> bool:  # noqa: ANN401
        for child in run:
            name = _local(child)
            if name == "br":
                if child.get(self.q("type"), "textWrapping") != "textWrapping":
                    return False
            elif name not in _TEXT_ONLY:
                return False
        return True

    # ----- parts beside the document --------------------------------------------------

    def related(self, type_name: str) -> Any | None:  # noqa: ANN401
        for rel in self.relationships:
            if rel.type_name == type_name and not rel.external:
                stored = self.package.find(rel.target)
                if stored is not None:
                    return parse(stored, self.package.read(stored))
        return None

    def tracked(self) -> bool:
        body = any(_namespace(e) == self.w and _local(e) in _TRACKED for e in self.body.iter())
        if body:
            return True
        settings = self.related("settings")
        if settings is None:
            return False
        flag = settings.find(self.q("trackRevisions"))
        return flag is not None and flag.get(self.q("val"), "1").lower() not in _OFF

    def protected(self) -> bool:
        """Enforced editing restrictions, or a password to modify (``w:writeProtection``
        with anything more than ``w:recommended``, which only suggests opening read-only)."""
        settings = self.related("settings")
        if settings is None:
            return False
        write = settings.find(self.q("writeProtection"))
        if write is not None and set(write.attrib) - {self.q("recommended")}:
            return True
        protection = settings.find(self.q("documentProtection"))
        if protection is None:
            return False
        enforced = protection.get(self.q("enforcement"), "0").lower() not in _OFF
        return enforced and protection.get(self.q("edit"), "") != "none"

    def damage(self) -> DamageReason | None:
        names = self.package.names()
        kinds = [(n.casefold(), self.package.content_type(n).casefold()) for n in names]
        if any(
            "vbaproject" in kind or "macroenabled" in kind or name.endswith("vbaproject.bin")
            for name, kind in kinds
        ) or any(r.type_name in ("vbaProject", "wordVbaData") for r in self.relationships):
            return "has_macros"
        package_rels = self.package.relationships("")
        if any(r.type.endswith("digital-signature/origin") for r in package_rels) or any(
            name.startswith("_xmlsignatures/") for name, _ in kinds
        ):
            return "signed"
        if self.strict:
            return "strict_ooxml"
        if self.tracked():
            return "tracked_changes"
        if self.protected():
            return "document_protected"
        return None


# ----- reading --------------------------------------------------------------------------


def _style(doc: _Doc, paragraph: Any) -> str | None:  # noqa: ANN401
    properties = paragraph.find(doc.q("pPr"))
    style = properties.find(doc.q("pStyle")) if properties is not None else None
    value = style.get(doc.q("val")) if style is not None else None
    return str(value) if value else None


def _cell_text(doc: _Doc, cell: Any) -> str:  # noqa: ANN401
    return "\n".join(
        "".join(doc.run_text(r) for r in doc.runs(p)) for p in cell if p.tag == doc.q("p")
    )


def _comments(doc: _Doc, numbers: dict[Any, int]) -> list[CommentAnchor]:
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


def _window(window: ReadWindow | None) -> ParagraphWindow:
    return window if isinstance(window, ParagraphWindow) else ParagraphWindow()


class DocxEngine:
    kind: Literal["docx"] = "docx"

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        doc = _Doc(data)
        chosen = _window(window)
        paragraphs = doc.paragraphs()
        numbers = {p: n for n, p in enumerate(paragraphs, start=1)}
        first = chosen.start - 1
        picked = paragraphs[first : first + chosen.count]
        truncated = first + len(picked) < len(paragraphs)
        spent = 0
        shown: list[ParagraphRead] = []
        for offset, paragraph in enumerate(picked):
            runs = []
            fits = True
            for number, run in enumerate(doc.runs(paragraph), start=1):
                text, was_cut = cut(doc.run_text(run))
                spent, fits = within_read_budget(spent, text, 0.6)
                if not fits:
                    break
                runs.append(RunRead(number=number, text=text, truncated=was_cut))
                truncated = truncated or was_cut
            if not fits:
                truncated = True
                break
            shown.append(
                ParagraphRead(
                    number=first + offset + 1, style=_style(doc, paragraph), runs=tuple(runs)
                )
            )
        tables: list[TableRead] = []
        table_spent = 0
        for number, table in enumerate(doc.tables(), start=1):
            rows = []
            for row in doc.rows(table):  # a nested table's rows belong to its cell
                cells = []
                for cell in doc.cells(row):
                    text, was_cut = cut(_cell_text(doc, cell))
                    truncated = truncated or was_cut
                    cells.append(text)
                rows.append(tuple(cells))
            table_spent, fits = within_read_budget(table_spent, repr(rows), 0.25)
            if not fits:
                truncated = True
                break
            tables.append(TableRead(number=number, rows=tuple(rows)))
        comments = _comments(doc, numbers)
        comment_spent = 0
        kept = []
        for anchor in comments:
            comment_spent, fits = within_read_budget(comment_spent, anchor.text, 0.1)
            if not fits:
                truncated = True
                break
            kept.append(anchor)
        reason = doc.damage()
        extra: dict[str, Any] = {}
        if reason is not None:
            extra = {"editable": False, "not_editable_reason": reason}
        return DocxRead(
            total_paragraphs=len(paragraphs),
            window=chosen,
            paragraphs=tuple(shown),
            tables=tuple(tables),
            comments=tuple(kept),
            has_tracked_changes=doc.tracked(),
            truncated=truncated,
            limits=LIMITS,
            **extra,
        )

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        doc = _Doc(data)
        chosen = _window(window)
        paragraphs = doc.paragraphs()
        first = chosen.start - 1
        header = f"{len(paragraphs)} paragraphs, {len(doc.tables())} tables\n"
        parts, size, shown = [header], len(header.encode()), 0
        for offset, paragraph in enumerate(paragraphs[first : first + chosen.count]):
            text = "".join(doc.run_text(r) for r in doc.runs(paragraph))
            value, was_cut = cut(text)
            line = f"{first + offset + 1:>5}| {value}{' [cut]' if was_cut else ''}\n"
            size += len(line.encode("utf-8"))
            if size > MAX_RENDER_BYTES:
                break
            parts.append(line)
            shown += 1
        more = first + shown < len(paragraphs)
        return RenderedText(
            kind="docx",
            text="".join(parts),
            truncated=more,
            next_window=ParagraphWindow(start=first + shown + 1, count=chosen.count)
            if more
            else None,
        )

    # ----- editing --------------------------------------------------------------------

    def apply(self, data: bytes, edit: FileEdit) -> EngineOutput:
        operations = getattr(edit, "operations", ())
        if not operations:
            return EngineOutput(data=data, changed=False)
        doc = _Doc(data, editing=True)
        reason = doc.damage()
        if reason is not None:
            raise FileEditWouldDamageError(kind="docx", reason=reason)
        fields, open_after = doc.fields()
        for number, op in enumerate(operations, start=1):
            if isinstance(op, DocxReplaceRunText):
                run = _run(doc, op.paragraph, op.run, op.op, number)
                _editable(doc, run, fields, op.op, number)
                run.text = op.text  # python-docx's run setter: w:t, w:tab, xml:space
                doc.guard.touched.add(run)
            elif isinstance(op, ReplaceText):
                _replace_text(doc, op, fields, number)
            elif isinstance(op, InsertParagraphAfter):
                _insert_paragraph_after(doc, op, fields, open_after, number)
            elif isinstance(op, SetTableCell):
                _set_table_cell(doc, op, fields, number)
            elif isinstance(op, AddTableRow):
                _add_table_row(doc, op, fields, number)
            else:  # pragma: no cover - the edit's union admits nothing else
                msg = "not a docx operation"
                raise TypeError(msg)
        doc.guard.check_untouched(doc.part, doc.runs, doc.run_text)
        out_part = serialize(doc.root, doc.data)
        doc.guard.check_written(doc.part, doc.root, out_part, parse)
        doc.package.write(doc.part, out_part)
        if not doc.package.changed:
            return EngineOutput(data=data, changed=False)
        doc.package.check_changed_parts()  # never a malformed part: refuse instead
        out = doc.package.to_bytes()
        return EngineOutput(data=out, changed=out != data)


def _refused(
    reason: UnsupportedReason, op: str, number: int, detail: str = ""
) -> UnsupportedFileOperationError:
    return UnsupportedFileOperationError(
        kind="docx", reason=reason, op=op, operation_number=number, detail=detail
    )


def _paragraph(doc: _Doc, number: int, op: str, operation: int) -> Any:  # noqa: ANN401
    paragraphs = doc.paragraphs()
    if number > len(paragraphs):
        raise _refused("out_of_range", op, operation, f"the body has {len(paragraphs)} paragraphs")
    return paragraphs[number - 1]


def _run(doc: _Doc, paragraph: int, run: int, op: str, operation: int) -> Any:  # noqa: ANN401
    runs = doc.runs(_paragraph(doc, paragraph, op, operation))
    if run > len(runs):
        raise _refused("out_of_range", op, operation, f"paragraph {paragraph} has {len(runs)} runs")
    return runs[run - 1]


def _editable(doc: _Doc, run: Any, fields: set[Any], op: str, operation: int) -> None:  # noqa: ANN401
    if run in fields:
        raise _refused("in_field", op, operation)
    if not doc.text_only(run):
        raise _refused(
            "unsupported_layout",
            op,
            operation,
            "the run holds more than text (an image, a note or comment reference, a break)",
        )


def _replace_text(doc: _Doc, op: ReplaceText, fields: set[Any], operation: int) -> None:
    runs = doc.runs(_paragraph(doc, op.paragraph, op.op, operation))
    texts = [doc.run_text(r) for r in runs]
    starts, position = [], 0
    for text in texts:
        starts.append(position)
        position += len(text)
    whole = "".join(texts)
    matches: list[int] = []
    at = whole.find(op.find)
    while at >= 0:
        matches.append(at)
        at = whole.find(op.find, at + len(op.find))
    if not matches:
        raise _refused("out_of_range", op.op, operation, "no match in that paragraph")
    by_run: dict[int, list[int]] = {}
    for match in matches:
        index = max(i for i, s in enumerate(starts) if s <= match)
        if match + len(op.find) > starts[index] + len(texts[index]):
            raise _refused("match_spans_runs", op.op, operation)
        by_run.setdefault(index, []).append(match - starts[index])
    for index in by_run:
        _editable(doc, runs[index], fields, op.op, operation)
    # Review A, B-1: only the w:t that holds a match changes; the run's other children (a
    # non-breaking or soft hyphen, a positional tab, a break) stay as they are. Every
    # match is placed before anything changes, so a refusal leaves nothing half done.
    placed = [
        (
            runs[index],
            [
                _text_node(doc, runs[index], offset, len(op.find), op.op, operation)
                for offset in offsets
            ],
        )
        for index, offsets in by_run.items()
    ]
    for run, spots in placed:
        for node, start in reversed(spots):  # right to left: earlier offsets stay true
            _splice_text(doc, node, start, len(op.find), op.replace)
        doc.guard.touched.add(run)


def _text_node(
    doc: _Doc,
    run: Any,  # noqa: ANN401
    offset: int,
    length: int,
    op: str,
    operation: int,
) -> tuple[Any, int]:
    """The ``w:t`` holding ``[offset, offset + length)`` of ``run``'s text, and where the
    match starts in it. A match that takes in a character no ``w:t`` holds (a tab, a
    positional tab, a break, a non-breaking hyphen) or that crosses from one ``w:t`` into
    the next (a soft hyphen may sit between them) is refused: changing it would rebuild
    the run."""
    position = 0
    for child in run:
        name = _local(child)
        if name == "t":
            size = len(child.text or "")
        elif name in ("tab", "ptab", "noBreakHyphen", "cr") or (
            name == "br" and child.get(doc.q("type"), "textWrapping") == "textWrapping"
        ):
            size = 1
        else:
            continue  # rPr, a soft hyphen, a rendered page break: no character
        if position <= offset and offset + length <= position + size and name == "t":
            return child, offset - position
        if offset < position + size and position < offset + length:
            break  # the match touches this child but does not lie inside one w:t
        position += size
    raise _refused(
        "unsupported_layout",
        op,
        operation,
        "the match crosses a tab, a break, a special hyphen or a text boundary in the run",
    )


def _splice_text(doc: _Doc, t_node: Any, start: int, length: int, replace: str) -> None:  # noqa: ANN401
    """Replace ``length`` characters of ``t_node``'s text at ``start``; a tab in ``replace``
    becomes a ``w:tab`` between two ``w:t``, as the run setter writes one."""
    text = t_node.text or ""
    before, after = text[:start], text[start + length :]
    pieces = replace.split("\t")
    _set_t(t_node, before + pieces[0] + (after if len(pieces) == 1 else ""))
    anchor = t_node
    for number, piece in enumerate(pieces[1:], start=2):
        tab = t_node.makeelement(doc.q("tab"))
        anchor.addnext(tab)
        anchor = tab
        rest = piece + (after if number == len(pieces) else "")
        if rest:
            following = t_node.makeelement(doc.q("t"))
            _set_t(following, rest)
            anchor.addnext(following)
            anchor = following


def _set_t(t_node: Any, text: str) -> None:  # noqa: ANN401
    t_node.text = text
    if text != text.strip():
        t_node.set(_XML_SPACE, "preserve")


# ----- new paragraphs, cells and rows -------------------------------------------------


def _copy(element: Any, *, without: frozenset[str] = frozenset()) -> Any:  # noqa: ANN401
    """A deep copy of ``element`` with its children named in ``without`` removed."""
    copied = deepcopy(element)
    for child in list(copied):
        if _local(child) in without:
            copied.remove(child)
    return copied


def _in_hyperlink(doc: _Doc, run: Any, paragraph: Any) -> bool:  # noqa: ANN401
    parent = run.getparent()
    while parent is not None and parent is not paragraph:
        if parent.tag == doc.q("hyperlink"):
            return True
        parent = parent.getparent()
    return False


def _run_properties(doc: _Doc, paragraph: Any | None, fields: set[Any]) -> Any | None:  # noqa: ANN401
    """The ``rPr`` new text takes: the paragraph's last plain text run's (not in a hyperlink
    or a field), or else the paragraph mark's, without its revision marks."""
    if paragraph is None:
        return None
    for run in reversed(doc.runs(paragraph)):
        if run in fields or not doc.text_only(run) or _in_hyperlink(doc, run, paragraph):
            continue
        properties = run.find(doc.q("rPr"))
        return None if properties is None else _copy(properties)
    mark = paragraph.find(f"{doc.q('pPr')}/{doc.q('rPr')}")
    return None if mark is None else _copy(mark, without=_MARK_ONLY)


def _new_run(doc: _Doc, parent: Any, properties: Any | None, text: str) -> None:  # noqa: ANN401
    """Append a run holding ``text`` (none for empty text) to ``parent``."""
    if not text:
        return
    run = parent.makeelement(doc.q("r"))
    if properties is not None:
        run.append(properties)
    parent.append(run)
    run.text = text  # python-docx's run setter: w:t, w:tab, xml:space
    doc.guard.touched.add(run)


def _new_paragraph(doc: _Doc, holder: Any, properties: Any | None) -> Any:  # noqa: ANN401
    paragraph = holder.makeelement(doc.q("p"))
    if properties is not None:
        paragraph.append(properties)
    return paragraph


def _insert_paragraph_after(
    doc: _Doc, op: InsertParagraphAfter, fields: set[Any], open_after: set[Any], operation: int
) -> None:
    source = _paragraph(doc, op.paragraph, op.op, operation)
    if source in open_after:
        raise _refused("in_field", op.op, operation, "that paragraph ends inside a field")
    properties = source.find(doc.q("pPr"))
    paragraph = _new_paragraph(
        doc,
        source,
        None if properties is None else _copy(properties, without=frozenset({"sectPr"})),
    )
    source.addnext(paragraph)
    _new_run(doc, paragraph, _run_properties(doc, source, fields), op.text)


def _table(doc: _Doc, number: int, op: str, operation: int) -> Any:  # noqa: ANN401
    tables = doc.tables()
    if number > len(tables):
        raise _refused("out_of_range", op, operation, f"the body has {len(tables)} tables")
    return tables[number - 1]


def _merged_on(doc: _Doc, cell: Any) -> bool:  # noqa: ANN401
    """Whether ``cell`` continues a vertical or a horizontal merge (its text is hidden)."""
    properties = cell.find(doc.q("tcPr"))
    if properties is None:
        return False
    for name in ("vMerge", "hMerge"):
        merge = properties.find(doc.q(name))
        if merge is not None and merge.get(doc.q("val"), "continue") != "restart":
            return True
    return False


def _set_table_cell(doc: _Doc, op: SetTableCell, fields: set[Any], operation: int) -> None:
    rows = doc.rows(_table(doc, op.table, op.op, operation))
    if op.row > len(rows):
        raise _refused("out_of_range", op.op, operation, f"table {op.table} has {len(rows)} rows")
    cells = doc.cells(rows[op.row - 1])
    if op.column > len(cells):
        raise _refused("out_of_range", op.op, operation, f"row {op.row} has {len(cells)} cells")
    cell = cells[op.column - 1]
    if _merged_on(doc, cell):
        raise _refused("unsupported_layout", op.op, operation, "the cell continues a merged cell")
    paragraphs = [c for c in cell if c.tag == doc.q("p")]
    other = [c for c in cell if not (_namespace(c) == doc.w and _local(c) in _CELL_MARKS)]
    if len(paragraphs) != 1 or other:
        raise _refused(
            "unsupported_layout",
            op.op,
            operation,
            "the cell holds more than one paragraph (or a nested table or other block)",
        )
    runs = doc.runs(paragraphs[0])
    for run in runs:
        _editable(doc, run, fields, op.op, operation)  # every run is changed
    if not runs:
        _new_run(doc, paragraphs[0], _run_properties(doc, paragraphs[0], fields), op.text)
        return
    runs[0].text = op.text  # python-docx's run setter
    for run in runs[1:]:
        run.text = ""
    doc.guard.touched.update(runs)


def _top(element: Any, table: Any) -> Any:  # noqa: ANN401
    """``element``'s ancestor (or itself) that is a child of ``table``."""
    while element.getparent() is not table:
        element = element.getparent()
    return element


def _add_table_row(doc: _Doc, op: AddTableRow, fields: set[Any], operation: int) -> None:
    table = _table(doc, op.table, op.op, operation)
    rows = doc.rows(table)
    if not rows:
        raise _refused("unsupported_layout", op.op, operation, "the table has no rows")
    last = rows[-1]
    sources = doc.cells(last)
    if len(op.cells) > len(sources):
        raise _refused("out_of_range", op.op, operation, f"the last row has {len(sources)} cells")
    row = last.makeelement(doc.q("tr"))
    for name, without in (("tblPrEx", frozenset()), ("trPr", frozenset({"tblHeader"}))):
        properties = last.find(doc.q(name))
        if properties is not None:
            row.append(_copy(properties, without=without))
    texts = list(op.cells) + [""] * (len(sources) - len(op.cells))
    for source, text in zip(sources, texts, strict=True):
        cell = row.makeelement(doc.q("tc"))
        properties = source.find(doc.q("tcPr"))
        if properties is not None:
            cell.append(_copy(properties, without=frozenset({"vMerge", "hMerge"})))
        first = source.find(doc.q("p"))
        paragraph_properties = first.find(doc.q("pPr")) if first is not None else None
        paragraph = _new_paragraph(
            doc, cell, None if paragraph_properties is None else _copy(paragraph_properties)
        )
        cell.append(paragraph)
        row.append(cell)
        _new_run(doc, cell[-1], _run_properties(doc, first, fields), text)
    _top(last, table).addnext(row)


ENGINE = DocxEngine()
