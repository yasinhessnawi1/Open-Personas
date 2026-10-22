"""Spec FV0 T9a: every producer registers version 1, through the real route or tool.

A community app (SQLite and the real T8 store; no Postgres needed) is driven through its
real HTTP routes for the uploads and image generation, and the real ``file_write`` tool
with the real ``WorkspaceDirPersister`` for a persona's own files. The rows are read back
as stored. Code execution (P4) and Turn-into-file (P11) are proven through their real
tool and renderer in ``test_api_sandbox_runtime_tool.py``, ``test_api_produced_file_safety.py``
and ``unit/test_file_extract_render.py``.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _file_rows import file_rows
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.config import APIConfig, Edition
from persona_api.services.file_registry import content_hash, version_path

if TYPE_CHECKING:
    from fastapi import FastAPI
    from persona.stores.embedder import Embedder

_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Sigrid\n"
    "  role: research assistant\n"
    "  background: A research assistant built to help with literature reviews.\n"
    "self_facts:\n"
    "  - fact: I was built to help with literature reviews.\n"
)
#: A 1x1 PNG.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGD4DwABBAEAwS2OUAAAAABJRU5ErkJggg=="
)


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> FastAPI:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    from persona_api.services import persona_service  # noqa: PLC0415

    monkeypatch.setattr(persona_service, "default_embedder", lambda *_a, **_k: embedder)
    return create_app(
        APIConfig(
            edition=Edition.community,
            community_db_path=tmp_path / "community.db",
            community_memory_path=tmp_path / "chroma",
            workspace_root=tmp_path / "work",
            audit_root=str(tmp_path / "audit"),
        )
    )


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Any:  # noqa: ANN401
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield client


def _persona_and_conversation(client: TestClient) -> tuple[str, str]:
    pid = client.post("/v1/personas", json={"yaml": _YAML}).json()["id"]
    conv = client.post(f"/v1/personas/{pid}/conversations", json={"title": ""}).json()["id"]
    return pid, conv


def _rows(client: TestClient) -> list[dict[str, Any]]:
    return file_rows(client.app.state.rls_engine)  # type: ignore[attr-defined]


def test_a_document_upload_registers_its_file_linked_by_doc_ref(client: TestClient) -> None:
    pid, conv = _persona_and_conversation(client)
    body = b"The lease runs twelve months.\n"
    response = client.post(
        f"/v1/personas/{pid}/uploads",
        files={"file": ("lease notes.txt", body, "text/plain")},
        data={"conversation_id": conv},
    )
    assert response.status_code == 201, response.text
    doc_ref = response.json()["doc_ref"]
    (row,) = _rows(client)
    assert {k: row[k] for k in ("persona_id", "conversation_id", "origin", "kind")} == {
        "persona_id": pid,
        "conversation_id": conv,
        "origin": "uploaded",
        "kind": "txt",
    }
    assert (row["document_ref"], row["display_name"], row["head_version"]) == (
        doc_ref,
        "lease notes.txt",
        1,
    )
    (version,) = row["versions"]
    assert version["workspace_path"] == version_path(body, "lease notes.txt")
    assert (version["content_hash"], version["size_bytes"]) == (content_hash(body), len(body))
    assert (version["source"], version["actor"]) == ("user", row["owner_id"])
    # Version 1's bytes are under files/; the document directory stays the working copy.
    served = client.get(f"/v1/personas/{pid}/uploads/{version['workspace_path']}")
    assert served.status_code == 200
    assert served.content == body


def test_a_task_attachment_registers_at_its_content_addressed_path(client: TestClient) -> None:
    pid, _ = _persona_and_conversation(client)
    body = b"col_a,col_b\n1,2\n"
    response = client.post(
        f"/v1/personas/{pid}/uploads",
        files={"file": ("brief.csv", body, "text/csv")},
        data={"scope": "task"},
    )
    assert response.status_code == 201, response.text
    (row,) = _rows(client)
    assert (row["origin"], row["kind"], row["conversation_id"], row["document_ref"]) == (
        "uploaded",
        "csv",
        None,
        None,
    )
    (version,) = row["versions"]
    assert version["workspace_path"] == response.json()["workspace_path"]  # no copy
    assert version["content_hash"] == content_hash(body)


def test_an_image_upload_registers_a_file_of_kind_other(client: TestClient) -> None:
    pid, conv = _persona_and_conversation(client)
    response = client.post(
        f"/v1/personas/{pid}/uploads",
        files={"file": ("dot.png", _PNG, "image/png")},
        data={"conversation_id": conv},
    )
    assert response.status_code == 201, response.text
    (row,) = _rows(client)
    assert (row["origin"], row["kind"], row["conversation_id"], row["display_name"]) == (
        "uploaded",
        "other",
        conv,
        "dot.png",
    )
    assert row["versions"][0]["workspace_path"] == response.json()["workspace_path"]


def test_an_image_upload_with_a_foreign_conversation_has_no_home(client: TestClient) -> None:
    """Images never checked their conversation; the file simply has no home."""
    pid, _ = _persona_and_conversation(client)
    response = client.post(
        f"/v1/personas/{pid}/uploads",
        files={"file": ("dot.png", _PNG, "image/png")},
        data={"conversation_id": "not-a-conversation"},
    )
    assert response.status_code == 201, response.text
    (row,) = _rows(client)
    assert row["conversation_id"] is None


class _ImageBackend:
    """An image backend that returns one fixed PNG (the provider is not ours to test)."""

    provider_name = "test"
    model_name = "test-model"

    async def generate(self, prompt: str, *, options: Any = None) -> Any:  # noqa: ANN401, ARG002
        from persona.imagegen.result import GeneratedImage, GenerationResult  # noqa: PLC0415

        return GenerationResult(
            images=[GeneratedImage(image_bytes=_PNG, media_type="image/png", width=1, height=1)],
            provider=self.provider_name,
            model=self.model_name,
            latency_ms=0.0,
        )


def test_a_generated_image_registers_as_the_users_produced_file(client: TestClient) -> None:
    """Ruling U1 (P16): ``origin='produced'``, ``source='user'``, kind ``other``, no home."""
    pid, _ = _persona_and_conversation(client)
    client.app.state.image_backend = _ImageBackend()  # type: ignore[attr-defined]
    response = client.post(f"/v1/personas/{pid}/imagegen", json={"prompt": "a dot"})
    assert response.status_code == 201, response.text
    (row,) = _rows(client)
    assert (row["origin"], row["kind"], row["conversation_id"]) == ("produced", "other", None)
    (version,) = row["versions"]
    assert (version["source"], version["actor"]) == ("user", row["owner_id"])
    assert version["workspace_path"] == f"uploads/{content_hash(_PNG)}.png"  # no copy


@pytest.mark.asyncio
async def test_file_write_through_the_real_persister_registers_a_produced_file(
    tmp_path: Path,
) -> None:
    """P5: the real ``file_write`` tool and ``WorkspaceDirPersister`` on the real store."""
    from _file_rows import seeded_engine  # noqa: PLC0415
    from persona.tools.builtin.file_write import make_file_write_tool  # noqa: PLC0415
    from persona_api.sandbox import (  # noqa: PLC0415
        SandboxRequestContext,
        reset_sandbox_request_context,
        set_sandbox_request_context,
    )
    from persona_api.services.workspace_persister import WorkspaceDirPersister  # noqa: PLC0415
    from persona_api.storage import LocalFileStorage  # noqa: PLC0415

    engine = seeded_engine(tmp_path / "community.db", conversations={"c-1": "persona-A"})
    workspace = tmp_path / "work"
    persister = WorkspaceDirPersister(
        file_storage=LocalFileStorage(workspace), persona_id="persona-A", rls_engine=engine
    )
    tool = make_file_write_tool(sandbox_root=workspace / "alice" / "persona-A", persister=persister)
    token = set_sandbox_request_context(
        SandboxRequestContext(owner_id="alice", conversation_id="c-1")
    )
    try:
        result = await tool.execute(path="notes/plan.md", content="# Plan\n")
    finally:
        reset_sandbox_request_context(token)
    assert not result.is_error, result.content
    (artifact,) = result.artifacts
    (row,) = file_rows(engine)
    assert (row["origin"], row["kind"], row["conversation_id"], row["display_name"]) == (
        "produced",
        "md",
        "c-1",
        "plan.md",
    )
    (version,) = row["versions"]
    assert version["workspace_path"] == artifact.workspace_path  # the ref the card shows
    assert (version["source"], version["actor"]) == ("persona_self", "persona-A")


@pytest.mark.asyncio
async def test_a_background_runs_file_has_no_home_conversation(tmp_path: Path) -> None:
    """A run binds the sandbox context to its run id, not a conversation."""
    from _file_rows import seeded_engine  # noqa: PLC0415
    from persona_api.sandbox import (  # noqa: PLC0415
        SandboxRequestContext,
        reset_sandbox_request_context,
        set_sandbox_request_context,
    )
    from persona_api.services.workspace_persister import WorkspaceDirPersister  # noqa: PLC0415
    from persona_api.storage import LocalFileStorage  # noqa: PLC0415

    engine = seeded_engine(tmp_path / "community.db")
    persister = WorkspaceDirPersister(
        file_storage=LocalFileStorage(tmp_path / "work"), persona_id="persona-A", rls_engine=engine
    )
    token = set_sandbox_request_context(
        SandboxRequestContext(owner_id="alice", conversation_id="run_123")
    )
    try:
        await persister.persist(b"x,y\n", mime_type="text/csv", suggested_filename="out.csv")
    finally:
        reset_sandbox_request_context(token)
    (row,) = file_rows(engine)
    assert row["conversation_id"] is None


class _CopyingSandbox:
    """A sandbox that produced one file (the substrate is not ours to test)."""

    def __init__(self, ref: str, data: bytes) -> None:
        self.ref, self.data = ref, data

    async def execute(self, code: str, **_: Any) -> Any:  # noqa: ANN401, ARG002
        from persona.sandbox.result import ExecutionResult, SandboxFile  # noqa: PLC0415

        return ExecutionResult(
            stdout="",
            stderr="",
            exit_status=0,
            outcome="ok",
            produced_files=(SandboxFile(path=self.ref, size_bytes=len(self.data)),),
        )

    async def create_session(self, session_id: str, **_: Any) -> None:  # noqa: ANN401, ARG002
        return None

    async def destroy_session(self, session_id: str) -> None:  # noqa: ARG002
        return None

    async def aclose(self) -> None:
        return None

    async def copy_produced_file_to(
        self,
        session_id: str,  # noqa: ARG002
        ref: str,  # noqa: ARG002
        target_path: Path,
        *,
        root: Path,
    ) -> None:
        from persona.tools._sandbox import write_file_under_root  # noqa: PLC0415

        write_file_under_root(target_path, self.data, root=root)

    async def read_produced_file_bytes(self, session_id: str, ref: str) -> bytes:  # noqa: ARG002
        return self.data


@pytest.mark.asyncio
async def test_an_old_by_name_ref_and_a_new_produced_ref_both_serve(client: TestClient) -> None:
    """The P4 reader check: a legacy ``uploads/<name>`` ref from history keeps serving
    exactly what is there, and a new code-execution ref (``files/<hash>/<name>``) serves
    through the same route. Both through the real app."""
    from persona_api.sandbox import (  # noqa: PLC0415
        SandboxRequestContext,
        make_pool_code_execution_tool,
        reset_sandbox_request_context,
        set_sandbox_request_context,
    )
    from persona_api.sandbox.pool import SandboxPool  # noqa: PLC0415
    from persona_api.services.artifact_storage import artifact_key  # noqa: PLC0415

    # Real office bytes: a docx is served only after its structure check (T13, R9-149).
    fixtures = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures" / "docx"
    old_bytes = (fixtures / "libreoffice_plain.docx").read_bytes()
    new_bytes = (fixtures / "libreoffice_combined.docx").read_bytes()
    pid, conv = _persona_and_conversation(client)
    state = client.app.state  # type: ignore[attr-defined]
    owner = state.config.community_owner_id
    # A file a code run saved by name before FV0, as durable history still names it.
    state.file_storage.put(artifact_key(owner, pid, "uploads/report.docx"), old_bytes)
    pool = SandboxPool(sandbox=_CopyingSandbox("report.docx", new_bytes))
    tool = make_pool_code_execution_tool(
        pool=pool,
        rls_engine=state.rls_engine,
        persona_id=pid,
        workspace_root=state.workspace_root,
        file_storage=state.file_storage,
    )
    token = set_sandbox_request_context(SandboxRequestContext(owner_id=owner, conversation_id=conv))
    try:
        result = await tool.execute(code="doc.save('report.docx')")
    finally:
        reset_sandbox_request_context(token)
        await pool.aclose()
    assert not result.is_error, result.content
    (artifact,) = result.artifacts
    assert artifact.workspace_path == version_path(new_bytes, "report.docx")

    old = client.get(f"/v1/personas/{pid}/uploads/uploads/report.docx")
    new = client.get(f"/v1/personas/{pid}/uploads/{artifact.workspace_path}")
    assert (old.status_code, old.content) == (200, old_bytes)  # not overwritten (R9-258)
    assert (new.status_code, new.content) == (200, new_bytes)
    (row,) = _rows(client)
    assert (row["origin"], row["conversation_id"]) == ("produced", conv)


def test_an_image_is_kind_other_whatever_name_the_client_gives_it(client: TestClient) -> None:
    """The kind comes from what was stored (an image), never from the client's name."""
    pid, _ = _persona_and_conversation(client)
    response = client.post(
        f"/v1/personas/{pid}/uploads",
        files={"file": ("chart.csv", _PNG, "image/png")},
    )
    assert response.status_code == 201, response.text
    (row,) = _rows(client)
    assert (row["kind"], row["display_name"]) == ("other", "chart.csv")


# ----- Spec FV0 T9b on the community path: the list and a delete ---------------------------


def test_community_lists_an_uploaded_document_once_and_deletes_it_with_its_conversation(
    client: TestClient,
) -> None:
    pid, conv = _persona_and_conversation(client)
    client.post(
        f"/v1/personas/{pid}/uploads",
        files={"file": ("lease.txt", b"twelve months\n", "text/plain")},
        data={"conversation_id": conv},
    )
    (row,) = _rows(client)
    listed = [i["ref"] for i in client.get(f"/v1/personas/{pid}/artifacts").json()["items"]]
    scoped = [
        i["ref"]
        for i in client.get(
            f"/v1/personas/{pid}/artifacts", params={"conversation_id": conv}
        ).json()["items"]
    ]
    assert row["versions"][0]["workspace_path"] not in listed
    assert len([r for r in listed if r.startswith(f"conversations/{conv}/")]) == 1
    assert scoped == [r for r in listed if r.startswith(f"conversations/{conv}/")]
    assert client.delete(f"/v1/conversations/{conv}").status_code == 204
    assert _rows(client) == []


# ----- Spec FV0 T9b: the composition sites keep D-FV0-01's identity, and still open -------


async def _produce(client: TestClient, pid: str, conv: str, name: str, data: bytes) -> Any:  # noqa: ANN401
    """A real produced file, through the real code-execution tool, as a card carries it."""
    from persona_api.sandbox import (  # noqa: PLC0415
        SandboxRequestContext,
        make_pool_code_execution_tool,
        reset_sandbox_request_context,
        set_sandbox_request_context,
    )
    from persona_api.sandbox.pool import SandboxPool  # noqa: PLC0415

    state = client.app.state  # type: ignore[attr-defined]
    pool = SandboxPool(sandbox=_CopyingSandbox(name, data))
    tool = make_pool_code_execution_tool(
        pool=pool,
        rls_engine=state.rls_engine,
        persona_id=pid,
        workspace_root=state.workspace_root,
        file_storage=state.file_storage,
    )
    owner = state.config.community_owner_id
    token = set_sandbox_request_context(SandboxRequestContext(owner_id=owner, conversation_id=conv))
    try:
        result = await tool.execute(code=f"save('{name}')")
    finally:
        reset_sandbox_request_context(token)
        await pool.aclose()
    (artifact,) = result.artifacts
    return artifact


#: D-FV0-01: no artifact shape changes in FV0.
_ARTIFACT_FIELDS = {"workspace_path", "mime_type", "size_bytes", "rendered_inline", "ai_generated"}


@pytest.mark.asyncio
async def test_a_card_from_durable_history_carries_the_ref_and_opens(client: TestClient) -> None:
    """A real turn records a tool result with the artifact; the conversation, read back,
    carries it in the same shape, and its ref opens through the serve route."""
    from persona.schema.tools import ToolResult  # noqa: PLC0415
    from persona_runtime.agentic.events import RunEvent  # noqa: PLC0415

    pid, conv = _persona_and_conversation(client)
    artifact = await _produce(client, pid, conv, "plan.pdf", b"%PDF-plan")

    class _Loop:
        async def turn(
            self,
            conversation: Any,  # noqa: ANN401
            user_message: str,
            on_event: Any = None,  # noqa: ANN401
            **_: Any,  # noqa: ANN401
        ) -> Any:  # noqa: ANN401
            from datetime import UTC, datetime  # noqa: PLC0415

            from persona.backends import StreamChunk, TokenUsage  # noqa: PLC0415
            from persona.schema.conversation import ConversationMessage  # noqa: PLC0415

            now = datetime.now(UTC)
            conversation.messages.append(
                ConversationMessage(role="user", content=user_message, created_at=now)
            )
            if on_event is not None:
                result = ToolResult(tool_name="code_execution", content="ok", artifacts=(artifact,))
                await on_event(RunEvent.tool_result(0, "code_execution", result))
            yield StreamChunk(delta="Done.", is_final=False)
            conversation.messages.append(
                ConversationMessage(role="assistant", content="Done.", created_at=now)
            )
            yield StreamChunk(
                delta="",
                is_final=True,
                usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )

    async def _build(_pid: str) -> _Loop:
        return _Loop()

    client.app.state.build_conversation_loop = _build  # type: ignore[attr-defined]
    sent = client.post(f"/v1/conversations/{conv}/messages", json={"content": "make a plan"})
    assert sent.status_code == 200, sent.text
    history = client.get(f"/v1/conversations/{conv}").json()
    cards = [
        card
        for message in history["messages"]
        for event in (message.get("events") or [])
        if event.get("type") == "tool_result"
        for card in event.get("data", event).get("artifacts", [])
    ]
    assert len(cards) == 1, history
    (card,) = cards
    assert set(card) <= _ARTIFACT_FIELDS
    assert card["workspace_path"] == artifact.workspace_path
    opened = client.get(f"/v1/personas/{pid}/uploads/{card['workspace_path']}")
    assert (opened.status_code, opened.content) == (200, b"%PDF-plan")


@pytest.mark.asyncio
async def test_a_run_step_and_a_task_pointer_carry_the_ref_and_open(client: TestClient) -> None:
    from datetime import UTC, datetime  # noqa: PLC0415

    from persona.schema.tools import ToolResult  # noqa: PLC0415
    from persona.tasks.artifacts import pointers_from_artifacts  # noqa: PLC0415
    from persona_api.services import run_record  # noqa: PLC0415
    from persona_runtime.agentic.events import RunEvent  # noqa: PLC0415

    pid, conv = _persona_and_conversation(client)
    artifact = await _produce(client, pid, conv, "out.csv", b"a,b\n1,2\n")
    state = client.app.state  # type: ignore[attr-defined]
    owner = state.config.community_owner_id
    run_record.insert_run(
        state.rls_engine,
        run_id="run_files_1",
        owner_id=owner,
        persona_id=pid,
        task="export",
        started_at=datetime.now(UTC),
    )
    event = RunEvent.tool_result(
        0,
        "code_execution",
        ToolResult(tool_name="code_execution", content="ok", artifacts=(artifact,)),
    )
    run_record.persist_progress(
        state.rls_engine,
        run_id="run_files_1",
        event_log=[event.model_dump(mode="json")],
        owner_id=owner,
    )
    run = client.get("/v1/runs/run_files_1")
    assert run.status_code == 200, run.text
    refs = [
        card["workspace_path"]
        for step in run.json()["steps"]
        for card in step.get("data", {}).get("artifacts", [])
    ]
    (pointer,) = pointers_from_artifacts([artifact])
    assert refs == [artifact.workspace_path] == [pointer.ref]
    for ref in refs:
        opened = client.get(f"/v1/personas/{pid}/uploads/{ref}")
        assert (opened.status_code, opened.content) == (200, b"a,b\n1,2\n")
