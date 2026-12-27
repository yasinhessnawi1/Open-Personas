"""The json engine (D-FV0-13): an edit changes only the text it names, nothing is re-written.

A json edit never loads the file into Python values and dumps it again: that would reorder
nothing but would still lose number literals (``12.50`` becomes ``12.5``, a 30-digit integer
stays exact but a long decimal does not), indentation and spacing. Instead the engine finds
the exact span of text an operation names and replaces, removes or inserts text there.
Every other byte stays as it was: key order, indentation, separators, number literals,
string escapes, a byte order mark, a final newline or its absence.

- **Pointers** are RFC 6901. Array indexes in them count from 0, as the RFC defines them:
  the one 0-based position in the file contract.
- **A value is sent as JSON text** and inserted with its literals exactly as sent; a new
  object or array is laid out in the file's own style (its indent unit and separators).
- ``set`` replaces an existing value or adds a new key at the end of an object; it does
  not add array elements (``insert`` does).
- **Refused:** a file with a key repeated in one object is never edited
  (``duplicate_keys``: saving would lose one value); a file that is not UTF-8 is never
  edited (``not_utf8``); a pointer to a member that does not exist, or an index past an
  array, is ``out_of_range``.
- **Invalid json** is corrupt, and so is nesting deeper than the standard decoder reads.
  A sent value nesting deeper than :data:`MAX_DEPTH` is refused.

Validity and duplicate keys are checked by the standard library's decoder (C speed). An
edit opens only the containers on its operations' paths, each once, into members that
keep their exact text, skipping every sibling value with the same decoder; the file is
joined back from them once, and the result is checked again before it is returned.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from persona.documents.errors import CorruptDocumentError
from persona.files.engines._text import BOM, cut, within_read_budget
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_RENDER_BYTES
from persona.files.operations import JsonDelete, JsonInsert, JsonSet, json_problem
from persona.files.ports import EngineOutput
from persona.files.reads import JSON_POINTER_LIMIT, JsonNode, JsonRead, RenderedText
from persona.files.windows import JsonWindow

if TYPE_CHECKING:
    from collections.abc import Iterator

    from persona.files.operations import FileEdit
    from persona.files.reads import FileRead
    from persona.files.windows import ReadWindow

__all__ = ["ENGINE", "MAX_DEPTH", "JsonEngine", "decode_pointer"]

#: The deepest nesting the engine reads or edits.
MAX_DEPTH: int = 200

_WS = re.compile(r"[ \t\n\r]*")
_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"')
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_LITERALS = {"t": "true", "f": "false", "n": "null"}


def _no_constant(name: str) -> object:
    msg = f"{name} is not JSON"
    raise ValueError(msg)


#: Skips a value at C speed; numbers stay text (an integer of any length is fine) and
#: NaN or Infinity are not JSON.
_DECODER = json.JSONDecoder(parse_int=str, parse_float=str, parse_constant=_no_constant)
_INDEX = re.compile(r"0|[1-9][0-9]*")

_LITERAL_LIMIT = (
    "Scalars are shown exactly as written in the file (strings with their quotes, numbers "
    "with all their digits); an edit keeps every value it does not name byte for byte."
)


class _CorruptError(Exception):
    pass


def decode_pointer(pointer: str) -> list[str]:
    """The reference tokens of an RFC 6901 pointer (``""`` is the whole document)."""
    if not pointer:
        return []
    return [t.replace("~1", "/").replace("~0", "~") for t in pointer[1:].split("/")]


def _encode_token(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _skip_ws(text: str, i: int) -> int:
    match = _WS.match(text, i)
    return match.end() if match else i


def _value_end(text: str, i: int) -> int:
    """The end of the value starting at ``i`` (the standard decoder, so C speed)."""
    try:
        _, end = _DECODER.raw_decode(text, i)
    except (ValueError, RecursionError) as exc:
        raise _CorruptError from exc
    return int(end)


@dataclass
class _Item:
    """One member or element: where it starts (its key, for a member), its value's span."""

    start: int
    value_start: int
    value_end: int
    key: str | None = None


@dataclass
class _Container:
    kind: Literal["object", "array"]
    start: int
    end: int  # one past the closing bracket
    items: list[_Item]


def _container(text: str, i: int) -> _Container:
    """The object or array starting at ``i``, its members' spans read, values skipped."""
    opener = text[i]
    kind: Literal["object", "array"] = "object" if opener == "{" else "array"
    closer = "}" if opener == "{" else "]"
    items: list[_Item] = []
    j = _skip_ws(text, i + 1)
    if text[j : j + 1] == closer:
        return _Container(kind=kind, start=i, end=j + 1, items=items)
    while True:
        start = j
        key: str | None = None
        if kind == "object":
            match = _STRING.match(text, j)
            if match is None:
                raise _CorruptError
            key = json.loads(match.group(0))
            j = _skip_ws(text, match.end())
            if text[j : j + 1] != ":":
                raise _CorruptError
            j = _skip_ws(text, j + 1)
        value_end = _value_end(text, j)
        items.append(_Item(start=start, value_start=j, value_end=value_end, key=key))
        j = _skip_ws(text, value_end)
        if text[j : j + 1] == ",":
            j = _skip_ws(text, j + 1)
            continue
        if text[j : j + 1] == closer:
            return _Container(kind=kind, start=i, end=j + 1, items=items)
        raise _CorruptError


_NodeType = Literal["object", "array", "string", "number", "boolean", "null"]


def _type_of(text: str, i: int) -> _NodeType:
    c = text[i : i + 1]
    if c == "{":
        return "object"
    if c == "[":
        return "array"
    if c == '"':
        return "string"
    if c in ("t", "f"):
        return "boolean"
    if c == "n":
        return "null"
    return "number"


@dataclass
class _Style:
    """How the file lays out its containers: an indent unit (empty if compact), separators."""

    unit: str
    newline: str
    key_sep: str
    item_sep: str


def _style(text: str, root: int) -> _Style:
    """The root container's layout: its indent unit, line break and separators."""
    unit, newline, key_sep, item_sep = "", "\n", ":", ","
    if text[root : root + 1] in ("{", "["):
        container = _container(text, root)
        if container.items:
            first = container.items[0]
            lead = text[root + 1 : first.start]
            if "\n" in lead:
                newline = "\r\n" if "\r\n" in lead else "\n"
                unit = lead.rsplit("\n", 1)[-1]
            if first.key is not None:
                key_end = _STRING.match(text, first.start)
                key_sep = text[key_end.end() : first.value_start] if key_end else ":"
            if len(container.items) > 1 and not unit:
                between = text[first.value_end : container.items[1].start]
                item_sep = between.strip() + (" " if between.endswith(" ") else "")
            elif not unit and key_sep.endswith(" "):
                item_sep = ", "  # one member, spaced after its colon: spaced after commas too
    return _Style(unit=unit, newline=newline, key_sep=key_sep, item_sep=item_sep)


def _render_value(value_text: str, style: _Style, depth: int) -> str:
    """A sent value laid out in the file's style at ``depth``; its literals as sent."""
    if depth > MAX_DEPTH:
        raise _CorruptError
    i = _skip_ws(value_text, 0)
    kind = _type_of(value_text, i)
    if kind not in ("object", "array"):
        return value_text[i : _value_end(value_text, i)]
    container = _container(value_text, i)
    opener, closer = ("{", "}") if kind == "object" else ("[", "]")
    if not container.items:
        return opener + closer
    parts = []
    for item in container.items:
        inner = _render_value(value_text[item.value_start : item.value_end], style, depth + 1)
        if item.key is not None:
            inner = json.dumps(item.key, ensure_ascii=False) + style.key_sep + inner
        parts.append(inner)
    if not style.unit:
        return opener + style.item_sep.join(parts) + closer
    pad = style.newline + style.unit * (depth + 1)
    return opener + pad + ("," + pad).join(parts) + style.newline + style.unit * depth + closer


def _array_index(token: str, size: int) -> int | None:
    if _INDEX.fullmatch(token) and int(token) < size:
        return int(token)
    return None


@dataclass
class _Member:
    """One member or element of an opened container, with the exact text around it."""

    before: str  # whitespace before it, and the comma for every member but the first
    key: str | None  # None in an array
    key_text: str  # the key as written with its colon and spacing ("" in an array)
    value: str | _Tree  # the value's exact text, or the value opened for an edit


@dataclass
class _Tree:
    """An object or array opened for editing: its members, then its closing text.

    Joining ``opener``, each member's ``before + key_text + value`` and ``tail`` gives back
    exactly the text it was opened from; an edit changes only the members it names.
    """

    kind: Literal["object", "array"]
    members: list[_Member]
    tail: str  # whitespace before the closing bracket, and the bracket

    @classmethod
    def open(cls, text: str) -> _Tree:
        container = _container(text, 0)
        members: list[_Member] = []
        previous = 1
        for item in container.items:
            members.append(
                _Member(
                    before=text[previous : item.start],
                    key=item.key,
                    key_text=text[item.start : item.value_start],
                    value=text[item.value_start : item.value_end],
                )
            )
            previous = item.value_end
        return cls(kind=container.kind, members=members, tail=text[previous:])

    @property
    def closer(self) -> str:
        return "}" if self.kind == "object" else "]"

    def find(self, token: str) -> int | None:
        if self.kind == "array":
            return _array_index(token, len(self.members))
        return next((n for n, m in enumerate(self.members) if m.key == token), None)

    def add(self, position: int, member: _Member, style: _Style, depth: int) -> None:
        """Put ``member`` at ``position``, separated like its neighbours."""
        members = self.members
        if not members:
            if style.unit:
                member.before = style.newline + style.unit * (depth + 1)
                self.tail = style.newline + style.unit * depth + self.closer
            else:
                self.tail = self.closer
            members.append(member)
            return
        if len(members) >= 2:
            separator = members[min(max(position, 1), len(members) - 1)].before
        elif "\n" in members[0].before:
            separator = "," + members[0].before
        else:
            separator = style.item_sep  # one member on one line: the file's separator
        if position == len(members):
            member.before = separator
            members.append(member)
        else:
            member.before = members[position].before
            members[position].before = separator
            members.insert(position, member)

    def remove(self, position: int) -> None:
        """Take out the member at ``position`` with the separator that went with it."""
        members = self.members
        if len(members) == 1:
            members.clear()
            self.tail = self.closer
        elif position < len(members) - 1:
            members[position + 1].before = members[position].before
            del members[position]
        else:
            del members[position]

    def dump(self, parts: list[str]) -> None:
        parts.append("{" if self.kind == "object" else "[")
        for member in self.members:
            parts.append(member.before)
            parts.append(member.key_text)
            if isinstance(member.value, str):
                parts.append(member.value)
            else:
                member.value.dump(parts)
        parts.append(self.tail)


@dataclass
class _Document:
    lead: str
    value: str | _Tree
    trail: str

    def dump(self) -> str:
        parts = [self.lead]
        if isinstance(self.value, str):
            parts.append(self.value)
        else:
            self.value.dump(parts)
        parts.append(self.trail)
        return "".join(parts)


def _corrupt() -> CorruptDocumentError:
    return CorruptDocumentError(
        "this file is not valid json", context={"format": "json", "reason": "invalid_json"}
    )


class JsonFile:
    """A json file's text, its byte order mark, and the edits that splice it."""

    def __init__(self, data: bytes) -> None:
        self.bom = data.startswith(BOM)
        body = data[len(BOM) :] if self.bom else data
        try:
            self.text = body.decode("utf-8")
            self.decodable = True
        except UnicodeDecodeError:
            self.text = body.decode("utf-8", errors="replace")
            self.decodable = False
        problem = json_problem(self.text)
        if problem == "invalid_json":
            raise _corrupt()
        self.duplicate_keys = problem == "duplicate_keys"
        self.root = _skip_ws(self.text, 0)
        self._style: _Style | None = None
        self._edited: _Document | None = None

    @property
    def style(self) -> _Style:
        """The file's layout, read once before any edit: new values follow it."""
        if self._style is None:
            self._style = _style(self.text, self.root)
        return self._style

    def to_bytes(self) -> bytes:
        text = self.text if self._edited is None else self._edited.dump()
        return (BOM if self.bom else b"") + text.encode("utf-8")

    # ----- finding ----------------------------------------------------------------------

    def _out_of_range(self, op: str, number: int, detail: str) -> UnsupportedFileOperationError:
        return UnsupportedFileOperationError(
            kind="json", reason="out_of_range", op=op, operation_number=number, detail=detail
        )

    def _value_start(self, tokens: list[str], *, op: str, number: int) -> int:
        """Where the value at ``tokens`` starts in the text (for reading)."""
        i = self.root
        for depth, token in enumerate(tokens):
            if self.text[i : i + 1] not in ("{", "["):
                raise self._out_of_range(op, number, "a path goes through a value with no members")
            container = _container(self.text, i)
            if container.kind == "object":
                found = next((n for n, it in enumerate(container.items) if it.key == token), None)
            else:
                found = _array_index(token, len(container.items))
            if found is None:
                raise self._out_of_range(op, number, f"nothing at '{token}' (level {depth + 1})")
            i = container.items[found].value_start
        return i

    # ----- editing ----------------------------------------------------------------------

    def _document(self) -> _Document:
        if self._edited is None:
            end = _value_end(self.text, self.root)
            self._edited = _Document(
                lead=self.text[: self.root],
                value=self.text[self.root : end],
                trail=self.text[end:],
            )
        return self._edited

    def _parent(self, tokens: list[str], *, op: str, number: int) -> _Tree:
        """The container holding ``tokens``' last one, opened along the way."""
        document = self._document()
        if isinstance(document.value, str):
            if document.value[:1] not in ("{", "["):
                raise self._out_of_range(op, number, "the document has no members")
            document.value = _Tree.open(document.value)
        tree = document.value
        for depth, token in enumerate(tokens[:-1]):
            found = tree.find(token)
            if found is None:
                raise self._out_of_range(op, number, f"nothing at '{token}' (level {depth + 1})")
            member = tree.members[found]
            if isinstance(member.value, str):
                if member.value[:1] not in ("{", "["):
                    raise self._out_of_range(
                        op, number, "a path goes through a value with no members"
                    )
                member.value = _Tree.open(member.value)
            tree = member.value
        return tree

    def set(self, pointer: str, value: str, *, number: int) -> None:
        tokens = decode_pointer(pointer)
        style = self.style
        if not tokens:
            self._document().value = _render_value(value, style, 0)
            return
        parent = self._parent(tokens, op="set", number=number)
        depth = len(tokens)
        found = parent.find(tokens[-1])
        rendered = _render_value(value, style, depth)
        if found is not None:
            parent.members[found].value = rendered
            return
        if parent.kind == "array":
            raise self._out_of_range("set", number, "set does not add array elements; use insert")
        key_text = json.dumps(tokens[-1], ensure_ascii=False) + style.key_sep
        member = _Member(before="", key=tokens[-1], key_text=key_text, value=rendered)
        parent.add(len(parent.members), member, style, depth - 1)

    def insert(self, pointer: str, value: str, *, number: int) -> None:
        tokens = decode_pointer(pointer)
        parent = self._parent(tokens, op="insert", number=number)
        if parent.kind != "array":
            raise self._out_of_range("insert", number, "insert adds to an array")
        last = tokens[-1]
        size = len(parent.members)
        position = size if last == "-" else int(last)
        if position > size:
            raise self._out_of_range("insert", number, f"the array has {size} elements")
        rendered = _render_value(value, self.style, len(tokens))
        member = _Member(before="", key=None, key_text="", value=rendered)
        parent.add(position, member, self.style, len(tokens) - 1)

    def delete(self, pointer: str, *, number: int) -> None:
        tokens = decode_pointer(pointer)
        parent = self._parent(tokens, op="delete", number=number)
        found = parent.find(tokens[-1])
        if found is None:
            raise self._out_of_range("delete", number, f"nothing at '{tokens[-1]}'")
        parent.remove(found)

    # ----- reading ----------------------------------------------------------------------

    def nodes(
        self, pointer: str, limit: int
    ) -> Iterator[tuple[str, _NodeType, str | None, int | None]]:
        """``(pointer, type, literal, size)`` depth first under ``pointer``, at most ``limit``."""
        start = self._value_start(decode_pointer(pointer), op="read", number=1)
        stack: list[tuple[str, int]] = [(pointer, start)]
        emitted = 0
        while stack and emitted < limit:
            where, i = stack.pop()
            kind = _type_of(self.text, i)
            emitted += 1
            if kind in ("object", "array"):
                container = _container(self.text, i)
                yield where, kind, None, len(container.items)
                children = []
                for n, item in enumerate(container.items):
                    token = item.key if item.key is not None else str(n)
                    children.append((f"{where}/{_encode_token(token)}", item.value_start))
                stack.extend(reversed(children))
            else:
                yield where, kind, self.text[i : _value_end(self.text, i)], None

    def indent(self) -> str:
        return self.style.unit


def _window(window: ReadWindow | None) -> JsonWindow:
    return window if isinstance(window, JsonWindow) else JsonWindow()


class JsonEngine:
    kind: Literal["json"] = "json"

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        json_file = JsonFile(data)
        chosen = _window(window)
        nodes: list[JsonNode] = []
        spent, truncated = 0, False
        try:
            for where, kind, literal, size in json_file.nodes(chosen.pointer, chosen.max_nodes + 1):
                if len(nodes) == chosen.max_nodes:
                    truncated = True
                    break
                shown, was_cut = cut(literal) if literal is not None else (None, False)
                spent, fits = within_read_budget(spent, where + (shown or ""), 0.85)
                if not fits:
                    truncated = True
                    break
                nodes.append(
                    JsonNode(
                        pointer=where,
                        type=kind,
                        literal=shown,
                        size=size,
                        truncated=was_cut,
                    )
                )
                truncated = truncated or was_cut
        except _CorruptError as exc:
            raise _corrupt() from exc
        extra: dict[str, Any] = {}
        if not json_file.decodable:
            extra = {"editable": False, "not_editable_reason": "not_utf8"}
        elif json_file.duplicate_keys:
            extra = {"editable": False, "not_editable_reason": "duplicate_keys"}
        return JsonRead(
            indent=json_file.indent()[:16],
            window=chosen,
            nodes=tuple(nodes),
            truncated=truncated,
            limits=(JSON_POINTER_LIMIT, _LITERAL_LIMIT),
            **extra,
        )

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        json_file = JsonFile(data)
        chosen = _window(window)
        parts: list[str] = []
        size = 0
        shown = 0
        more = False
        try:
            for where, kind, literal, count in json_file.nodes(
                chosen.pointer, chosen.max_nodes + 1
            ):
                if shown == chosen.max_nodes:
                    more = True
                    break
                if literal is None:
                    noun = "members" if kind == "object" else "elements"
                    line = f"{where or '(root)'}: {kind}, {count} {noun}\n"
                else:
                    value, was_cut = cut(literal)
                    line = f"{where or '(root)'} = {value}{' [cut]' if was_cut else ''}\n"
                size += len(line.encode("utf-8"))
                if size > MAX_RENDER_BYTES:
                    more = True
                    break
                parts.append(line)
                shown += 1
        except _CorruptError as exc:
            raise _corrupt() from exc
        return RenderedText(kind="json", text="".join(parts), truncated=more)

    def apply(self, data: bytes, edit: FileEdit) -> EngineOutput:
        operations = getattr(edit, "operations", ())
        if not operations:
            return EngineOutput(data=data, changed=False)
        json_file = JsonFile(data)
        if not json_file.decodable:
            raise FileEditWouldDamageError(kind="json", reason="not_utf8")
        if json_file.duplicate_keys:
            raise FileEditWouldDamageError(kind="json", reason="duplicate_keys")
        try:
            for number, op in enumerate(operations, start=1):
                if isinstance(op, JsonSet):
                    json_file.set(op.pointer, op.value, number=number)
                elif isinstance(op, JsonInsert):
                    json_file.insert(op.pointer, op.value, number=number)
                elif isinstance(op, JsonDelete):
                    json_file.delete(op.pointer, number=number)
                else:  # pragma: no cover - the edit's union admits nothing else
                    msg = "not a json operation"
                    raise TypeError(msg)
        except _CorruptError as exc:
            raise _corrupt() from exc
        out = json_file.to_bytes()
        if JsonFile(out).duplicate_keys:  # invalid json raises here: never a damaged file
            raise FileEditWouldDamageError(kind="json", reason="duplicate_keys")
        return EngineOutput(data=out, changed=out != data)


ENGINE = JsonEngine()
