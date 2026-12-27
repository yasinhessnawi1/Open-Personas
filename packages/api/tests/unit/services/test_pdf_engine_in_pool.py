"""FV0 T7: the pdf engine runs in the real worker, through the real pool.

An edit, a read and a render cross the pipe to a real worker; each refusal comes back as
the contract's error, and hostile structure as ``corrupt`` with the engine's own reason.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona.documents.errors import CorruptDocumentError
from persona.files.engines import engine_for
from persona.files.errors import (
    FileEditWouldDamageError,
    FileTooLargeError,
    UnsupportedFileOperationError,
)
from persona.files.limits import MAX_EDIT_BYTES_OFFICE
from persona.files.operations import FileEdit
from persona.files.reads import PdfRead
from persona.files.windows import PageWindow
from persona_api.document_worker.pool import ProcessDocumentParser
from pydantic import TypeAdapter

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURES = Path(__file__).resolve().parents[4] / "core" / "tests" / "fixtures" / "pdf"
_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)


def _edit(**values: Any) -> Any:  # noqa: ANN401
    fields = [{"name": k, "value": v} for k, v in values.items()]
    return _EDIT.validate_python(
        {"kind": "pdf", "base_version": 1, "operations": [{"op": "fill_fields", "fields": fields}]}
    )


def _run(work: Callable[[ProcessDocumentParser], Any]) -> Any:  # noqa: ANN401
    async def _go() -> Any:  # noqa: ANN401
        pool = ProcessDocumentParser(workers=1, spare_worker=False)
        try:
            return await work(pool)
        finally:
            await pool.aclose()

    return asyncio.run(_go())


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_a_fill_through_the_real_pool_is_the_engines_and_keeps_every_byte() -> None:
    data = _fixture("libreoffice_form.pdf")
    edit = _edit(name="Ada Lovelace", newsletter=True)
    outcome = _run(lambda pool: pool.edit_file(data, edit=edit, owner_id="u1", extract_text=True))
    assert outcome.changed
    assert outcome.data[: len(data)] == data
    assert outcome.data == engine_for("pdf").apply(data, edit).data
    assert outcome.parse_result is not None  # the text parser reads pdf


def test_a_read_and_a_render_through_the_real_pool() -> None:
    data = _fixture("reportlab_fields.pdf")

    async def _both(pool: ProcessDocumentParser) -> tuple[Any, Any]:
        read = await pool.inspect_file(data, kind="pdf", window=PageWindow(), owner_id="u1")
        rendered = await pool.render_file(data, kind="pdf", window=None, owner_id="u1")
        return read, rendered

    read, rendered = _run(_both)
    assert isinstance(read, PdfRead)
    assert {f.name for f in read.fields} >= {"name", "agree", "colour"}
    assert "field fixed (text) = 'set by issuer'" in rendered.text


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("handmade_encrypted_owner_password.pdf", "encrypted"),
        ("handmade_encrypted_user_password.pdf", "encrypted"),
        ("handmade_signed.pdf", "signed"),
        ("handmade_perms_docmdp.pdf", "signed"),
        ("handmade_xfa_hybrid.pdf", "xfa_form"),
        ("handmade_broken_xref.pdf", "broken_structure"),
    ],
)
def test_each_file_refusal_crosses_the_pipe(fixture: str, reason: str) -> None:
    data = _fixture(fixture)
    with pytest.raises(FileEditWouldDamageError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(name="x"), owner_id="u1"))
    assert caught.value.reason == reason


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"colour": "green"}, "radio_field"),
        ({"size": "L"}, "field_not_fillable"),
        ({"fixed": "x"}, "field_read_only"),
        ({"code": "123456"}, "out_of_range"),
        ({"name": "a\nb"}, "single_line_field"),
        ({"name": "tick ✓"}, "unsupported_characters"),
        ({"agree": "yes"}, "wrong_value_type"),
        ({"nobody": "x"}, "no_such_field"),
    ],
)
def test_each_field_refusal_crosses_the_pipe(values: dict[str, Any], reason: str) -> None:
    data = _fixture("reportlab_fields.pdf")
    with pytest.raises(UnsupportedFileOperationError) as caught:
        _run(lambda pool: pool.edit_file(data, edit=_edit(**values), owner_id="u1"))
    assert caught.value.reason == reason


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("handmade_deep_value.pdf", "too_deep"),
        ("handmade_page_tree_loop.pdf", "loop"),
        ("handmade_field_loop.pdf", "loop"),
    ],
)
def test_hostile_structure_is_the_engines_corrupt_through_the_pool(
    fixture: str, reason: str
) -> None:
    data = _fixture(fixture)
    with pytest.raises(CorruptDocumentError) as caught:
        _run(lambda pool: pool.inspect_file(data, kind="pdf", window=None, owner_id="u1"))
    assert caught.value.context["reason"] == reason


def test_a_pdf_past_the_edit_size_never_reaches_a_worker() -> None:
    data = b"%PDF-1.7\n" + b"\0" * MAX_EDIT_BYTES_OFFICE

    async def _go(pool: ProcessDocumentParser) -> tuple[int, ...]:
        with pytest.raises(FileTooLargeError) as caught:
            await pool.edit_file(data, edit=_edit(name="x"), owner_id="u1")
        assert caught.value.max_bytes == MAX_EDIT_BYTES_OFFICE
        return pool.worker_pids

    assert _run(_go) == ()
