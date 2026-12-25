"""A document is read in a process of its own, which cannot take the api with it.

The tests of the process start it for real. The limits of one document are lowered in this
process instead, by calling what the child runs (``read_into``) directly.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from persona.documents import parsers
from persona.documents.errors import (
    CorruptDocumentError,
    DocumentTooLongError,
    MissingDependencyError,
)
from persona_api import document_reader, document_reader_child
from persona_api.document_reader import read_document
from persona_api.document_reader_child import (
    MAX_PAGE_PIXELS,
    MAX_PAGE_SIDE_PX,
    _page_scale,
    read_into,
)

FIXTURES = Path(__file__).resolve().parents[3] / "core" / "tests" / "fixtures" / "documents"


def _read(name: str) -> str:
    """The text of the fixture ``name``, uploaded as ``mine.<ext>``."""
    data, extension = (FIXTURES / name).read_bytes(), Path(name).suffix
    with read_document(data, extension=extension, filename=f"mine{extension}") as reading:
        return reading.result.full_text


def _child_runs(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    """Let the child process run ``code``. Its folder is ``sys.argv[2]``."""
    monkeypatch.setattr(document_reader, "_CHILD", ("-c", code))


class TestTheProcess:
    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("sample.txt", "The lease agreement is for twelve months."),
            ("sample-text.pdf", "The lease is for twelve months"),
            ("sample.docx", "Tenancy Memo"),
            ("sample.xlsx", "month | revenue | cost"),
        ],
    )
    def test_it_reads_the_document_and_the_api_does_not(
        self, name: str, text: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _not_here(_path: Path) -> None:
            raise AssertionError("the document was parsed in the api process")

        monkeypatch.setattr(parsers, "parse_document", _not_here)

        assert _read(name).startswith(text)

    def test_the_pages_of_a_scan_come_as_pictures_and_do_not_stay(self) -> None:
        scan = (FIXTURES / "scanned-like.pdf").read_bytes()

        with read_document(scan, extension=".pdf", filename="scan.pdf") as reading:
            pages = [page.read_bytes()[:8] for page in reading.pages]

        assert pages == [b"\x89PNG\r\n\x1a\n"] * 3
        assert not any(page.exists() for page in reading.pages)

    def test_its_error_is_raised_here_with_the_name_the_person_knows(self) -> None:
        with pytest.raises(CorruptDocumentError) as info:
            _read("corrupt.docx")

        assert info.value.context["reason"] == "not_a_zip"
        assert info.value.context["filename"] == "mine.docx"

    def test_it_gets_the_parser_settings_and_no_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APP_DATABASE_URL", "secret")
        monkeypatch.setenv("PERSONA_DOC_PDF_RASTER_DPI", "200")
        _child_runs(
            monkeypatch,
            "import json, os, pathlib, sys\n"
            "names = {'sections': [{'text': ' '.join(sorted(os.environ))}]}\n"
            "pathlib.Path(sys.argv[2], 'result.json').write_text(json.dumps(names))\n",
        )

        names = _read("sample.txt").split()

        assert "PERSONA_DOC_PDF_RASTER_DPI" in names
        assert "APP_DATABASE_URL" not in names

    def test_it_is_stopped_when_it_takes_too_long(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(document_reader, "READ_SECONDS", 1.0)
        _child_runs(monkeypatch, "import time; time.sleep(600)")

        with pytest.raises(DocumentTooLongError, match="takes too long to read") as info:
            _read("sample.txt")

        assert info.value.context["reason"] == "effort"

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows has no signals")
    @pytest.mark.parametrize("name", ["SIGXCPU", "SIGKILL"])
    def test_a_process_ended_at_a_limit_took_too_much(
        self, name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _child_runs(monkeypatch, f"import os, signal; os.kill(os.getpid(), signal.{name})")

        with pytest.raises(DocumentTooLongError, match="takes too long to read"):
            _read("sample.txt")

    @pytest.mark.parametrize(
        "code",
        [
            "import os; os._exit(3)",
            "import pathlib, sys; pathlib.Path(sys.argv[2], 'result.json').write_text('{}')",
            "import pathlib, sys; pathlib.Path(sys.argv[2], 'result.json').write_text('no')",
            "import pathlib, sys; pathlib.Path(sys.argv[2], 'error.json').write_text('[]')",
            'import pathlib, sys; pathlib.Path(sys.argv[2], "error.json").write_text('
            '\'{"error": "SystemExit", "message": "", "context": {}}\')',
        ],
        ids=["it crashes", "no sections", "no json", "no error object", "not an error of ours"],
    )
    def test_a_document_without_a_proper_answer_cannot_be_read(
        self, code: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _child_runs(monkeypatch, code)

        with pytest.raises(CorruptDocumentError) as info:
            _read("sample.txt")

        assert info.value.context == {"reason": "unreadable", "filename": "mine.txt"}

    @pytest.mark.parametrize("limit", ["MAX_RESULT_BYTES", "MAX_PAGES_BYTES"])
    def test_no_more_is_taken_from_it_than_the_limits(
        self, limit: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(document_reader, limit, 100)

        with pytest.raises(CorruptDocumentError) as info:
            _read("scanned-like.pdf")

        assert info.value.context["reason"] == "unreadable"

    @pytest.mark.skipif(sys.platform != "linux", reason="only Linux has all the limits")
    def test_it_has_limits_on_memory_processor_time_and_files(self) -> None:
        code = (
            "import json, mmap, os, resource\n"
            "from persona_api.document_reader_child import limit_this_process\n"
            "limit_this_process()\n"
            "try:\n"
            "    mmap.mmap(-1, 2 * 1024**3)\n"
            "    refused = False\n"
            "except OSError:\n"
            "    refused = True\n"
            "names = ('RLIMIT_CPU', 'RLIMIT_FSIZE', 'RLIMIT_CORE')\n"
            "limits = [resource.getrlimit(getattr(resource, name)) for name in names]\n"
            "print(json.dumps([refused, limits, os.nice(0)]))\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
        )

        refused, limits, niceness = json.loads(done.stdout)
        assert refused
        assert limits == [[60, 65], [64 * 1024 * 1024] * 2, [0, 0]]
        assert niceness >= 10


class TestTheLimitsAreSetFirst:
    def test_before_a_library_is_loaded_or_the_document_is_opened(self) -> None:
        code = (
            "import sys\n"
            "import persona_api.document_reader_child\n"
            "print([n for n in ('persona.documents', 'pydantic', 'pypdf') if n in sys.modules])\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
        )

        assert done.stdout.strip() == "[]"


class TestWhatTheProcessWrites:
    @pytest.fixture(autouse=True)
    def _in_this_process(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(document_reader, "_run_child", read_into)

    @pytest.mark.parametrize("dpi", [150, 300])
    def test_an_ordinary_page_is_rendered_in_full(self, dpi: int) -> None:
        assert _page_scale(595.28, 841.89, dpi) == dpi / 72.0  # A4

    @pytest.mark.parametrize(
        ("width", "height"),
        [(14_400.0, 14_400.0), (2_000_000.0, 2_000_000.0), (1.0, 5_000_000.0), (0.0, 0.0)],
    )
    def test_no_page_is_rendered_larger_than_the_limits(self, width: float, height: float) -> None:
        """The size is computed here, never rendered: such a page would need gigabytes."""
        scale = _page_scale(width, height, 300)

        assert scale > 0
        assert width * scale * height * scale <= MAX_PAGE_PIXELS * 1.001
        assert max(width, height) * scale <= MAX_PAGE_SIDE_PX * 1.001

    def test_the_pages_are_rendered_at_that_scale(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(document_reader_child, "MAX_PAGE_PIXELS", 10_000)
        scan = (FIXTURES / "scanned-like.pdf").read_bytes()

        with read_document(scan, extension=".pdf", filename="scan.pdf") as reading:
            headers = [page.read_bytes()[16:24] for page in reading.pages]

        for header in headers:
            width, height = int.from_bytes(header[:4], "big"), int.from_bytes(header[4:], "big")
            assert (width - 1) * (height - 1) <= 10_000  # each side is rounded up

    def test_a_scan_with_too_many_pages_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(document_reader_child, "MAX_SCANNED_PAGES", 2)

        with pytest.raises(DocumentTooLongError, match="has 3 pages.*at most 2.*Split") as info:
            _read("scanned-like.pdf")

        assert info.value.context["reason"] == "scanned_pages"

    def test_a_scan_whose_pictures_are_too_large_together_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(document_reader_child, "MAX_PAGES_BYTES", 100_000)

        with pytest.raises(DocumentTooLongError, match="takes too long to read"):
            _read("scanned-like.pdf")

    def test_a_document_that_needs_too_much_memory_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _too_much(_path: Path) -> None:
            raise MemoryError

        monkeypatch.setattr(parsers, "parse_document", _too_much)

        with pytest.raises(DocumentTooLongError, match="takes too long to read") as info:
            _read("sample.txt")

        assert info.value.context["reason"] == "effort"

    def test_a_missing_library_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "pypdf", None)

        with pytest.raises(MissingDependencyError) as info:
            _read("sample-text.pdf")

        assert "documents" in str(info.value)
