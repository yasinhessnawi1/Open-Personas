"""Spec FV0 T13 (D-FV0-23, R9-149): the archive guard's directory check, in memory.

``check_ooxml_directory`` is the first stage of ``check_ooxml_archive`` for bytes about to
be served: the same refusals, with the central directory read record by record (never
through :mod:`zipfile`, which builds an object for every record before anything counts
them). Valid files pass as hard as hostile ones are refused.
"""

from __future__ import annotations

import io
import struct
import tracemalloc
import zipfile
from pathlib import Path, PurePosixPath

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files import archive_guard
from persona.files.archive_guard import (
    MAX_ARCHIVE_ENTRIES,
    MAX_ENTRY_UNCOMPRESSED_BYTES,
    MAX_TOTAL_UNCOMPRESSED_BYTES,
    check_ooxml_directory,
    is_encrypted_office_file,
)

from tests.unit.files.test_archive_guard import (
    _CONTENT_TYPES,
    _docx_bytes,
    _docx_with_media,
    _forge_directory,
    _members,
    _three_entries_declaring,
    _xlsx_bytes,
    _zip,
)


def _reason(data: bytes, document_format: str = "docx") -> str:
    with pytest.raises(CorruptDocumentError) as caught:
        check_ooxml_directory(data, document_format=document_format, name=f"f.{document_format}")
    return caught.value.context["reason"]


def _entries(data: bytes) -> list[tuple[str, int, int, int]]:
    return [
        (e.filename, e.file_size, e.flag_bits, e.compress_type)
        for e in archive_guard._directory_entries(  # noqa: SLF001
            data, document_format="docx", path=PurePosixPath("f.docx")
        )
    ]


def _corpus() -> list[Path]:
    root = Path(__file__).resolve().parents[5]
    return sorted(
        path
        for pattern in ("*.docx", "*.xlsx", "*.pptx")
        for path in (root / "packages").rglob(pattern)
        if "node_modules" not in path.parts and not path.name.startswith("corrupt.")
    )


# --------------------------------------------------------------------------- valid files pass


def test_every_real_office_file_in_the_repo_passes_and_reads_as_zipfile_reads_it() -> None:
    files = _corpus()
    assert len(files) >= 3
    checked = 0
    for path in files:
        data = path.read_bytes()
        if is_encrypted_office_file(data):
            continue
        check_ooxml_directory(data, document_format=path.suffix.lstrip("."), name=path.name)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            expected = [
                (i.filename, i.file_size, i.flag_bits, i.compress_type) for i in archive.infolist()
            ]
        assert _entries(data) == expected, path.name
        checked += 1
    assert checked >= 3


def test_freshly_generated_files_pass() -> None:
    check_ooxml_directory(_docx_bytes(), document_format="docx", name="a.docx")
    check_ooxml_directory(_xlsx_bytes(), document_format="xlsx", name="a.xlsx")


def test_a_name_marked_utf8_reads_as_utf8() -> None:
    data = _zip([("[Content_Types].xml", _CONTENT_TYPES), ("word/média.xml", b"<a/>")])
    assert [name for name, *_ in _entries(data)] == ["[Content_Types].xml", "word/média.xml"]


def _as_zip64(data: bytes) -> bytes:
    """The same archive ended by a Zip64 record and locator, the classic record full."""
    end = data.rfind(b"PK\x05\x06")
    count, size, offset = struct.unpack_from("<H2L", data, end + 10)
    record = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, size, offset)
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, end, 1)
    classic = struct.pack(
        "<4s4H2LH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0
    )
    return data[:end] + record + locator + classic


def test_a_zip64_ending_passes() -> None:
    data = _as_zip64(_docx_bytes())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist(), "precondition: zipfile reads the Zip64 ending"
    check_ooxml_directory(data, document_format="docx", name="z.docx")


def test_a_size_carried_in_a_zip64_extra_field_is_read_from_it() -> None:
    data = _docx_with_media()
    raw = bytearray(_forge_directory(data, "word/media/image1.bin", file_size=0xFFFFFFFF))
    assert _reason(bytes(raw)) == "entry_too_large"  # no extra field: the largest size
    assert archive_guard._zip64_size(struct.pack("<2HQ", 1, 8, 2052)) == 2052  # noqa: SLF001
    assert archive_guard._zip64_size(struct.pack("<2H4s2HQ", 9, 4, b"abcd", 1, 8, 7)) == 7  # noqa: SLF001


# --------------------------------------------------------------------------- refusals


def test_a_name_marked_utf8_that_is_not_utf8_is_refused() -> None:
    data = _zip([("[Content_Types].xml", _CONTENT_TYPES), ("word/média.xml", b"<a/>")])
    broken = data.replace("é".encode(), b"\xff\xff")
    assert broken != data, "precondition: the name was in the archive"
    assert _reason(broken) == "not_a_zip"


def test_bytes_that_are_not_a_zip_are_refused() -> None:
    assert _reason(b"not an archive at all") == "not_a_zip"


def _prefixed_with_offsets_fixed(prefix: bytes, data: bytes) -> bytes:
    """``prefix`` before the archive, with every offset moved to match: a polyglot whose
    directory is consistent, so only the first bytes give it away."""
    raw = bytearray(data)
    end = raw.rfind(b"PK\x05\x06")
    count, _, offset = struct.unpack_from("<H2L", raw, end + 10)
    at = offset
    for _ in range(count):
        name_length, extra_length, comment_length = struct.unpack_from("<3H", raw, at + 28)
        (local,) = struct.unpack_from("<L", raw, at + 42)
        struct.pack_into("<L", raw, at + 42, local + len(prefix))
        at += 46 + name_length + extra_length + comment_length
    struct.pack_into("<L", raw, end + 16, offset + len(prefix))
    return prefix + bytes(raw)


def test_data_prefixed_before_the_archive_is_refused() -> None:
    assert _reason(b"<html>" + _docx_bytes()) == "not_a_zip"
    polyglot = _prefixed_with_offsets_fixed(b"<html><script>x</script>", _docx_bytes())
    with zipfile.ZipFile(io.BytesIO(polyglot)) as archive:
        assert archive.testzip() is None, "precondition: a consistent archive behind the prefix"
    assert _reason(polyglot) == "not_a_zip"


def test_a_directory_that_does_not_fit_the_bytes_is_refused() -> None:
    data = bytearray(_docx_bytes())
    end = data.rfind(b"PK\x05\x06")
    struct.pack_into("<L", data, end + 12, len(data))  # a directory longer than the file
    assert _reason(bytes(data)) == "not_a_zip"
    assert _reason(_docx_bytes()[:-10]) == "not_a_zip"  # the ending cut off


def test_a_record_that_is_not_a_directory_record_is_refused() -> None:
    data = bytearray(_docx_bytes())
    end = data.rfind(b"PK\x05\x06")
    (offset,) = struct.unpack_from("<L", data, end + 16)
    data[offset : offset + 4] = b"XXXX"
    assert _reason(bytes(data)) == "not_a_zip"


def test_an_archive_at_the_entry_limit_passes_and_one_over_is_refused() -> None:
    entries = [("[Content_Types].xml", _CONTENT_TYPES)]
    entries += [(f"p/{i}.bin", b"") for i in range(MAX_ARCHIVE_ENTRIES - 1)]
    check_ooxml_directory(_zip(entries), document_format="docx", name="n.docx")
    entries.append(("p/last.bin", b""))
    assert _reason(_zip(entries)) == "too_many_entries"


def test_a_huge_directory_costs_no_more_than_the_entry_limit() -> None:
    """Fifty thousand records: refused after reading one past the limit, in a fraction of
    the memory zipfile takes just to list them."""
    entries = [("[Content_Types].xml", _CONTENT_TYPES)]
    entries += [(f"p/{i}.bin", b"") for i in range(50_000)]
    data = _zip(entries, method=zipfile.ZIP_STORED)

    tracemalloc.start()
    assert _reason(data) == "too_many_entries"
    ours = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    tracemalloc.start()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert len(archive.infolist()) == 50_001
    theirs = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert ours * 3 < theirs, (ours, theirs)


def test_duplicate_entry_names_are_refused() -> None:
    with pytest.warns(UserWarning, match="Duplicate name"):
        data = _zip([("[Content_Types].xml", _CONTENT_TYPES), ("a.xml", b"1"), ("a.xml", b"2")])
    assert _reason(data) == "duplicate_entry"


def test_an_encrypted_entry_is_refused() -> None:
    assert _reason(_forge_directory(_docx_bytes(), "word/document.xml", flag_bits=0x1)) == (
        "encrypted_entry"
    )


def test_an_archive_without_content_types_is_refused() -> None:
    members = _members(_docx_bytes())
    members.pop("[Content_Types].xml")
    assert _reason(_zip(list(members.items()))) == "missing_part"


def test_an_unsupported_compression_method_is_refused() -> None:
    data = _zip([("[Content_Types].xml", _CONTENT_TYPES)], method=zipfile.ZIP_BZIP2)
    assert _reason(data) == "unsupported_compression"


def test_the_entry_and_total_size_limits_hold_at_the_boundary() -> None:
    media = "word/media/image1.bin"
    at = _forge_directory(_docx_with_media(), media, file_size=MAX_ENTRY_UNCOMPRESSED_BYTES)
    check_ooxml_directory(at, document_format="docx", name="l.docx")  # nothing inflated
    over = _forge_directory(_docx_with_media(), media, file_size=MAX_ENTRY_UNCOMPRESSED_BYTES + 1)
    assert _reason(over) == "entry_too_large"
    check_ooxml_directory(
        _three_entries_declaring(MAX_TOTAL_UNCOMPRESSED_BYTES), document_format="docx", name="t"
    )
    assert _reason(_three_entries_declaring(MAX_TOTAL_UNCOMPRESSED_BYTES + 1)) == (
        "archive_too_large"
    )
