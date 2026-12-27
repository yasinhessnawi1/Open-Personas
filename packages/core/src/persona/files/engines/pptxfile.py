"""The pptx engine (D-FV0-13, and the T6 ruling of 2026-10-10).

An edit changes the slide parts it names and nothing else. Every other part of the package
keeps its uncompressed bytes (T4's package writer). A changed slide part is parsed and
serialized with lxml, so it is held to **C14N equality** outside the edited elements, with
its original XML declaration kept byte for byte (as for docx).

- **The parser is the only door** (:func:`parser`): every pptx part the engine reads goes
  through one hardened lxml parser that keeps blank text (python-pptx's own drops the
  whitespace LibreOffice writes between elements), resolves no entity, reaches no
  network, loads no DTD and has libxml2's size limits on. python-pptx's element classes
  are attached, so a run's ``text`` setter is python-pptx's own; ``pptx.Presentation``
  and python-pptx's save are never used, so no other part is rewritten.
- **Numbering.** Slides count from 1 in ``p:sldIdLst`` order, hidden slides included and
  marked. A shape is named by its ``p:cNvPr`` id, which stays with it when slides move;
  shapes inside group shapes are listed on their own. A text shape's paragraphs are its
  ``a:p`` elements and a paragraph's runs its ``a:r`` and ``a:fld`` children in order,
  all counting from 1; ``a:br`` is not a run. The read and the edits use the same walk.
- **Read, never edited:** a table's cell text. Not shown: chart text, SmartArt,
  pictures, media, comments, and shapes inside alternate content (``mc:AlternateContent``
  holds a choice and a fallback copy, and editing one would leave the other stale).
- **Notes** are read only through a slide's existing notes relationship: reading never
  makes a notes slide (python-pptx's ``notes_slide`` would).
- **Layouts** count from 1 across the deck's masters, in ``p:sldMasterIdLst`` and then
  ``p:sldLayoutIdLst`` order.
- **Edits.** ``replace_run_text`` sets the text with python-pptx's run setter; the run
  keeps its ``a:rPr``. A field (a slide number, a date) is refused as ``in_field``.
  Operations apply in order, and each one's numbers see what the earlier ones did.
- **add_slide** (T6b) adds one slide part, its relationship to the layout, a relationship
  from the presentation with a fresh id, a ``p:sldId`` with a fresh id (at least 256), a
  content-type override, and, on a deck with sections, the slide's id in the last section.
  Its shapes are the layout's placeholders cloned as python-pptx clones them (``p:ph``
  references only, no copied text; date, footer and slide number left to the layout), and
  a given title goes into the title placeholder (``layout_has_no_title`` without one).
  ``presentation.xml``, its relationships and the content types are byte splices.
- **move_slide** moves one ``p:sldId`` inside ``p:sldIdLst`` (a byte splice) and nothing
  else, so relationships, hidden slides and custom shows (which name slides by
  relationship id) are untouched; a deck with sections is refused (``deck_has_sections``).
- **Refused for the file** (the read says ``editable`` false): macros (``has_macros``), a
  signed package (``signed``), Strict Open XML (``strict_ooxml``), a password to modify
  (``p:modifyVerifier``, ``document_protected``); an encrypted file is ``encrypted``.
"""

from __future__ import annotations

import posixpath
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from persona.documents.errors import CorruptDocumentError
from persona.files.engines._ooxml import (
    CONTENT_TYPES,
    Element,
    Package,
    TextGuard,
    children,
    close_start,
    refuse_doctype,
    rels_name,
    require_spliceable,
    serialize_tree,
    splice,
    top_level,
    xml_escape,
)
from persona.files.engines._text import cut, within_read_budget
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_RENDER_BYTES, MAX_WINDOW_ITEMS
from persona.files.operations import AddSlide, MoveSlide, PptxReplaceRunText
from persona.files.ports import EngineOutput
from persona.files.reads import (
    LayoutRead,
    PptxRead,
    RenderedText,
    RunRead,
    ShapeParagraph,
    ShapeRead,
    SlideRead,
)
from persona.files.windows import SlideWindow

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.files.operations import FileEdit
    from persona.files.reads import FileRead
    from persona.files.refusals import DamageReason, UnsupportedReason
    from persona.files.windows import ReadWindow

__all__ = ["ENGINE", "LIMITS", "PptxEngine", "parser"]

_Structural = TypeVar("_Structural", AddSlide, MoveSlide)

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
STRICT_P = "http://purl.oclc.org/ooxml/presentationml/main"
STRICT_A = "http://purl.oclc.org/ooxml/drawingml/main"
STRICT_R = "http://purl.oclc.org/ooxml/officeDocument/relationships"
P14 = "http://schemas.microsoft.com/office/powerpoint/2010/main"

LIMITS: tuple[str, ...] = (
    "Slides count from 1 in the deck's order; hidden slides are counted and marked.",
    "A shape is named by its id in the file, which stays the same when slides move; "
    "shapes inside groups are listed on their own.",
    "A shape's paragraphs and a paragraph's runs count from 1. A field (a slide number, "
    "a date) counts as a run and is not edited; a line break is not a run.",
    "Only text shapes are edited. Tables are shown but not edited; chart text, SmartArt, "
    "pictures, media, comments and shapes inside alternate content are not shown.",
    "Notes are shown only for slides that have them; reading never adds notes.",
    "Text on layouts and masters (placeholder prompts, footers) is not shown or edited.",
    "Layouts count from 1 across the deck's masters, in order.",
    "A new slide gets its layout's placeholders, empty but for the title, and no notes; "
    "it goes at the end, and into the last section when the deck has sections.",
    "Slides are moved but never deleted; the slides of a deck with sections are not moved.",
    "The deck's properties (its slide count and titles) are not updated: the application "
    "rewrites them when the deck is next saved.",
)


def parser() -> Any:  # noqa: ANN401 - an lxml parser (no type stubs)
    """The one parser every pptx part goes through (T6 ruling): blank text kept, no entity
    resolved, no network, no DTD, libxml2's size and depth limits on, python-pptx's
    element classes attached."""
    from lxml import etree  # noqa: PLC0415 - the worker only
    from pptx.oxml import element_class_lookup  # noqa: PLC0415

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

    refuse_doctype(name, data, kind="pptx")
    try:
        return etree.fromstring(data, parser())
    except etree.XMLSyntaxError as exc:
        raise CorruptDocumentError(
            "this pptx file has an XML part the parser refuses",
            context={"format": "pptx", "reason": "malformed_xml", "part": name},
        ) from exc


def _local(element: Any) -> str:  # noqa: ANN401
    tag = element.tag
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _namespace(element: Any) -> str:  # noqa: ANN401
    tag = element.tag
    return tag[1:].split("}", 1)[0] if isinstance(tag, str) and tag.startswith("{") else ""


def _missing(what: str) -> CorruptDocumentError:
    return CorruptDocumentError(
        f"this pptx file has no {what}", context={"format": "pptx", "reason": "missing_part"}
    )


class _Deck:
    """A pptx package, its presentation part, and the slide parts read so far."""

    def __init__(self, data: bytes, *, editing: bool = False) -> None:
        self.package = Package(data, kind="pptx")
        office = next(
            (r for r in self.package.relationships("") if r.type_name == "officeDocument"),
            None,
        )
        part = self.package.find(office.target) if office is not None else None
        if part is None:
            raise _missing("presentation part")
        self.part = part
        self.root = parse(part, self.package.read(part))
        self.p = _namespace(self.root) or P
        self.strict = self.p == STRICT_P
        self.a = STRICT_A if self.strict else A
        self.r = STRICT_R if self.strict else R
        self.relationships = self.package.relationships(part)
        self._parsed: dict[str, tuple[Any, bytes]] = {}
        self.guard = TextGuard("pptx")
        self.editing = editing  # only an edit needs the snapshot its last check compares against

    def refresh(self) -> None:
        """Read the presentation part again, after an operation changed its bytes."""
        self.root = parse(self.part, self.package.read(self.part))
        self.relationships = self.package.relationships(self.part)

    def qp(self, name: str) -> str:
        return f"{{{self.p}}}{name}"

    def qa(self, name: str) -> str:
        return f"{{{self.a}}}{name}"

    # ----- parts ------------------------------------------------------------------------

    def tree(self, part: str) -> Any:  # noqa: ANN401
        """``part`` parsed once (edits change this tree)."""
        if part not in self._parsed:
            data = self.package.read(part)
            root = parse(part, data)
            self._parsed[part] = (root, data)
            if self.editing:
                self.guard.snapshot(part, list(root.iter(self.qa("p"))), self.runs, self.run_text)
        return self._parsed[part][0]

    def write_back(self, part: str) -> None:
        root, original = self._parsed[part]
        self.guard.check_untouched(part, self.runs, self.run_text)
        written = serialize_tree(root, original, kind="pptx")
        self.guard.check_written(part, root, written, parse)
        self.package.write(part, written)

    def _targets(self, source: str) -> dict[str, str]:
        return {r.id: r.target for r in self.package.relationships(source) if not r.external}

    def slides(self) -> list[tuple[Any, str]]:
        """Each ``p:sldId`` with its slide part, in the deck's order."""
        listed = self.root.find(self.qp("sldIdLst"))
        targets = self._targets(self.part)
        found = []
        for entry in listed if listed is not None else ():
            if entry.tag != self.qp("sldId"):
                continue
            part = self.package.find(targets.get(entry.get(f"{{{self.r}}}id", ""), ""))
            if part is None:
                raise _missing("slide part for a listed slide")
            found.append((entry, part))
        return found

    def related(self, part: str, type_name: str) -> str | None:
        for rel in self.package.relationships(part):
            if rel.type_name == type_name and not rel.external:
                stored = self.package.find(rel.target)
                if stored is not None:
                    return stored
        return None

    def layouts(self) -> list[str]:
        """Every layout part, numbered across the masters (the order ``add_slide`` uses)."""
        found: list[str] = []
        masters = self.root.find(self.qp("sldMasterIdLst"))
        targets = self._targets(self.part)
        for entry in masters if masters is not None else ():
            master = self.package.find(targets.get(entry.get(f"{{{self.r}}}id", ""), ""))
            if master is None:
                continue
            listed = self.tree(master).find(self.qp("sldLayoutIdLst"))
            layout_targets = self._targets(master)
            for item in listed if listed is not None else ():
                layout = self.package.find(layout_targets.get(item.get(f"{{{self.r}}}id", ""), ""))
                if layout is not None and layout not in found:
                    found.append(layout)
        return found

    def name(self, part: str) -> str:
        data = self.tree(part).find(self.qp("cSld"))
        return str(data.get("name", "")) if data is not None else ""

    def has_title(self, part: str) -> bool:
        return any(
            ph.get("type") in ("title", "ctrTitle") for ph in self.tree(part).iter(self.qp("ph"))
        )

    # ----- shapes -----------------------------------------------------------------------

    def shapes(self, slide: Any) -> list[Any]:  # noqa: ANN401
        """The slide's text shapes and tables in reading order, through group shapes,
        never into alternate content."""
        found: list[Any] = []

        def walk(container: Any) -> None:  # noqa: ANN401
            for child in container:
                if child.tag == self.qp("sp") and child.find(self.qp("txBody")) is not None:
                    found.append(child)
                elif child.tag == self.qp("grpSp"):
                    walk(child)
                elif child.tag == self.qp("graphicFrame") and self.table(child) is not None:
                    found.append(child)

        tree = slide.find(f"{self.qp('cSld')}/{self.qp('spTree')}")
        if tree is not None:
            walk(tree)
        return found

    def shape_id(self, shape: Any) -> tuple[int, str] | None:  # noqa: ANN401
        """The shape's ``p:cNvPr`` id and name, or None when the id is not a number."""
        for holder in shape:
            properties = holder.find(self.qp("cNvPr"))
            if properties is not None:
                value = str(properties.get("id", ""))
                if value.isascii() and value.isdigit():
                    return int(value), str(properties.get("name", ""))
                return None
        return None

    def table(self, frame: Any) -> Any | None:  # noqa: ANN401
        return frame.find(f".//{self.qa('graphicData')}/{self.qa('tbl')}")

    def paragraphs(self, shape: Any) -> list[Any]:  # noqa: ANN401
        body = shape.find(self.qp("txBody"))
        return [] if body is None else [c for c in body if c.tag == self.qa("p")]

    def runs(self, paragraph: Any) -> list[Any]:  # noqa: ANN401
        """A paragraph's runs: its ``a:r`` and ``a:fld`` children, in order."""
        return [c for c in paragraph if c.tag in (self.qa("r"), self.qa("fld"))]

    def run_text(self, run: Any) -> str:  # noqa: ANN401
        text = run.find(self.qa("t"))
        return "" if text is None or text.text is None else str(text.text)

    def text_of(self, paragraphs: list[Any]) -> str:
        return "\n".join("".join(self.run_text(r) for r in self.runs(p)) for p in paragraphs)

    def table_rows(self, frame: Any) -> list[tuple[str, ...]]:  # noqa: ANN401
        rows = []
        table = self.table(frame)
        for row in table if table is not None else ():
            if row.tag != self.qa("tr"):
                continue
            cells = []
            for cell in row:
                if cell.tag != self.qa("tc"):
                    continue
                body = cell.find(self.qa("txBody"))
                paragraphs = [] if body is None else [c for c in body if c.tag == self.qa("p")]
                cells.append(cut(self.text_of(paragraphs))[0])
            rows.append(tuple(cells))
        return rows

    def notes(self, slide_part: str) -> str | None:
        """The notes text, only through the slide's existing notes relationship."""
        part = self.related(slide_part, "notesSlide")
        if part is None:
            return None
        texts = []
        for shape in self.shapes(self.tree(part)):
            placeholder = shape.find(f".//{self.qp('ph')}")
            if placeholder is not None and placeholder.get("type") == "body":
                texts.append(self.text_of(self.paragraphs(shape)))
        return "\n".join(texts)

    # ----- the file ---------------------------------------------------------------------

    def has_sections(self) -> bool:
        return self.root.find(f".//{{{P14}}}sectionLst") is not None

    def damage(self) -> DamageReason | None:
        names = self.package.names()
        kinds = [(n.casefold(), self.package.content_type(n).casefold()) for n in names]
        if any(
            "vbaproject" in kind or "macroenabled" in kind or name.endswith("vbaproject.bin")
            for name, kind in kinds
        ) or any(r.type_name == "vbaProject" for r in self.relationships):
            return "has_macros"
        package_rels = self.package.relationships("")
        if any(r.type.endswith("digital-signature/origin") for r in package_rels) or any(
            name.startswith("_xmlsignatures/") for name, _ in kinds
        ):
            return "signed"
        if self.strict:
            return "strict_ooxml"
        if self.root.find(self.qp("modifyVerifier")) is not None:
            return "document_protected"
        return None


# ----- reading --------------------------------------------------------------------------


def _hidden(slide: Any) -> bool:  # noqa: ANN401
    """A slide left out of the slide show: ``show="0"`` on its ``p:sld``."""
    return str(slide.get("show", "1")).lower() in ("0", "false")


def _window(window: ReadWindow | None) -> SlideWindow:
    return window if isinstance(window, SlideWindow) else SlideWindow()


_SHARE = 0.8  # of the read's JSON bound, for slides; the rest is layouts and framing


class _Budget:
    """The read's running JSON size: once full, the read stops where it is."""

    def __init__(self) -> None:
        self.spent = 0
        self.full = False

    def take(self, value: str) -> bool:
        self.spent, fits = within_read_budget(self.spent, value, _SHARE)
        self.full = self.full or not fits
        return fits


def _shape_read(deck: _Deck, shape: Any, budget: _Budget) -> tuple[ShapeRead | None, bool]:  # noqa: ANN401
    """The shape as read (None without a numeric id), up to where the budget ran out, and
    whether a value was cut."""
    identity = deck.shape_id(shape)
    if identity is None:
        return None, False
    shape_id, name = identity
    name = cut(name)[0]
    if not budget.take(name):
        return None, False
    if shape.tag == deck.qp("graphicFrame"):
        rows = []
        for row in deck.table_rows(shape):
            if not budget.take(repr(row)):
                break
            rows.append(row)
        read = ShapeRead(
            shape_id=shape_id, name=name, paragraphs=(), table=tuple(rows), editable=False
        )
        return read, False
    paragraphs = []
    was_cut = False
    for number, paragraph in enumerate(deck.paragraphs(shape), start=1):
        if not budget.take(""):
            break
        runs = []
        for run_number, run in enumerate(deck.runs(paragraph), start=1):
            text, cut_here = cut(deck.run_text(run))
            if not budget.take(text):
                break
            was_cut = was_cut or cut_here
            runs.append(RunRead(number=run_number, text=text, truncated=cut_here))
        paragraphs.append(ShapeParagraph(number=number, runs=tuple(runs)))
        if budget.full:
            break
    return ShapeRead(shape_id=shape_id, name=name, paragraphs=tuple(paragraphs)), was_cut


class PptxEngine:
    kind: Literal["pptx"] = "pptx"

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        deck = _Deck(data)
        chosen = _window(window)
        slides = deck.slides()
        first = chosen.start - 1
        picked = slides[first : first + chosen.count]
        truncated = first + len(picked) < len(slides)
        budget = _Budget()
        shown: list[SlideRead] = []
        for offset, (_entry, part) in enumerate(picked):
            tree = deck.tree(part)
            shapes: list[ShapeRead] = []
            for shape in deck.shapes(tree):
                read, was_cut = _shape_read(deck, shape, budget)
                truncated = truncated or was_cut
                if read is not None:
                    shapes.append(read)
                if budget.full:
                    break
            notes = deck.notes(part)
            notes_text, notes_cut = cut(notes) if notes is not None else (None, False)
            if notes_text is not None and not budget.take(notes_text):
                notes_text = None
            if budget.full:
                truncated = True
                if shown:
                    break  # the window ends before this slide
            layout = deck.related(part, "slideLayout")
            shown.append(
                SlideRead(
                    number=first + offset + 1,
                    layout=deck.name(layout) if layout is not None else None,
                    hidden=_hidden(tree),
                    shapes=tuple(shapes),
                    notes=notes_text,
                )
            )
            truncated = truncated or notes_cut
            if budget.full:
                break  # the first slide, shown in part rather than not at all
        layout_parts = deck.layouts()[:MAX_WINDOW_ITEMS]
        layouts = tuple(
            LayoutRead(number=n, name=cut(deck.name(part))[0], has_title=deck.has_title(part))
            for n, part in enumerate(layout_parts, start=1)
        )
        reason = deck.damage()
        extra: dict[str, Any] = {}
        if reason is not None:
            extra = {"editable": False, "not_editable_reason": reason}
        return PptxRead(
            total_slides=len(slides),
            window=chosen,
            slides=tuple(shown),
            layouts=layouts,
            has_sections=deck.has_sections(),
            truncated=truncated,
            limits=LIMITS,
            **extra,
        )

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        deck = _Deck(data)
        chosen = _window(window)
        slides = deck.slides()
        first = chosen.start - 1
        header = f"{len(slides)} slides\n"
        parts, size, shown = [header], len(header.encode()), 0
        for offset, (_entry, part) in enumerate(slides[first : first + chosen.count]):
            tree = deck.tree(part)
            hidden = " (hidden)" if _hidden(tree) else ""
            lines = [f"Slide {first + offset + 1}{hidden}"]
            for shape in deck.shapes(tree):
                identity = deck.shape_id(shape)
                label = f"  #{identity[0]} {identity[1]}" if identity else "  #?"
                if shape.tag == deck.qp("graphicFrame"):
                    for row in deck.table_rows(shape):
                        lines.append(f"{label} | " + " | ".join(row))
                    continue
                for paragraph in deck.paragraphs(shape):
                    text = "".join(deck.run_text(r) for r in deck.runs(paragraph))
                    lines.append(f"{label}: {cut(text)[0]}")
            notes = deck.notes(part)
            if notes:
                lines.append(f"  notes: {cut(notes)[0]}")
            block = "\n".join(lines) + "\n"
            size += len(block.encode("utf-8"))
            if size > MAX_RENDER_BYTES:
                break
            parts.append(block)
            shown += 1
        more = first + shown < len(slides)
        return RenderedText(
            kind="pptx",
            text="".join(parts),
            truncated=more,
            next_window=SlideWindow(start=first + shown + 1, count=chosen.count) if more else None,
        )

    # ----- editing --------------------------------------------------------------------

    def apply(self, data: bytes, edit: FileEdit) -> EngineOutput:
        operations = getattr(edit, "operations", ())
        if not operations:
            return EngineOutput(data=data, changed=False)
        deck = _Deck(data, editing=True)
        reason = deck.damage()
        if reason is not None:
            raise FileEditWouldDamageError(kind="pptx", reason=reason)
        touched: list[str] = []
        for number, op in enumerate(operations, start=1):
            if isinstance(op, PptxReplaceRunText):
                part = _replace_run_text(deck, op, number)
                if part not in touched:
                    touched.append(part)
            elif isinstance(op, AddSlide):
                _numbered(_add_slide, deck, op, number)
            elif isinstance(op, MoveSlide):
                _numbered(_move_slide, deck, op, number)
            else:  # pragma: no cover - the edit's union admits nothing else
                msg = "not a pptx operation"
                raise TypeError(msg)
        for part in touched:
            deck.write_back(part)
        if not deck.package.changed:
            return EngineOutput(data=data, changed=False)
        deck.package.check_changed_parts()  # never a malformed part: refuse instead
        out = deck.package.to_bytes()
        return EngineOutput(data=out, changed=out != data)


def _numbered(
    run: Callable[[_Deck, _Structural, int], object], deck: _Deck, op: _Structural, number: int
) -> None:
    """Run a structural operation; a refusal from the shared byte scanner (which knows no
    operation) is given this one's name and number."""
    try:
        run(deck, op, number)
    except UnsupportedFileOperationError as exc:
        if exc.operation_number is not None:
            raise
        detail = str(exc.context.get("detail", ""))
        raise _refused(exc.reason, op.op, number, detail) from exc


def _refused(
    reason: UnsupportedReason, op: str, number: int, detail: str = ""
) -> UnsupportedFileOperationError:
    return UnsupportedFileOperationError(
        kind="pptx", reason=reason, op=op, operation_number=number, detail=detail
    )


def _replace_run_text(deck: _Deck, op: PptxReplaceRunText, operation: int) -> str:
    slides = deck.slides()
    if op.slide > len(slides):
        raise _refused("out_of_range", op.op, operation, f"the deck has {len(slides)} slides")
    part = slides[op.slide - 1][1]
    matches = [
        s for s in deck.shapes(deck.tree(part)) if (deck.shape_id(s) or (None,))[0] == op.shape_id
    ]
    if not matches:
        raise _refused(
            "out_of_range", op.op, operation, f"slide {op.slide} has no text shape {op.shape_id}"
        )
    if len(matches) > 1:
        raise _refused(
            "unsupported_layout", op.op, operation, "two shapes on that slide share the id"
        )
    shape = matches[0]
    if shape.tag != deck.qp("sp"):
        raise _refused("unsupported_layout", op.op, operation, "a table is read, not edited")
    paragraphs = deck.paragraphs(shape)
    if op.paragraph > len(paragraphs):
        raise _refused(
            "out_of_range", op.op, operation, f"the shape has {len(paragraphs)} paragraphs"
        )
    runs = deck.runs(paragraphs[op.paragraph - 1])
    if op.run > len(runs):
        raise _refused("out_of_range", op.op, operation, f"the paragraph has {len(runs)} runs")
    run = runs[op.run - 1]
    if run.tag == deck.qa("fld"):
        raise _refused("in_field", op.op, operation, "a slide number or date fills itself in")
    if run.find(deck.qa("t")) is None:
        raise _refused("unsupported_layout", op.op, operation, "the run has no text element")
    run.text = op.text  # python-pptx's run setter: the a:t text, the a:rPr kept
    deck.guard.touched.add(run)
    return part


# ----- adding and moving slides (T6b) ---------------------------------------------------

_SLIDE_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
_RELS_TYPE = "application/vnd.openxmlformats-package.relationships+xml"
_DECLARATION = b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
#: Placeholders a new slide does not get: python-pptx leaves these to the layout too.
_LATENT = frozenset({"dt", "ftr", "sldNum"})
#: Placeholder types that get a text frame (python-pptx's ``new_placeholder_sp``).
_WITH_TEXT = frozenset({"title", "ctrTitle", "subTitle", "body", "obj"})
#: python-pptx's ``ph_basename``: a new placeholder's name, before its number.
_PLACEHOLDER_NAMES = {
    "clipArt": "ClipArt Placeholder",
    "body": "Text Placeholder",
    "ctrTitle": "Title",
    "chart": "Chart Placeholder",
    "hdr": "Header Placeholder",
    "media": "Media Placeholder",
    "obj": "Content Placeholder",
    "dgm": "SmartArt Placeholder",
    "pic": "Picture Placeholder",
    "subTitle": "Subtitle",
    "tbl": "Table Placeholder",
    "title": "Title",
}
_MIN_SLIDE_ID = 256
_MAX_SLIDE_ID = 2_147_483_647


def _attr(value: str) -> str:
    return xml_escape(value, attribute=True)


def _placeholders(deck: _Deck, layout: str) -> list[tuple[str, str, str, str, str]]:
    """The layout's placeholders a new slide clones, in z-order, as python-pptx clones
    them: (type, idx, orient, sz, name) with the attribute defaults left out."""
    tree = deck.tree(layout).find(f"{deck.qp('cSld')}/{deck.qp('spTree')}")
    found = []
    for shape in tree if tree is not None else ():
        holder = shape[0] if len(shape) else None
        ph = holder.find(f"{deck.qp('nvPr')}/{deck.qp('ph')}") if holder is not None else None
        if ph is None:
            continue
        kind = str(ph.get("type", "obj"))
        if kind in _LATENT:
            continue
        orient = str(ph.get("orient", "horz"))
        base = _PLACEHOLDER_NAMES.get(kind, "Placeholder")
        found.append(
            (
                kind,
                str(ph.get("idx", "0")),
                orient,
                str(ph.get("sz", "full")),
                f"Vertical {base}" if orient == "vert" else base,
            )
        )
    return found


def _new_slide(deck: _Deck, layout: str, title: str | None) -> bytes:
    """A slide part like python-pptx's ``add_slide``: the layout's placeholders by
    ``p:ph`` reference only, and the title written into the title placeholder."""
    shapes = []
    names: set[str] = set()
    titled = False
    for number, (kind, idx, orient, size, base) in enumerate(_placeholders(deck, layout), 2):
        attributes = "".join(
            f' {name}="{_attr(value)}"'
            for name, value, default in (
                ("type", kind, "obj"),
                ("idx", idx, "0"),
                ("orient", orient, "horz"),
                ("sz", size, "full"),
            )
            if value != default
        )
        suffix = number - 1
        while f"{base} {suffix}" in names:
            suffix += 1
        name = f"{base} {suffix}"
        names.add(name)
        body = ""
        if kind in _WITH_TEXT:
            paragraph = "<a:p/>"
            if title is not None and not titled and kind in ("title", "ctrTitle"):
                titled = True
                paragraph = f"<a:p><a:r><a:t>{xml_escape(title)}</a:t></a:r></a:p>"
            body = f"<p:txBody><a:bodyPr/><a:lstStyle/>{paragraph}</p:txBody>"
        shapes.append(
            f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="{_attr(name)}"/><p:cNvSpPr>'
            f'<a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr><p:ph{attributes}/></p:nvPr>'
            f"</p:nvSpPr><p:spPr/>{body}</p:sp>"
        )
    return (
        _DECLARATION
        + (
            f'<p:sld xmlns:a="{deck.a}" xmlns:p="{deck.p}" xmlns:r="{deck.r}"><p:cSld><p:spTree>'
            '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            f"<p:grpSpPr/>{''.join(shapes)}</p:spTree></p:cSld><p:clrMapOvr>"
            "<a:masterClrMapping/></p:clrMapOvr></p:sld>"
        ).encode()
    )


def _free_name(package: Package, pattern: str) -> str:
    number = 1
    while package.find(pattern % number) is not None:
        number += 1
    return pattern % number


def _free_rel_id(package: Package, source: str) -> str:
    used = {r.id for r in package.relationships(source)}
    number = 1
    while f"rId{number}" in used:
        number += 1
    return f"rId{number}"


def _free_slide_id(used: list[int]) -> int:
    """python-pptx's rule: one past the largest id in use, from 256; past the largest id a
    deck may hold, the lowest free one."""
    simple = max([_MIN_SLIDE_ID - 1, *used]) + 1
    if simple <= _MAX_SLIDE_ID:
        return simple
    taken = set(used)
    return next(n for n in range(_MIN_SLIDE_ID, _MAX_SLIDE_ID + 1) if n not in taken)


def _append_child(data: bytes, name: str, element: bytes, operation: int) -> bytes:
    """``data`` with ``element`` added as the root's last child (bytes spliced)."""
    require_spliceable(name, data, kind="pptx")
    root, _, close = top_level(data, kind="pptx")
    if root.empty:
        raise _refused("unsupported_layout", "add_slide", operation, f"{name} is empty")
    return splice(data, [(close, close, element)])


def _r_prefix(deck: _Deck) -> tuple[str, str]:
    """The prefix ``presentation.xml``'s root binds to the relationships namespace, and a
    local declaration to add when the root binds none."""
    for prefix, uri in deck.root.nsmap.items():
        if uri == deck.r and prefix:
            return str(prefix), ""
    return "r", f' xmlns:r="{deck.r}"'


def _find(data: bytes, parent: Element, local_name: bytes) -> list[Element]:
    return [c for c in children(data, parent, kind="pptx") if c.open.local == local_name]


def _with_child(data: bytes, parent: Element, element: bytes) -> bytes:
    """``element`` added as ``parent``'s last child (an empty parent is opened)."""
    if parent.open.empty:
        tag = parent.open
        opened = b"<" + tag.qname + tag.attrs + b">" + element + b"</" + tag.qname + b">"
        return splice(data, [(tag.start, tag.end, opened)])
    close = close_start(data, parent)
    return splice(data, [(close, close, element)])


def _add_to_presentation(deck: _Deck, slide_id: int, rel_id: str, operation: int) -> None:
    """The new ``p:sldId`` at the end of ``p:sldIdLst``, and in the last section if the deck
    has sections (a slide added at the end belongs to the last one)."""
    data = deck.package.read(deck.part)
    require_spliceable(deck.part, data, kind="pptx")
    root, top, _ = top_level(data, kind="pptx")
    prefix, declaration = _r_prefix(deck)
    p = root.prefix
    entry = f'<{p.decode()}sldId id="{slide_id}" {prefix}:id="{rel_id}"{declaration}/>'.encode()
    listed = next((c for c in top if c.open.local == b"sldIdLst"), None)
    if listed is not None:
        data = _with_child(data, listed, entry)
    else:  # no slides yet: the list goes after the master lists that precede it
        before = (b"sldMasterIdLst", b"notesMasterIdLst", b"handoutMasterIdLst")
        anchor = max((c.end for c in top if c.open.local in before), default=root.end)
        lst = b"<" + p + b"sldIdLst>" + entry + b"</" + p + b"sldIdLst>"
        data = splice(data, [(anchor, anchor, lst)])
    if deck.has_sections():
        data = _add_to_last_section(data, slide_id, operation)
    deck.package.write(deck.part, data)


def _add_to_last_section(data: bytes, slide_id: int, operation: int) -> bytes:
    _, top, _ = top_level(data, kind="pptx")
    sections: list[Element] = []
    for extensions in (c for c in top if c.open.local == b"extLst"):
        for extension in _find(data, extensions, b"ext"):
            for section_list in _find(data, extension, b"sectionLst"):
                sections.extend(_find(data, section_list, b"section"))
    if not sections:
        return data
    listed = _find(data, sections[-1], b"sldIdLst")
    if not listed:
        raise _refused(
            "unsupported_layout", "add_slide", operation, "the last section lists no slides"
        )
    prefix = listed[0].open.prefix.decode()
    return _with_child(data, listed[0], f'<{prefix}sldId id="{slide_id}"/>'.encode())


def _add_slide(deck: _Deck, op: AddSlide, operation: int) -> None:
    layouts = deck.layouts()
    if op.layout > len(layouts):
        raise _refused("out_of_range", op.op, operation, f"the deck has {len(layouts)} layouts")
    layout = layouts[op.layout - 1]
    if op.title is not None and not any(
        kind in ("title", "ctrTitle") for kind, *_ in _placeholders(deck, layout)
    ):
        raise _refused("layout_has_no_title", op.op, operation)
    package = deck.package
    part = _free_name(package, "ppt/slides/slide%d.xml")
    package.write(part, _new_slide(deck, layout, op.title))
    target = posixpath.relpath(layout, posixpath.dirname(part))
    package.write(
        rels_name(part),
        _DECLARATION
        + (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            f'relationships"><Relationship Id="rId1" Type="{_rel_type(deck, "slideLayout")}"'
            f' Target="{_attr(target)}"/></Relationships>'
        ).encode(),
    )
    rel_id = _free_rel_id(package, deck.part)
    presentation_rels = rels_name(deck.part)
    package.write(
        presentation_rels,
        _append_child(
            package.read(presentation_rels),
            presentation_rels,
            (
                f'<Relationship Id="{rel_id}" Type="{_rel_type(deck, "slide")}" '
                f'Target="{_attr(posixpath.relpath(part, posixpath.dirname(deck.part)))}"/>'
            ).encode(),
            operation,
        ),
    )
    types = package.read(CONTENT_TYPES)
    overrides = f'<Override PartName="/{part}" ContentType="{_SLIDE_TYPE}"/>'
    if package.content_type(rels_name(part)) == "":
        overrides += f'<Override PartName="/{rels_name(part)}" ContentType="{_RELS_TYPE}"/>'
    package.write(CONTENT_TYPES, _append_child(types, CONTENT_TYPES, overrides.encode(), operation))
    used = [int(str(e.get("id", "0"))) for e, _ in deck.slides() if str(e.get("id", "")).isdigit()]
    _add_to_presentation(deck, _free_slide_id(used), rel_id, operation)
    deck.refresh()


def _rel_type(deck: _Deck, name: str) -> str:
    """The relationship type URI for ``name``, in the deck's own flavour."""
    for rel in deck.relationships:
        if rel.type_name == "slideMaster":
            return rel.type.rsplit("/", 1)[0] + "/" + name
    return f"{R}/{name}"


def _move_slide(deck: _Deck, op: MoveSlide, operation: int) -> None:
    if deck.has_sections():
        raise _refused("deck_has_sections", op.op, operation)
    slides = deck.slides()
    if op.slide > len(slides) or op.to_position > len(slides):
        raise _refused("out_of_range", op.op, operation, f"the deck has {len(slides)} slides")
    if op.slide == op.to_position:
        return
    data = deck.package.read(deck.part)
    require_spliceable(deck.part, data, kind="pptx")
    _, top, _ = top_level(data, kind="pptx")
    listed = next(c for c in top if c.open.local == b"sldIdLst")
    entries = _find(data, listed, b"sldId")
    moving = entries[op.slide - 1]
    rest = [e for e in entries if e is not moving]
    anchor = (
        rest[op.to_position - 1].open.start
        if op.to_position <= len(rest)
        else close_start(data, listed)
    )
    piece = data[moving.open.start : moving.end]
    data = splice(data, [(moving.open.start, moving.end, b""), (anchor, anchor, piece)])
    deck.package.write(deck.part, data)
    deck.refresh()


ENGINE = PptxEngine()
