"""What a text field's stored appearance draws around its text: background, border, pictures.

pypdf builds a new appearance from the field's text and the colours its ``/MK`` names. A
form can draw its box in the stored appearance only, or draw more than those colours say
(a bevel, a dashed line, a logo), so that drawing is carried over: every operation of the
old stream outside its text objects, under the new text. The two streams may use different
coordinates, so the kept drawing is mapped to the place a viewer showed it at (PDF 32000-1,
12.5.5).
"""

from __future__ import annotations

from typing import Any

__all__ = ["keep_box", "turned"]

#: The longest stored appearance that is taken apart (a field's is a few hundred bytes).
_MAX_APPEARANCE_BYTES = 1024 * 1024
_PAINTS = frozenset(
    (b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"sh", b"Do", b"INLINE IMAGE")
)
_TEXT_MARKER = b"/Tx BMC"
_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

_Matrix = tuple[float, float, float, float, float, float]
_Operation = tuple[Any, bytes]


def turned(widget: Any) -> bool:  # noqa: ANN401
    """Whether the field's text runs up or down its rectangle: its colours (``/MK``) say so,
    or its stored appearance's matrix does. pypdf lays text out along the rectangle's width
    only, so in such a field it comes out squashed."""
    from pypdf.generic import StreamObject  # noqa: PLC0415 - the worker only

    turn = _inside(_inside(widget, "/MK"), "/R")
    if isinstance(turn, (int, float)) and turn % 180:
        return True
    stored = _inside(_inside(widget, "/AP"), "/N")
    matrix = _inside(stored, "/Matrix") if isinstance(stored, StreamObject) else None
    first = [v.get_object() for v in matrix[:2]] if isinstance(matrix, list) else []
    if len(first) < 2 or not all(isinstance(v, (int, float)) for v in first):  # noqa: PLR2004
        return False  # none, or one no viewer can use: the text is level
    return bool(abs(first[1]) > abs(first[0]))


def _inside(holder: Any, key: str) -> Any:  # noqa: ANN401
    """The entry ``key`` of a dictionary, read through its reference; None when ``holder``
    is no dictionary. An entry that is null in the file means the same as a missing one."""
    value = holder.get(key) if isinstance(holder, dict) else None
    return value.get_object() if value is not None else None


def keep_box(old: Any, new: Any) -> None:  # noqa: ANN401
    """Draw ``old``'s box under the text of ``new``, in place; nothing when it has none, or
    when ``old`` is not a stream that can be taken apart."""
    from pypdf.errors import PyPdfError  # noqa: PLC0415 - the worker only
    from pypdf.generic import (  # noqa: PLC0415
        ContentStream,
        DictionaryObject,
        NameObject,
        NumberObject,
        StreamObject,
    )

    old = old.get_object() if old is not None else None
    if not isinstance(old, StreamObject) or old.get("/Type") == "/XRef":
        return
    try:
        if len(old.get_data()) > _MAX_APPEARANCE_BYTES:
            return
        resources = old.get("/Resources")
        resources = resources.get_object() if resources is not None else DictionaryObject()
        kept = _box(ContentStream(old, None).operations, resources)
        matrix = _between(old, new)
        if not kept or matrix is None:
            return
        drawn = ContentStream(None, None)
        drawn.operations = kept
        box = bytes(drawn.get_data())
    except (PyPdfError, ValueError, TypeError, AttributeError, KeyError, NotImplementedError):
        return
    placed = b""
    if any(abs(a - b) > 1e-6 for a, b in zip(matrix, _IDENTITY, strict=True)):
        placed = " ".join(f"{v:.6f}" for v in matrix).encode() + b" cm\n"
    text = bytes(new.get_data())
    at = text.find(_TEXT_MARKER)
    if at >= 0:  # the box pypdf drew from the colours goes: the stored one takes its place
        text = b"q\n" + text[at:]
    content = b"q\n" + placed + box + b"\nQ\n" + text
    new.set_data(content)
    new[NameObject("/Length")] = NumberObject(len(content))
    own = new["/Resources"].get_object()
    for name in resources:
        if name not in own:
            own[NameObject(name)] = resources.raw_get(name)


def _box(operations: list[_Operation], resources: Any) -> list[_Operation]:  # noqa: ANN401
    """The operations outside every text object, without the field-text marks and without
    the ``q`` to ``Q`` groups that paint nothing; empty when nothing is painted."""
    kept: list[_Operation] = []
    groups: list[int] = []  # where each open q stands in ``kept``
    painted = [False]  # whether each open group, and the stream itself, paints
    marks: list[bool] = []  # each open mark: whether it is the field-text mark
    in_text = False
    for operands, operator in operations:
        if operator == b"BT" or in_text:
            in_text = operator != b"ET"
            continue
        if operator in (b"BMC", b"BDC"):
            marks.append(bool(operands) and operands[0] == "/Tx")
            if marks[-1]:
                continue
        elif operator == b"EMC":
            if not marks or marks.pop():
                continue
        elif operator == b"q":
            groups.append(len(kept))
            painted.append(False)
        elif operator == b"Q":
            if not groups:
                return []  # the stream closes a group it never opened
            start = groups.pop()
            if not painted.pop():
                del kept[start:]
                continue
            painted[-1] = True
        elif operator == b"Do" and _holds_text(operands, resources):
            continue
        elif operator in _PAINTS:
            painted[-1] = True
        kept.append((operands, operator))
    if not any(painted):
        return []
    return kept + [([], b"Q")] * len(groups)


def _holds_text(operands: Any, resources: Any) -> bool:  # noqa: ANN401
    """Whether the object ``Do`` draws may show text (the old value): a form that has a
    text object, or draws other objects. A picture never does."""
    drawn = resources["/XObject"][operands[0]].get_object()
    if drawn.get("/Subtype") == "/Image":
        return False
    data = drawn.get_data()
    return b"BT" in data or b"Do" in data


def _between(old: Any, new: Any) -> _Matrix | None:  # noqa: ANN401
    """The matrix from ``old``'s coordinates to ``new``'s, both shown in one rectangle."""
    source, target = _to_unit(old), _to_unit(new)
    if source is None or target is None:
        return None
    a, b, c, d, e, f = target
    size = a * d - b * c
    if not size:
        return None
    inverse = (d / size, -b / size, -c / size, a / size)
    return _times(
        source,
        (*inverse, -(e * inverse[0] + f * inverse[2]), -(e * inverse[1] + f * inverse[3])),
    )


def _to_unit(stream: Any) -> _Matrix | None:  # noqa: ANN401
    """The matrix that takes an appearance's coordinates to the unit square, as a viewer
    takes them to the field's rectangle: its ``/Matrix``, then its box scaled to fit."""
    left, bottom, right, top = (float(v) for v in stream["/BBox"])
    raw = stream.get("/Matrix")
    matrix: Any = _IDENTITY if raw is None else tuple(float(v) for v in raw.get_object())
    corners = [
        (x * matrix[0] + y * matrix[2] + matrix[4], x * matrix[1] + y * matrix[3] + matrix[5])
        for x in (left, right)
        for y in (bottom, top)
    ]
    x0, x1 = min(x for x, _ in corners), max(x for x, _ in corners)
    y0, y1 = min(y for _, y in corners), max(y for _, y in corners)
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        return None
    across, up = 1 / (x1 - x0), 1 / (y1 - y0)
    return _times(matrix, (across, 0.0, 0.0, up, -x0 * across, -y0 * up))


def _times(first: _Matrix, then: _Matrix) -> _Matrix:
    a, b, c, d, e, f = first
    g, h, i, j, k, m = then
    return (
        a * g + b * i,
        a * h + b * j,
        c * g + d * i,
        c * h + d * j,
        e * g + f * i + k,
        e * h + f * j + m,
    )
