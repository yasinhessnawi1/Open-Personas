"""The xlsx engine (D-FV0-12 and D-FV0-13, as amended by the T4 ruling of 2026-10-10).

An edit changes the package directly: only the parts an operation names change, and only
the bytes it means to (``_ooxml``, ``_sheetxml``). Nothing is loaded into a spreadsheet
library and saved again, so nothing the library does not model is lost.

- **Read:** every sheet (name, number, used range, hidden), and a window of cells in A1
  references: the value, or the formula and the value Excel last cached for it. Dates are
  ISO 8601 text from the workbook's own epoch. One read of the sheet's bytes gives both
  formula and cached value; openpyxl is used read-only, for its number format and date
  helpers, inside the worker only.
- **Edit:** ``set_cells``. A value is text, a number, true or false (None empties the cell
  and keeps its style); text that starts with ``=`` is text. A formula only ever comes from
  the formula field, and nothing evaluates it.
- **Recalculation (D-FV0-12):** after ``set_cells``, ``calcChain.xml`` goes (with its
  relationship and content type), ``fullCalcOnLoad`` is set, and no formula cell, nor any
  cell of an array formula's range, keeps a cached value: no viewer shows a stale one.
- **Refused for the whole file:** macros (``workbook_has_macros``); charts, images, shapes,
  form controls or embedded objects (``workbook_has_drawings``); Strict Open XML
  (``strict_ooxml``). All three are found in the package's parts (content types,
  relationships, part names), never from what a library kept after loading. A password to
  modify (``fileSharing`` with ``reservationPassword`` or a hash) is ``document_protected``;
  a ``fileSharing`` that only recommends opening read-only is not.
- **Refused for a cell:** inside an array formula or data table (``in_array_formula``); a
  shared formula's master (``shared_formula_master``); a table's header row
  (``table_header``); inside a pivot table (``in_pivot_table``); hidden under a merged range
  (``merged_cell``, naming the range's top left cell); past Excel's grid
  (``out_of_range``). A part the byte scanner should not trust is ``unsupported_layout``.
"""

from __future__ import annotations

import bisect
import io
import posixpath
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from xml.etree import ElementTree

from persona.documents.errors import CorruptDocumentError
from persona.files.engines._celldates import CellDates, looks_like_a_date
from persona.files.engines._ooxml import (
    CONTENT_TYPES,
    MAX_COLUMNS,
    MAX_ROWS,
    Element,
    Package,
    Tag,
    a1,
    attributes,
    children,
    close_start,
    local,
    parse_part,
    parse_range,
    parse_ref,
    refuse_doctype,
    rels_name,
    require_spliceable,
    splice,
    top_level,
    with_attributes,
    xml_escape,
    xml_unescape,
    xstring_unescape,
)
from persona.files.engines._sheetxml import NewValue, RawCell, SheetXml, slow_window
from persona.files.engines._text import cut, within_read_budget
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_RENDER_BYTES, MAX_WINDOW_CELLS
from persona.files.operations import AddSheet, RenameSheet, SetCells
from persona.files.ports import EngineOutput
from persona.files.reads import CellRead, RenderedText, SheetInfo, XlsxRead
from persona.files.windows import CellWindow

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.files.operations import FileEdit
    from persona.files.reads import CellScalar, FileRead
    from persona.files.refusals import DamageReason, UnsupportedReason
    from persona.files.windows import ReadWindow

__all__ = ["ENGINE", "LIMITS", "XlsxEngine"]

#: D-FV0-12's stated limit, in every xlsx read.
RECALCULATION_LIMIT = (
    "Formulas show no value in viewers that do not calculate, until the file is opened in a "
    "spreadsheet application."
)
#: Adding or renaming a sheet leaves docProps/app.xml as it was (T4b ruling).
APP_PROPERTIES_LIMIT = (
    "Adding or renaming a sheet does not update the file's summary properties (the sheet "
    "list in docProps/app.xml); Excel rewrites them when it saves, and nothing reads sheet "
    "names from them."
)
LIMITS: tuple[str, ...] = (
    RECALCULATION_LIMIT,
    "After an edit that writes cells, no formula in the workbook keeps its cached value; a "
    "spreadsheet application recalculates them all when it opens the file.",
    "Dates and times are shown as ISO 8601 text, counted from the workbook's own epoch "
    "(1900, or 1904 when the workbook uses it).",
    "A date or time is stored as one only when it is written exactly as a read shows it "
    "(2026-10-10, 2026-10-10T09:30:00, 09:30:00) into a cell that already has a date or time "
    "format; anywhere else it is stored as text, and the read then names the cell as text.",
    "A formula is written in the form the file stores: English function names, commas between "
    "arguments and a point in decimals.",
    "A merged range takes a value only in its top left cell.",
    "Cells are named in A1 style; rows and sheet numbers count from 1. Styles, number "
    "formats, comments and objects are not shown.",
    "A written cell keeps its style and a new cell has none; text that starts with = is "
    "written as text, and only the formula field writes a formula.",
    APP_PROPERTIES_LIMIT,
)

#: ``fileSharing`` attributes that carry a password to modify (legacy, then hashed).
_MODIFY_PASSWORD_ATTRIBUTES = ("reservationPassword", "algorithmName", "hashValue")
_STRICT_MAIN = "http://purl.oclc.org/ooxml/spreadsheetml/main"
_MACRO_TYPES = ("vbaproject", "macroenabled", "macrosheet", "dialogsheet")
_DRAWING_TYPES = (
    "drawing+xml",
    "drawingml",
    "chartsheet",
    "image/",
    "chartstyle",
    "chartcolorstyle",
    "oleobject",
    "activex",
    "controlproperties",
    "model3d",
    "slicer",
    "timeline",
    "webextension",
    "inkml",
)
_DRAWING_FOLDERS = (
    "xl/drawings/",
    "xl/charts/",
    "xl/media/",
    "xl/embeddings/",
    "xl/activex/",
    "xl/ctrlprops/",
    "xl/chartsheets/",
)
_MACRO_FOLDERS = ("xl/macrosheets/", "xl/dialogsheets/")
_VML_OBJECT = re.compile(rb"""ObjectType\s*=\s*["']?([A-Za-z]+)""")
_FORMULA_TAG = re.compile(rb"<(?:[A-Za-z_][\w.\-]*:)?f[\s/>]")
_INTEGER = re.compile(r"-?[0-9]+")
_SHEET_PROTECTION = re.compile(
    rb"<(?:[A-Za-z_][\w.\-]*:)?sheetProtection\b[^>]*\ssheet\s*=\s*[\"'](?:1|true)[\"']"
)
#: workbook.xml children that come after ``calcPr``, in the schema's order.
_AFTER_CALC_PR = {
    b"oleSize",
    b"customWorkbookViews",
    b"pivotCaches",
    b"smartTagPr",
    b"smartTagTypes",
    b"webPublishing",
    b"fileRecoveryPr",
    b"webPublishObjects",
    b"extLst",
}


@dataclass
class SheetEntry:
    name: str
    number: int
    kind: str  # worksheet, chartsheet, dialogsheet, macrosheet
    part: str | None
    hidden: bool


@dataclass
class _Styles:
    formats: list[int] = field(default_factory=list)  # numFmtId per cellXfs index
    codes: dict[int, str] = field(default_factory=dict)
    locked: list[bool] = field(default_factory=list)  # per cellXfs index

    def is_locked(self, index: int) -> bool:
        """A cell format is locked unless it says otherwise, as Excel has it."""
        return self.locked[index] if 0 <= index < len(self.locked) else True


class Workbook:
    """A workbook's package and what its workbook part says."""

    def __init__(self, data: bytes) -> None:
        self.package = Package(data)
        office = next(
            (r for r in self.package.relationships("") if r.type_name == "officeDocument"),
            None,
        )
        if office is None or self.package.find(office.target) is None:
            raise CorruptDocumentError(
                "this workbook has no workbook part",
                context={"format": "xlsx", "reason": "missing_part"},
            )
        self.part = self.package.find(office.target) or office.target
        root = parse_part(self.part, self.package.read(self.part))
        self.strict = root.tag.startswith("{" + _STRICT_MAIN + "}")
        self.date1904 = False
        #: ``workbookProtection lockStructure``: no sheet may be added or renamed.
        self.structure_locked = False
        #: ``fileSharing`` with a password: the author asked for one before any change.
        self.password_to_modify = False
        self.relationships = {r.id: r for r in self.package.relationships(self.part)}
        self.sheets: list[SheetEntry] = []
        for child in root:
            if local(child.tag) == "workbookPr":
                self.date1904 = child.get("date1904", "").lower() in ("1", "true")
            if local(child.tag) == "fileSharing":
                self.password_to_modify = any(
                    child.get(name) for name in _MODIFY_PASSWORD_ATTRIBUTES
                )
            if local(child.tag) == "workbookProtection":
                lock = child.get("lockStructure", "").lower()
                self.structure_locked = lock in ("1", "true")
            if local(child.tag) != "sheets":
                continue
            for number, sheet in enumerate(child, start=1):
                rel_id = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), None)
                rel = self.relationships.get(rel_id or "")
                part = None if rel is None or rel.external else self.package.find(rel.target)
                self.sheets.append(
                    SheetEntry(
                        name=sheet.get("name", ""),
                        number=number,
                        kind=rel.type_name.removeprefix("xl").lower() if rel else "unknown",
                        part=part,
                        hidden=sheet.get("state", "visible") in ("hidden", "veryHidden"),
                    )
                )
        self._xml: dict[str, SheetXml | None] = {}
        if not self.sheets:
            raise CorruptDocumentError(
                "this workbook has no sheets", context={"format": "xlsx", "reason": "no_sheets"}
            )

    # ----- what the package holds -------------------------------------------------------

    def damage(self) -> DamageReason | None:
        names = self.package.names()
        folded = [(n, n.casefold(), self.package.content_type(n).casefold()) for n in names]
        package_rels = self.package.relationships("")
        if any(
            any(t in kind for t in _MACRO_TYPES)
            or name.startswith(_MACRO_FOLDERS)
            or name.endswith("vbaproject.bin")
            for _, name, kind in folded
        ):
            return "workbook_has_macros"
        for stored, name, kind in folded:
            vml = "vmldrawing" in kind or name.endswith(".vml")  # comment boxes use VML too
            if not vml and (
                any(t in kind for t in _DRAWING_TYPES) or name.startswith(_DRAWING_FOLDERS)
            ):
                return "workbook_has_drawings"
            if vml:
                shapes = self.package.read(stored)
                kinds = {m.group(1).lower() for m in _VML_OBJECT.finditer(shapes)}
                if kinds - {b"note"} or b"imagedata" in shapes.lower():
                    return "workbook_has_drawings"
        if any(r.type.endswith("digital-signature/origin") for r in package_rels) or any(
            name.startswith("_xmlsignatures/") for _, name, _ in folded
        ):
            return "signed"
        if self.strict:
            return "strict_ooxml"
        if self.password_to_modify:
            return "document_protected"
        return None

    def sheet_xml(self, part: str) -> SheetXml | None:
        """The part as the byte scanner sees it, or None when the scanner must not trust it
        (read those through the slow, exact path; an edit refuses them)."""
        if part not in self._xml:
            data = self.package.read(part)
            try:
                require_spliceable(part, data)
                self._xml[part] = SheetXml(data)
            except UnsupportedFileOperationError:
                self._xml[part] = None
        return self._xml[part]

    def sheet(self, name: str) -> SheetEntry | None:
        exact = next((s for s in self.sheets if s.name == name), None)
        if exact is not None:
            return exact
        return next((s for s in self.sheets if s.name.casefold() == name.casefold()), None)

    def related(self, part: str, type_name: str) -> list[str]:
        found = []
        for rel in self.package.relationships(part):
            if rel.type_name == type_name and not rel.external:
                stored = self.package.find(rel.target)
                if stored is not None:
                    found.append(stored)
        return found

    def workbook_part(self, type_name: str) -> str | None:
        for rel in self.relationships.values():
            if rel.type_name == type_name and not rel.external:
                return self.package.find(rel.target)
        return None

    def styles(self) -> _Styles:
        styles = _Styles()
        part = self.workbook_part("styles")
        if part is None:
            return styles
        root = parse_part(part, self.package.read(part))
        base: list[bool] = []  # cellStyleXfs: the named styles a cell format can inherit from
        for child in root:
            if local(child.tag) == "cellStyleXfs":
                base = [_locked(item) is not False for item in child]
        for child in root:
            name = local(child.tag)
            if name == "numFmts":
                for item in child:
                    number = item.get("numFmtId", "")
                    if number.isdigit():
                        styles.codes[int(number)] = item.get("formatCode", "")
            elif name == "cellXfs":
                for item in child:
                    number = item.get("numFmtId", "0")
                    styles.formats.append(int(number) if number.isdigit() else 0)
                    own = _locked(item)
                    parent = item.get("xfId", "0")
                    index = int(parent) if parent.isdigit() else 0
                    inherited = base[index] if index < len(base) else True
                    styles.locked.append(own if own is not None else inherited)
        return styles

    def dates(self) -> CellDates:
        styles = self.styles()
        return CellDates(styles.formats, styles.codes, date1904=self.date1904)

    def shared_strings(self, needed: set[int]) -> dict[int, str]:
        part = self.workbook_part("sharedStrings")
        if part is None or not needed:
            return {}
        data = self.package.read(part)
        refuse_doctype(part, data)  # before streaming it
        found: dict[int, str] = {}
        index = -1
        last = max(needed)
        for _, element in ElementTree.iterparse(io.BytesIO(data), events=("end",)):
            if local(element.tag) != "si":
                continue
            index += 1
            if index in needed:
                found[index] = _string_item(element)
            element.clear()
            if index >= last:
                break
        return found


class _Sheets:
    """Adding and renaming sheets: workbook.xml, its relationships and the content types,
    each changed by splices."""

    def __init__(self, workbook: Workbook) -> None:
        self.workbook = workbook

    def _parts(self) -> tuple[bytes, list[Element], Element, list[Element]]:
        workbook = self.workbook
        data = workbook.package.read(workbook.part)
        require_spliceable(workbook.part, data)
        _, top, _ = top_level(data)
        sheets = next((e for e in top if e.open.local == b"sheets"), None)
        if sheets is None:
            raise _unsupported("unsupported_layout", "workbook", 0, "no sheets element")
        found = [e for e in children(data, sheets) if e.open.local == b"sheet"]
        return data, top, sheets, found

    def _refuse_if_locked(self, op: str, number: int) -> None:
        if self.workbook.structure_locked:
            raise _unsupported("workbook_protected", op, number)

    def add(self, name: str, position: int | None, *, number: int) -> None:
        workbook, package = self.workbook, self.workbook.package
        self._refuse_if_locked("add_sheet", number)
        if any(s.name.casefold() == name.casefold() for s in workbook.sheets):
            raise _unsupported("sheet_exists", "add_sheet", number, name)
        index = len(workbook.sheets) if position is None else position - 1
        if index > len(workbook.sheets):
            raise _unsupported(
                "out_of_range",
                "add_sheet",
                number,
                f"the workbook has {len(workbook.sheets)} sheets",
            )
        folder = posixpath.join(posixpath.dirname(workbook.part), "worksheets")
        count = 1
        while package.find(posixpath.join(folder, f"sheet{count}.xml")) is not None:
            count += 1
        part = posixpath.join(folder, f"sheet{count}.xml")
        ids = {r.id for r in package.relationships(workbook.part)}
        serial = 1
        while f"rId{serial}" in ids:
            serial += 1
        rel_id = f"rId{serial}"
        data, top, sheets, elements = self._parts()
        model = elements[0].open
        rel_attribute = next(
            (k for k in attributes(model.attrs) if k.endswith(":id")), "r:id"
        ).encode("utf-8")
        # The prefix may be declared on each sheet element instead of the root (openpyxl
        # does that): the new element declares it itself, with the namespace it maps to.
        rel_namespace = next(
            (k[1:].split("}", 1)[0] for k in _sheet_attributes(data, model) if k.endswith("}id")),
            _RELATIONSHIPS_NAMESPACE,
        )
        declaration = (
            b" xmlns:"
            + rel_attribute.split(b":", 1)[0]
            + b'="'
            + xml_escape(rel_namespace, attribute=True).encode("utf-8")
            + b'"'
        )
        taken = [attributes(e.open.attrs).get("sheetId", "") for e in elements]
        sheet_id = max((int(t) for t in taken if t.isascii() and t.isdigit()), default=0) + 1
        prefix = model.qname[: len(model.qname) - len(b"sheet")]
        new_sheet = (
            b"<"
            + prefix
            + b"sheet"
            + declaration
            + b' name="'
            + xml_escape(name, attribute=True).encode("utf-8")
            + b'" sheetId="'
            + str(sheet_id).encode()
            + b'" '
            + rel_attribute
            + b'="'
            + rel_id.encode()
            + b'"/>'
        )
        at = elements[index].open.start if index < len(elements) else close_start(data, sheets)
        changes = [(at, at, new_sheet)]
        for element in top:
            if element.open.local == b"definedNames":
                for defined in children(data, element):
                    value = attributes(defined.open.attrs).get("localSheetId", "")
                    if value.isascii() and value.isdigit() and int(value) >= index:
                        changes.append(
                            (
                                defined.open.start,
                                defined.open.end,
                                with_attributes(
                                    defined.open, {b"localSheetId": str(int(value) + 1)}
                                ),
                            )
                        )
            if element.open.local == b"bookViews":
                for view in children(data, element):
                    attrs = attributes(view.open.attrs)
                    # The active tab stays the same sheet; the tab bar's first shown tab
                    # moves only when the new sheet goes before it.
                    shifted = {
                        key.encode(): str(int(attrs[key]) + 1)
                        for key, at_or_after in (("activeTab", True), ("firstSheet", False))
                        if attrs.get(key, "").isascii()
                        and attrs.get(key, "").isdigit()
                        and (int(attrs[key]) >= index if at_or_after else int(attrs[key]) > index)
                        and index < len(workbook.sheets)
                    }
                    if shifted:
                        changes.append(
                            (view.open.start, view.open.end, with_attributes(view.open, shifted))
                        )
        package.write(workbook.part, splice(data, changes))
        existing = next((s for s in workbook.sheets if s.kind == "worksheet" and s.part), None)
        rel_type = next(
            (r.type for r in package.relationships(workbook.part) if r.type_name == "worksheet"),
            _WORKSHEET_REL,
        )
        content_type = package.content_type(existing.part) if existing and existing.part else ""
        rels = rels_name(workbook.part)
        target = posixpath.relpath(part, posixpath.dirname(workbook.part))
        package.write(
            rels,
            _appended(
                package.read(rels),
                rels,
                b"Relationship",
                (
                    f'Id="{rel_id}" Type="{xml_escape(rel_type, attribute=True)}" '
                    f'Target="{xml_escape(target, attribute=True)}"'
                ),
            ),
        )
        package.write(
            CONTENT_TYPES,
            _appended(
                package.read(CONTENT_TYPES),
                CONTENT_TYPES,
                b"Override",
                (
                    f'PartName="/{xml_escape(part, attribute=True)}" '
                    f'ContentType="{xml_escape(content_type or _WORKSHEET_TYPE, attribute=True)}"'
                ),
            ),
        )
        package.write(part, _NEW_SHEET)
        workbook.relationships = {r.id: r for r in package.relationships(workbook.part)}
        workbook.sheets.insert(index, SheetEntry(name, 0, "worksheet", part, hidden=False))
        for n, entry in enumerate(workbook.sheets, start=1):
            entry.number = n

    def rename(self, sheet: str, new_name: str, *, number: int, pending: list[str]) -> None:
        """Rename a sheet nothing refers to: no part, and none of ``pending``, the formulas
        this edit has yet to write."""
        workbook = self.workbook
        entry = workbook.sheet(sheet)
        if entry is None:
            raise _unsupported("no_such_sheet", "rename_sheet", number, sheet)
        self._refuse_if_locked("rename_sheet", number)
        if new_name == entry.name:
            return
        if any(
            s is not entry and s.name.casefold() == new_name.casefold() for s in workbook.sheets
        ):
            raise _unsupported("sheet_exists", "rename_sheet", number, new_name)
        # A change of case keeps every reference working (names compare ignoring case).
        if entry.name.casefold() != new_name.casefold() and (
            any(names_sheet(formula, entry.name) for formula in pending)
            or self.referenced(entry.name)
        ):
            raise _unsupported("sheet_referenced", "rename_sheet", number, entry.name)
        data, _, _, elements = self._parts()
        element = next(
            (e for e in elements if attributes(e.open.attrs).get("name") == entry.name), None
        )
        if element is None:
            raise _unsupported("unsupported_layout", "rename_sheet", number, entry.name)
        renamed = with_attributes(element.open, {b"name": new_name})
        workbook.package.write(
            workbook.part, splice(data, [(element.open.start, element.open.end, renamed)])
        )
        entry.name = new_name

    def referenced(self, name: str) -> bool:
        """Whether anything may name the sheet: may refuse too much, never too little.

        Formulas in every sheet, defined names, data validation and conditional formatting
        formulas, hyperlink locations, table formulas and pivot cache sources: the name,
        quoted or not and compared ignoring case, before a ``!`` (or a 3D range's ``:``).
        """
        package = self.workbook.package
        for part in package.names():
            kind = package.content_type(part).casefold()
            folded = part.casefold()
            pivot_cache = "pivotcachedefinition" in kind or folded.startswith("xl/pivotcache/")
            if not (
                part == self.workbook.part
                or pivot_cache
                or kind.endswith(("worksheet+xml", "table+xml"))
                or folded.startswith(("xl/worksheets/", "xl/tables/"))
            ):
                continue
            data = package.read(part)
            if names_sheet(xml_unescape(data.decode("utf-8", "replace")), name):
                return True
            if pivot_cache and not folded.endswith(".rels"):
                for element in parse_part(part, data).iter():
                    source = element.get("sheet", "")
                    if local(element.tag) == "worksheetSource" and (
                        source.casefold() == name.casefold()
                    ):
                        return True
        return False


_NAME_CHARACTER = re.compile(r"[\w.]")
_SHEET_SPAN = re.compile(r"'?[^\s!()+\-*/^&=<>,;\"{}]*'?")


def names_sheet(text: str, name: str) -> bool:
    """Whether ``text`` names the sheet ``name`` before a ``!``: ``Name!A1``, ``'Name'!A1``,
    ``'O''Brien'!A1``, ``[1]Name!A1``, or either end of ``Jan:Mar!A1``. Ignores case."""
    folded = text.casefold()
    for candidate in {name.casefold(), name.replace("'", "''").casefold()}:
        position = folded.find(candidate)
        while position >= 0:
            before = folded[position - 1] if position else ""
            after = position + len(candidate)
            if not (before and _NAME_CHARACTER.match(before) and before != "'"):
                if folded.startswith("'", after):
                    after += 1
                if folded.startswith("!", after):
                    return True
                if folded.startswith(":", after):
                    bang = folded.find("!", after)
                    if bang > 0 and _SHEET_SPAN.fullmatch(folded[after + 1 : bang]):
                        return True
            position = folded.find(candidate, position + 1)
    return False


def _appended(data: bytes, name: str, element: bytes, attrs: str) -> bytes:
    """``data`` with ``<element attrs/>`` added as the root's last child."""
    require_spliceable(name, data)
    root, _, close = top_level(data)
    if root.empty:
        raise _unsupported("unsupported_layout", "add_sheet", 0, f"{name} is empty")
    new = b"<" + root.prefix + element + b" " + attrs.encode("utf-8") + b"/>"
    return splice(data, [(close, close, new)])


def _unsupported(
    reason: UnsupportedReason, op: str, number: int, detail: str = ""
) -> UnsupportedFileOperationError:
    return UnsupportedFileOperationError(
        kind="xlsx", reason=reason, op=op, operation_number=number or None, detail=detail
    )


_RELATIONSHIPS_NAMESPACE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _sheet_attributes(data: bytes, tag: Tag) -> dict[str, str]:
    """A sheet element's attributes with their namespaces, as the parser binds them."""
    name = attributes(tag.attrs).get("name")
    for element in parse_part("xl/workbook.xml", data).iter():
        if local(element.tag) == "sheet" and element.get("name") == name:
            return dict(element.attrib)
    return {}


_WORKSHEET_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
_WORKSHEET_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
#: A new sheet: what Excel needs to open it, and nothing else.
_NEW_SHEET = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
    b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    b'<dimension ref="A1"/><sheetViews><sheetView workbookViewId="0"/></sheetViews>'
    b'<sheetFormatPr defaultRowHeight="15"/><sheetData/>'
    b'<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>'
    b"</worksheet>"
)


def _locked(xf: ElementTree.Element) -> bool | None:
    """An xf's own ``<protection locked>``: True or False, or None when it says nothing."""
    protection = next((c for c in xf if local(c.tag) == "protection"), None)
    if protection is None:
        return None
    return protection.get("locked", "1").lower() not in ("0", "false")


def _string_item(element: ElementTree.Element) -> str:
    parts: list[str] = []
    for child in element:
        name = local(child.tag)
        if name == "t":
            parts.append(child.text or "")
        elif name == "r":
            parts.extend(t.text or "" for t in child if local(t.tag) == "t")
    return xstring_unescape("".join(parts))


# ----- reading cells --------------------------------------------------------------------


class _Decoder:
    """Turns a cell as written into the read's value: strings looked up, dates as text."""

    def __init__(self, workbook: Workbook, sheet: SheetXml | None, cells: list[RawCell]) -> None:
        self._dates = workbook.dates()
        needed = {int(c.value) for c in cells if c.type == "s" and c.value and c.value.isdigit()}
        self._strings = workbook.shared_strings(needed)
        self._sheet = sheet
        self._masters: dict[str, tuple[int, int, str]] | None = None

    def value(self, cell: RawCell) -> CellScalar:
        text = cell.value
        kind = cell.type
        if kind == "s":
            return self._strings.get(int(text)) if text and text.isdigit() else None
        if kind == "inlineStr":
            return cell.inline or ""
        if kind in ("str", "e", "d"):
            return text
        if kind == "b":
            return text in ("1", "true") if text is not None else None
        if not text:
            return None  # no value, or an empty one (<v></v>)
        number: int | float
        try:
            number = int(text) if _INTEGER.fullmatch(text) else float(text)
        except ValueError:
            return text
        shown = self._dates.shown(number, cell.style)
        return number if shown is None else shown

    def formula(self, cell: RawCell) -> str | None:
        if cell.formula is None:
            return None
        attrs = cell.formula_attrs
        if attrs.get("t") == "dataTable":
            return f"=TABLE({attrs.get('r1', '')},{attrs.get('r2', '')})"
        if attrs.get("t") == "shared" and "ref" not in attrs and not cell.formula:
            return self._shared(cell, attrs.get("si", ""))
        return "=" + cell.formula

    def _shared(self, cell: RawCell, group: str) -> str | None:
        from openpyxl.formula.translate import Translator  # noqa: PLC0415

        if self._sheet is None:
            return None
        if self._masters is None:
            self._masters = self._sheet.shared_formulas()
        master = self._masters.get(group)
        if master is None:
            return None
        row, column, text = master
        try:
            return str(
                Translator("=" + text, origin=a1(row, column)).translate_formula(
                    a1(cell.row, cell.column)
                )
            )
        except Exception:  # noqa: BLE001 - a formula openpyxl cannot move is shown as None
            return None


@dataclass
class _Window:
    sheet: SheetEntry
    box: tuple[int, int, int, int]
    cells: list[RawCell]
    xml: SheetXml | None
    more: bool  # cells past the window's cell count


def _window(workbook: Workbook, window: CellWindow) -> _Window:
    if window.sheet is not None:
        entry = workbook.sheet(window.sheet)
        if entry is None:
            raise UnsupportedFileOperationError(
                kind="xlsx", reason="no_such_sheet", op="read", detail=window.sheet
            )
    else:
        entry = next((s for s in workbook.sheets if s.kind == "worksheet"), workbook.sheets[0])
    if entry.kind != "worksheet" or entry.part is None:
        return _Window(entry, (1, 1, 1, 1), [], None, more=False)
    data = workbook.package.read(entry.part)
    xml = workbook.sheet_xml(entry.part)
    trusted = xml is not None
    asked = window.cell_range if window.cell_range is not None else _used_range(xml)
    found = parse_range(asked) if asked else None
    box = (1, 1, 1, 1) if found is None else found
    box = (box[0], box[1], min(box[2], MAX_ROWS), min(box[3], MAX_COLUMNS))
    source: Iterator[RawCell]
    if trusted and xml is not None:
        try:
            source = iter(list(_take(xml.window(*box), MAX_WINDOW_CELLS + 1)))
        except UnsupportedFileOperationError:
            trusted = False
    if not trusted:
        refuse_doctype(entry.part, data)  # before streaming it
        source = iter(list(_take(slow_window(data, *box), MAX_WINDOW_CELLS + 1)))
        xml = None
    cells = list(source)
    more = len(cells) > MAX_WINDOW_CELLS
    return _Window(entry, box, cells[:MAX_WINDOW_CELLS], xml, more)


def _take(cells: Iterator[RawCell], count: int) -> Iterator[RawCell]:
    for n, cell in enumerate(cells):
        if n >= count:
            return
        yield cell


def _used_range(xml: SheetXml | None) -> str | None:
    if xml is None:
        return None
    try:
        return xml.used_range()
    except UnsupportedFileOperationError:
        return None


def _sheet_infos(workbook: Workbook) -> tuple[SheetInfo, ...]:
    infos = []
    for entry in workbook.sheets:
        used = None
        protected = False
        if entry.kind == "worksheet" and entry.part is not None:
            xml = workbook.sheet_xml(entry.part)
            used = _used_range(xml)
            if xml is not None:
                protected = xml.sheet_protected()
            else:  # the slow path's sheet: a plain search, for the read only
                protected = bool(_SHEET_PROTECTION.search(workbook.package.read(entry.part)))
        infos.append(
            SheetInfo(
                name=entry.name[:31] or "?",
                number=entry.number,
                used_range=used,
                hidden=entry.hidden,
                protected=protected,
            )
        )
    return tuple(infos)


# ----- the engine -----------------------------------------------------------------------


class XlsxEngine:
    kind: Literal["xlsx"] = "xlsx"

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        return self._inspect(data, window)[0]

    def _inspect(self, data: bytes, window: ReadWindow | None) -> tuple[XlsxRead, list[str]]:
        """The read, and its cells that hold text which looks like a date."""
        workbook = Workbook(data)
        chosen = window if isinstance(window, CellWindow) else CellWindow()
        found = _window(workbook, chosen)
        decoder = _Decoder(workbook, found.xml, found.cells)
        cells: list[CellRead] = []
        text_dates: list[str] = []
        spent, truncated = 0, found.more
        for raw in found.cells:
            formula = decoder.formula(raw)
            decoded = decoder.value(raw)
            if formula is None and decoded is None:
                continue  # a cell with only a style holds nothing to read
            shown_formula, formula_cut = cut(formula) if formula is not None else (None, False)
            shown, value_cut = _cut_scalar(decoded)
            spent, fits = within_read_budget(spent, f"{shown_formula}{shown}", 0.8)
            if not fits:
                truncated = True
                break
            cells.append(
                CellRead(
                    ref=a1(raw.row, raw.column),
                    value=None if formula is not None else shown,
                    formula=shown_formula,
                    cached_value=shown if formula is not None else None,
                    truncated=formula_cut or value_cut,
                )
            )
            truncated = truncated or formula_cut or value_cut
            if (
                formula is None
                and raw.type in ("s", "inlineStr", "str")
                and isinstance(decoded, str)
                and looks_like_a_date(decoded)
            ):
                text_dates.append(cells[-1].ref)
        reason = workbook.damage()
        extra: dict[str, Any] = {}
        if reason is not None:
            extra = {"editable": False, "not_editable_reason": reason}
        notes = _named("These cells hold text that looks like a date, not a date", text_dates)
        if found.xml is not None:
            top, left, bottom, right = found.box
            merged = [
                _ref(box)
                for box in found.xml.merged()
                if box[0] <= bottom and box[2] >= top and box[1] <= right and box[3] >= left
            ]
            notes += _named("Merged ranges here", merged)
        read = XlsxRead(
            sheets=_sheet_infos(workbook),
            window=CellWindow(sheet=found.sheet.name[:31] or None, cell_range=_ref(found.box)),
            sheet=found.sheet.name[:31] or "?",
            cells=tuple(cells),
            truncated=truncated,
            limits=(*LIMITS, *notes),
            **extra,
        )
        return read, text_dates

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        read, text_dates = self._inspect(data, window)
        as_text = set(text_dates)
        header = f"sheet {read.sheet}, cells {read.window.cell_range}" + "\n"  # type: ignore[union-attr]
        parts, size, last_row = [header], len(header.encode()), 0
        more = read.truncated
        for cell in read.cells:
            if cell.formula is not None:
                line = f"{cell.ref}: {cell.formula}  (cached: {cell.cached_value})\n"
            else:
                mark = "  (text, not a date)" if cell.ref in as_text else ""
                line = f"{cell.ref}: {cell.value}{mark}\n"
            size += len(line.encode("utf-8"))
            if size > MAX_RENDER_BYTES:
                more = True
                break
            parts.append(line)
            position = parse_ref(cell.ref)
            last_row = position[0] if position is not None else last_row
        next_window = None
        box = parse_range(read.window.cell_range or "A1")  # type: ignore[union-attr]
        if more and box is not None:
            start = max(last_row, box[0])
            next_window = CellWindow(
                sheet=read.sheet, cell_range=_ref((start, box[1], box[2], box[3]))
            )
        return RenderedText(
            kind="xlsx", text="".join(parts), truncated=more, next_window=next_window
        )

    def apply(self, data: bytes, edit: FileEdit) -> EngineOutput:
        operations = getattr(edit, "operations", ())
        if not operations:
            return EngineOutput(data=data, changed=False)
        workbook = Workbook(data)
        reason = workbook.damage()
        if reason is not None:
            raise FileEditWouldDamageError(kind="xlsx", reason=reason)
        writes: dict[str, dict[tuple[int, int], tuple[NewValue, int]]] = {}
        for number, op in enumerate(operations, start=1):
            if isinstance(op, SetCells):
                entry = workbook.sheet(op.sheet)
                if entry is None or entry.kind != "worksheet" or entry.part is None:
                    raise UnsupportedFileOperationError(
                        kind="xlsx",
                        reason="no_such_sheet",
                        op="set_cells",
                        operation_number=number,
                        detail=op.sheet,
                    )
                targets = writes.setdefault(entry.part, {})
                for cell in op.cells:
                    position = parse_ref(cell.ref)
                    if position is None or position[0] > MAX_ROWS or position[1] > MAX_COLUMNS:
                        raise UnsupportedFileOperationError(
                            kind="xlsx",
                            reason="out_of_range",
                            op="set_cells",
                            operation_number=number,
                            detail=cell.ref,
                        )
                    targets.pop(position, None)  # a later write wins, in its own order
                    targets[position] = (NewValue(cell.value, cell.formula), number)
            elif isinstance(op, AddSheet):
                _Sheets(workbook).add(op.name, op.position, number=number)
            elif isinstance(op, RenameSheet):
                pending = [
                    value.formula
                    for targets in writes.values()
                    for value, _ in targets.values()
                    if value.formula is not None
                ]
                _Sheets(workbook).rename(op.sheet, op.new_name, number=number, pending=pending)
            else:  # pragma: no cover - the edit's union admits nothing else
                msg = "not an xlsx operation"
                raise TypeError(msg)
        for part, targets in writes.items():
            sheet_data = workbook.package.read(part)
            require_spliceable(part, sheet_data)
            sheet = SheetXml(sheet_data)
            _check_cells(workbook, part, sheet, targets)
            values = _with_dates(workbook, sheet, {k: v for k, (v, _) in targets.items()})
            workbook.package.write(part, sheet.write(values))
        if writes:
            _recalculate(workbook)
        if not workbook.package.changed:
            return EngineOutput(data=data, changed=False)
        workbook.package.check_changed_parts()  # never a malformed part: refuse instead
        out = workbook.package.to_bytes()
        return EngineOutput(data=out, changed=out != data)


def _check_cells(
    workbook: Workbook,
    part: str,
    sheet: SheetXml,
    targets: dict[tuple[int, int], tuple[NewValue, int]],
) -> None:
    arrays, masters = sheet.protected()
    headers: list[tuple[int, int, int, int]] = []
    for table in workbook.related(part, "table"):
        root = parse_part(table, workbook.package.read(table))
        box = parse_range(root.get("ref", ""))
        count = root.get("headerRowCount", "1")
        if box is not None and count.isdigit() and int(count) > 0:
            headers.append((box[0], box[1], box[0] + int(count) - 1, box[3]))
    pivots: list[tuple[int, int, int, int]] = []
    for pivot in workbook.related(part, "pivotTable"):
        root = parse_part(pivot, workbook.package.read(pivot))
        location = next((c for c in root if local(c.tag) == "location"), None)
        box = parse_range(location.get("ref", "")) if location is not None else None
        if box is None:
            continue
        pages = location.get("rowPageCount", "0") if location is not None else "0"
        top = box[0] - (int(pages) + 1 if pages.isdigit() and int(pages) > 0 else 0)
        pivots.append((max(top, 1), box[1], box[2], box[3]))
    covered = _covered(sheet, targets)
    styles = workbook.styles() if sheet.sheet_protected() else None
    rows = {row for row, _ in targets} if styles is not None else ()
    cell_styles = {row: sheet.styles_in(row) for row in rows}
    for (row, column), (_, number) in sorted(targets.items(), key=lambda t: t[1][1]):
        reason: UnsupportedReason | None = None
        if styles is not None:
            # A protected sheet: only the cells its author unlocked may change. A new cell
            # has no style, so it is locked, as in Excel.
            style = cell_styles[row].get(column)
            if style is None or styles.is_locked(style):
                reason = "sheet_protected"
        if reason is not None:
            pass
        elif any(_inside(row, column, box) for box in arrays):
            reason = "in_array_formula"
        elif (row, column) in masters:
            reason = "shared_formula_master"
        elif any(_inside(row, column, box) for box in headers):
            reason = "table_header"
        elif any(_inside(row, column, box) for box in pivots):
            reason = "in_pivot_table"
        elif (row, column) in covered:
            box = covered[row, column]
            raise _unsupported(
                "merged_cell",
                "set_cells",
                number,
                f"{a1(row, column)} is hidden under the merged range {_ref(box)}; "
                f"write {a1(box[0], box[1])} instead",
            )
        if reason is not None:
            raise UnsupportedFileOperationError(
                kind="xlsx",
                reason=reason,
                op="set_cells",
                operation_number=number,
                detail=a1(row, column),
            )


def _covered(
    sheet: SheetXml, targets: dict[tuple[int, int], tuple[NewValue, int]]
) -> dict[tuple[int, int], tuple[int, int, int, int]]:
    """The targets that would put something under a merged range's top left cell, where no
    one sees it, each with its range. Emptying such a cell is fine."""
    filled = sorted(
        position
        for position, (new, _) in targets.items()
        if new.value is not None or new.formula is not None
    )
    found: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    for box in sheet.merged() if filled else ():
        for position in filled[bisect.bisect_left(filled, (box[0], 0)) :]:
            if position[0] > box[2]:
                break
            if _inside(*position, box) and position != box[:2]:
                found[position] = box
    return found


def _with_dates(
    workbook: Workbook, sheet: SheetXml, values: dict[tuple[int, int], NewValue]
) -> dict[tuple[int, int], NewValue]:
    """``values`` with each date or time that is written as a read shows it, into a cell with
    a date format, as the number that format shows."""
    texts = {
        position: new.value
        for position, new in values.items()
        if isinstance(new.value, str) and looks_like_a_date(new.value)
    }
    if not texts:
        return values
    dates = workbook.dates()
    styles = {row: sheet.styles_in(row) for row in {row for row, _ in texts}}
    dated = dict(values)
    for (row, column), text in texts.items():
        serial = dates.serial(text, styles[row].get(column, 0))
        if serial is not None:
            dated[row, column] = NewValue(serial)
    return dated


def _inside(row: int, column: int, box: tuple[int, int, int, int]) -> bool:
    return box[0] <= row <= box[2] and box[1] <= column <= box[3]


def _ref(box: tuple[int, int, int, int]) -> str:
    start, end = a1(box[0], box[1]), a1(box[2], box[3])
    return start if start == end else f"{start}:{end}"


#: The most cells or ranges one note of a read names.
_MAX_NAMED = 20


def _named(what: str, refs: list[str]) -> tuple[str, ...]:
    """One sentence naming ``refs`` (the first ones, and how many more), or none."""
    if not refs:
        return ()
    more = len(refs) - _MAX_NAMED
    return (f"{what}: {', '.join(refs[:_MAX_NAMED])}{f' and {more} more' if more > 0 else ''}.",)


def _cut_scalar(value: CellScalar) -> tuple[CellScalar, bool]:
    if isinstance(value, str):
        return cut(value)
    return value, False


# ----- recalculation (D-FV0-12) ---------------------------------------------------------


def _recalculate(workbook: Workbook) -> None:
    package = workbook.package
    for entry in workbook.sheets:
        if entry.kind != "worksheet" or entry.part is None:
            continue
        data = package.read(entry.part)
        if _FORMULA_TAG.search(data) is None:
            continue
        require_spliceable(entry.part, data)
        package.write(entry.part, SheetXml(data).clear_cached_values())
    chain = workbook.workbook_part("calcChain")
    if chain is not None:
        package.remove(chain)
        rels = rels_name(workbook.part)
        package.write(
            rels,
            _without_child(
                package.read(rels),
                rels,
                b"Relationship",
                lambda a: a.get("Type", "").endswith("/calcChain"),
            ),
        )
        package.write(
            CONTENT_TYPES,
            _without_child(
                package.read(CONTENT_TYPES),
                CONTENT_TYPES,
                b"Override",
                lambda a: a.get("PartName", "").lstrip("/").casefold() == chain.casefold(),
            ),
        )
    package.write(workbook.part, _full_calc_on_load(package.read(workbook.part), workbook.part))


def _without_child(data: bytes, name: str, child: bytes, matches: Any) -> bytes:  # noqa: ANN401
    require_spliceable(name, data)
    _, children, _ = top_level(data)
    changes = [
        (e.open.start, e.end, b"")
        for e in children
        if e.open.local == child and matches(attributes(e.open.attrs))
    ]
    return splice(data, changes)


def _full_calc_on_load(data: bytes, name: str) -> bytes:
    require_spliceable(name, data)
    root, children, close = top_level(data)
    for element in children:
        if element.open.local != b"calcPr":
            continue
        tag = element.open
        attrs = attributes(tag.attrs)
        if attrs.get("fullCalcOnLoad", "").lower() in ("1", "true"):
            return data
        raw = re.sub(rb"""\s+fullCalcOnLoad\s*=\s*(?:"[^"]*"|'[^']*')""", b"", tag.attrs)
        rebuilt = b"<" + tag.qname + raw + b' fullCalcOnLoad="1"' + (b"/>" if tag.empty else b">")
        return splice(data, [(tag.start, tag.end, rebuilt)])
    position = next((e.open.start for e in children if e.open.local in _AFTER_CALC_PR), close)
    new = b"<" + root.prefix + b'calcPr fullCalcOnLoad="1"/>'
    return splice(data, [(position, position, new)])


ENGINE = XlsxEngine()
