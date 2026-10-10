"""FV0 T2: inspect, render and edit run in T0's worker pool, and their replies are checked.

Three levels:

- the real worker, through the real pool: a kind with no engine yet (pdf) is refused as
  unsupported, over the pipe; a file past its kind's edit size never reaches a worker
  (the text engines through the real pool: ``test_text_engines_in_pool``);
- the misbehaving stand-in worker (``_fake_document_worker``), through the real pool:
  well-formed replies come back as the contract's models, and every reply that is not the
  one its job asked for (another type, another kind, an output outside its directory, a
  hash that does not match, a link, too many sections, an invented refusal) is refused and
  its worker killed;
- the pool's own bounds: admission and the scratch directory.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from persona.documents.errors import CorruptDocumentError, UnsupportedFormatError
from persona.files.errors import FileTooLargeError, UnsupportedFileOperationError
from persona.files.limits import MAX_EDIT_BYTES_TEXT
from persona.files.operations import AppendText, FieldFill, FillFields, PdfEdit, TextEdit
from persona.files.reads import TextRead
from persona.files.windows import LineWindow
from persona_api.document_worker import pool as pool_module
from persona_api.document_worker.admission import DocumentAdmission
from persona_api.document_worker.pool import DocumentParseBudgetError, ProcessDocumentParser

_TESTS_DIR = Path(__file__).resolve().parents[2]
_EDIT = TextEdit(base_version=1, operations=(AppendText(text="more"),))


def _pool(**overrides: Any) -> ProcessDocumentParser:  # noqa: ANN401
    settings: dict[str, Any] = {"workers": 1, "spare_worker": False}
    settings.update(overrides)
    return ProcessDocumentParser(**settings)


@pytest.fixture
def fake_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool_module, "WORKER_MODULE", "_fake_document_worker")
    monkeypatch.setenv("PYTHONPATH", str(_TESTS_DIR))


def _run(coro: Any) -> Any:  # noqa: ANN401
    return asyncio.run(coro)


async def _with(pool: ProcessDocumentParser, coro: Any) -> Any:  # noqa: ANN401
    try:
        return await coro
    finally:
        await pool.aclose()


# ----- the real worker --------------------------------------------------------------


class TestTheRealWorker:
    # pdf has no engine yet (and, unlike the Office kinds, no archive check before it).

    def test_a_kind_with_no_engine_yet_is_refused_over_the_pipe(self) -> None:
        pool = _pool()
        with pytest.raises(UnsupportedFormatError) as caught:
            _run(
                _with(pool, pool.inspect_file(b"%PDF-1.7", kind="pdf", window=None, owner_id="u1"))
            )
        assert caught.value.context["reason"] == "no_engine"

    def test_an_edit_of_a_kind_with_no_engine_is_refused_too(self) -> None:
        pool = _pool()
        fill = PdfEdit(
            base_version=1,
            operations=(FillFields(fields=(FieldFill(name="name", value="Ada"),)),),
        )
        with pytest.raises(UnsupportedFormatError):
            _run(_with(pool, pool.edit_file(b"%PDF-1.7", edit=fill, owner_id="u1")))

    def test_a_file_past_its_edit_size_never_reaches_a_worker(self) -> None:
        pool = _pool()
        data = b"x" * (MAX_EDIT_BYTES_TEXT + 1)

        async def _go() -> tuple[int, ...]:
            with pytest.raises(FileTooLargeError) as caught:
                await pool.render_file(data, kind="csv", window=None, owner_id="u1")
            assert caught.value.max_bytes == MAX_EDIT_BYTES_TEXT
            return pool.worker_pids  # read before the pool closes

        assert _run(_with(pool, _go())) == ()

    def test_parse_still_parses(self, tmp_path: Path) -> None:
        memo = tmp_path / "memo.txt"
        memo.write_text("The lease runs for twelve months.", encoding="utf-8")
        pool = _pool()
        parsed = _run(
            _with(pool, pool.parse(memo, render_dir=None, owner_id="u1", purpose="reparse"))
        )
        assert "twelve months" in parsed.parse_result.sections[0].text


# ----- well-formed replies come back as the contract's models -------------------------


@pytest.mark.usefixtures("fake_worker")
class TestWellFormedReplies:
    def test_an_inspect(self) -> None:
        pool = _pool()
        read = _run(
            _with(
                pool,
                pool.inspect_file(
                    b"file:inspect_ok", kind="txt", window=LineWindow(), owner_id="u1"
                ),
            )
        )
        assert isinstance(read, TextRead)
        assert read.lines[0].text == "from the fake worker"

    def test_a_render(self) -> None:
        pool = _pool()
        rendered = _run(
            _with(pool, pool.render_file(b"file:render_ok", kind="txt", window=None, owner_id="u1"))
        )
        assert rendered.text == "rendered by the fake"

    def test_an_edit_returns_the_output_bytes_and_the_new_text(self) -> None:
        pool = _pool()
        outcome = _run(
            _with(
                pool, pool.edit_file(b"file:edit_ok", edit=_EDIT, owner_id="u1", extract_text=True)
            )
        )
        assert outcome.changed
        assert outcome.data == b"edited by the fake worker\n"
        assert outcome.size_bytes == len(outcome.data)
        assert outcome.parse_result is not None
        assert outcome.parse_result.sections[0].text == "edited"

    def test_an_unchanged_edit_returns_no_bytes(self) -> None:
        pool = _pool()
        outcome = _run(_with(pool, pool.edit_file(b"file:unchanged", edit=_EDIT, owner_id="u1")))
        assert (outcome.changed, outcome.data) == (False, None)

    def test_a_refusal_comes_back_as_the_contracts_error(self) -> None:
        pool = _pool()
        with pytest.raises(UnsupportedFileOperationError) as caught:
            _run(_with(pool, pool.edit_file(b"file:refusal", edit=_EDIT, owner_id="u1")))
        assert caught.value.reason == "out_of_range"
        assert caught.value.operation_number == 2

    def test_the_scratch_directory_is_removed_after_the_job(self) -> None:
        pool = _pool()
        rendered = _run(
            _with(pool, pool.render_file(b"file:where", kind="txt", window=None, owner_id="u1"))
        )
        scratch = Path(rendered.text).parent
        assert scratch.name.startswith("persona-filejob-")
        assert not scratch.exists()

    def test_a_parse_reply_without_its_type_is_refused(self, tmp_path: Path) -> None:
        upload = tmp_path / "upload.pdf"
        upload.write_text("notype", encoding="utf-8")
        pool = _pool()
        with pytest.raises(CorruptDocumentError) as caught:
            _run(_with(pool, pool.parse(upload, render_dir=None, owner_id="u1", purpose="reparse")))
        assert caught.value.context["limit"] == "reply"

    def test_the_scratch_directory_holds_only_the_input_and_the_output_directory(self) -> None:
        pool = _pool()
        rendered = _run(
            _with(pool, pool.render_file(b"file:scratch", kind="txt", window=None, owner_id="u1"))
        )
        assert json.loads(rendered.text) == ["in.txt"]


# ----- a reply that is not the one its job asked for ----------------------------------


@pytest.mark.usefixtures("fake_worker")
class TestAReplyThatIsNotTheJobs:
    @pytest.mark.parametrize(
        "mode",
        [
            "file:edit_ok_outside",
            "file:edit_ok_wrong_hash",
            "file:edit_ok_symlink",
            "file:edit_ok_sections",
        ],
    )
    def test_a_bad_edit_output_is_refused_and_its_worker_killed(self, mode: str) -> None:
        pool = _pool()

        async def _go() -> tuple[int, ...]:
            with pytest.raises(CorruptDocumentError) as caught:
                await pool.edit_file(mode.encode(), edit=_EDIT, owner_id="u1")
            assert caught.value.context["reason"] == "file_limit"
            assert caught.value.context["limit"] == "reply"
            return pool.worker_pids

        assert _run(_with(pool, _go())) == ()

    @pytest.mark.parametrize("mode", ["file:wrong_type", "file:wrong_kind"])
    def test_a_reply_for_another_type_or_kind_is_refused(self, mode: str) -> None:
        pool = _pool()
        with pytest.raises(CorruptDocumentError) as caught:
            _run(
                _with(
                    pool, pool.inspect_file(mode.encode(), kind="txt", window=None, owner_id="u1")
                )
            )
        assert caught.value.context["limit"] == "reply"

    def test_an_invented_refusal_is_a_failure_not_a_refusal(self) -> None:
        pool = _pool()
        with pytest.raises(CorruptDocumentError) as caught:
            _run(_with(pool, pool.edit_file(b"file:bogus_refusal", edit=_EDIT, owner_id="u1")))
        assert caught.value.context["reason"] == "file_limit"


# ----- admission ------------------------------------------------------------------------


@pytest.mark.usefixtures("fake_worker")
def test_a_file_job_is_charged_to_its_owner_like_a_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    admission = DocumentAdmission()
    charged: list[tuple[str, bool]] = []
    real = admission.charge

    def _charge(owner_id: str, seconds: float, *, hit_limit: bool) -> None:
        charged.append((owner_id, hit_limit))
        real(owner_id, seconds, hit_limit=hit_limit)

    monkeypatch.setattr(admission, "charge", _charge)
    pool = _pool(admission=admission)
    _run(_with(pool, pool.render_file(b"file:render_ok", kind="txt", window=None, owner_id="u9")))
    assert charged == [("u9", False)]


def test_an_owner_over_budget_is_refused_before_a_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    admission = DocumentAdmission()
    pool = _pool(admission=admission)

    def _over(owner_id: str) -> None:
        raise DocumentParseBudgetError("over", context={"owner": owner_id})

    monkeypatch.setattr(admission, "check", _over)
    with pytest.raises(DocumentParseBudgetError):
        _run(_with(pool, pool.inspect_file(b"x", kind="txt", window=None, owner_id="u1")))
    assert pool.worker_pids == ()


def test_the_worker_imports_no_document_library_for_a_file_job() -> None:
    """The api process never imports one either: only the worker's engines will."""
    import subprocess

    script = (
        "import sys\n"
        "import persona_api.document_worker.pool\n"
        "import persona_api.document_worker.file_jobs\n"
        "libs = ('openpyxl', 'docx', 'pptx', 'pypdf', 'pypdfium2')\n"
        "print(sorted(m for m in libs if m in sys.modules))\n"
    )
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=True
    )
    assert done.stdout.strip().splitlines()[-1] == "[]"
