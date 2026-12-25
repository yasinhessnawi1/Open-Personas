"""The json engine (FV0 T3): an edit changes only the text it names.

Key order, indentation, separators, number literals (a 30-digit integer, a long decimal,
``12.50``), string escapes, a byte order mark and a final newline or its absence all
survive every edit that does not name them: nothing is ever loaded and dumped again.
"""

from __future__ import annotations

import json
import random
from typing import Any

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_READ_JSON_BYTES, MAX_RENDER_BYTES, MAX_VALUE_CHARS
from persona.files.reads import JsonRead
from persona.files.windows import JsonWindow

from ._helpers import edit, no_ops

JSON = engine_for("json")

BIG_INT = "123456789012345678901234567890"
LONG_DECIMAL = "0.1000000000000000055511151231257827021181583404541015625"


def _set(pointer: str, value: str) -> dict[str, object]:
    return {"op": "set", "pointer": pointer, "value": value}


def _insert(pointer: str, value: str) -> dict[str, object]:
    return {"op": "insert", "pointer": pointer, "value": value}


def _delete(pointer: str) -> dict[str, object]:
    return {"op": "delete", "pointer": pointer}


def _apply(data: bytes, *ops: dict[str, object]) -> bytes:
    return bytes(JSON.apply(data, edit("json", *ops)).data)


# ----- fidelity -------------------------------------------------------------------------


def test_numbers_keep_their_digits_and_keys_their_order() -> None:
    data = (
        '{\n  "z": ' + BIG_INT + ',\n  "a": ' + LONG_DECIMAL + ',\n  "price": 12.50,\n'
        '  "e": 1E+2,\n  "s": "caf\\u00e9",\n  "n": 1\n}'
    ).encode()
    out = _apply(data, _set("/n", "2"))
    assert out == data.replace(b'"n": 1', b'"n": 2')  # everything else byte for byte


def test_a_number_sent_keeps_exactly_the_digits_it_was_sent_with() -> None:
    out = _apply(b'{"a": 1}', _set("/a", "12.50"), _set("/b", BIG_INT), _set("/c", LONG_DECIMAL))
    assert out == (
        b'{"a": 12.50, "b": ' + BIG_INT.encode() + b', "c": ' + LONG_DECIMAL.encode() + b"}"
    )


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        # two spaces, LF, final newline
        (b'{\n  "a": 1,\n  "b": [1, 2]\n}\n', b'{\n  "a": 1,\n  "b": [1, 2],\n  "c": true\n}\n'),
        # four spaces, CRLF, no final newline
        (b'{\r\n    "a": 1\r\n}', b'{\r\n    "a": 1,\r\n    "c": true\r\n}'),
        # tabs, a byte order mark
        (b'\xef\xbb\xbf{\n\t"a": 1\n}\n', b'\xef\xbb\xbf{\n\t"a": 1,\n\t"c": true\n}\n'),
        # compact with spaces after the separators
        (b'{"a": 1, "b": 2}', b'{"a": 1, "b": 2, "c": true}'),
        # compact, no spaces
        (b'{"a":1,"b":2}', b'{"a":1,"b":2,"c":true}'),
    ],
)
def test_a_new_key_is_laid_out_like_its_neighbours(data: bytes, expected: bytes) -> None:
    assert _apply(data, _set("/c", "true")) == expected


def test_a_new_object_follows_the_files_indentation() -> None:
    data = b'{\n  "a": {\n    "x": 1\n  }\n}\n'
    out = _apply(data, _set("/a/y", '{"k": [1, {"m": null}], "e": {}}'))
    assert out == (
        b'{\n  "a": {\n    "x": 1,\n    "y": {\n      "k": [\n        1,\n        {\n'
        b'          "m": null\n        }\n      ],\n      "e": {}\n    }\n  }\n}\n'
    )
    assert json.loads(out)["a"]["y"] == {"k": [1, {"m": None}], "e": {}}


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("/a/0", b'{"a": [0, 1, 2, 3]}'),
        ("/a/1", b'{"a": [1, 0, 2, 3]}'),
        ("/a/3", b'{"a": [1, 2, 3, 0]}'),
        ("/a/-", b'{"a": [1, 2, 3, 0]}'),
    ],
)
def test_insert_counts_array_indexes_from_0(pointer: str, expected: bytes) -> None:
    assert _apply(b'{"a": [1, 2, 3]}', _insert(pointer, "0")) == expected


@pytest.mark.parametrize("unit", ["\t", "    "])
def test_a_new_container_takes_the_files_own_indent_unit(unit: str) -> None:
    data = ("{\n" + unit + '"a": []\n}').encode()
    out = _apply(data, _insert("/a/0", "1"), _set("/b", '{"k": [2]}'))
    u = unit.encode()
    assert out == (
        b"{\n"
        + u
        + b'"a": [\n'
        + u * 2
        + b"1\n"
        + u
        + b"],\n"
        + u
        + b'"b": {\n'
        + u * 2
        + b'"k": [\n'
        + u * 3
        + b"2\n"
        + u * 2
        + b"]\n"
        + u
        + b"}\n}"
    )


def test_insert_into_an_empty_array_in_a_pretty_file() -> None:
    out = _apply(b'{\n  "a": [],\n  "b": {}\n}', _insert("/a/0", "1"), _set("/b/k", '"v"'))
    assert out == b'{\n  "a": [\n    1\n  ],\n  "b": {\n    "k": "v"\n  }\n}'


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("/a/0", b'{\n  "a": [\n    2,\n    3\n  ]\n}'),
        ("/a/1", b'{\n  "a": [\n    1,\n    3\n  ]\n}'),
        ("/a/2", b'{\n  "a": [\n    1,\n    2\n  ]\n}'),
    ],
)
def test_delete_takes_its_separator_with_it(pointer: str, expected: bytes) -> None:
    assert _apply(b'{\n  "a": [\n    1,\n    2,\n    3\n  ]\n}', _delete(pointer)) == expected


def test_deleting_the_only_member_leaves_an_empty_container() -> None:
    assert _apply(b'{\n  "a": {\n    "k": 1\n  }\n}', _delete("/a/k")) == b'{\n  "a": {}\n}'


def test_pointer_escapes_name_keys_with_a_slash_or_a_tilde() -> None:
    data = b'{"a/b": 1, "m~n": 2, "": 3}'
    out = _apply(data, _set("/a~1b", "10"), _set("/m~0n", "20"), _set("/", "30"))
    assert out == b'{"a/b": 10, "m~n": 20, "": 30}'


def test_a_pointer_decodes_tilde_one_before_tilde_zero() -> None:
    """RFC 6901: ``~01`` is the key ``~1``, not ``/``."""
    out = _apply(b'{"~1": 1, "/": 2}', _set("/~01", "10"))
    assert out == b'{"~1": 10, "/": 2}'


def test_an_integer_past_4300_digits_is_kept_and_can_be_sent() -> None:
    """Numbers are never converted, so Python's int digit limit never applies."""
    huge = "7" * 5_000
    out = _apply(b'{"a": ' + huge.encode() + b', "b": 1}', _set("/b", huge))
    assert out == b'{"a": ' + huge.encode() + b', "b": ' + huge.encode() + b"}"


def test_setting_the_whole_document() -> None:
    assert _apply(b'  {"a": 1}\n', _set("", "[1, 2]")) == b"  [1, 2]\n"


def test_operations_apply_in_order_each_seeing_the_last() -> None:
    out = _apply(b'{"a": [1]}', _insert("/a/-", "2"), _delete("/a/0"), _set("/a/0", '"x"'))
    assert out == b'{"a": ["x"]}'


def test_no_operations_and_a_no_op_leave_the_bytes_identical() -> None:
    data = b'\xef\xbb\xbf{\r\n  "a": 1.0\r\n}'
    assert JSON.apply(data, no_ops("json")).data == data
    same = JSON.apply(data, edit("json", _set("/a", "1.0")))
    assert (same.data, same.changed) == (data, False)


# ----- refusals -------------------------------------------------------------------------


def test_a_file_with_a_repeated_key_is_read_but_never_edited() -> None:
    data = b'{"a": 1, "b": {"k": 1, "k": 2}}'
    read = JSON.inspect(data, None)
    assert isinstance(read, JsonRead)
    assert (read.editable, read.not_editable_reason) == (False, "duplicate_keys")
    with pytest.raises(FileEditWouldDamageError) as caught:
        JSON.apply(data, edit("json", _set("/a", "2")))
    assert caught.value.reason == "duplicate_keys"


def test_a_file_that_is_not_utf8_is_read_but_never_edited() -> None:
    data = b'{"name": "caf\xe9"}'
    read = JSON.inspect(data, None)
    assert isinstance(read, JsonRead)
    assert (read.editable, read.not_editable_reason) == (False, "not_utf8")
    with pytest.raises(FileEditWouldDamageError) as caught:
        JSON.apply(data, edit("json", _set("/name", '"x"')))
    assert caught.value.reason == "not_utf8"


@pytest.mark.parametrize("data", [b"{", b'{"a": 1,}', b"NaN", b'{"a": Infinity}', b"", b"[1] [2]"])
def test_invalid_json_is_corrupt(data: bytes) -> None:
    with pytest.raises(CorruptDocumentError):
        JSON.inspect(data, None)
    with pytest.raises(CorruptDocumentError):
        JSON.apply(data, edit("json", _set("", "1")))


@pytest.mark.parametrize(
    "op",
    [
        _set("/missing/x", "1"),  # a path through a member that is not there
        _set("/a/5", "1"),  # set does not add array elements
        _set("/s/x", "1"),  # a path through a string
        _insert("/a/4", "1"),  # past the end of a three element array
        _insert("/o/0", "1"),  # insert adds to an array only
        _delete("/o/missing"),
        _delete("/a/3"),
        _delete("/a/01"),  # not an RFC 6901 index
    ],
)
def test_a_pointer_to_nothing_is_out_of_range(op: dict[str, object]) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        JSON.apply(b'{"a": [1, 2, 3], "o": {}, "s": "t"}', edit("json", _set("/n", "1"), op))
    assert (caught.value.reason, caught.value.operation_number) == ("out_of_range", 2)


def test_a_read_of_a_pointer_to_nothing_is_out_of_range() -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        JSON.inspect(b'{"a": 1}', JsonWindow(pointer="/b"))
    assert caught.value.reason == "out_of_range"


# ----- reading --------------------------------------------------------------------------


def test_a_read_shows_literals_exactly_as_written() -> None:
    data = b'{\n  "price": 12.50,\n  "big": ' + BIG_INT.encode() + b',\n  "s": "caf\\u00e9",\n'
    data += b'  "list": [true, null]\n}'
    read = JSON.inspect(data, None)
    assert isinstance(read, JsonRead)
    assert [(n.pointer, n.type, n.literal, n.size) for n in read.nodes] == [
        ("", "object", None, 4),
        ("/price", "number", "12.50", None),
        ("/big", "number", BIG_INT, None),
        ("/s", "string", '"caf\\u00e9"', None),
        ("/list", "array", None, 2),
        ("/list/0", "boolean", "true", None),
        ("/list/1", "null", "null", None),
    ]
    assert read.indent == "  "
    assert not read.truncated


def test_a_window_starts_at_its_pointer_and_stops_at_its_count() -> None:
    read = JSON.inspect(b'{"a": {"b": [1, 2, 3]}, "z": 0}', JsonWindow(pointer="/a/b", max_nodes=2))
    assert isinstance(read, JsonRead)
    assert [n.pointer for n in read.nodes] == ["/a/b", "/a/b/0"]
    assert read.truncated


def test_a_long_literal_is_cut_and_marked() -> None:
    read = JSON.inspect(b'["' + b"x" * (MAX_VALUE_CHARS + 10) + b'"]', None)
    assert isinstance(read, JsonRead)
    literal = read.nodes[1].literal
    assert literal is not None
    assert len(literal) == MAX_VALUE_CHARS
    assert read.nodes[1].truncated
    assert read.truncated


def test_a_window_of_long_literals_stays_within_the_read_bound() -> None:
    data = json.dumps(["\x01" * MAX_VALUE_CHARS] * 500).encode()
    read = JSON.inspect(data, JsonWindow(max_nodes=500))
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES
    assert read.truncated


def test_a_render_is_bounded() -> None:
    rendered = JSON.render(json.dumps(["y" * 200] * 2_000).encode(), JsonWindow(max_nodes=1_000))
    assert len(rendered.text.encode()) <= MAX_RENDER_BYTES
    assert rendered.truncated


# ----- fuzz: every edit leaves json that loads and matches a model -----------------------

_NUMBERS = ["0", "-1", "12.50", "1e5", "-0.0", BIG_INT, LONG_DECIMAL]
_KEYS = ["a", "b", "a/b", "m~n", "é", "", "k"]


def _hooks(text: str) -> Any:  # noqa: ANN401
    """The document with key order kept and number literals as written."""
    return json.loads(
        text,
        object_pairs_hook=lambda pairs: ("obj", [[k, v] for k, v in pairs]),
        parse_int=lambda s: ("num", s),
        parse_float=lambda s: ("num", s),
    )


def _random_value(rng: random.Random, depth: int = 0) -> Any:  # noqa: ANN401
    roll = rng.random()
    if depth < 3 and roll < 0.25:
        keys = rng.sample(_KEYS, rng.randint(0, 3))
        return ("obj", [[k, _random_value(rng, depth + 1)] for k in keys])
    if depth < 3 and roll < 0.45:
        return [_random_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return rng.choice([("num", rng.choice(_NUMBERS)), "s", 'é\n"q"', True, False, None])


def _dump(value: Any, unit: str | None, sep: tuple[str, str], level: int = 0) -> str:  # noqa: ANN401
    if isinstance(value, tuple) and value[0] == "num":
        return str(value[1])
    if not isinstance(value, (tuple, list)):
        return json.dumps(value)
    is_obj = isinstance(value, tuple)
    items = value[1] if is_obj else value
    if not items:
        return "{}" if is_obj else "[]"
    parts = [
        (json.dumps(k) + sep[1] if is_obj else "") + _dump(v, unit, sep, level + 1)
        for k, v in (items if is_obj else [(None, v) for v in items])
    ]
    opener, closer = ("{", "}") if is_obj else ("[", "]")
    if unit is None:
        return opener + sep[0].join(parts) + closer
    pad = "\n" + unit * (level + 1)
    return opener + pad + ("," + pad).join(parts) + "\n" + unit * level + closer


def _random_document(rng: random.Random) -> bytes:
    value = _random_value(rng)
    if rng.random() < 0.8:
        value = ("obj", [[k, _random_value(rng, 1)] for k in rng.sample(_KEYS, 3)])
    unit = rng.choice([None, "  ", "    ", "\t"])
    text = _dump(value, unit, (", ", ": ") if unit or rng.random() < 0.5 else (",", ":"))
    if unit is not None and rng.random() < 0.3:
        text = text.replace("\n", "\r\n")
    text += rng.choice(["", "\n", "\r\n", "  "])
    return (b"\xef\xbb\xbf" if rng.random() < 0.2 else b"") + text.encode()


def _pointers(value: Any, where: str = "") -> list[tuple[str, Any]]:  # noqa: ANN401
    found = [(where, value)]
    if isinstance(value, tuple) and value[0] == "obj":
        for k, v in value[1]:
            found += _pointers(v, f"{where}/{k.replace('~', '~0').replace('/', '~1')}")
    elif isinstance(value, list):
        for n, v in enumerate(value):
            found += _pointers(v, f"{where}/{n}")
    return found


def _random_op(rng: random.Random, model: list[Any]) -> dict[str, object]:
    """One random operation, applied to ``model`` (``model[0]`` is the document)."""
    pointers = _pointers(model[0])
    objects = [(p, v) for p, v in pointers if isinstance(v, tuple) and v[0] == "obj"]
    arrays = [(p, v) for p, v in pointers if isinstance(v, list)]
    members = [(p, v) for p, v in pointers if p]
    new = _random_value(rng, 2)
    text = _dump(new, None, (",", ":"))
    roll = rng.random()
    if roll < 0.25 and objects:
        where, obj = rng.choice(objects)
        key = rng.choice(_KEYS)
        for pair in obj[1]:
            if pair[0] == key:
                pair[1] = new
                break
        else:
            obj[1].append([key, new])
        return _set(f"{where}/{key.replace('~', '~0').replace('/', '~1')}", text)
    if roll < 0.45 and arrays:
        where, array = rng.choice(arrays)
        position = rng.randint(0, len(array))
        token = "-" if position == len(array) and rng.random() < 0.5 else str(position)
        array.insert(position, new)
        return _insert(f"{where}/{token}", text)
    if roll < 0.7 and members:
        where, _ = rng.choice(members)
        parent_pointer, _, last = where.rpartition("/")
        parent = dict(pointers)[parent_pointer]
        if isinstance(parent, list):
            del parent[int(last)]
        else:
            key = last.replace("~1", "/").replace("~0", "~")
            parent[1][:] = [pair for pair in parent[1] if pair[0] != key]
        return _delete(where)
    where, _ = rng.choice(pointers)
    if not where:
        model[0] = new
    else:
        parent_pointer, _, last = where.rpartition("/")
        parent = dict(pointers)[parent_pointer]
        if isinstance(parent, list):
            parent[int(last)] = new
        else:
            key = last.replace("~1", "/").replace("~0", "~")
            next(pair for pair in parent[1] if pair[0] == key)[1] = new
    return _set(where, text)


def test_random_edits_leave_json_that_loads_to_the_model() -> None:
    rng = random.Random(7)
    for _ in range(1_500):
        data = _random_document(rng)
        bom = data.startswith(b"\xef\xbb\xbf")
        text = data.removeprefix(b"\xef\xbb\xbf").decode()
        assert JSON.apply(data, no_ops("json")).data == data
        model = [_hooks(text)]
        ops = [_random_op(rng, model) for _ in range(rng.randint(1, 4))]
        out = _apply(data, *ops)
        assert out.startswith(b"\xef\xbb\xbf") == bom
        assert _hooks(out.removeprefix(b"\xef\xbb\xbf").decode()) == model[0], (data, ops, out)
        # Whatever was after the document (a final newline or its absence) is untouched.
        assert out.endswith(text[len(text.rstrip()) :].encode())
