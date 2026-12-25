"""What one document may hold, and that a file over a limit is refused early.

The limits are lowered here instead of building files that reach them.
"""

from __future__ import annotations

import os
import re
import sys
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import docx
import openpyxl
import pytest
from persona.documents import archive_guard, chunker, ingest, parsers
from persona.documents.errors import CorruptDocumentError, DocumentTooLongError
from persona.documents.ingest import ingest_document
from persona.documents.parsers import FLAG_ROW_CAP_TRUNCATED, ParseResult, parse_document
from persona.documents.parsers import pdf as pdf_parser
from persona.documents.parsers import text as text_parser
from persona.documents.parsers import xlsx as xlsx_parser
from persona.schema.documents import DocumentSection
from persona.skills import count_tokens

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "documents"


def _rewritten(source: Path, target: Path, change: Callable[[str, bytes], bytes]) -> Path:
    """A copy of the zip file ``source`` with ``change(name, content)`` as each part."""
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as new:
        for name in old.namelist():
            new.writestr(name, change(name, old.read(name)))
    return target


def _workbook(target: Path, *sheets: list[list[Any]]) -> Path:
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for number, rows in enumerate(sheets, 1):
        sheet = workbook.create_sheet(f"S{number}")
        for row in rows:
            sheet.append(row)
    workbook.save(str(target))
    return target


def _is_open(path: Path) -> bool:
    """Whether this process still has ``path`` open."""
    if sys.platform == "win32":
        try:
            path.rename(path)
        except PermissionError:
            return True
        return False
    links = [f"/proc/self/fd/{fd}" for fd in os.listdir("/proc/self/fd")]  # noqa: PTH208
    return any(os.path.lexists(link) and os.readlink(link) == str(path) for link in links)  # noqa: PTH115


class TestArchives:
    @pytest.mark.parametrize("name", ["sample.docx", "sample.xlsx"])
    @pytest.mark.parametrize("limit", ["MAX_PARTS", "MAX_UNPACKED_BYTES", "MAX_XML_PART_BYTES"])
    def test_a_file_that_unpacks_to_too_much_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, name: str, limit: str
    ) -> None:
        assert parse_document(FIXTURES / name).sections
        monkeypatch.setattr(archive_guard, limit, 3)
        with pytest.raises(DocumentTooLongError, match="Split it") as refused:
            parse_document(FIXTURES / name)
        assert refused.value.context["reason"] == "unpacked_size"

    def test_the_rows_of_a_workbook_may_be_larger_than_another_part(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with zipfile.ZipFile(FIXTURES / "oversize.xlsx") as archive:
            sizes = {part.filename: part.file_size for part in archive.infolist()}
        rows = max(size for name, size in sizes.items() if name.startswith("xl/worksheets/"))
        others = max(size for name, size in sizes.items() if not name.startswith("xl/worksheets/"))
        assert rows > others
        monkeypatch.setattr(archive_guard, "MAX_XML_PART_BYTES", others)
        assert parse_document(FIXTURES / "oversize.xlsx").sections

    @pytest.mark.parametrize("name", ["sample.docx", "sample.xlsx"])
    def test_a_part_larger_than_the_file_says_is_refused(self, tmp_path: Path, name: str) -> None:
        path = tmp_path / name
        path.write_bytes((FIXTURES / name).read_bytes())
        content = b"x" * 100_000
        with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("extra.xml", content)
            stated = archive.getinfo("extra.xml")
            stated.file_size, stated.CRC = 10, zlib.crc32(content[:10])
        with zipfile.ZipFile(path) as archive:
            assert archive.read("extra.xml") == content[:10]  # zipfile itself says nothing
        with pytest.raises(CorruptDocumentError):
            parse_document(path)

    def test_a_compression_that_office_does_not_use_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "a.docx"
        path.write_bytes((FIXTURES / "sample.docx").read_bytes())
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("extra.xml", b"x" * 100, compress_type=zipfile.ZIP_BZIP2)
        with pytest.raises(CorruptDocumentError) as refused:
            parse_document(path)
        assert refused.value.context["reason"] == "size_mismatch"

    @pytest.mark.parametrize("name", ["a.docx", "a.xlsx"])
    def test_a_file_with_a_password_is_refused_as_that(self, tmp_path: Path, name: str) -> None:
        path = tmp_path / name
        path.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 600)
        with pytest.raises(CorruptDocumentError) as refused:
            parse_document(path)
        assert refused.value.context["reason"] == "password_or_old_format"


class TestWorkbooks:
    def test_the_file_is_closed_on_every_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        good = tmp_path / "good.xlsx"
        good.write_bytes((FIXTURES / "sample.xlsx").read_bytes())
        parse_document(good)
        assert not _is_open(good)

        def _broken_rows(name: str, content: bytes) -> bytes:
            return content[:-40] if name.startswith("xl/worksheets/") else content

        bad = _rewritten(good, tmp_path / "bad.xlsx", _broken_rows)
        with pytest.raises(CorruptDocumentError) as damaged:
            parse_document(bad)
        assert damaged.value.context["reason"] == "unknown"
        assert not _is_open(bad)

        monkeypatch.setattr(xlsx_parser, "MAX_CELLS", 5)
        with pytest.raises(DocumentTooLongError) as refused:
            parse_document(good)
        assert refused.value.context["reason"] == "cells"
        assert not _is_open(good)

    def test_rows_that_are_not_there_count_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workbook = openpyxl.Workbook()
        workbook.active["A1"] = "first"
        workbook.active["A900"] = "last"
        workbook.save(str(tmp_path / "gap.xlsx"))
        assert parse_document(tmp_path / "gap.xlsx").sections
        monkeypatch.setattr(xlsx_parser, "MAX_CELLS", 500)
        with pytest.raises(DocumentTooLongError):
            parse_document(tmp_path / "gap.xlsx")

    def test_the_size_a_sheet_claims_is_not_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _claim(name: str, content: bytes) -> bytes:
            if not name.startswith("xl/worksheets/"):
                return content
            return re.sub(rb'<dimension ref="[^"]*"', b'<dimension ref="A1:XFD1048576"', content)

        path = _rewritten(FIXTURES / "sample.xlsx", tmp_path / "claim.xlsx", _claim)
        monkeypatch.setattr(xlsx_parser, "MAX_CELLS", 1_000)
        claimed = parse_document(path)
        assert claimed.sections == parse_document(FIXTURES / "sample.xlsx").sections

    def test_a_row_wider_than_the_first_one_keeps_all_its_cells(self, tmp_path: Path) -> None:
        path = _workbook(tmp_path / "title.xlsx", [["Report"], ["a", "b", "c"], [1, None, 3]])
        assert parse_document(path).sections[0].text == "Report\na | b | c\n1 |  | 3"

    def test_a_chart_sheet_is_left_out(self, tmp_path: Path) -> None:
        workbook = openpyxl.load_workbook(str(FIXTURES / "sample.xlsx"))
        chart = openpyxl.chart.BarChart()
        chart.add_data(openpyxl.chart.Reference(workbook["Q1"], min_col=2, min_row=1, max_row=3))
        workbook.create_chartsheet("Graph").add_chart(chart)
        workbook.save(str(tmp_path / "chart.xlsx"))
        result = parse_document(tmp_path / "chart.xlsx")
        assert result.sheet_names == ("Q1", "Q2", "Graph")
        assert [section.sheet for section in result.sections] == ["Q1", "Q2"]

    def test_large_sheets_together_show_only_their_first_and_last_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rows = [[f"row {number}", number] for number in range(150)]
        path = _workbook(tmp_path / "many.xlsx", rows, rows, [["small", 1]])
        whole = parse_document(path)
        assert whole.flags == ()
        one_sheet = len(whole.sections[0].text)
        monkeypatch.setattr(xlsx_parser, "MAX_WHOLE_TABLES_CHARS", one_sheet + 1000)
        result = parse_document(path)
        first, second, small = (section.text for section in result.sections)
        assert first == whole.sections[0].text
        assert second.startswith("[Sheet summary: 2 columns, 149 data rows]\nrow 0 | 0\n")
        assert "row 50 | 50\n... 49 rows hidden ...\nrow 100 | 100\n" in second
        assert "row 149 | 149\n(Truncated" in second
        assert small == "small | 1"
        assert result.flags == (FLAG_ROW_CAP_TRUNCATED,)

    def test_too_much_text_is_refused_before_the_table_is_built(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A workbook stores a long string once, however many cells show it.
        path = _workbook(tmp_path / "same.xlsx", [["x" * 1000] * 20] * 20)
        monkeypatch.setattr(parsers, "MAX_DOCUMENT_CHARS", 100_000)
        monkeypatch.delattr(xlsx_parser, "_format_sheet_table")
        with pytest.raises(DocumentTooLongError) as refused:
            parse_document(path)
        assert refused.value.context["reason"] == "text"


class TestWord:
    def test_a_table_that_cannot_be_read_is_a_damaged_document(self, tmp_path: Path) -> None:
        document = docx.Document()
        document.add_paragraph("Before the table.")
        # A cell that continues the one above it, in the first row.
        document.add_table(rows=1, cols=1).cell(0, 0)._tc.vMerge = "continue"
        document.save(str(tmp_path / "table.docx"))
        with pytest.raises(CorruptDocumentError) as refused:
            parse_document(tmp_path / "table.docx")
        assert refused.value.context["reason"] == "unknown"
        assert not _is_open(tmp_path / "table.docx")


class TestText:
    @pytest.mark.parametrize(
        ("limit", "value"), [("MAX_DOCUMENT_CHARS", 10), ("MAX_DOCUMENT_SECTIONS", 2)]
    )
    def test_too_much_text_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, value: int
    ) -> None:
        path = tmp_path / "long.txt"
        path.write_text("first\n\nsecond\n\nthird")
        assert len(parse_document(path).sections) == 3
        monkeypatch.setattr(parsers, limit, value)
        with pytest.raises(DocumentTooLongError, match="Split it"):
            parse_document(path)

    def test_a_long_text_file_is_refused_before_it_is_split(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "long.txt").write_text("a\n\n" * 20)
        monkeypatch.setattr(parsers, "MAX_DOCUMENT_CHARS", 10)
        monkeypatch.delattr(text_parser, "_build_sections")
        with pytest.raises(DocumentTooLongError):
            parse_document(tmp_path / "long.txt")

    @pytest.mark.parametrize("name", ["a.txt", "a.csv"])
    def test_nul_does_not_reach_the_text(self, tmp_path: Path, name: str) -> None:
        # Postgres refuses it. A text saved as UTF-16 is full of it.
        path = tmp_path / name
        path.write_bytes("hello".encode("utf-16-le"))
        assert parse_document(path).full_text == "hello"

    def test_a_pdf_font_cannot_put_half_characters_in_the_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = SimpleNamespace(extract_text=lambda: "\ud835\udc00 and \ud800 and \0 end" + "." * 50)
        reader = SimpleNamespace(pages=[page], is_encrypted=False)
        monkeypatch.setattr(
            pdf_parser, "_import_pypdf", lambda: SimpleNamespace(PdfReader=lambda _path: reader)
        )
        (tmp_path / "a.pdf").write_bytes(b"%PDF")
        result = parse_document(tmp_path / "a.pdf")
        assert result.full_text.startswith("\U0001d400 and \ufffd and  end")
        assert result.model_dump_json()

    def test_a_document_with_too_many_tokens_is_not_ingested(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ingest, "MAX_DOCUMENT_TOKENS", 200)
        with pytest.raises(DocumentTooLongError, match="at most about 150 words"):
            ingest_document(
                parse_result=ParseResult(sections=(DocumentSection(text="word " * 300),)),
                conversation_id="c",
                doc_ref="d",
                title="t",
                document_format="txt",
                document_store=None,  # type: ignore[arg-type]  # nothing may be written
            )

    def test_a_text_the_tokenizer_gives_up_on_is_not_ingested(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _gives_up(_text: str) -> int:
            raise ValueError("Max stack size exceeded")

        monkeypatch.setattr(ingest, "count_tokens", _gives_up)
        with pytest.raises(CorruptDocumentError):
            ingest_document(
                parse_result=ParseResult(sections=(DocumentSection(text="a" + " " * 9 + "b"),)),
                conversation_id="c",
                doc_ref="d",
                title="t",
                document_format="txt",
                document_store=None,  # type: ignore[arg-type]  # nothing may be written
            )

    def test_splitting_a_text_without_spaces_takes_time_in_proportion(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        counted: list[int] = []

        def _count(text: str) -> int:
            counted.append(len(text))
            return len(text) // 4 + 1

        monkeypatch.setattr(chunker, "count_tokens", _count)
        text = "x" * 400_000
        chunks = chunker.chunk_document(
            [DocumentSection(text=text)],
            conversation_id="c",
            doc_ref="d",
            document_format="txt",
            title="t",
        )
        assert len(chunks) > 100
        assert sum(counted) < 100 * len(text)

    def test_the_name_of_a_special_token_is_only_text(self) -> None:
        assert count_tokens("a text about <|endoftext|>") > 5
