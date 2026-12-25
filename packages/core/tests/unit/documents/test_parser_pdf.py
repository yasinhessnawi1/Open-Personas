"""Tests for ``persona.documents.parsers.pdf`` (spec 14 T10): the text of each page, and
which pages have none.
"""

from __future__ import annotations

from pathlib import Path

import pypdf
import pytest
from persona.documents.errors import CorruptDocumentError
from persona.documents.parsers.pdf import (
    DEFAULT_NO_TEXT_LAYER_THRESHOLD,
    NO_TEXT_LAYER_THRESHOLD_ENV_VAR,
    parse_pdf,
    resolve_no_text_layer_threshold,
)

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "documents"


class TestDefaults:
    def test_default_threshold_is_50(self) -> None:
        # D-14-2 lean: conservative, tolerates extraction noise.
        assert DEFAULT_NO_TEXT_LAYER_THRESHOLD == 50


class TestResolveThreshold:
    def test_no_env_var_returns_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(NO_TEXT_LAYER_THRESHOLD_ENV_VAR, raising=False)
        assert resolve_no_text_layer_threshold() == DEFAULT_NO_TEXT_LAYER_THRESHOLD

    def test_valid_env_var_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(NO_TEXT_LAYER_THRESHOLD_ENV_VAR, "100")
        assert resolve_no_text_layer_threshold() == 100

    def test_malformed_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(NO_TEXT_LAYER_THRESHOLD_ENV_VAR, "not_a_number")
        assert resolve_no_text_layer_threshold() == DEFAULT_NO_TEXT_LAYER_THRESHOLD


class TestSampleTextPdf:
    def test_returns_sections(self) -> None:
        result = parse_pdf(FIXTURE_DIR / "sample-text.pdf")
        assert len(result.sections) > 0

    def test_text_content_preserved(self) -> None:
        result = parse_pdf(FIXTURE_DIR / "sample-text.pdf")
        full = result.full_text
        assert "twelve months" in full
        assert "12000" in full

    def test_page_number_stamped_on_section(self) -> None:
        result = parse_pdf(FIXTURE_DIR / "sample-text.pdf")
        assert result.sections[0].page == 1

    def test_page_count_populated(self) -> None:
        result = parse_pdf(FIXTURE_DIR / "sample-text.pdf")
        assert result.page_count == 1

    def test_no_page_is_without_text(self) -> None:
        result = parse_pdf(FIXTURE_DIR / "sample-text.pdf")
        assert result.pages_without_text is None

    def test_size_bytes_populated(self) -> None:
        result = parse_pdf(FIXTURE_DIR / "sample-text.pdf")
        assert result.size_bytes is not None
        assert result.size_bytes > 0


def _pages(path: Path, numbers: list[int]) -> Path:
    """A PDF at ``path`` with these pages of ``partly-scanned.pdf``.

    Page 1 has a text of 80 characters, and page 3 the words "Thank you.". The others are
    pictures, page 4 with the words "Scanned by a phone" on it.
    """
    reader, writer = pypdf.PdfReader(FIXTURE_DIR / "partly-scanned.pdf"), pypdf.PdfWriter()
    for number in numbers:
        writer.add_page(reader.pages[number - 1])
    writer.write(path)
    return path


class TestPagesWithoutText:
    @pytest.mark.parametrize("numbers", [[2], [4], [2, 4, 5]])
    def test_a_scan_is_refused_in_plain_words(self, numbers: list[int], tmp_path: Path) -> None:
        with pytest.raises(CorruptDocumentError) as excinfo:
            parse_pdf(_pages(tmp_path / "scan.pdf", numbers))

        assert excinfo.value.message == (
            "This PDF is a scan, so there is no text in it to read. Attach a version with "
            "text, or pictures of the pages you need."
        )
        assert excinfo.value.context["reason"] == "scan"

    def test_the_scans_among_other_pages_are_named(self) -> None:
        result = parse_pdf(FIXTURE_DIR / "partly-scanned.pdf")

        assert result.page_count == 5
        assert result.pages_without_text == "2, 4-5"
        assert "twelve months" in result.full_text

    def test_a_few_words_without_a_picture_are_text(self, tmp_path: Path) -> None:
        result = parse_pdf(_pages(tmp_path / "short.pdf", [3]))

        assert result.full_text == "Thank you."
        assert result.pages_without_text is None

    def test_a_long_list_of_them_is_cut(self, tmp_path: Path) -> None:
        result = parse_pdf(_pages(tmp_path / "mixed.pdf", [3, 2] * 21))

        assert result.pages_without_text == ", ".join([*map(str, range(2, 41, 2)), "..."])

    def test_a_page_whose_pictures_cannot_be_listed_is_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _broken(_page: pypdf.PageObject) -> None:
            raise KeyError("/XObject")

        monkeypatch.setattr(pypdf.PageObject, "images", property(_broken))

        result = parse_pdf(_pages(tmp_path / "stamp.pdf", [1, 3]))

        assert result.pages_without_text == "2"
        assert "Thank you." in result.full_text


def _too_much(*_args: object) -> None:
    raise MemoryError


class TestTooMuchMemory:
    @pytest.mark.parametrize(
        ("owner", "name", "value"),
        [
            (pypdf.PdfReader, "__init__", _too_much),
            (pypdf.PdfReader, "decrypt", _too_much),
            (pypdf.PdfReader, "pages", property(_too_much)),
            (pypdf.PageObject, "extract_text", _too_much),
            (pypdf.PageObject, "images", property(_too_much)),
        ],
        ids=["open", "decrypt", "pages", "text", "pictures"],
    )
    def test_it_is_no_scan_and_no_damaged_file(
        self,
        owner: type,
        name: str,
        value: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = FIXTURE_DIR / "partly-scanned.pdf"
        if name == "decrypt":
            writer = pypdf.PdfWriter(clone_from=path)
            writer.encrypt("secret", algorithm="RC4-128")
            path = tmp_path / "encrypted.pdf"
            writer.write(path)
        monkeypatch.setattr(owner, name, value)

        with pytest.raises(MemoryError):
            parse_pdf(path)


class TestCorruptPdf:
    def test_corrupt_bytes_raise_corrupt_error(self) -> None:
        with pytest.raises(CorruptDocumentError) as excinfo:
            parse_pdf(FIXTURE_DIR / "corrupt.pdf")
        assert excinfo.value.context["format"] == "pdf"
        assert excinfo.value.context["reason"] in {
            "not_a_pdf",
            "empty_file",
            "unknown",
        }

    def test_a_list_of_pages_that_holds_itself_is_corrupt(self, tmp_path: Path) -> None:
        path = tmp_path / "loop.pdf"
        path.write_bytes(
            b"%PDF-1.4\n1 0 obj <</Pages 2 0 R>> endobj\n"
            b"2 0 obj <</Type /Pages /Kids [2 0 R]>> endobj\n"
            b"trailer <</Root 1 0 R>>\nstartxref\n0\n%%EOF"
        )
        with pytest.raises(CorruptDocumentError) as excinfo:
            parse_pdf(path)
        assert excinfo.value.context["reason"] == "unreadable"

    def test_a_pdf_whose_pages_all_fail_is_corrupt_and_no_scan(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _broken(_page: pypdf.PageObject) -> str:
            raise KeyError("/DescendantFonts")

        monkeypatch.setattr(pypdf.PageObject, "extract_text", _broken)

        with pytest.raises(CorruptDocumentError) as excinfo:
            parse_pdf(FIXTURE_DIR / "sample-text.pdf")
        assert excinfo.value.context["reason"] == "unreadable"

    def test_a_pdf_without_pages_is_corrupt_and_no_scan(self, tmp_path: Path) -> None:
        with pytest.raises(CorruptDocumentError) as excinfo:
            parse_pdf(_pages(tmp_path / "nothing.pdf", []))
        assert excinfo.value.context["reason"] == "no_pages"


class TestEmpty:
    def test_empty_file_raises_corrupt(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty.pdf"
        empty.write_bytes(b"")
        with pytest.raises(CorruptDocumentError) as excinfo:
            parse_pdf(empty)
        assert excinfo.value.context["reason"] == "empty_file"
