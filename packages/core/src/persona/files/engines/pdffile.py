"""The pdf engine (D-FV0-13, D-FV0-14, D-FV0-15, and the T7 ruling of 2026-10-22).

A read shows a window of page text and every form field; an edit fills text fields and
checkboxes and is **always saved incrementally**: the output starts with the input's exact
bytes, and only an appended update follows (asserted on every edit). There is no
annotation operation.

- **Library.** pypdf, inside the worker only. Text is pypdf's ``extract_text``, as T0's
  parser reads it; pdfium is not needed for reading.
- **Fields** are named by their fully qualified names (``parent.child``), found by walking
  the AcroForm field tree without recursion (a loop or a depth past 64 is ``corrupt``).
  Inheritable entries (``/FT``, ``/Ff``, ``/V``, ``/DA``, ``/MaxLen``, ``/Opt``) are taken
  from the nearest ancestor. Terminal fields that share one qualified name are one field.
- **Filling a text field** sets ``/V`` and gives every widget a new appearance stream from
  pypdf's generator, so a viewer that draws stored appearances (pdf.js, pdfium) shows the
  value; what the old one drew around its text is kept (``_pdfbox``).
  ``/NeedAppearances`` is left as the file had it: the generated appearances do not need
  it, and a file that asked viewers to rebuild appearances still asks. Refused: a
  read-only field (Ff bit 1, ``field_read_only``), text past ``/MaxLen`` (``out_of_range``),
  a line break in a field without the multiline flag (Ff bit 13, ``single_line_field``),
  and characters the field's font cannot encode (``unsupported_characters``: the stored
  appearance would show something else).
- **A checkbox** is set to each widget's own on-state name (the key of ``/AP /N`` that is
  not ``/Off``; never an assumed ``/Yes``), or to ``/Off``; ``/V`` on the field and ``/AS``
  on every widget agree. Widgets with different on-states behave as radio buttons and are
  refused as such (``radio_field``).
- **Refused for a field:** radio buttons (``radio_field``); choice lists, signature fields
  and push buttons (``field_not_fillable``); a name the form does not have
  (``no_such_field``); a value of the wrong kind (``wrong_value_type``).
- **Refused for the file** (the read says ``editable`` false): any encryption, owner
  password only included (``encrypted``; a file that needs a password to open is not read
  either); a signature with a value, or ``/Perms`` (DocMDP or usage rights, ``signed``); an
  XFA form, hybrid or full (``xfa_form``); a cross-reference an update could not chain to
  (``broken_structure``).
- **Never run:** JavaScript, including calculate, format and validate actions; a
  calculated field may show a stale value.
- **Hostile input:** deep nesting (Python's recursion limit; a value pypdf drops for it),
  loops in the page tree or the field tree, and anything pypdf cannot parse are
  ``corrupt``, never a raw exception.
- **A last check before bytes leave the engine:** the output is opened again, and every
  filled field must read back as written.
"""

from __future__ import annotations

import io
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from persona.documents.errors import CorruptDocumentError
from persona.files.engines._pdfbox import keep_box, turned
from persona.files.engines._text import cut, within_read_budget
from persona.files.errors import (
    FileEditWouldDamageError,
    FileTooLargeError,
    UnsupportedFileOperationError,
)
from persona.files.limits import MAX_PDF_PAGES, MAX_RENDER_BYTES
from persona.files.operations import FillFields
from persona.files.ports import EngineOutput
from persona.files.reads import FormField, PageText, PdfRead, RenderedText
from persona.files.windows import PageWindow

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.files.operations import FieldFill, FileEdit
    from persona.files.reads import FileRead
    from persona.files.refusals import DamageReason, UnsupportedReason
    from persona.files.windows import ReadWindow

__all__ = ["ENGINE", "LIMITS", "PdfEngine"]

LIMITS: tuple[str, ...] = (
    "Pages count from 1; a page's text is what the PDF's text layer holds (a scanned page "
    "has none).",
    "Form fields are named by their full names (parent.child); text fields and checkboxes "
    "can be filled, radio buttons, lists, signatures and buttons cannot.",
    "A filled text field gets a new appearance, so viewers show it: the text in the field is "
    "replaced, and the field's own background and border are kept (drawn from the colours the "
    "field names when its stored drawing cannot be read). Nothing else on the page changes, "
    "and every edit is added after the original bytes, which stay as they were.",
    "JavaScript in the form (calculations, formatting, checks) is never run, so a calculated "
    "field may show a stale value until the form is opened in a viewer that runs it.",
    "Comments and other annotations are counted, not shown, and never added or changed.",
    "XFA forms are reported, not shown, and never filled.",
    "A comb field's characters are not spread into its boxes, and a field turned on its side "
    "is not filled.",
)

#: Field flags (PDF 32000-1, 12.7.3 and 12.7.4).
_READ_ONLY = 1
_MULTILINE = 1 << 12
_RADIO = 1 << 15
_PUSHBUTTON = 1 << 16
#: How deep a field tree may nest before the file is refused as corrupt.
_MAX_FIELD_DEPTH = 64
_INHERITED = ("/FT", "/Ff", "/V", "/DA", "/MaxLen", "/Opt")
_PDF_ERRORS: tuple[type[BaseException], ...] = (
    KeyError,
    ValueError,
    TypeError,
    AttributeError,
    IndexError,
    AssertionError,
    ZeroDivisionError,
    OverflowError,
    UnicodeError,
)


def _corrupt(reason: str, message: str) -> CorruptDocumentError:
    return CorruptDocumentError(message, context={"format": "pdf", "reason": reason})


#: What pypdf's lenient reader reports for a value it dropped for want of depth or memory.
_DROPPED = "PdfReadError('Error reading PDF file.')"
_reads = threading.local()


def _watch_dropped_values() -> None:
    """Have pypdf's lenient dictionary reader tell this module when it drops a value.

    Since pypdf 7 a lenient read turns the ``RecursionError`` of a deeply nested value into a
    warning, and returns the dictionary without that value and every key after it. An edit
    would write the object back with those keys lost, so the engine refuses the file, as
    pypdf 6 made it do. The hook is on ``logger_warning``, which pypdf keeps for overriding,
    and not on the logger: the document worker turns logging off. Installed once.
    """
    from pypdf.generic import _data_structures as reader  # noqa: PLC0415 - the worker only

    module: Any = reader
    warn = module.logger_warning
    if getattr(warn, "watches_dropped_values", False):
        return

    def _warning(message: str, *, source: str, **values: Any) -> None:  # noqa: ANN401
        if values.get("exception") == _DROPPED:
            _reads.dropped = True
        warn(message, source=source, **values)

    _warning.watches_dropped_values = True  # type: ignore[attr-defined]
    module.logger_warning = _warning


@contextmanager
def _guarded() -> Iterator[None]:
    """pypdf's failures, and Python's recursion limit, become ``corrupt``; the engine's own
    refusals pass through."""
    from pypdf.errors import PyPdfError  # noqa: PLC0415 - the worker only

    _watch_dropped_values()
    _reads.dropped = False
    try:
        yield
        if _reads.dropped:
            raise RecursionError
    except (
        CorruptDocumentError,
        FileEditWouldDamageError,
        UnsupportedFileOperationError,
        FileTooLargeError,
        MemoryError,
    ):
        raise
    except RecursionError as exc:
        raise _corrupt("too_deep", "this PDF nests its objects too deeply to read") from exc
    except PyPdfError as exc:
        if "cyclic" in str(exc).lower() or "loop" in str(exc).lower():
            raise _corrupt("loop", "this PDF's page tree refers back to itself") from exc
        if "recursion" in str(exc).lower():
            raise _corrupt("too_deep", "this PDF nests its objects too deeply to read") from exc
        raise _corrupt("malformed_pdf", "this PDF has a structure that cannot be read") from exc
    except _PDF_ERRORS as exc:
        raise _corrupt("malformed_pdf", "this PDF has a structure that cannot be read") from exc


def _refused(
    reason: UnsupportedReason, number: int, detail: str = ""
) -> UnsupportedFileOperationError:
    return UnsupportedFileOperationError(
        kind="pdf", reason=reason, op="fill_fields", operation_number=number, detail=detail
    )


# ----- the document ---------------------------------------------------------------------


@dataclass
class _Field:
    name: str
    objects: list[Any]  # the terminal field dictionaries sharing this name
    kind: str  # /Tx, /Btn, /Ch, /Sig, or "" when the tree never says
    flags: int
    max_length: int | None
    value: Any
    options: Any
    inherited: dict[str, Any]
    widgets: list[Any] = field(default_factory=list)

    @property
    def field_type(self) -> Literal["text", "checkbox", "radio", "choice", "signature", "other"]:
        if self.kind == "/Tx":
            return "text"
        if self.kind == "/Btn":
            if self.flags & _PUSHBUTTON:
                return "other"
            return "radio" if self.flags & _RADIO else "checkbox"
        if self.kind == "/Ch":
            return "choice"
        if self.kind == "/Sig":
            return "signature"
        return "other"


def _name(value: Any) -> str:  # noqa: ANN401
    return str(value) if value is not None else ""


def _number(value: Any) -> int | None:  # noqa: ANN401
    try:
        return int(value.get_object()) if value is not None else None
    except (TypeError, ValueError):
        return None


def _walk_fields(form: Any) -> list[_Field]:  # noqa: ANN401
    """Every terminal field, by qualified name, without recursion."""
    from pypdf.generic import DictionaryObject  # noqa: PLC0415

    found: dict[str, _Field] = {}
    roots = form.get("/Fields")
    roots = roots.get_object() if roots is not None else []
    stack: list[tuple[Any, str, dict[str, Any], int]] = [
        (ref, "", {}, 0) for ref in reversed(list(roots))
    ]
    seen: set[int] = set()
    while stack:
        ref, prefix, inherited, depth = stack.pop()
        if depth > _MAX_FIELD_DEPTH:
            raise _corrupt("too_deep", "this PDF's form fields nest too deeply to read")
        number = getattr(ref, "idnum", None)
        if number is not None:
            if number in seen:
                raise _corrupt("loop", "this PDF's form field tree refers back to itself")
            seen.add(number)
        node = ref.get_object()
        if not isinstance(node, DictionaryObject):
            continue
        partial = node.get("/T")
        name = (
            f"{prefix}.{partial}"
            if prefix and partial is not None
            else (str(partial) if partial is not None else prefix)
        )
        here = dict(inherited)
        for key in _INHERITED:
            if key in node:
                here[key] = node[key]
        kids = node.get("/Kids")
        kids = list(kids.get_object()) if kids is not None else []
        child_fields = [k for k in kids if "/T" in k.get_object()]
        widgets = [k for k in kids if "/T" not in k.get_object()]
        if child_fields:
            stack.extend((k, name, here, depth + 1) for k in reversed(child_fields))
        if child_fields and not widgets:
            continue
        if not name:
            continue  # a field with no name at all cannot be filled or reported by name
        own_widgets = [w.get_object() for w in widgets]
        if node.get("/Subtype") == "/Widget":
            own_widgets.insert(0, node)
        for widget in own_widgets:
            wid = getattr(widget.indirect_reference, "idnum", None)
            if wid is not None and wid != number:
                if wid in seen:
                    raise _corrupt("loop", "this PDF's form field tree refers back to itself")
                seen.add(wid)
        if name in found:
            found[name].objects.append(node)
            found[name].widgets.extend(own_widgets)
            continue
        found[name] = _Field(
            name=name,
            objects=[node],
            kind=_name(here.get("/FT")),
            flags=_number(here.get("/Ff")) or 0,
            max_length=_number(here.get("/MaxLen")),
            value=here.get("/V"),
            options=here.get("/Opt"),
            inherited=here,
            widgets=own_widgets,
        )
    return list(found.values())


def _on_states(widget: Any) -> list[str]:  # noqa: ANN401
    appearance = widget.get("/AP")
    normal = appearance.get_object().get("/N") if appearance is not None else None
    normal = normal.get_object() if normal is not None else None
    if normal is None or not hasattr(normal, "keys"):
        return []
    return [str(k) for k in normal if str(k) != "/Off"]


class _Pdf:
    """A pdf opened through pypdf, with what the read and the refusals need."""

    def __init__(self, data: bytes) -> None:
        import pypdf  # noqa: PLC0415 - the worker only

        if b"%PDF-" not in data[:1024]:
            raise _corrupt("not_a_pdf", "this file is not a PDF")
        self.data = data
        self.reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
        self.encrypted = bool(self.reader.is_encrypted)
        if self.encrypted and not self.reader.decrypt(""):
            raise FileEditWouldDamageError(kind="pdf", reason="encrypted")
        root: Any = self.reader.trailer["/Root"].get_object()
        self.root = root
        tree: Any = root.get("/Pages")
        declared = _number(tree.get_object().get("/Count")) if tree is not None else None
        if declared is not None and declared > MAX_PDF_PAGES:
            raise _corrupt("too_many_pages", "this PDF has too many pages")
        self.page_count = len(self.reader.pages)
        if self.page_count > MAX_PDF_PAGES:
            raise _corrupt("too_many_pages", "this PDF has too many pages")
        form: Any = root.get("/AcroForm")
        self.form: Any = form.get_object() if form is not None else None
        self.fields = _walk_fields(self.form) if self.form is not None else []

    def xfa(self) -> Literal["none", "hybrid", "full"]:
        needs = self.root.get("/NeedsRendering")
        if self.form is None or "/XFA" not in self.form:
            return "full" if needs else "none"
        return "full" if needs or not self.fields else "hybrid"

    def signed(self) -> bool:
        if "/Perms" in self.root:
            return True  # DocMDP certification or usage rights: both are signatures
        return any(
            f.kind == "/Sig" and any(o.get("/V") is not None for o in f.objects)
            for f in self.fields
        )

    def chained(self) -> bool:
        """Whether ``startxref`` points at a cross-reference an update can chain to."""
        tail = self.data[-2048:]
        at = tail.rfind(b"startxref")
        match = re.match(rb"startxref\s+(\d+)", tail[at:]) if at >= 0 else None
        if match is None:
            return False
        offset = int(match.group(1))
        here = self.data[offset : offset + 64].lstrip()
        return here.startswith(b"xref") or re.match(rb"\d+\s+\d+\s+obj\b", here) is not None

    def damage(self) -> DamageReason | None:
        if self.encrypted:
            return "encrypted"
        if self.signed():
            return "signed"
        if self.xfa() != "none":
            return "xfa_form"
        if not self.chained():
            return "broken_structure"
        return None

    def widget_pages(self) -> tuple[dict[int, int], int]:
        """Each widget's page number by object number, and how many other annotations."""
        pages: dict[int, int] = {}
        others = 0
        for number, page in enumerate(self.reader.pages, start=1):
            annotations = page.get("/Annots")
            for ref in annotations.get_object() if annotations is not None else ():
                annotation = ref.get_object()
                if annotation.get("/Subtype") == "/Widget":
                    idnum = getattr(ref, "idnum", None)
                    if idnum is not None:
                        pages.setdefault(idnum, number)
                else:
                    others += 1
        return pages, others


# ----- reading --------------------------------------------------------------------------


def _text(value: Any) -> str | None:  # noqa: ANN401
    if value is None:
        return None
    value = value.get_object()
    if isinstance(value, list):
        return ", ".join(str(v.get_object()) for v in value)
    if hasattr(value, "get_data"):
        return None  # a rich-text stream value is not shown
    return str(value)


def _form_field(item: _Field, pages: dict[int, int]) -> tuple[FormField, bool]:
    kind = item.field_type
    was_cut = False
    value: str | bool | None
    if kind == "checkbox":
        value = item.value is not None and str(item.value.get_object()) != "/Off"
    elif kind == "radio":
        current = _text(item.value)
        value = current.lstrip("/") if current and current != "/Off" else None
    elif kind == "signature":
        value = None
    else:
        current = _text(item.value)
        value, was_cut = cut(current) if current is not None else (None, False)
    options: list[str] = []
    if kind == "choice" and item.options is not None:
        for option in item.options.get_object():
            option = option.get_object()
            options.append(cut(str(option[0] if isinstance(option, list) else option))[0])
    elif kind == "radio":
        for widget in item.widgets:
            options.extend(s.lstrip("/") for s in _on_states(widget))
    page = next(
        (
            pages[w.indirect_reference.idnum]
            for w in item.widgets
            if w.indirect_reference is not None and w.indirect_reference.idnum in pages
        ),
        None,
    )
    return FormField(
        name=item.name,
        field_type=kind,
        value=value,
        options=tuple(options),
        read_only=bool(item.flags & _READ_ONLY),
        multiline=bool(item.flags & _MULTILINE),
        max_length=item.max_length if item.max_length is None or item.max_length >= 0 else None,
        page=page,
    ), was_cut


def _window(window: ReadWindow | None) -> PageWindow:
    return window if isinstance(window, PageWindow) else PageWindow()


def _page_text(pdf: _Pdf, number: int) -> str:
    try:
        return pdf.reader.pages[number - 1].extract_text() or ""
    except (MemoryError, RecursionError):
        raise
    except Exception:  # noqa: BLE001 - a page whose text cannot be extracted reads as none
        return ""


class PdfEngine:
    kind: Literal["pdf"] = "pdf"

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        with _guarded():
            pdf = _Pdf(data)
            chosen = _window(window)
            first = chosen.start_page
            last = min(pdf.page_count, first + chosen.page_count - 1)
            truncated = last < pdf.page_count and first <= pdf.page_count
            spent = 0
            pages: list[PageText] = []
            for number in range(first, last + 1):
                text, was_cut = cut(_page_text(pdf, number).strip())
                spent, fits = within_read_budget(spent, text, 0.5)
                if not fits:
                    truncated = True
                    break
                pages.append(PageText(number=number, text=text, truncated=was_cut))
                truncated = truncated or was_cut
            widget_pages, others = pdf.widget_pages()
            fields: list[FormField] = []
            field_spent = 0
            for item in pdf.fields:
                read, was_cut = _form_field(item, widget_pages)
                field_spent, fits = within_read_budget(field_spent, read.model_dump_json(), 0.35)
                if not fits:
                    truncated = True
                    break
                fields.append(read)
                truncated = truncated or was_cut
            reason = pdf.damage()
            signed, xfa = pdf.signed(), pdf.xfa()
        extra: dict[str, Any] = {}
        if reason is not None:
            extra = {"editable": False, "not_editable_reason": reason}
        return PdfRead(
            page_count=pdf.page_count,
            window=chosen,
            pages=tuple(pages),
            fields=tuple(fields),
            annotation_count=others,
            encrypted=pdf.encrypted,
            signed=signed,
            xfa=xfa,
            truncated=truncated,
            limits=LIMITS,
            **extra,
        )

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        with _guarded():
            pdf = _Pdf(data)
            chosen = _window(window)
            header = f"{pdf.page_count} pages, {len(pdf.fields)} form fields\n"
            parts, size = [header], len(header.encode())
            for item in pdf.fields:
                value = _form_field(item, {})[0].value
                line = f"  field {item.name} ({item.field_type}) = {value!r}\n"
                size += len(line.encode("utf-8"))
                if size > MAX_RENDER_BYTES // 2:
                    parts.append("  (more fields)\n")
                    break
                parts.append(line)
            first, shown = chosen.start_page, 0
            last = min(pdf.page_count, first + chosen.page_count - 1)
            for number in range(first, last + 1):
                text = cut(_page_text(pdf, number).strip())[0]
                block = f"--- page {number} ---\n{text}\n"
                size += len(block.encode("utf-8"))
                if size > MAX_RENDER_BYTES:
                    break
                parts.append(block)
                shown += 1
            more = first + shown <= pdf.page_count
        return RenderedText(
            kind="pdf",
            text="".join(parts),
            truncated=more,
            next_window=PageWindow(start_page=first + shown, page_count=chosen.page_count)
            if more
            else None,
        )

    # ----- editing --------------------------------------------------------------------

    def apply(self, data: bytes, edit: FileEdit) -> EngineOutput:
        operations = getattr(edit, "operations", ())
        if not operations:
            return EngineOutput(data=data, changed=False)
        with _guarded():
            pdf = _Pdf(data)
            reason = pdf.damage()
            if reason is not None:
                raise FileEditWouldDamageError(kind="pdf", reason=reason)
            out, expected = _fill(data, operations)
            if out[: len(data)] != data:  # pragma: no cover - the incremental writer's promise
                msg = "an incremental save changed the original bytes"
                raise AssertionError(msg)
            _check_filled(out, expected)
        return EngineOutput(data=out, changed=out != data)


# ----- filling --------------------------------------------------------------------------


def _encodable(form: Any, widget: Any, text: str) -> bool:  # noqa: ANN401
    """Whether the font the appearance generator picks for ``widget`` can encode ``text``:
    the generator's own font lookup (which also tries the core fonts' other encodings and
    an embedded TrueType program), asked directly, so the answer never depends on logging."""
    from pypdf.generic._appearance_stream import TextStreamAppearance  # noqa: PLC0415

    appearance = widget.get_inherited("/DA", form.get("/DA")) or "/Helv 0 Tf 0 g"
    tokens = str(appearance.get_object() if hasattr(appearance, "get_object") else appearance)
    words = tokens.split()
    name = words[words.index("Tf") - 2] if "Tf" in words and words.index("Tf") >= 2 else "/Helv"
    plain = text.replace("\r", "").replace("\n", "")
    _, font = TextStreamAppearance._find_annotation_font_resource(  # noqa: SLF001
        name, widget, form, plain
    )
    return bool(font.can_encode(plain))


def _fill(data: bytes, operations: tuple[Any, ...]) -> tuple[bytes, dict[str, Any]]:
    """The incremental update for every operation, and what each field must read back as."""
    import pypdf  # noqa: PLC0415

    writer = pypdf.PdfWriter(io.BytesIO(data), incremental=True)
    _skip_used_numbers(writer)
    form = writer._root_object.get("/AcroForm")  # noqa: SLF001 - pypdf's documented root
    form = form.get_object() if form is not None else None
    by_name = {f.name: f for f in _walk_fields(form)} if form is not None else {}
    pages: dict[int, Any] = {}
    for page in writer.pages:
        annotations = page.get("/Annots")
        for ref in annotations.get_object() if annotations is not None else ():
            idnum = getattr(ref, "idnum", None)
            if idnum is not None:
                pages.setdefault(idnum, page)
    expected: dict[str, Any] = {}
    for number, op in enumerate(operations, start=1):
        if not isinstance(op, FillFields):  # pragma: no cover - the edit's union
            msg = "not a pdf operation"
            raise TypeError(msg)
        for fill in op.fields:
            item = by_name.get(fill.name)
            if item is None:
                raise _refused("no_such_field", number, fill.name[:200])
            expected[item.name] = _fill_one(writer, form, item, fill, pages, number)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), expected


#: The most object numbers left unused before a new object (a file states its own size).
_MAX_SKIPPED_NUMBERS = 10_000


def _skip_used_numbers(writer: Any) -> None:  # noqa: ANN401
    """Number new objects after every number the file has used.

    An earlier update's cross-reference stream has a number that no table lists. pypdf would
    give it to the next new object, and then read the old stream back in that object's
    place: a field filled twice would lose its appearance.
    """
    objects = writer._objects  # noqa: SLF001 - no public way to reserve a number
    size = _number(writer._reader.trailer.get("/Size")) or 0  # noqa: SLF001
    missing = size - 1 - len(objects)
    objects.extend([None] * min(max(missing, 0), _MAX_SKIPPED_NUMBERS))


def _fill_one(
    writer: Any,  # noqa: ANN401
    form: Any,  # noqa: ANN401
    item: _Field,
    fill: FieldFill,
    pages: dict[int, Any],
    number: int,
) -> Any:  # noqa: ANN401
    kind = item.field_type
    if kind == "radio":
        raise _refused("radio_field", number, item.name[:200])
    if kind not in ("text", "checkbox"):
        raise _refused("field_not_fillable", number, f"{item.name[:200]} is a {kind} field")
    if item.flags & _READ_ONLY:
        raise _refused("field_read_only", number, item.name[:200])
    if kind == "checkbox":
        if not isinstance(fill.value, bool):
            raise _refused("wrong_value_type", number, f"{item.name[:200]} is a checkbox")
        return _check(item, fill.value, number)
    if not isinstance(fill.value, str):
        raise _refused("wrong_value_type", number, f"{item.name[:200]} is a text field")
    return _write_text(writer, form, item, fill.value, pages, number)


def _check(item: _Field, value: bool, number: int) -> str:  # noqa: FBT001
    from pypdf.generic import NameObject  # noqa: PLC0415

    states = {tuple(_on_states(w)) for w in item.widgets}
    if len(states) != 1 or len(next(iter(states))) != 1:
        raise _refused(
            "radio_field",
            number,
            f"{item.name[:200]}: its widgets have different on-states, as radio buttons do",
        )
    state = next(iter(states))[0] if value else "/Off"
    for obj in item.objects:
        obj[NameObject("/V")] = NameObject(state)
    for widget in item.widgets:
        widget[NameObject("/AS")] = NameObject(state)
    return state


def _write_text(
    writer: Any,  # noqa: ANN401
    form: Any,  # noqa: ANN401
    item: _Field,
    value: str,
    pages: dict[int, Any],
    number: int,
) -> str:
    from pypdf.generic import DictionaryObject, NameObject, TextStringObject  # noqa: PLC0415
    from pypdf.generic._appearance_stream import TextStreamAppearance  # noqa: PLC0415

    if item.max_length is not None and len(value) > item.max_length:
        raise _refused(
            "out_of_range", number, f"{item.name[:200]} holds at most {item.max_length} characters"
        )
    if ("\n" in value or "\r" in value) and not item.flags & _MULTILINE:
        raise _refused("single_line_field", number, item.name[:200])
    if any(turned(widget) for widget in item.widgets):
        raise _refused("field_turned", number, item.name[:200])
    for obj in item.objects:
        obj[NameObject("/V")] = TextStringObject(value)
    view = DictionaryObject(item.objects[0])
    for key, inherited in item.inherited.items():
        view.setdefault(NameObject(key), inherited)
    view[NameObject("/V")] = TextStringObject(value)
    for widget in item.widgets:
        idnum = getattr(widget.indirect_reference, "idnum", None)
        page = pages.get(idnum) if idnum is not None else None
        if page is None:
            page = writer.pages[0]
        if not _encodable(form, widget, value):
            raise _refused("unsupported_characters", number, item.name[:200])
        for key in ("/MK", "/BS"):  # each widget has its own colours and border
            view.pop(key, None)
            if key in widget:
                view[NameObject(key)] = widget[key]
        stream = TextStreamAppearance.from_text_annotation(writer, page, False, form, view, widget)
        appearance = widget.get("/AP")
        if appearance is not None:
            keep_box(appearance.get_object().get("/N"), stream)
        rebuilt = (
            DictionaryObject(appearance.get_object())
            if appearance is not None
            else DictionaryObject()
        )
        rebuilt[NameObject("/N")] = writer._add_object(stream)  # noqa: SLF001
        widget[NameObject("/AP")] = rebuilt
    return value


def _check_filled(out: bytes, expected: dict[str, Any]) -> None:
    """Open the output again: every filled field must read back as written."""
    import pypdf  # noqa: PLC0415

    reader = pypdf.PdfReader(io.BytesIO(out), strict=False)
    root: Any = reader.trailer["/Root"].get_object()
    form = root.get("/AcroForm")
    found = {f.name: f for f in _walk_fields(form.get_object())} if form is not None else {}
    for name, value in expected.items():
        item = found.get(name)
        current = item.value.get_object() if item is not None and item.value is not None else None
        if current is None or str(current) != str(value):
            raise _corrupt("fill_not_kept", f"the filled field {name[:80]} did not read back")


ENGINE = PdfEngine()
