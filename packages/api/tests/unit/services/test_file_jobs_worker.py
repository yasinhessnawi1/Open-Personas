"""FV0 T2: the worker side of the inspect, render and edit jobs, in-process.

The engines land in T3 to T7; here a stand-in engine shows what the worker does around one:
the size bound and the archive guard before any engine opens the bytes, the output written
beside the input and re-extracted, and every refusal answered as its typed error code.
"""

# ruff: noqa: ARG001, ARG005 - the engine fixture is used for its patch; fakes ignore args.
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files import engines
from persona.files.errors import (
    FileEditWouldDamageError,
    UnsupportedFileOperationError,
)
from persona.files.jobs import EditReply, InspectReply, RenderReply, WorkerError, WorkerReply
from persona.files.limits import MAX_EDIT_BYTES_OFFICE, MAX_EDIT_BYTES_TEXT
from persona.files.operations import AppendText, TextEdit
from persona.files.ports import EngineOutput
from persona.files.reads import NumberedLine, RenderedText, TextRead
from persona.files.windows import LineWindow
from persona_api.document_worker import file_jobs, worker
from pydantic import TypeAdapter

JOB = "0123456789abcdef0123456789abcdef"
REPLY = TypeAdapter(WorkerReply)


class _Engine:
    """A stand-in txt engine: reads lines, appends text, or refuses on request."""

    kind = "txt"

    def __init__(self) -> None:
        self.opened: list[bytes] = []
        self.refuse: Exception | None = None
        self.read_override: Any = None

    def inspect(self, data: bytes, window: Any) -> Any:  # noqa: ANN401
        self.opened.append(data)
        if self.read_override is not None:
            return self.read_override
        lines = data.decode().splitlines()
        return TextRead(
            encoding="utf-8",
            line_ending="lf",
            total_lines=len(lines),
            window=window or LineWindow(),
            lines=tuple(NumberedLine(number=n, text=t) for n, t in enumerate(lines, 1)),
        )

    def render(self, data: bytes, window: Any) -> RenderedText:  # noqa: ANN401, ARG002
        self.opened.append(data)
        return RenderedText(kind="txt", text=data.decode())

    def apply(self, data: bytes, edit: Any) -> EngineOutput:  # noqa: ANN401
        self.opened.append(data)
        if self.refuse is not None:
            raise self.refuse
        added = "".join(op.text for op in edit.operations).encode()
        return EngineOutput(data=data + added, changed=bool(added))


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _Engine:
    fake = _Engine()
    monkeypatch.setattr(file_jobs, "engine_for", lambda kind: fake)
    return fake


def _scratch(tmp_path: Path, data: bytes, name: str = "in.txt") -> tuple[Path, Path]:
    path = tmp_path / name
    path.write_bytes(data)
    out = tmp_path / "out"
    out.mkdir()
    return path, out


def _job(kind: str, path: Path, job_type: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"type": job_type, "job_id": JOB, "path": str(path), "kind": kind, **extra}


def _edit_job(path: Path, out: Path, text: str = " more", **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    edit = TextEdit(base_version=1, operations=(AppendText(text=text),))
    return _job(
        "txt", path, "edit", edit=edit.model_dump(mode="json"), output_dir=str(out), **extra
    )


def test_an_inspect_answers_the_engines_read(tmp_path: Path, engine: _Engine) -> None:
    path, _ = _scratch(tmp_path, b"one\ntwo\n")
    reply, leave = file_jobs.run_file_job(_job("txt", path, "inspect"))
    model = REPLY.validate_python({**reply, "job_id": JOB})
    assert isinstance(model, InspectReply)
    assert [line.text for line in model.read.lines] == ["one", "two"]
    assert leave is False


def test_a_render_answers_the_engines_text(tmp_path: Path, engine: _Engine) -> None:
    path, _ = _scratch(tmp_path, b"plain")
    reply, _ = file_jobs.run_file_job(_job("txt", path, "render"))
    model = REPLY.validate_python(reply)
    assert isinstance(model, RenderReply)
    assert model.rendered.text == "plain"


def test_an_edit_writes_its_output_beside_the_input_and_re_extracts_it(
    tmp_path: Path, engine: _Engine
) -> None:
    path, out = _scratch(tmp_path, b"start")
    reply, _ = file_jobs.run_file_job(_edit_job(path, out, extract_text=True))
    model = REPLY.validate_python(reply)
    assert isinstance(model, EditReply)
    assert model.changed
    output = Path(str(model.output_path))
    assert output.parent == out
    assert output.read_bytes() == b"start more"
    assert model.content_hash == file_jobs.content_hash(b"start more")
    assert model.parse_result is not None
    assert model.parse_result.sections[0].text == "start more"
    assert path.read_bytes() == b"start"  # the input is never written


def test_an_edit_that_changes_nothing_writes_nothing(tmp_path: Path, engine: _Engine) -> None:
    path, out = _scratch(tmp_path, b"start")
    edit = {"kind": "txt", "base_version": 1, "operations": [{"op": "append_text", "text": "x"}]}
    engine.apply = lambda data, e: EngineOutput(data=data, changed=False)  # type: ignore[method-assign]
    reply, _ = file_jobs.run_file_job(_job("txt", path, "edit", edit=edit, output_dir=str(out)))
    model = REPLY.validate_python(reply)
    assert isinstance(model, EditReply)
    assert (model.changed, model.output_path) == (False, None)
    assert model.content_hash == file_jobs.content_hash(b"start")
    assert list(out.iterdir()) == []


def test_an_existing_output_is_never_overwritten(tmp_path: Path, engine: _Engine) -> None:
    path, out = _scratch(tmp_path, b"start")
    (out / "out.txt").write_bytes(b"planted")
    reply, leave = file_jobs.run_file_job(_edit_job(path, out))
    assert reply["error"] == "internal"
    assert leave is True
    assert (out / "out.txt").read_bytes() == b"planted"


@pytest.mark.parametrize(
    ("kind", "cap"),
    [
        ("txt", MAX_EDIT_BYTES_TEXT),
        ("pdf", MAX_EDIT_BYTES_OFFICE),
        ("docx", MAX_EDIT_BYTES_OFFICE),
        ("pptx", MAX_EDIT_BYTES_OFFICE),
    ],
)
def test_a_file_past_its_kinds_edit_size_is_refused_before_the_engine(
    tmp_path: Path, engine: _Engine, kind: str, cap: int
) -> None:
    path = tmp_path / "big"
    with path.open("wb") as handle:
        handle.truncate(cap + 1)
    reply, _ = file_jobs.run_file_job(_job(kind, path, "render"))
    assert reply["error"] == "too_large"
    assert reply["context"]["max_bytes"] == str(cap)
    assert engine.opened == []


def test_an_office_file_passes_the_archive_guard_before_the_engine(
    tmp_path: Path, engine: _Engine
) -> None:
    path, _ = _scratch(tmp_path, b"not a zip at all", name="in.xlsx")
    reply, _ = file_jobs.run_file_job(_job("xlsx", path, "inspect"))
    assert reply["error"] == "corrupt"
    assert reply["context"]["reason"] == "not_a_zip"
    assert engine.opened == []


@pytest.mark.parametrize(
    ("refusal", "code"),
    [
        (
            UnsupportedFileOperationError(
                kind="txt", reason="out_of_range", op="replace_lines", operation_number=3
            ),
            "unsupported_operation",
        ),
        (FileEditWouldDamageError(kind="txt", reason="not_utf8"), "would_damage"),
        (CorruptDocumentError("bad", context={"reason": "x"}), "corrupt"),
    ],
)
def test_a_refusal_is_answered_as_its_code_with_its_fields(
    tmp_path: Path, engine: _Engine, refusal: Exception, code: str
) -> None:
    path, out = _scratch(tmp_path, b"start")
    engine.refuse = refusal
    reply, leave = file_jobs.run_file_job(_edit_job(path, out))
    model = REPLY.validate_python({**reply, "job_id": JOB})
    assert isinstance(model, WorkerError)
    assert model.error == code
    assert leave is False
    if code == "unsupported_operation":
        assert model.context["operation_number"] == "3"
        assert model.context["reason"] == "out_of_range"


def test_a_memory_failure_answers_and_leaves(tmp_path: Path, engine: _Engine) -> None:
    path, out = _scratch(tmp_path, b"start")
    engine.refuse = MemoryError()
    reply, leave = file_jobs.run_file_job(_edit_job(path, out))
    assert (reply["error"], leave) == ("memory_limit", True)


def test_a_read_past_the_contracts_bounds_is_never_sent(tmp_path: Path, engine: _Engine) -> None:
    path, _ = _scratch(tmp_path, b"x")

    class _Wrong:
        kind = "md"

    engine.read_override = _Wrong()
    reply, leave = file_jobs.run_file_job(_job("txt", path, "inspect"))
    assert (reply["error"], leave) == ("internal", True)


def test_a_kind_with_no_engine_is_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every editable kind has an engine since T7; the path stays for a kind without one."""
    path, _ = _scratch(tmp_path, b"%PDF-1.7")
    monkeypatch.delitem(engines.ENGINE_MODULES, "pdf")
    reply, leave = file_jobs.run_file_job(_job("pdf", path, "inspect"))
    assert (reply["error"], reply["context"]["reason"], leave) == (
        "unsupported",
        "no_engine",
        False,
    )


def test_a_malformed_job_is_answered_not_raised(tmp_path: Path) -> None:
    reply, leave = file_jobs.run_file_job({"type": "inspect", "job_id": "nope"})
    assert (reply["error"], leave) == ("internal", False)


def test_the_worker_dispatches_on_the_job_type(tmp_path: Path, engine: _Engine) -> None:
    memo = tmp_path / "memo.txt"
    memo.write_text("twelve months", encoding="utf-8")
    parsed, _ = worker._run_job({"type": "parse", "job_id": JOB, "path": str(memo), "dpi": 150})
    assert (parsed["kind"], parsed["type"]) == ("ok", "parse")
    path, _ = _scratch(tmp_path, b"plain", name="in2.txt")
    rendered, _ = worker._run_job(_job("txt", path, "render"))
    assert rendered["type"] == "render"
    unknown, leave = worker._run_job({"type": "format_disk", "job_id": JOB})
    assert (unknown["error"], leave) == ("internal", False)
    untyped, _ = worker._run_job({"job_id": JOB, "path": str(memo), "dpi": 150})
    assert untyped["error"] == "internal"
