"""A page names its own encoding, so only those that browsers know are used."""

from __future__ import annotations

import codecs

import pytest
from persona.tools import page_charset
from persona.tools.page_charset import codec_of, decode_page


@pytest.mark.parametrize(
    "name", ["punycode", "idna", "zlib", "hex", "utf-7", "unicode_escape", "no-such-name", ""]
)
def test_a_name_that_no_browser_knows_is_read_as_utf8(name: str) -> None:
    assert codec_of(b"", f"text/plain; charset={name}") == "utf-8"


@pytest.mark.parametrize(
    ("content_type", "codec"),
    [
        ("text/plain", "utf-8"),
        ("text/plain; charset=utf-8", "utf-8"),
        ("text/plain; charset=ISO-8859-1", "cp1252"),
        ('text/html; charset="shift_jis"; x=1', "cp932"),
        ("text/html;charset = 'gb2312'", "gb18030"),
        ("text/html; charset=windows-1251", "cp1251"),
    ],
)
def test_the_named_encoding_is_used(content_type: str, codec: str) -> None:
    assert codec_of(b"", content_type) == codec


@pytest.mark.parametrize(
    ("mark", "codec"),
    [
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ],
)
def test_the_mark_at_the_start_counts_more_than_the_header(mark: bytes, codec: str) -> None:
    body = mark + "Grüße".encode(codec)
    assert codec_of(body, "text/plain; charset=latin1") == codec
    assert decode_page(body, codec) == "Grüße"


def test_every_encoding_of_the_list_exists_and_decodes_text() -> None:
    for codec in page_charset._NAMES:
        assert decode_page("web page".encode(codec), codec) == "web page"


@pytest.mark.parametrize("codec", ["utf-8", "cp932", "iso2022_jp", "gb18030", "utf-16-le"])
def test_a_character_between_two_pieces_stays_whole(
    monkeypatch: pytest.MonkeyPatch, codec: str
) -> None:
    monkeypatch.setattr(page_charset, "_PIECE_BYTES", 3)
    assert decode_page("日本語のページ".encode(codec), codec) == "日本語のページ"


def test_what_is_not_valid_is_replaced_also_at_the_end() -> None:
    assert decode_page(b"a\xffb\xe2\x82", "utf-8") == "a\ufffdb\ufffd"
