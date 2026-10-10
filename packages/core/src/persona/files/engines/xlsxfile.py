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
  relationships, part names), never from what a library kept after loading.
- **Refused for a cell:** inside an array formula or data table (``in_array_formula``); a
  shared formula's master (``shared_formula_master``); a table's header row
  (``table_header``); inside a pivot table (``in_pivot_table``); past Excel's grid
  (``out_of_range``). A part the byte scanner should not trust is ``unsupported_layout``.
"""

from __future__ import annotations

import datetime as dt
import io
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from xml.etree import ElementTree

from persona.documents.errors import CorruptDocumentError
from persona.files.engines._ooxml import (
    CONTENT_TYPES,
    MAX_COLUMNS,
    MAX_ROWS,
    Package,
    a1,
    attributes,
    local,
    parse_part,
    parse_range,
    parse_ref,
    refuse_doctype,
    rels_name,
    require_spliceable,
    splice,
    top_level,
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
LIMITS: tuple[str, ...] = (
    RECALCULATION_LIMIT,
    "After an edit that writes cells, no formula in the workbook keeps its cached value; a "
    "spreadsheet application recalculates them all when it opens the file.",
    "Dates and times are shown as ISO 8601 text, counted from the workbook's own epoch "
    "(1900, or 1904 when the workbook uses it).",
    "Cells are named in A1 style; rows and sheet numbers count from 1. Styles, number "
    "formats, comments and objects are not shown.",
    "A written cell keeps its style and a new cell has none; text that starts with = is "
    "written as text, and only the formula field writes a formula.",
)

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
#: Quoted text and bracketed sections of a number format: not date or time tokens.
_QUOTED = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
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
        self.relationships = {r.id: r for r in self.package.relationships(self.part)}
        self.sheets: list[SheetEntry] = []
        for child in root:
            if local(child.tag) == "workbookPr":
                self.date1904 = child.get("date1904", "").lower() in ("1", "true")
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
        if self.strict:
            return "strict_ooxml"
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
        from openpyxl.styles.numbers import (  # noqa: PLC0415 - read-only helpers, in the worker
            BUILTIN_FORMATS,
            is_date_format,
            is_timedelta_format,
        )

        self._date1904 = workbook.date1904
        self._styles = workbook.styles()
        self._dates: dict[int, bool] = {}
        self._times: dict[int, bool] = {}  # a time with no date part (hh:mm:ss)
        for index, number in enumerate(self._styles.formats):
            code = self._styles.codes.get(number, BUILTIN_FORMATS.get(number, "General"))
            self._dates[index] = is_date_format(code) and not is_timedelta_format(code)
            bare = _QUOTED.sub("", code).lower()
            self._times[index] = self._dates[index] and "y" not in bare and "d" not in bare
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
        if self._dates.get(cell.style):
            return self._date(number, time_only=self._times.get(cell.style, False))
        return number

    def _date(self, number: float, *, time_only: bool) -> CellScalar:
        moment = _moment(number, date1904=self._date1904)
        if moment is None:
            return number
        if time_only:
            return moment.time().isoformat()
        if moment.time() == dt.time(0, 0):
            return moment.date().isoformat()
        return moment.isoformat()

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


def _moment(number: float, *, date1904: bool) -> dt.datetime | None:
    """A serial date as a moment: days from 1904-01-01, or from 1900 with Excel's fictitious
    29 February 1900 (serial 60, which has no moment)."""
    if date1904:
        base = dt.datetime(1904, 1, 1)
    elif number >= 61 or 0 <= number < 1:
        base = dt.datetime(1899, 12, 30)
    elif 1 <= number < 60:
        base = dt.datetime(1899, 12, 31)
    else:
        return None
    try:
        return base + dt.timedelta(milliseconds=round(number * 86_400_000))
    except OverflowError:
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
        workbook = Workbook(data)
        chosen = window if isinstance(window, CellWindow) else CellWindow()
        found = _window(workbook, chosen)
        decoder = _Decoder(workbook, found.xml, found.cells)
        cells: list[CellRead] = []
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
        reason = workbook.damage()
        extra: dict[str, Any] = {}
        if reason is not None:
            extra = {"editable": False, "not_editable_reason": reason}
        return XlsxRead(
            sheets=_sheet_infos(workbook),
            window=CellWindow(sheet=found.sheet.name[:31] or None, cell_range=_ref(found.box)),
            sheet=found.sheet.name[:31] or "?",
            cells=tuple(cells),
            truncated=truncated,
            limits=LIMITS,
            **extra,
        )

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        read = self.inspect(data, window)
        assert isinstance(read, XlsxRead)
        header = f"sheet {read.sheet}, cells {read.window.cell_range}" + "\n"  # type: ignore[union-attr]
        parts, size, last_row = [header], len(header.encode()), 0
        more = read.truncated
        for cell in read.cells:
            if cell.formula is not None:
                line = f"{cell.ref}: {cell.formula}  (cached: {cell.cached_value})\n"
            else:
                line = f"{cell.ref}: {cell.value}\n"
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
            elif isinstance(op, (AddSheet, RenameSheet)):
                raise UnsupportedFileOperationError(
                    kind="xlsx",
                    reason="unknown_operation",
                    op=op.op,
                    operation_number=number,
                    detail="adding and renaming sheets lands in T4b",
                )
            else:  # pragma: no cover - the edit's union admits nothing else
                msg = "not an xlsx operation"
                raise TypeError(msg)
        for part, targets in writes.items():
            sheet_data = workbook.package.read(part)
            require_spliceable(part, sheet_data)
            sheet = SheetXml(sheet_data)
            _check_cells(workbook, part, sheet, targets)
            workbook.package.write(part, sheet.write({k: v for k, (v, _) in targets.items()}))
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
    styles = workbook.styles() if sheet.sheet_protected() else None
    for (row, column), (_, number) in sorted(targets.items(), key=lambda t: t[1][1]):
        reason: UnsupportedReason | None = None
        if styles is not None:
            # A protected sheet: only the cells its author unlocked may change. A new cell
            # has no style, so it is locked, as in Excel.
            style = sheet.style_of(row, column)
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
        if reason is not None:
            raise UnsupportedFileOperationError(
                kind="xlsx",
                reason=reason,
                op="set_cells",
                operation_number=number,
                detail=a1(row, column),
            )


def _inside(row: int, column: int, box: tuple[int, int, int, int]) -> bool:
    return box[0] <= row <= box[2] and box[1] <= column <= box[3]


def _ref(box: tuple[int, int, int, int]) -> str:
    start, end = a1(box[0], box[1]), a1(box[2], box[3])
    return start if start == end else f"{start}:{end}"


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
