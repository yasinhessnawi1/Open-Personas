"""A file the persona wrote is its own, by the name it wrote it under (Spec FV0).

Each case is a real chat turn: only the model is scripted. The persona writes a file with
``file_write`` and then names it as it did there.
"""

# ruff: noqa: PLR2004 - versions are numbers in these cases.
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona_api.services.file_registry import FileRegistrar
from test_file_edit_service import _app, _edit, _World
from test_file_tools_turn import _Turns

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.stores.embedder import Embedder


@pytest.fixture
def turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_Turns]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _Turns(_World(client, tmp_path / "work"))


def _write(path: str, content: str) -> tuple[str, dict[str, Any]]:
    return "file_write", {"path": path, "content": content}


def _append(path: str, added: str, base: int = 1) -> tuple[str, dict[str, Any]]:
    operations = [{"op": "append_text", "text": added}]
    return "file_edit", {"file": path, "base_version": base, "operations": operations}


def _listed(turns: _Turns) -> list[str]:
    r = turns.world.client.get(f"/v1/personas/{turns.pid}/artifacts")
    return [item["ref"] for item in r.json()["items"]]


@pytest.mark.parametrize("name", ["report.md", "out/report.md"])
def test_a_written_file_is_edited_by_the_same_name_without_a_grant(
    turns: _Turns, name: str
) -> None:
    seen = turns.turn(
        [
            _write(name, "one\n"),
            ("file_inspect", {"file": name}),
            _append(name, "two\n"),
            ("file_read", {"path": name}),
        ]
    )
    assert json.loads(seen["file_inspect"])["file"]["origin"] == "produced"
    assert seen["file_edit"].startswith("Saved"), seen["file_edit"]
    assert "two" in seen["file_read"]
    (row,) = turns.world.rows()  # one file, the one the card names
    assert (row["origin"], row["head_version"]) == ("produced", 2)
    assert _listed(turns) == [row["versions"][1]["workspace_path"]]


def test_the_name_follows_what_the_persona_writes_there_next(turns: _Turns) -> None:
    turns.turn([_write("report.md", "FIRST\n"), ("file_inspect", {"file": "report.md"})])
    seen = turns.turn([_write("report.md", "SECOND\n"), ("file_render", {"file": "report.md"})])
    assert "SECOND" in seen["file_render"]
    assert "FIRST" not in seen["file_render"]
    seen = turns.turn([_append("report.md", "more\n"), ("file_read", {"path": "report.md"})])
    assert "SECOND\nmore" in seen["file_read"].replace("\r\n", "\n")


def test_writing_earlier_text_again_is_what_the_name_means(turns: _Turns) -> None:
    turns.turn([_write("report.md", "FIRST\n"), _append("report.md", "more\n")])
    seen = turns.turn([_write("report.md", "FIRST\n"), ("file_render", {"file": "report.md"})])
    assert "FIRST" in seen["file_render"]
    assert "more" not in seen["file_render"]
    assert turns.world.bytes_at("report.md") == b"FIRST\n"


def test_a_file_changed_by_another_tool_is_read_as_it_is_now(turns: _Turns) -> None:
    turns.turn([_write("report.md", "FIRST\n"), ("file_inspect", {"file": "report.md"})])
    path = turns.world.workspace / turns.world.owner / turns.pid / "report.md"
    path.write_bytes(b"by another tool\n")
    seen = turns.turn([("file_render", {"file": "report.md"})])
    assert "by another tool" in seen["file_render"]
    seen = turns.turn([_append("report.md", "more\n")])
    assert seen["file_edit"].startswith("Saved"), seen["file_edit"]


def test_the_users_edit_reaches_the_name_the_persona_reads(turns: _Turns) -> None:
    turns.turn([_write("report.md", "one\n")])
    (row,) = turns.world.rows()
    turns.world.edit(row["id"], _edit("md", {"op": "append_text", "text": "the user's\n"}))
    seen = turns.turn(
        [("file_render", {"file": "report.md"}), ("file_read", {"path": "report.md"})]
    )
    assert "the user's" in seen["file_render"]
    assert "the user's" in seen["file_read"]
    assert len(turns.world.rows()) == 1


def test_deleting_a_written_file_deletes_it_under_its_name_too(turns: _Turns) -> None:
    turns.turn([_write("report.md", "one\n"), _append("report.md", "two\n")])
    (ref,) = _listed(turns)
    r = turns.world.client.delete(f"/v1/personas/{turns.pid}/artifacts/{ref}")
    assert r.status_code == 204, r.text
    assert (_listed(turns), turns.world.rows()) == ([], [])


# ----- an upload stays the user's ----------------------------------------------------------


@pytest.mark.parametrize("copied_to", ["copy/contract.txt", "contract.txt"])
def test_writing_a_copy_never_makes_the_users_upload_the_personas(
    turns: _Turns, copied_to: str
) -> None:
    ref = turns.upload("contract.txt", b"terms\n")
    seen = turns.turn([_write(copied_to, "terms\n"), _append(ref, "changed\n")])
    assert "consent_required" in seen["file_edit"]
    turns.turn([_append(copied_to, "changed\n")])
    assert turns.world.bytes_at(ref) == b"terms\n"
    uploads = [row for row in turns.world.rows() if row["document_ref"]]
    assert [(u["origin"], u["head_version"]) for u in uploads] == [("uploaded", 1)]


@pytest.mark.parametrize("name", ["uploads/contract.txt", "uploads/kept/contract.txt"])
def test_a_name_in_the_uploads_folder_is_never_the_personas(turns: _Turns, name: str) -> None:
    """The user's files from before versions are there, so the persona needs the grant even
    for text it wrote over one."""
    path = turns.world.workspace / turns.world.owner / turns.pid / name
    path.parent.mkdir(parents=True)
    path.write_bytes(b"the user's\n")
    seen = turns.turn([_append(name, "x\n")])
    assert "consent_required" in seen["file_edit"]
    seen = turns.turn([_write(name, "mine now\n"), _append(name, "x\n")])
    assert "consent_required" in seen["file_edit"]


def test_a_task_attachment_with_the_written_bytes_stays_the_users(turns: _Turns) -> None:
    r = turns.world.client.post(
        f"/v1/personas/{turns.pid}/uploads",
        files={"file": ("ledger.csv", b"a,b\n", "text/csv")},
        data={"scope": "task"},
    )
    assert r.status_code == 201, r.text
    turns.turn([_write("ledger.csv", "a,b\n")])
    edit = {"op": "append_row", "cells": ["1", "2"]}
    turns.turn([("file_edit", {"file": "ledger.csv", "base_version": 1, "operations": [edit]})])
    (row,) = [x for x in turns.world.rows() if x["origin"] == "uploaded"]
    assert row["head_version"] == 1


def test_a_written_file_another_producer_also_made_is_not_taken_over(turns: _Turns) -> None:
    """The name finds only the persona's own files."""
    registrar = FileRegistrar(
        rls_engine=turns.world.state.rls_engine,
        file_storage=turns.world.state.file_storage,
        owner_id=turns.world.owner,
        persona_id=turns.pid,
    )
    made = registrar.register_new(
        b"one\n", name="report.md", origin="produced", source="system", actor="file_extract"
    ).file.file_id
    turns.turn([_write("report.md", "one\n"), _append("report.md", "two\n")])
    heads = {row["id"]: row["head_version"] for row in turns.world.rows()}
    assert heads.pop(made) == 1
    assert list(heads.values()) == [2]
