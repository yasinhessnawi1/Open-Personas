"""Office Open XML packages, read and changed without re-serialising a part (FV0 T4).

An edit changes only the parts it names, and only the bytes it means to: a part is never
parsed and written out again. Small parts (the workbook, relationships, content types,
tables, pivot tables, styles, shared strings) are *read* with the standard library's
expat-based parser, after a check that refuses a DOCTYPE, so no entity is ever declared
or expanded. Changes are byte splices, located with a tag scanner that knows attributes
and nesting. Sheet parts are never parsed into a tree (``_sheetxml``).

Writing keeps every zip entry in its order with its compression method; an entry no
operation names keeps its uncompressed bytes exactly.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote
from xml.etree import ElementTree

from persona.documents.archive_guard import is_encrypted_office_file
from persona.documents.errors import CorruptDocumentError
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "Package",
    "Relationship",
    "Tag",
    "a1",
    "attributes",
    "children",
    "close_start",
    "column_letters",
    "column_number",
    "local",
    "parse_part",
    "parse_range",
    "parse_ref",
    "refuse_doctype",
    "require_spliceable",
    "TextGuard",
    "serialize_tree",
    "splice",
    "tags",
    "top_level",
    "with_attributes",
    "xml_escape",
    "xml_unescape",
    "xstring_escape",
    "xstring_unescape",
]

CONTENT_TYPES = "[Content_Types].xml"

#: An optional namespace prefix: any prefix, not only the default one.
QNAME_PREFIX = rb"(?:[A-Za-z_][\w.\-]*:)?"
_ATTRIBUTE = rb"""[^\s=/<>"']+\s*=\s*(?:"[^"]*"|'[^']*')"""
_TAG = re.compile(
    rb"<(/?)(" + QNAME_PREFIX + rb"[A-Za-z_][\w.\-]*)((?:\s+" + _ATTRIBUTE + rb")*)\s*(/?)>"
)
_ATTRIBUTE_PARTS = re.compile(rb"""([^\s=/<>"']+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_ENTITY = re.compile(r"&(#x[0-9A-Fa-f]+|#[0-9]+|amp|lt|gt|quot|apos);")
_NAMED = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
_XSTRING_ESCAPED = re.compile(r"_x([0-9A-Fa-f]{4})_")
_NOT_XML_CHAR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_DECLARATION = re.compile(rb"""^(?:\xef\xbb\xbf)?<\?xml[^>]*?encoding\s*=\s*["']([^"']+)["']""")
_REF = re.compile(r"^\$?([A-Z]{1,3})\$?([0-9]{1,7})$")

#: Excel's grid: 1,048,576 rows and 16,384 columns (A to XFD).
MAX_ROWS = 1_048_576
MAX_COLUMNS = 16_384


# ----- names and references -----------------------------------------------------------


def local(tag: str) -> str:
    """An ElementTree tag's local name (``{namespace}name`` or ``name``)."""
    return tag.rsplit("}", 1)[-1]


def column_number(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + (ord(letter) - 64)
    return number


def column_letters(number: int) -> str:
    letters = ""
    while number:
        number, rest = divmod(number - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def a1(row: int, column: int) -> str:
    return f"{column_letters(column)}{row}"


def parse_ref(ref: str) -> tuple[int, int] | None:
    """``(row, column)`` of an A1 reference (``$`` allowed), or None if it is not one."""
    match = _REF.match(ref)
    if match is None:
        return None
    return int(match.group(2)), column_number(match.group(1))


def parse_range(ref: str) -> tuple[int, int, int, int] | None:
    """``(top, left, bottom, right)`` of ``A1`` or ``A1:C3``, or None."""
    first, _, last = ref.partition(":")
    start = parse_ref(first)
    end = parse_ref(last) if last else start
    if start is None or end is None:
        return None
    return (
        min(start[0], end[0]),
        min(start[1], end[1]),
        max(start[0], end[0]),
        max(start[1], end[1]),
    )


# ----- text ---------------------------------------------------------------------------


def xml_unescape(text: str) -> str:
    """``text`` with its entity and character references resolved.

    A character reference past Unicode's range (``&#99999999999;``) is not XML: it is
    refused as corrupt here, so no caller ever sees a raw ``OverflowError`` or
    ``ValueError``.
    """

    def _one(match: re.Match[str]) -> str:
        name = match.group(1)
        try:
            if name.startswith("#x"):
                return chr(int(name[2:], 16))
            if name.startswith("#"):
                return chr(int(name[1:]))
        except (OverflowError, ValueError) as exc:
            raise CorruptDocumentError(
                "this workbook has a character reference that is not a character",
                context={"format": "xlsx", "reason": "malformed_xml"},
            ) from exc
        return _NAMED[name]

    return _ENTITY.sub(_one, text)


def xml_escape(text: str, *, attribute: bool = False) -> str:
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text.replace('"', "&quot;") if attribute else text


def xstring_escape(text: str) -> str:
    """Text as an OOXML string holds it: ``_xHHHH_`` for a character XML cannot carry, and
    a literal ``_xHHHH_`` kept literal (``_x005F_`` escapes its underscore)."""
    text = _XSTRING_ESCAPED.sub(lambda m: "_x005F" + m.group(0), text)
    return _NOT_XML_CHAR.sub(lambda m: f"_x{ord(m.group(0)):04X}_", text)


def xstring_unescape(text: str) -> str:
    return _XSTRING_ESCAPED.sub(lambda m: chr(int(m.group(1), 16)), text)


# ----- scanning and splicing ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Tag:
    """One tag in a part: ``<name ...>``, ``<name .../>`` or ``</name>``."""

    start: int
    end: int
    qname: bytes
    attrs: bytes
    closing: bool
    empty: bool

    @property
    def local(self) -> bytes:
        return self.qname.rsplit(b":", 1)[-1]

    @property
    def prefix(self) -> bytes:
        return self.qname[: len(self.qname) - len(self.local)]


def tags(data: bytes, start: int = 0, end: int | None = None) -> Iterator[Tag]:
    for match in _TAG.finditer(data, start, len(data) if end is None else end):
        yield Tag(
            start=match.start(),
            end=match.end(),
            qname=match.group(2),
            attrs=match.group(3),
            closing=bool(match.group(1)),
            empty=bool(match.group(4)),
        )


def attributes(raw: bytes) -> dict[str, str]:
    """A tag's attributes by name as written (``r:id`` keeps its prefix), values unescaped."""
    found: dict[str, str] = {}
    for match in _ATTRIBUTE_PARTS.finditer(raw):
        value = match.group(2) if match.group(2) is not None else match.group(3)
        found[match.group(1).decode("utf-8")] = xml_unescape(value.decode("utf-8"))
    return found


@dataclass(frozen=True, slots=True)
class Element:
    """A top-level child of a part's root: its open tag and where the element ends."""

    open: Tag
    end: int


def top_level(data: bytes, *, kind: str = "xlsx") -> tuple[Tag, list[Element], int]:
    """The root's open tag, its children, and where the root's closing tag starts.

    The part must be spliceable (:func:`require_spliceable`); nesting is tracked by tag so
    an element nested deeper is never taken for a child.
    """
    root: Tag | None = None
    children: list[Element] = []
    stack: list[Tag] = []
    for tag in tags(data):
        if tag.closing:
            if not stack or stack[-1].qname != tag.qname:
                raise UnsupportedFileOperationError(
                    kind=kind, reason="unsupported_layout", detail="unbalanced tags"
                )
            opened = stack.pop()
            if len(stack) == 1:
                children.append(Element(open=opened, end=tag.end))
            elif not stack:
                assert root is not None
                return root, children, tag.start
            continue
        if root is None:
            root = tag
            if tag.empty:
                return root, children, tag.end
            stack.append(tag)
            continue
        if tag.empty:
            if len(stack) == 1:
                children.append(Element(open=tag, end=tag.end))
            continue
        stack.append(tag)
    raise UnsupportedFileOperationError(
        kind=kind, reason="unsupported_layout", detail="the root element is not closed"
    )


def children(data: bytes, element: Element, *, kind: str = "xlsx") -> list[Element]:
    """The direct children of a top-level element (or of any element found the same way)."""
    if element.open.empty:
        return []
    found: list[Element] = []
    stack: list[Tag] = []
    close = close_start(data, element)
    for tag in tags(data, element.open.end, close):
        if tag.closing:
            if not stack:
                raise UnsupportedFileOperationError(
                    kind=kind, reason="unsupported_layout", detail="unbalanced tags"
                )
            opened = stack.pop()
            if not stack:
                found.append(Element(open=opened, end=tag.end))
        elif tag.empty:
            if not stack:
                found.append(Element(open=tag, end=tag.end))
        else:
            stack.append(tag)
    return found


def close_start(data: bytes, element: Element) -> int:
    """Where the element's closing tag starts (its end, for an empty element)."""
    if element.open.empty:
        return element.end
    return data.rfind(b"<", element.open.end, element.end)


def with_attributes(tag: Tag, values: dict[bytes, str]) -> bytes:
    """``tag`` written again with each attribute in ``values`` set (added at the end when it
    was not there); every other attribute keeps its bytes."""
    attrs = tag.attrs
    for name, value in values.items():
        escaped = xml_escape(value, attribute=True).encode("utf-8")
        pattern = re.compile(rb"(\s+" + re.escape(name) + rb"\s*=\s*)(?:\"[^\"]*\"|'[^']*')")
        match = pattern.search(attrs)
        if match is None:
            attrs = attrs + b" " + name + b'="' + escaped + b'"'
        else:
            attrs = (
                attrs[: match.start()]
                + match.group(1)
                + b'"'
                + escaped
                + b'"'
                + attrs[match.end() :]
            )
    return b"<" + tag.qname + attrs + (b"/>" if tag.empty else b">")


def splice(data: bytes, changes: list[tuple[int, int, bytes]]) -> bytes:
    """``data`` with each ``(start, end, replacement)`` applied; spans may not overlap."""
    if not changes:
        return data
    pieces: list[bytes] = []
    position = 0
    for start, end, replacement in sorted(changes, key=lambda c: (c[0], c[1])):
        if start < position:
            msg = "overlapping splices"
            raise ValueError(msg)
        pieces.append(data[position:start])
        pieces.append(replacement)
        position = end
    pieces.append(data[position:])
    return b"".join(pieces)


def require_spliceable(name: str, data: bytes, *, kind: str = "xlsx") -> None:
    """Refuse to change a part a byte scanner could misread.

    A DOCTYPE is refused as the archive guard refuses it. A part that is not UTF-8, or that
    holds a comment, a CDATA section or a processing instruction after its declaration
    (which no spreadsheet application writes, and which could hide a tag from the
    scanner), is ``unsupported_layout``. Not UTF-8 covers a declared encoding, a UTF-16
    byte order mark, bytes that do not decode, and any NUL byte: XML forbids the character,
    so a NUL is UTF-16 or UTF-32 without a mark, which ASCII text would otherwise let decode
    as UTF-8 (Review A).
    """
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise CorruptDocumentError(
            f"this {kind} file has an XML part with a DOCTYPE",
            context={"format": kind, "reason": "xml_doctype", "part": name},
        )
    declared = _DECLARATION.match(data)
    encoding = declared.group(1).decode("ascii", "replace").lower() if declared else "utf-8"
    unmarked = data.removeprefix(b"\xef\xbb\xbf")
    body = unmarked[unmarked.find(b"?>") + 2 :] if unmarked.startswith(b"<?xml") else unmarked
    if (
        encoding not in ("utf-8", "utf8")
        or data.startswith((b"\xff\xfe", b"\xfe\xff"))
        or b"\x00" in data
        or b"<!--" in body
        or b"<![CDATA[" in body
        or b"<?" in body
    ):
        raise UnsupportedFileOperationError(
            kind=kind, reason="unsupported_layout", detail=f"part {name}"
        )
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UnsupportedFileOperationError(
            kind=kind, reason="unsupported_layout", detail=f"part {name} is not UTF-8"
        ) from exc


def refuse_doctype(name: str, data: bytes, *, kind: str = "xlsx") -> None:
    """Refuse a part with a DOCTYPE or an entity declaration, in UTF-8 or UTF-16."""
    utf16 = data.startswith((b"\xff\xfe", b"\xfe\xff"))
    text = data.decode("utf-16" if utf16 else "utf-8", "replace")
    if "<!DOCTYPE" in text or "<!ENTITY" in text or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise CorruptDocumentError(
            f"this {kind} file has an XML part with a DOCTYPE",
            context={"format": kind, "reason": "xml_doctype", "part": name},
        )


def parse_part(name: str, data: bytes, *, kind: str = "xlsx") -> ElementTree.Element:
    """A small part as a tree, for reading only (never written back).

    The standard library's parser (expat) never fetches an external entity; a part with a
    DOCTYPE or an entity declaration is refused before it is parsed, so no entity is ever
    declared or expanded either (defusedxml is not a dependency, and this is its guard).
    """
    refuse_doctype(name, data, kind=kind)
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise CorruptDocumentError(
            f"this {kind} file has a malformed XML part",
            context={"format": kind, "reason": "malformed_xml", "part": name},
        ) from exc


_DECLARED_ENCODING = re.compile(r"""encoding\s*=\s*(["'])([^"']*)\1""")
_UTF16_STARTS = (b"\xff\xfe", b"\xfe\xff", b"<\x00?\x00", b"\x00<\x00?")


def _head(original: bytes, *, kind: str = "docx") -> tuple[str, str, str] | None:
    """``original``'s declaration, the whitespace after it, and the encoding it was read in,
    decoded; None when the part has no declaration. A UTF-16 part is recognised by its byte
    order mark or by the shape of its first characters.

    XML allows any amount of whitespace inside a declaration, so when its end is not in the
    first 4,096 characters the whole part is read for it (Review A, B-2); a declaration
    that never ends is ``corrupt`` (``malformed_xml``), never a raw error.
    """
    if original.startswith(_UTF16_STARTS):
        codec = (
            "utf-16"
            if original.startswith((b"\xff\xfe", b"\xfe\xff"))
            else ("utf-16-le" if original.startswith(b"<\x00") else "utf-16-be")
        )
        unmarked = original
    else:
        codec = "latin-1"  # the declaration itself is ASCII in every single-byte encoding
        unmarked = original.removeprefix(b"\xef\xbb\xbf")
    text = unmarked[:4096].decode(codec, errors="ignore")
    if not text.startswith("<?xml"):
        return ("", "", codec) if codec.startswith("utf-16") else None
    if "?>" not in text:
        text = unmarked.decode(codec, errors="ignore")
    end = text.find("?>")
    if end < 0:
        raise CorruptDocumentError(
            f"this {kind} file has an XML declaration that never ends",
            context={"format": kind, "reason": "malformed_xml"},
        )
    rest = text[end + 2 : end + 2 + 4096]
    return text[: end + 2], rest[: len(rest) - len(rest.lstrip())], codec


def serialize_tree(root: Any, original: bytes, *, kind: str = "docx") -> bytes:  # noqa: ANN401
    """An lxml tree written out again as UTF-8 (Review A, A-1).

    A UTF-8 part keeps its XML declaration, any byte order mark and the whitespace after
    the declaration byte for byte (docx and pptx parts are held to C14N equality, and their
    declaration to byte identity). A part in any other encoding (ISO-8859-1, UTF-16, ...)
    is written in UTF-8 too, so its declaration's ``encoding`` is rewritten to ``UTF-8``
    and a UTF-16 byte order mark is dropped: the one byte change outside the edit, and
    only for a part that was not UTF-8. Every character is kept.
    """
    from lxml import etree  # noqa: PLC0415 - the worker only

    body = bytes(etree.tostring(root.getroottree(), encoding="UTF-8", xml_declaration=False))
    head = _head(original, kind=kind)
    if head is None:  # no declaration: UTF-8 by default, an optional UTF-8 BOM kept
        start = 3 if original.startswith(b"\xef\xbb\xbf") else 0
        return bytes(original[:start]) + body
    declaration, gap, codec = head
    found = _DECLARED_ENCODING.search(declaration)
    declared = found.group(2).strip().lower() if found else ""
    if not codec.startswith("utf-16") and declared in ("", "utf-8", "utf8"):
        start = 3 if original.startswith(b"\xef\xbb\xbf") else 0
        end = original.index(b"?>", start) + 2
        size = len(original[end:]) - len(original[end:].lstrip())
        return bytes(original[: end + size]) + body
    if not declaration:  # UTF-16 with no declaration: UTF-8 needs none
        return body
    if found:
        quote = found.group(1)
        declaration = (
            declaration[: found.start()]
            + f"encoding={quote}UTF-8{quote}"
            + declaration[found.end() :]
        )
    return (declaration + gap).encode("utf-8") + body


class TextGuard:
    """The safety net Review A asked for (A-1): before bytes leave a docx or pptx engine,
    every paragraph and run the edit did not name must read as it did, and the part as
    written must read back, through the engine's own parser, as the tree the edit holds.

    ``snapshot`` is taken when a part is parsed, before any edit; the engine adds every
    run it changes or adds to ``touched``. A paragraph is read again through its current
    runs, so a run removed from or added to a paragraph the edit did not name is caught.
    """

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.snapshots: dict[str, list[tuple[Any, Any, str]]] = {}
        self.touched: set[Any] = set()

    def snapshot(self, part: str, paragraphs: list[Any], runs_of: Any, text_of: Any) -> None:  # noqa: ANN401
        """Record each paragraph and each of its runs with its text, as read now."""
        entries: list[tuple[Any, Any, str]] = []
        for paragraph in paragraphs:
            runs = runs_of(paragraph)
            entries.append((paragraph, tuple(runs), "".join(text_of(r) for r in runs)))
            entries.extend((run, None, text_of(run)) for run in runs)
        self.snapshots[part] = entries

    def check_untouched(self, part: str, runs_of: Any, text_of: Any) -> None:  # noqa: ANN401
        for element, runs, text in self.snapshots.get(part, ()):
            if runs is None:
                if element in self.touched:
                    continue
                now = text_of(element)
            else:
                current = tuple(runs_of(element))
                if any(r in self.touched for r in (*runs, *current)):
                    continue  # a paragraph the edit named (a run it changed or added)
                now = "".join(text_of(r) for r in current)  # a run removed or added counts
            if now != text:
                raise CorruptDocumentError(
                    f"an edit would have changed {self.kind} text it did not name",
                    context={"format": self.kind, "reason": "untouched_text_changed", "part": part},
                )

    def check_written(self, part: str, root: Any, written: bytes, parse: Any) -> None:  # noqa: ANN401
        from lxml import etree  # noqa: PLC0415 - the worker only

        again = parse(part, written)
        held = etree.tostring(root.getroottree(), method="c14n")
        if etree.tostring(again.getroottree(), method="c14n") != held:
            raise CorruptDocumentError(
                f"this {self.kind} part would not read back as edited",
                context={"format": self.kind, "reason": "written_text_changed", "part": part},
            )


# ----- the package --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Relationship:
    id: str
    type: str
    target: str  # a part name for an internal target; the raw target for an external one
    external: bool

    @property
    def type_name(self) -> str:
        """The relationship type's last segment (``worksheet``, ``calcChain``)."""
        return self.type.rsplit("/", 1)[-1]


def rels_name(part: str) -> str:
    directory, base = posixpath.split(part)
    return posixpath.join(directory, "_rels", base + ".rels")


class Package:
    """A zip package: its parts in order, what an edit changed, and the bytes to write."""

    def __init__(self, data: bytes, *, kind: str = "xlsx") -> None:
        self.kind = kind
        if is_encrypted_office_file(data):
            raise FileEditWouldDamageError(kind=kind, reason="encrypted")
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(data))
            self._infos = self._zip.infolist()
        except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError) as exc:
            raise CorruptDocumentError(
                f"this {kind} file is not a valid zip package",
                context={"format": kind, "reason": "not_a_zip"},
            ) from exc
        self._by_folded = {info.filename.casefold(): info.filename for info in self._infos}
        self._changed: dict[str, bytes] = {}
        self._removed: set[str] = set()
        self._added: dict[str, bytes] = {}
        self._cache: dict[str, bytes] = {}  # parts already decompressed, read only once
        self._defaults: dict[str, str] = {}
        self._overrides: dict[str, str] = {}
        if self.find(CONTENT_TYPES) is None:
            raise CorruptDocumentError(
                f"this {kind} file has no content types part",
                context={"format": kind, "reason": "missing_part"},
            )
        for child in parse_part(CONTENT_TYPES, self.read(CONTENT_TYPES), kind=kind):
            attrs = child.attrib
            if local(child.tag) == "Default" and "Extension" in attrs:
                self._defaults[attrs["Extension"].casefold()] = attrs.get("ContentType", "")
            elif local(child.tag) == "Override" and "PartName" in attrs:
                name = unquote(attrs["PartName"]).lstrip("/").casefold()
                self._overrides[name] = attrs.get("ContentType", "")

    # parts

    def names(self) -> list[str]:
        kept = [i.filename for i in self._infos if i.filename not in self._removed]
        return kept + list(self._added)

    def find(self, name: str) -> str | None:
        """The part's name as stored (part names compare ignoring case), or None."""
        if name in self._added:
            return name
        stored = self._by_folded.get(name.casefold())
        return None if stored is None or stored in self._removed else stored

    def read(self, name: str) -> bytes:
        stored = self.find(name)
        if stored is None:
            raise KeyError(name)
        if stored in self._added:
            return self._added[stored]
        if stored in self._changed:
            return self._changed[stored]
        return self._original(stored)

    def write(self, name: str, data: bytes) -> None:
        stored = self.find(name)
        if stored is None:
            self._added[name] = data
        elif stored in self._added:
            self._added[stored] = data
        elif self._original(stored) != data:
            self._changed[stored] = data
        else:
            self._changed.pop(stored, None)

    def _original(self, stored: str) -> bytes:
        if stored not in self._cache:
            self._cache[stored] = self._zip.read(stored)
        return self._cache[stored]

    def remove(self, name: str) -> None:
        stored = self.find(name)
        if stored is None:
            return
        if stored in self._added:
            del self._added[stored]
        else:
            self._removed.add(stored)
            self._changed.pop(stored, None)

    def check_changed_parts(self) -> None:
        """Parse every XML part an edit changed or added, except sheets over 8 MiB (their
        splices are checked by the scanner): a malformed result is corrupt, never written."""
        for name in [*self._changed, *self._added]:
            data = self.read(name)
            is_xml = name.endswith((".xml", ".rels")) or self.content_type(name).endswith("xml")
            if is_xml and len(data) <= 8 * 1024 * 1024:
                parse_part(name, data, kind=self.kind)

    @property
    def changed(self) -> bool:
        return bool(self._changed or self._removed or self._added)

    def content_type(self, name: str) -> str:
        override = self._overrides.get(name.casefold())
        if override is not None:
            return override
        extension = posixpath.splitext(name)[1].lstrip(".").casefold()
        return self._defaults.get(extension, "")

    def relationships(self, source: str) -> list[Relationship]:
        """The relationships of ``source`` (``""`` for the package's own)."""
        name = "_rels/.rels" if not source else rels_name(source)
        if self.find(name) is None:
            return []
        found: list[Relationship] = []
        base = posixpath.dirname(source)
        for child in parse_part(name, self.read(name), kind=self.kind):
            if local(child.tag) != "Relationship":
                continue
            attrs = child.attrib
            target = attrs.get("Target", "")
            external = attrs.get("TargetMode", "") == "External"
            if not external:
                path = unquote(target.split("#", 1)[0])
                path = path.lstrip("/") if path.startswith("/") else posixpath.join(base, path)
                target = posixpath.normpath(path)
            found.append(
                Relationship(
                    id=attrs.get("Id", ""),
                    type=attrs.get("Type", ""),
                    target=target,
                    external=external,
                )
            )
        return found

    def to_bytes(self) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as writer:
            for info in self._infos:
                if info.filename in self._removed:
                    continue
                copy = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                copy.compress_type = info.compress_type
                copy.external_attr = info.external_attr
                copy.create_system = info.create_system
                copy.comment = info.comment
                writer.writestr(copy, self.read(info.filename))
            for name, data in self._added.items():
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                writer.writestr(info, data)
        return out.getvalue()
