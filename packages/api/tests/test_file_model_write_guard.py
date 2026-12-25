"""Review B, B-H1 and B-H2: a persona's byte writers never change the file model's paths.

Every path a persona can reach that writes workspace bytes, through the real tool on a
community app (the real upload route, store, consent gate and serve route):

- ``file_write``, with the runtime factory's real per-request root;
- the built-in filesystem MCP server's ``write_file`` (it delegates to ``file_write``);
- code execution's copy-out: ``charts/`` and ``intermediate/`` refs, and the produced
  name of a file saved under ``files/<hash>/``.

Each refuses a target under ``files/``, in a conversation document's directory, at a
content-addressed ``uploads/<32 hex><ext>``, or a sidecar (``.f5.json``, ``.meta.json``,
``.text.json``, ``.index.json``), whatever its spelling, and tells the persona to use
``file_edit``. And a sidecar a persona did write never makes a lazily registered file its
own (B-H2): such a file is ``uploaded``, so its edit needs the grant.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.files.errors import FileEditConsentRequiredError
from persona.files.paths import PROTECTED_PATH_SENTENCE
from persona.tools.builtin.file_write import make_file_write_tool
from persona_api.sandbox import (
    SandboxRequestContext,
    reset_sandbox_request_context,
    set_sandbox_request_context,
)
from persona_api.services.file_registry import version_path
from persona_api.services.runtime_factory import RuntimeFactory
from test_file_edit_service import _app, _edit, _World
from test_file_registration_producers import _CopyingSandbox

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.stores.embedder import Embedder


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


def _context(world: _World) -> Any:  # noqa: ANN401
    return set_sandbox_request_context(
        SandboxRequestContext(owner_id=world.owner, conversation_id=world.conv)
    )


def _file_write(world: _World, path: str, content: str) -> Any:  # noqa: ANN401
    """The persona's real ``file_write``, with the root a chat turn gives it."""
    provider = RuntimeFactory._build_file_sandbox_root_provider(  # noqa: SLF001
        SimpleNamespace(_workspace_root=world.workspace), world.pid
    )
    tool = make_file_write_tool(sandbox_root=provider, persona_id=world.pid)
    token = _context(world)
    try:
        return asyncio.run(tool.execute(path=path, content=content))
    finally:
        reset_sandbox_request_context(token)


def _targets(world: _World) -> dict[str, str]:
    """One existing target of each protected kind, from a real upload and edit."""
    ref = world.upload("ledger.csv", b"name,amount\r\nada,10\r\n", "text/csv")
    assert (
        world.client.get(f"/v1/personas/{world.pid}/files/resolve", params={"ref": ref}).status_code
        == 200
    )
    version = version_path(b"name,amount\r\nada,10\r\n", "ledger.csv")
    doc_ref = ref.rsplit("/", 1)[1].split(".", 1)[0]
    documents = ref.rsplit("/", 1)[0]
    hashed = "uploads/" + "0" * 32 + ".txt"
    hashed_path = world.workspace / world.owner / world.pid / hashed
    hashed_path.parent.mkdir(parents=True, exist_ok=True)
    hashed_path.write_bytes(b"hashed\n")
    return {
        "version": version,
        "version, spelled with ./": f"./{version}",
        "version, spelled through another folder": f"out/../{version}",
        "version, another letter case": "Files/" + version.split("/", 1)[1],
        "working copy": ref,
        "document meta": f"{ref}.meta.json",
        "document text": f"{ref}.text.json",
        "document index": f"{ref}.index.json",
        "page image": f"{documents}/{doc_ref}.page-0001.png",
        "new name in a documents folder": f"{documents}/new.txt",
        "f5 sidecar": "uploads/budget.txt.f5.json",
        "f5 sidecar of a version": f"{version}.f5.json",
        "content-addressed upload": hashed,
    }


def _bytes_or_none(world: _World, relative: str) -> bytes | None:
    path = (world.workspace / world.owner / world.pid / relative).resolve()
    return path.read_bytes() if path.is_file() else None


def test_file_write_refuses_every_file_model_path_whatever_the_spelling(world: _World) -> None:
    for label, target in _targets(world).items():
        before = _bytes_or_none(world, target)
        result = _file_write(world, target, "persona bytes\n")
        assert result.is_error, label
        if "letter case" in label:
            # Review B second pass, C-4: another case of the product's own folder is not
            # a plain ref at all, and is refused as one.
            assert "not in its plain form" in result.content, label
        else:
            assert PROTECTED_PATH_SENTENCE in result.content, label
            assert "use file_edit" in result.content, label
        assert _bytes_or_none(world, target) == before, label


def test_file_write_still_writes_the_personas_own_paths(world: _World) -> None:
    for target in ("out/report.md", "uploads/notes.txt", "notes.json", "uploads/a.page-0001.png"):
        result = _file_write(world, target, "mine\n")
        assert not result.is_error, (target, result.content)
        assert _bytes_or_none(world, target) == b"mine\n"


def test_the_filesystem_servers_write_file_refuses_them_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp.server.fastmcp.exceptions import ToolError
    from persona.tools.mcp.builtin import filesystem_server

    targets = _targets(world)
    monkeypatch.setenv(
        "PERSONA_FILESYSTEM_SCOPE_ROOT", str(world.workspace / world.owner / world.pid)
    )
    server = filesystem_server.build("127.0.0.1", 0)

    async def _write(path: str) -> Any:  # noqa: ANN401
        return await server.call_tool("write_file", {"path": path, "content": "x"})

    for label in ("version", "working copy", "f5 sidecar", "content-addressed upload"):
        before = _bytes_or_none(world, targets[label])
        with pytest.raises(ToolError) as refused:
            asyncio.run(_write(targets[label]))
        assert PROTECTED_PATH_SENTENCE in str(refused.value), label
        assert _bytes_or_none(world, targets[label]) == before, label
    asyncio.run(_write("out/fine.md"))
    assert _bytes_or_none(world, "out/fine.md") == b"x"


def _code_execution(world: _World, produced: str, data: bytes) -> Any:  # noqa: ANN401
    from persona_api.sandbox import make_pool_code_execution_tool
    from persona_api.sandbox.pool import SandboxPool

    async def _run() -> Any:  # noqa: ANN401
        pool = SandboxPool(sandbox=_CopyingSandbox(produced, data))
        tool = make_pool_code_execution_tool(
            pool=pool,
            rls_engine=world.state.rls_engine,
            persona_id=world.pid,
            workspace_root=world.state.workspace_root,
            file_storage=world.state.file_storage,
        )
        token = _context(world)
        try:
            return await tool.execute(code="save()")
        finally:
            reset_sandbox_request_context(token)
            await pool.aclose()

    return asyncio.run(_run())


@pytest.mark.parametrize(
    "produced",
    [
        "charts/../{version}",
        "intermediate/../{working}",
        "charts/x.png.f5.json",
        "intermediate/x.meta.json",
        "report.docx.f5.json",
        "notes.text.json",
    ],
)
def test_code_execution_copy_out_refuses_them(world: _World, produced: str) -> None:
    targets = _targets(world)
    produced = produced.format(version=targets["version"], working=targets["working copy"])
    rows_before = world.rows()
    before = {label: _bytes_or_none(world, t) for label, t in targets.items()}

    result = _code_execution(world, produced, b"persona bytes\n")

    assert PROTECTED_PATH_SENTENCE in result.content
    assert {label: _bytes_or_none(world, t) for label, t in targets.items()} == before
    if ".." not in produced:
        assert _bytes_or_none(world, produced) is None
    assert len(world.rows()) == len(rows_before)  # nothing registered


def test_code_execution_still_saves_charts_and_files(world: _World) -> None:
    chart = _code_execution(world, "charts/plot.png", b"\x89PNG chart")
    assert not chart.is_error
    assert _bytes_or_none(world, "charts/plot.png") == b"\x89PNG chart"
    saved = _code_execution(world, "summary.txt", b"made\n")
    assert [a.workspace_path for a in saved.artifacts] == [version_path(b"made\n", "summary.txt")]


def test_a_sidecar_a_persona_writes_never_makes_an_upload_its_own(world: _World) -> None:
    """B-H2: the persona's own sidecar says "generated"; the file still counts as
    uploaded, and the persona's edit still needs the grant."""
    legacy = world.workspace / world.owner / world.pid / "uploads" / "budget.txt"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"total: 100\n")
    sidecar = json.dumps(
        {
            "source": "generated",
            "type": "doc",
            "producing_spec": "28",
            "conversation_id": None,
            "created_at": "2026-01-01T00:00:00Z",
            "original_name": "budget.txt",
        }
    )
    # Its file_write of the sidecar is refused (B-H1); one planted another way (an old
    # run, a copy) is ignored for origin (B-H2).
    assert _file_write(world, "uploads/budget.txt.f5.json", sidecar).is_error
    (world.workspace / world.owner / world.pid / "uploads" / "budget.txt.f5.json").write_text(
        sidecar, encoding="utf-8"
    )

    with pytest.raises(FileEditConsentRequiredError):
        world.edit(
            "uploads/budget.txt",
            _edit("txt", {"op": "replace_lines", "start_line": 1, "end_line": 1, "lines": ["0"]}),
            source="persona_self",
        )
    (row,) = world.rows()
    assert (row["origin"], [v["version"] for v in row["versions"]]) == ("uploaded", [1])
    assert legacy.read_bytes() == b"total: 100\n"
