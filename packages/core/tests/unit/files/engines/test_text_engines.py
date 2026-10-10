"""The txt and md engines (FV0 T3): bytes not touched stay byte-identical.

Line endings (``\\r\\n``, ``\\n``, ``\\r``, mixed), a byte order mark, a final line ending or
its absence, characters Python's ``splitlines`` would split on: each survives every edit
that does not name it. A file that is not UTF-8 is read but never edited.
"""

from __future__ import annotations

import random

import pytest
from persona.files.engines import engine_for
from persona.files.engines._text import TextFile
from persona.files.engines.markdown import outline
from persona.files.errors import FileEditWouldDamageError, UnsupportedFileOperationError
from persona.files.limits import MAX_READ_JSON_BYTES, MAX_RENDER_BYTES, MAX_VALUE_CHARS
from persona.files.reads import MarkdownRead, TextRead
from persona.files.windows import LineWindow

from ._helpers import edit, no_ops

TXT = engine_for("txt")
MD = engine_for("md")

INSERT_2 = {"op": "insert_lines", "before_line": 2, "lines": ["NEW"]}


# ----- fidelity -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"a\r\nb\r\nc\r\n", b"a\r\nNEW\r\nb\r\nc\r\n"),  # CRLF
        (b"a\nb\nc", b"a\nNEW\nb\nc"),  # no final newline: still none
        (b"a\rb\rc\r", b"a\rNEW\rb\rc\r"),  # old Mac endings
        (b"\xef\xbb\xbfa\nb\n", b"\xef\xbb\xbfa\nNEW\nb\n"),  # BOM kept
        (b"a\r\nb\nc\rd", b"a\r\nNEW\r\nb\nc\rd"),  # mixed: the neighbour's ending
        (b"a\x0cb\n\xe2\x80\xa8c\n", b"a\x0cb\nNEW\n\xe2\x80\xa8c\n"),  # \f, U+2028: not breaks
    ],
)
def test_an_insert_touches_no_other_byte(data: bytes, expected: bytes) -> None:
    assert TXT.apply(data, edit("txt", INSERT_2)).data == expected


def test_replacing_lines_keeps_the_replaced_blocks_final_ending() -> None:
    data = b"one\r\ntwo\r\nthree"
    out = TXT.apply(
        data,
        edit("txt", {"op": "replace_lines", "start_line": 2, "end_line": 3, "lines": ["2", "3"]}),
    ).data
    assert out == b"one\r\n2\r\n3"  # still no final ending


def test_deleting_lines_removes_exactly_their_bytes() -> None:
    """The line before keeps its own ending: no byte that was not named changes."""
    out = TXT.apply(
        b"a\nb\nc", edit("txt", {"op": "replace_lines", "start_line": 3, "end_line": 3})
    ).data
    assert out == b"a\nb\n"
    out = TXT.apply(
        b"a\r\nb\nc\n", edit("txt", {"op": "replace_lines", "start_line": 2, "end_line": 2})
    ).data
    assert out == b"a\r\nc\n"


def test_an_edit_never_lets_two_endings_read_back_as_one() -> None:
    """``\\r`` then an empty line ending ``\\n`` would read back as one ``\\r\\n``."""
    # A deletion brings two old lines together: the earlier ending gains its \n.
    out = TXT.apply(
        b"a\rx\n\nz\n", edit("txt", {"op": "replace_lines", "start_line": 2, "end_line": 2})
    ).data
    assert out == b"a\r\n\nz\n"
    # A new empty line after an old \r line: the new line's ending changes, not the old.
    out = TXT.apply(
        b"a\rb\n",
        edit("txt", {"op": "replace_lines", "start_line": 2, "end_line": 2, "lines": [""]}),
    ).data
    assert out == b"a\r\r\n"
    assert [line.text for line in TXT.inspect(out, None).lines] == ["a", ""]


def test_an_empty_last_line_gets_an_ending_so_it_is_still_a_line() -> None:
    out = TXT.apply(
        b"a\nb", edit("txt", {"op": "insert_lines", "before_line": 3, "lines": [""]})
    ).data
    assert out == b"a\nb\n\n"
    out = TXT.apply(
        b"a\nb", edit("txt", {"op": "replace_lines", "start_line": 2, "end_line": 2, "lines": [""]})
    ).data
    assert out == b"a\n\n"
    assert TXT.inspect(out, None).total_lines == 2


def test_appending_after_a_last_line_without_an_ending() -> None:
    out = TXT.apply(
        b"a\r\nb", edit("txt", {"op": "insert_lines", "before_line": 3, "lines": ["c"]})
    ).data
    assert out == b"a\r\nb\r\nc"


def test_appended_text_takes_the_files_line_ending() -> None:
    out = TXT.apply(b"a\r\n", edit("txt", {"op": "append_text", "text": "b\nc\n"})).data
    assert out == b"a\r\nb\r\nc\r\n"


def test_an_empty_file_can_be_written() -> None:
    assert (
        TXT.apply(
            b"", edit("txt", {"op": "insert_lines", "before_line": 1, "lines": ["first"]})
        ).data
        == b"first\n"
    )


def test_operations_apply_in_order_each_seeing_the_last() -> None:
    out = TXT.apply(
        b"1\n2\n3\n",
        edit(
            "txt",
            {"op": "insert_lines", "before_line": 1, "lines": ["0"]},
            {"op": "replace_lines", "start_line": 2, "end_line": 2, "lines": ["one"]},
        ),
    ).data
    assert out == b"0\none\n2\n3\n"


def test_a_yaml_file_keeps_its_comments_and_layout() -> None:
    data = b"# settings\r\nserver:\r\n  port: 8080  # keep me\r\n\r\nlist:\r\n  - a\r\n"
    out = TXT.apply(
        data,
        edit(
            "txt",
            {
                "op": "replace_lines",
                "start_line": 3,
                "end_line": 3,
                "lines": ["  port: 9090  # keep me"],
            },
        ),
    ).data
    assert out == data.replace(b"8080", b"9090")


def test_no_operations_and_a_no_op_leave_the_bytes_identical() -> None:
    data = b"\xef\xbb\xbfa\r\nb\nc"
    assert TXT.apply(data, no_ops("txt")).data == data
    same = TXT.apply(
        data, edit("txt", {"op": "replace_lines", "start_line": 2, "end_line": 2, "lines": ["b"]})
    )
    assert (same.data, same.changed) == (data, False)


# ----- refusals -------------------------------------------------------------------------


def test_a_file_that_is_not_utf8_is_read_but_never_edited() -> None:
    data = b"caf\xe9\nok\n"
    read = TXT.inspect(data, None)
    assert isinstance(read, TextRead)
    assert (read.editable, read.not_editable_reason, read.encoding) == (
        False,
        "not_utf8",
        "undecodable",
    )
    with pytest.raises(FileEditWouldDamageError) as caught:
        TXT.apply(data, edit("txt", INSERT_2))
    assert caught.value.reason == "not_utf8"


@pytest.mark.parametrize(
    "op",
    [
        {"op": "replace_lines", "start_line": 4, "end_line": 5, "lines": ["x"]},
        {"op": "insert_lines", "before_line": 6, "lines": ["x"]},
    ],
)
def test_a_line_past_the_file_is_out_of_range(op: dict[str, object]) -> None:
    with pytest.raises(UnsupportedFileOperationError) as caught:
        TXT.apply(b"a\nb\nc\n", edit("txt", {"op": "append_text", "text": "x"}, op))
    assert (caught.value.reason, caught.value.operation_number) == ("out_of_range", 2)


# ----- reading --------------------------------------------------------------------------


def test_a_read_counts_lines_from_1_and_names_the_ending() -> None:
    read = TXT.inspect(b"a\r\nb\r\nc\r\n", LineWindow(start_line=2, line_count=1))
    assert isinstance(read, TextRead)
    assert [(line.number, line.text) for line in read.lines] == [(2, "b")]
    assert (read.total_lines, read.line_ending, read.encoding, read.truncated) == (
        3,
        "crlf",
        "utf-8",
        True,
    )


def test_a_long_line_is_cut_and_marked() -> None:
    read = TXT.inspect(b"x" * (MAX_VALUE_CHARS + 10) + b"\nshort\n", None)
    assert isinstance(read, TextRead)
    assert len(read.lines[0].text) == MAX_VALUE_CHARS
    assert read.lines[0].truncated
    assert read.truncated


def test_a_line_exactly_at_the_bound_is_not_cut_and_one_more_is() -> None:
    read = TXT.inspect(b"x" * MAX_VALUE_CHARS + b"\n" + b"y" * (MAX_VALUE_CHARS + 1) + b"\n", None)
    assert isinstance(read, TextRead)
    assert (len(read.lines[0].text), read.lines[0].truncated) == (MAX_VALUE_CHARS, False)
    assert (len(read.lines[1].text), read.lines[1].truncated) == (MAX_VALUE_CHARS, True)


def test_a_window_of_long_lines_stays_within_the_read_bound() -> None:
    data = ("\x01" * MAX_VALUE_CHARS + "\n").encode() * 2_000
    read = TXT.inspect(data, LineWindow(line_count=2_000))
    assert len(read.model_dump_json().encode()) <= MAX_READ_JSON_BYTES
    assert read.truncated
    assert 0 < len(read.lines) < 2_000


def test_a_render_is_bounded_and_says_where_to_go_on() -> None:
    data = ("y" * 200 + "\n").encode() * 1_000
    rendered = TXT.render(data, LineWindow(line_count=1_000))
    assert len(rendered.text.encode()) <= MAX_RENDER_BYTES
    assert rendered.truncated
    assert rendered.next_window is not None
    assert rendered.next_window.start_line > 1


def test_a_render_goes_on_from_the_line_after_the_last_it_showed() -> None:
    data = ("z" * 300 + "\n").encode() * 1_000
    rendered = TXT.render(data, LineWindow(start_line=3, line_count=1_000))
    shown = rendered.text.splitlines()[1:]  # after the header line
    assert shown[0].startswith("     3| ")
    assert rendered.next_window is not None
    assert rendered.next_window.start_line == 3 + len(shown)


def test_markdown_outlines_headings_outside_code() -> None:
    data = b"# Title\n\ntext\n```\n# not a heading\n```\n## Part two ##\n    # indented code\n"
    read = MD.inspect(data, None)
    assert isinstance(read, MarkdownRead)
    assert [(h.level, h.text, h.line) for h in read.outline] == [
        (1, "Title", 1),
        (2, "Part two", 7),
    ]
    assert outline(["~~~", "# no", "~~~", "#yes"])[0] == ()  # "#yes" lacks the space


def test_a_fence_closes_only_on_its_own_kind_and_at_least_its_length() -> None:
    shorter = ["````", "```", "# inside", "````", "# outside"]
    assert [h.text for h in outline(shorter)[0]] == ["outside"]
    other_kind = ["```", "~~~", "# inside", "```", "# outside"]
    assert [h.text for h in outline(other_kind)[0]] == ["outside"]


def test_markdown_edits_like_txt() -> None:
    data = b"# T\r\n\r\nbody"
    assert MD.apply(data, edit("md", INSERT_2)).data == b"# T\r\nNEW\r\n\r\nbody"


# ----- fuzz: every edit leaves valid UTF-8 text that matches a plain model ------------------


def _random_text(rng: random.Random) -> bytes:
    pieces = ["a", "é", "\t", " ", "x" * 5, "\x0c", " ", "€"]
    endings = ["\n", "\r\n", "\r"]
    lines = [
        "".join(rng.choice(pieces) for _ in range(rng.randint(0, 4))) + rng.choice(endings)
        for _ in range(rng.randint(0, 8))
    ]
    text = "".join(lines)
    if text and rng.random() < 0.4:
        text = text.rstrip("\r\n")
    return (b"\xef\xbb\xbf" if rng.random() < 0.2 else b"") + text.encode()


def test_random_edits_match_a_plain_list_of_lines() -> None:
    import re

    rng = random.Random(3)
    for _ in range(1_500):
        data = _random_text(rng)
        bom = data.startswith(b"\xef\xbb\xbf")
        text = data[3:].decode() if bom else data.decode()
        model = [m.group(1) for m in re.finditer(r"([^\r\n]*)(\r\n|\r|\n)", text)]
        if text and not re.search(r"[\r\n]$", text):
            model.append(re.split(r"\r\n|\r|\n", text)[-1])
        ops = []
        for _ in range(rng.randint(1, 4)):
            choice = rng.random()
            if choice < 0.4 or not model:
                at = rng.randint(1, len(model) + 1)
                new = [rng.choice(["", f"n{rng.randint(0, 9)}"])]
                ops.append({"op": "insert_lines", "before_line": at, "lines": new})
                model[at - 1 : at - 1] = new
            else:
                start = rng.randint(1, len(model))
                end = rng.randint(start, len(model))
                new = [rng.choice(["", f"r{rng.randint(0, 9)}"])] * rng.randint(0, 2)
                ops.append(
                    {"op": "replace_lines", "start_line": start, "end_line": end, "lines": new}
                )
                model[start - 1 : end] = new
        out = TXT.apply(data, edit("txt", *ops)).data
        assert out.startswith(b"\xef\xbb\xbf") == bom
        decoded = (out[3:] if bom else out).decode("utf-8")  # always valid UTF-8
        got = [m.group(1) for m in re.finditer(r"([^\r\n]*)(\r\n|\r|\n)", decoded)]
        if decoded and not re.search(r"[\r\n]$", decoded):
            got.append(re.split(r"\r\n|\r|\n", decoded)[-1])
        assert got == model, (data, ops, out)


def test_after_every_operation_the_lines_are_what_the_bytes_read_back_as() -> None:
    """The engine's lines never drift from its bytes, so each operation's numbers are right."""
    rng = random.Random(9)
    texts = ["", "x", "\n", "\r", "\r\n", "a\nb", "\n\n", "c\r", "\rd"]
    for _ in range(2_000):
        text = TextFile.parse(_random_text(rng), kind="txt")
        for number in range(1, rng.randint(2, 6)):
            roll = rng.random()
            if roll < 0.35:
                text.append_text(rng.choice(texts) + rng.choice(texts))
            elif roll < 0.7 or not text.lines:
                at = rng.randint(1, len(text.lines) + 1)
                text.insert_lines(at, (rng.choice(["", "n"]),) * rng.randint(1, 2), number=number)
            else:
                start = rng.randint(1, len(text.lines))
                end = rng.randint(start, len(text.lines))
                new = (rng.choice(["", "r"]),) * rng.randint(0, 2)
                text.replace_lines(start, end, new, number=number)
            again = TextFile.parse(text.to_bytes(), kind="txt")
            assert (again.lines, again.endings) == (text.lines, text.endings)
