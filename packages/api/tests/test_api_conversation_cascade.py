"""T19 — Conversation cascade-delete tests.

Verifies the document cascade extension in ``routes/conversations.py``'s
DELETE handler (D-14-X-cascade-coordination): deleting a conversation
removes its workspace document files + DocumentStore chunks, and
**criterion #6 still holds** — the persona's four typed stores are NOT
touched by the cascade (the no-leak guard re-asserted at the cascade
boundary). Images and other files the persona made are not part of it:
they stay in Files (R9-399).

No DB — mocks ``chat_service.get_conversation`` + ``chat_service.delete_conversation``
+ ``persona_service.get_persona`` so the route's cascade path runs
end-to-end without Postgres.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import _document_upload
import pytest
from _document_upload import upload
from _rate_limit import frozen_rate_limiter
from fastapi.testclient import TestClient
from persona.sandbox.result import ExecutionResult, SandboxFile
from persona.stores.document_store import DocumentStore
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.errors import ConversationNotFoundError
from persona_api.jobs.handlers.file_extract import ExtractedContent, SandboxFileRenderer
from persona_api.sandbox import (
    SandboxRequestContext,
    reset_sandbox_request_context,
    set_sandbox_request_context,
)
from persona_api.sandbox.pool import SandboxPool
from persona_api.services import (
    audit_service,
    chat_service,
    document_service,
    image_service,
    persona_service,
)
from persona_api.services.workspace_persister import WorkspaceDirPersister
from persona_api.storage import LocalFileStorage
from persona_api.workspace_paths import new_persona_id

if TYPE_CHECKING:
    from persona.schema.chunks import PersonaChunk


class _InMemoryBackend:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], list[PersonaChunk]] = {}

    def upsert(
        self,
        *,
        persona_id: str,
        store_kind: str,
        chunks: list[PersonaChunk],
    ) -> None:
        key = (persona_id, store_kind)
        existing = self.store.setdefault(key, [])
        existing_ids = {c.id for c in chunks}
        kept = [c for c in existing if c.id not in existing_ids]
        kept.extend(chunks)
        self.store[key] = kept

    def query(
        self,
        *,
        persona_id: str,
        store_kind: str,
        text: str,  # noqa: ARG002
        top_k: int,
        where: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> list[PersonaChunk]:
        return list(self.store.get((persona_id, store_kind), []))[:top_k]

    def get_all(
        self,
        *,
        persona_id: str,
        store_kind: str,
        include_embeddings: bool = True,  # noqa: ARG002 - R9-208, a fake holds no vectors
    ) -> list[PersonaChunk]:
        return list(self.store.get((persona_id, store_kind), []))

    def delete_persona(self, persona_id: str, store_kind: str) -> None:
        self.store.pop((persona_id, store_kind), None)

    def delete_documents(self, *, persona_id: str, store_kind: str, ids: list[str]) -> None:
        key = (persona_id, store_kind)
        self.store[key] = [c for c in self.store.get(key, []) if c.id not in set(ids)]


@pytest.fixture
def workspace_root(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


@pytest.fixture
def document_store() -> DocumentStore:
    return DocumentStore(backend=_InMemoryBackend())  # type: ignore[arg-type]


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch,
    workspace_root: Path,
    document_store: DocumentStore,
) -> TestClient:
    app = create_app(
        # Cloud auth wall, but no lifespan engine is built here (the fixture
        # returns the client without entering its context + sets rls_engine=None).
        # Distinct app DSN satisfies the R2 cloud-config guard (R2-D-1).
        APIConfig(
            database_url="postgresql+psycopg://super@localhost/persona_shell",
            app_database_url="postgresql+psycopg://persona_app@localhost/persona_shell",
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    app.state.verify_token = _verify
    app.state.rls_engine = None
    app.state.workspace_root = workspace_root
    app.state.file_storage = LocalFileStorage(workspace_root)  # R5-D-4: routes read this
    app.state.build_document_store = lambda: document_store
    app.state.rate_limiter = frozen_rate_limiter(default_limit=1000)

    def _fake_get_conversation(
        *,
        rls_engine: Any,  # noqa: ANN401, ARG001
        conversation_id: str,
    ) -> dict[str, Any]:
        if conversation_id == "conv_u1":
            return {
                "id": "conv_u1",
                "owner_id": "u1",
                "persona_id": "astrid",
                "title": "test",
                "messages": [],
                "created_at": None,
                "updated_at": None,
            }
        raise ConversationNotFoundError(
            "conversation not found", context={"conversation_id": conversation_id}
        )

    def _fake_delete_conversation(
        *,
        rls_engine: Any,  # noqa: ANN401, ARG001
        conversation_id: str,
        **_kw: Any,  # noqa: ANN401 — K11-T3's forget_memory/persona_id/episodic_store/
        # match_texts/match_floor kwargs; this fixture only exercises the T19 document
        # cascade, not the K11 episodic cascade (covered by test_conversation_forget.py).
    ) -> None:
        # Existing chat_service contract — raise on unknown id; otherwise no-op
        # (DB row delete unobservable in unit test).
        if conversation_id != "conv_u1":
            raise ConversationNotFoundError(
                "conversation not found", context={"conversation_id": conversation_id}
            )

    monkeypatch.setattr(chat_service, "get_conversation", _fake_get_conversation)
    monkeypatch.setattr(chat_service, "delete_conversation", _fake_delete_conversation)
    monkeypatch.setattr(audit_service, "record", lambda **_kw: None)

    return TestClient(app)


def _auth() -> dict[str, str]:
    return {"Authorization": "Bearer u1"}


class TestDocumentCascadeOnConversationDelete:
    def test_workspace_files_removed_for_attached_documents(
        self,
        client: TestClient,
        workspace_root: Path,
        document_store: DocumentStore,
    ) -> None:
        # Upload two documents to the conversation.
        _document_upload.upload(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_u1",
            file_bytes=b"Lease memo content here.",
            filename="memo.txt",
            document_store=document_store,
        )
        _document_upload.upload(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_u1",
            file_bytes=b"another doc",
            filename="other.md",
            document_store=document_store,
        )
        assert (
            len(
                document_service.list_for_conversation(
                    file_storage=LocalFileStorage(workspace_root),
                    owner_id="u1",
                    persona_id="astrid",
                    conversation_id="conv_u1",
                )
            )
            == 2
        )

        # D-FV0-31: each document's extracted text is stored beside it.
        assert len(list(workspace_root.rglob("*.text.json"))) == 2

        # Delete the conversation.
        resp = client.delete("/v1/conversations/conv_u1", headers=_auth())
        assert resp.status_code == 204

        # ... and goes with the conversation.
        assert list(workspace_root.rglob("*.text.json")) == []
        # Workspace files for the conversation's documents are gone.
        remaining = document_service.list_for_conversation(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_u1",
        )
        assert remaining == []

    def test_the_copy_staged_for_the_file_tools_is_removed(
        self, client: TestClient, workspace_root: Path, document_store: DocumentStore
    ) -> None:
        upload(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_u1",
            file_bytes=b"private",
            filename="letter.txt",
            document_store=document_store,
        )
        copy = workspace_root / "u1/astrid/uploads/conv_u1/letter.txt"
        copy.parent.mkdir(parents=True)
        copy.write_bytes(b"private")

        assert client.delete("/v1/conversations/conv_u1", headers=_auth()).status_code == 204
        assert not copy.exists()

    def test_document_store_chunks_removed(
        self,
        client: TestClient,
        workspace_root: Path,
        document_store: DocumentStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Force large-doc path so chunks land in the store.
        monkeypatch.setenv("PERSONA_DOC_INJECT_THRESHOLD", "100")
        _document_upload.upload(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_u1",
            file_bytes=("Paragraph. " * 200).encode("utf-8"),
            filename="report.txt",
            document_store=document_store,
        )
        assert len(document_store.get_all("conv_u1")) >= 1

        resp = client.delete("/v1/conversations/conv_u1", headers=_auth())
        assert resp.status_code == 204

        # DocumentStore chunks for the conversation are gone.
        assert document_store.get_all("conv_u1") == []

    def test_cascade_does_not_touch_other_conversations(
        self,
        client: TestClient,
        workspace_root: Path,
        document_store: DocumentStore,
    ) -> None:
        # Upload to conv_u1 AND to a different conversation (conv_other —
        # workspace-scoped, not RLS-scoped here since fake delete only
        # accepts conv_u1).
        _document_upload.upload(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_u1",
            file_bytes=b"u1 doc",
            filename="a.txt",
            document_store=document_store,
        )
        _document_upload.upload(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_OTHER",
            file_bytes=b"other doc",
            filename="b.txt",
            document_store=document_store,
        )

        client.delete("/v1/conversations/conv_u1", headers=_auth())

        # conv_OTHER's documents survived the cascade.
        other_remaining = document_service.list_for_conversation(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_OTHER",
        )
        assert len(other_remaining) == 1


class TestWhatStaysInFiles:
    """R9-399: what the delete dialog says goes, goes, and what it says stays in Files, stays."""

    # A 1x1 PNG. A byte after its end makes another image of it: files are named by content.
    _PNG = bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
        "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae"
        "426082"
    )

    async def _make(
        self, storage: LocalFileStorage, persona_id: str, data: bytes, mime_type: str
    ) -> str:
        """A file the persona made in the conversation, saved as a chat turn saves it."""
        token = set_sandbox_request_context(
            SandboxRequestContext(owner_id="u1", conversation_id="conv_u1")
        )
        try:
            made = await WorkspaceDirPersister(file_storage=storage, persona_id=persona_id).persist(
                data, mime_type=mime_type, suggested_filename="made"
            )
        finally:
            reset_sandbox_request_context(token)
        return made.workspace_path

    async def _turn_into_file(self, workspace_root: Path, persona_id: str) -> None:
        """A file the user made from a message; only the sandbox that writes it is fake."""

        def _copy(_session: str, _ref: str, target: Path, **_: object) -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"plan")

        sandbox = AsyncMock()
        sandbox.copy_produced_file_to.side_effect = _copy
        sandbox.execute.return_value = ExecutionResult(
            stdout="",
            stderr="",
            exit_status=0,
            outcome="ok",
            produced_files=(SandboxFile(path="plan.pdf", size_bytes=4),),
        )
        renderer = SandboxFileRenderer(
            pool=SandboxPool(sandbox=sandbox), workspace_root=workspace_root
        )
        await renderer.render(
            ExtractedContent(title="Plan", kind="prose", body_markdown="Weekly."),
            format="pdf",
            owner_id="u1",
            persona_id=persona_id,
            conversation_id="conv_u1",
            message_id="msg_1",
        )

    def test_a_delete_takes_the_documents_and_leaves_the_images(
        self,
        client: TestClient,
        workspace_root: Path,
        document_store: DocumentStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        persona_id = new_persona_id()
        row = {"id": persona_id, "persona_id": persona_id}
        monkeypatch.setattr(chat_service, "get_conversation", lambda **_: row)
        monkeypatch.setattr(persona_service, "get_persona", lambda **_: row)
        storage = LocalFileStorage(workspace_root)
        uploaded = image_service.upload(
            file_storage=storage,
            owner_id="u1",
            persona_id=persona_id,
            file_bytes=self._PNG,
            declared_media_type="image/png",
            conversation_id="conv_u1",
            original_name="uploaded.png",
        ).workspace_path
        made = asyncio.run(self._make(storage, persona_id, self._PNG + b"1", "image/png"))
        note = asyncio.run(self._make(storage, persona_id, b"# Plan", "text/markdown"))
        asyncio.run(self._turn_into_file(workspace_root, persona_id))
        document_service.upload(
            file_storage=storage,
            owner_id="u1",
            persona_id=persona_id,
            conversation_id="conv_u1",
            file_bytes=b"Lease memo content here.",
            filename="memo.txt",
            document_store=document_store,
        )
        files = f"/v1/personas/{persona_id}/artifacts"

        def listed() -> set[str]:
            return {item["ref"] for item in client.get(files, headers=_auth()).json()["items"]}

        kept = {uploaded, made, note}
        assert len(kept) == 3
        assert len(listed()) == 5, "the kept ones, the attached document and the turned message"

        assert client.delete("/v1/conversations/conv_u1", headers=_auth()).status_code == 204
        assert listed() == kept

        for ref in kept:
            assert client.delete(f"{files}/{ref}", headers=_auth()).status_code == 204
        assert listed() == set()


class TestCriterion6HoldsAtCascadeBoundary:
    """Re-assert Dominant Concern #1 at the cascade boundary: even when
    the conversation is being torn down, the cascade does NOT write into
    the persona's four typed stores. (T04 covers the no-leak property
    for normal DocumentStore operations; this asserts it also holds in
    the cascade path.)
    """

    def test_cascade_no_typed_store_writes(
        self,
        client: TestClient,
        workspace_root: Path,
        document_store: DocumentStore,
    ) -> None:
        # The in-memory backend records all store_kind values it sees in
        # upsert + delete_persona + delete_documents calls; we assert that
        # only ``document`` shows up — never identity/self_facts/worldview/episodic.
        backend: _InMemoryBackend = document_store._backend  # type: ignore[assignment]
        seen_kinds_before = set()
        for _persona_id, store_kind in backend.store:
            seen_kinds_before.add(store_kind)

        _document_upload.upload(
            file_storage=LocalFileStorage(workspace_root),
            owner_id="u1",
            persona_id="astrid",
            conversation_id="conv_u1",
            file_bytes=b"doc body",
            filename="x.txt",
            document_store=document_store,
        )

        client.delete("/v1/conversations/conv_u1", headers=_auth())

        # Only "document" store_kind was used throughout — no typed-store
        # contamination.
        seen_kinds_after = set()
        for _persona_id, store_kind in backend.store:
            seen_kinds_after.add(store_kind)

        all_seen = seen_kinds_before | seen_kinds_after
        typed_kinds = {"identity", "self_facts", "worldview", "episodic"}
        assert not (all_seen & typed_kinds), (
            f"Cascade contaminated typed stores: {all_seen & typed_kinds} "
            "— Dominant Concern #1 regression at the cascade boundary"
        )


class TestCascadeWithNoDocuments:
    def test_delete_conversation_with_no_documents_is_no_op_safe(
        self,
        client: TestClient,
    ) -> None:
        # No uploads first; just delete. Cascade should not error.
        resp = client.delete("/v1/conversations/conv_u1", headers=_auth())
        assert resp.status_code == 204


class TestCrossTenantStillReturns404:
    def test_cross_tenant_delete_404s(self, client: TestClient) -> None:
        resp = client.delete("/v1/conversations/conv_OTHER", headers=_auth())
        assert resp.status_code == 404


class TestTheCascadeRunsWhileTheRowStillExists:
    """Fourth security review finding 7: chunk RLS matches through the conversation row."""

    def test_documents_and_chunks_go_before_the_row_and_the_backlog_is_dropped(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from persona_api.services import document_service  # noqa: PLC0415

        order: list[str] = []
        real_remove_all = document_service.remove_all_for_conversation

        def _remove_all(**kwargs: Any) -> None:  # noqa: ANN401
            order.append("documents")
            real_remove_all(**kwargs)

        def _delete_row(**_kw: Any) -> None:  # noqa: ANN401
            order.append("row")

        class _Scheduler:
            async def forget_conversation(self, *, owner_id: str, conversation_id: str) -> None:
                order.append(f"backlog:{owner_id}:{conversation_id}")

        monkeypatch.setattr(document_service, "remove_all_for_conversation", _remove_all)
        monkeypatch.setattr(chat_service, "delete_conversation", _delete_row)
        client.app.state.document_index_scheduler = _Scheduler()  # type: ignore[attr-defined]
        resp = client.delete("/v1/conversations/conv_u1", headers=_auth())
        assert resp.status_code == 204
        # Once more after the row: an upload can end while the conversation is deleted.
        assert order == ["documents", "backlog:u1:conv_u1", "row", "documents"]

    def test_a_backlog_that_cannot_be_dropped_does_not_stop_the_delete(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deleted: list[str] = []

        class _Broken:
            async def forget_conversation(self, **_: str) -> None:
                raise RuntimeError("the database is down")

        monkeypatch.setattr(
            chat_service, "delete_conversation", lambda **kw: deleted.append(kw["conversation_id"])
        )
        client.app.state.document_index_scheduler = _Broken()  # type: ignore[attr-defined]
        assert client.delete("/v1/conversations/conv_u1", headers=_auth()).status_code == 204
        assert deleted == ["conv_u1"]


class TestDocumentsGoWhileTheConversationExists:
    """R9-284: on hosted, document chunks are visible to ``persona_app`` only through their
    conversation, so removing them after the row has gone removed nothing and said nothing. And a
    store failure after the row delete answered 500 for a conversation that was already gone."""

    def _record(self, monkeypatch: pytest.MonkeyPatch, document_store: DocumentStore) -> list[str]:
        events: list[str] = []
        real_delete = document_store.delete

        def _delete(conversation_id: str) -> int:
            events.append("documents")
            return real_delete(conversation_id)

        def _delete_row(**_kw: Any) -> None:  # noqa: ANN401
            events.append("row")

        monkeypatch.setattr(document_store, "delete", _delete)
        monkeypatch.setattr(chat_service, "delete_conversation", _delete_row)
        return events

    def test_documents_are_removed_before_the_row(
        self,
        client: TestClient,
        document_store: DocumentStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events = self._record(monkeypatch, document_store)

        resp = client.delete("/v1/conversations/conv_u1", headers=_auth())

        assert resp.status_code == 204
        assert "documents" in events[: events.index("row")]

    def test_a_document_store_failure_leaves_the_conversation_in_place(
        self,
        client: TestClient,
        document_store: DocumentStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events = self._record(monkeypatch, document_store)

        def _broken(_conversation_id: str) -> int:
            raise OSError("the store is unavailable")

        monkeypatch.setattr(document_store, "delete", _broken)

        with pytest.raises(OSError, match="unavailable"):
            client.delete("/v1/conversations/conv_u1", headers=_auth())

        assert "row" not in events


class TestAnUploadThatEndsDuringTheDelete:
    """It stored its document after the documents were removed and before the row was gone, so
    its own check still found the conversation."""

    @pytest.fixture
    def _upload_during_the_row_delete(
        self,
        client: TestClient,  # noqa: ARG002 - its fixture stubs the row delete replaced here
        workspace_root: Path,
        document_store: DocumentStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PERSONA_DOC_INJECT_THRESHOLD", "100")  # so the text is chunked

        def _delete_row(**_kw: Any) -> None:  # noqa: ANN401
            upload(
                file_storage=LocalFileStorage(workspace_root),
                owner_id="u1",
                persona_id="astrid",
                conversation_id="conv_u1",
                file_bytes=("Paragraph. " * 200).encode(),
                filename="late.txt",
                document_store=document_store,
            )
            assert document_store.get_all("conv_u1")

        monkeypatch.setattr(chat_service, "delete_conversation", _delete_row)

    @pytest.mark.usefixtures("_upload_during_the_row_delete")
    def test_leaves_nothing_behind(
        self, client: TestClient, workspace_root: Path, document_store: DocumentStore
    ) -> None:
        assert client.delete("/v1/conversations/conv_u1", headers=_auth()).status_code == 204

        assert [p for p in workspace_root.rglob("*") if p.is_file()] == []
        assert document_store.get_all("conv_u1") == []

    @pytest.mark.usefixtures("_upload_during_the_row_delete")
    def test_a_failure_to_remove_it_does_not_fail_a_delete_that_happened(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = document_service.remove_all_for_conversation
        calls: list[str] = []

        def _second_fails(**kwargs: Any) -> None:  # noqa: ANN401
            calls.append("remove")
            if len(calls) == 2:
                raise OSError("the store is unavailable")
            real(**kwargs)

        monkeypatch.setattr(document_service, "remove_all_for_conversation", _second_fails)

        assert client.delete("/v1/conversations/conv_u1", headers=_auth()).status_code == 204
        assert len(calls) == 2
