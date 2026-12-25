"""T17 — content-type dispatch tests for ``POST /v1/personas/:id/uploads``.

Verifies the CSA-2 dispatcher in ``routes/uploads.py``: ``image/*``
content-type routes to the Spec 13 image_service path (covered by
``test_uploads.py``); document MIME types + supported extensions route
to Spec 14's document_service path; anything else returns 415.

No DB — mocks ``chat_service.get_conversation`` +
``persona_service.get_persona`` to return synthetic rows; uses an
in-memory ``DocumentStore`` and a ``tmp_path``-backed workspace root.
"""

from __future__ import annotations

import asyncio
import gc
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from persona.documents import parsers
from persona.documents.errors import MissingDependencyError
from persona.errors import MemoryOwnerMissingError
from persona.stores.document_store import DocumentStore
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.errors import ConversationNotFoundError, PersonaNotFoundError
from persona_api.routes import uploads
from persona_api.services import (
    audit_service,
    chat_service,
    document_service,
    image_service,
    persona_service,
)
from persona_api.storage import LocalFileStorage

#: The persona the stubbed lookup shows the caller (minted id format).
_PID = "persona_a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5"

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

    from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter

    app.state.verify_token = _verify
    app.state.rls_engine = None
    app.state.workspace_root = workspace_root
    app.state.file_storage = LocalFileStorage(workspace_root)  # R5-D-4: routes read this
    app.state.build_document_store = lambda: document_store
    # Rate limiter (in-memory; never hits the limit in these tests).
    app.state.rate_limiter = RateLimiter(
        InMemoryRateLimitStore(), default_limit=1000, per_endpoint={}
    )

    # Mock persona pre-flight (Spec 13's _ensure_persona_visible path).
    def _fake_get_persona(*, rls_engine: Any, persona_id: str) -> dict[str, Any]:  # noqa: ANN401, ARG001
        if persona_id in (_PID, "persona_0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f"):
            return {"id": persona_id, "owner_id": "u1", "yaml": ""}
        raise PersonaNotFoundError("persona not found", context={"persona_id": persona_id})

    monkeypatch.setattr(persona_service, "get_persona", _fake_get_persona)

    # Mock conversation lookup for document path.
    def _fake_get_conversation(*, rls_engine: Any, conversation_id: str) -> dict[str, Any]:  # noqa: ANN401, ARG001
        if conversation_id == "conv_u1":
            return {
                "id": "conv_u1",
                "owner_id": "u1",
                "persona_id": _PID,
                "title": "test",
                "messages": [],
                "created_at": None,
                "updated_at": None,
            }
        raise ConversationNotFoundError(
            "conversation not found", context={"conversation_id": conversation_id}
        )

    monkeypatch.setattr(chat_service, "get_conversation", _fake_get_conversation)
    monkeypatch.setattr(audit_service, "record", lambda **_kw: None)

    return TestClient(app)


def _auth(user_id: str = "u1") -> dict[str, str]:
    return {"Authorization": f"Bearer {user_id}"}


async def _upload_in_this_loop(
    client: TestClient, *, user_id: str = "u1", data: bytes = b"The lease runs for a year."
) -> httpx.Response:
    """Upload a text file without a loop of its own, so that uploads can wait for each other."""
    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        return await http.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(user_id),
            files={"file": ("memo.txt", data, "text/plain")},
            data={"conversation_id": "conv_u1"},
        )


class TestDocumentMIMEDispatch:
    """Documents (PDF / docx / xlsx / csv / txt / md / code) dispatch to
    document_service via the content-type / filename detector."""

    def test_txt_upload_routes_to_document_service(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={
                "file": ("memo.txt", b"The lease runs for twelve months.", "text/plain"),
            },
            data={"conversation_id": "conv_u1"},
        )
        assert resp.status_code == 201
        payload = resp.json()
        # The DocumentRef shape is the document path's return type.
        assert "doc_ref" in payload
        assert payload["format"] == "txt"
        assert payload["strategy"] == "whole_inject"
        assert payload["token_count"] > 0

    def test_csv_upload_routes_to_document_service(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={
                "file": ("data.csv", b"a,b\n1,2\n3,4\n", "text/csv"),
            },
            data={"conversation_id": "conv_u1"},
        )
        assert resp.status_code == 201
        assert resp.json()["format"] == "csv"

    def test_markdown_upload_routes_to_document_service(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={
                "file": ("notes.md", b"# Heading\n\nBody.", "text/markdown"),
            },
            data={"conversation_id": "conv_u1"},
        )
        assert resp.status_code == 201
        assert resp.json()["format"] == "md"

    def test_pdf_content_type_routes_to_document_service(self, client: TestClient) -> None:
        # A real text-PDF fixture from the core test fixtures.
        pdf_path = (
            Path(__file__).resolve().parents[2]
            / "core"
            / "tests"
            / "fixtures"
            / "documents"
            / "sample-text.pdf"
        ).resolve()
        pdf_bytes = pdf_path.read_bytes()
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("tenancy.pdf", pdf_bytes, "application/pdf")},
            data={"conversation_id": "conv_u1"},
        )
        assert resp.status_code == 201
        assert resp.json()["format"] == "pdf"


class TestConversationIdRequired:
    """Documents are conversation-scoped — uploads must carry conversation_id."""

    def test_document_without_conversation_id_returns_422(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("memo.txt", b"hi", "text/plain")},
            # NO conversation_id form field
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["detail"]["error"] == "conversation_id_required"

    def test_document_with_empty_conversation_id_returns_422(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("memo.txt", b"hi", "text/plain")},
            data={"conversation_id": "   "},
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "conversation_id_required"


class TestUnsupportedMediaType:
    def test_unknown_extension_returns_415(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={
                "file": ("archive.rar", b"junk-bytes", "application/x-rar"),
            },
            data={"conversation_id": "conv_u1"},
        )
        assert resp.status_code == 415

    def test_no_extension_no_content_type_returns_415(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={
                "file": ("noext", b"some bytes", "application/octet-stream"),
            },
            data={"conversation_id": "conv_u1"},
        )
        assert resp.status_code == 415


class TestCrossTenantConversation:
    def test_unknown_conversation_returns_404(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("memo.txt", b"hi", "text/plain")},
            data={"conversation_id": "conv_OTHER_TENANT"},
        )
        assert resp.status_code == 404


class TestCorruptDocument:
    def test_empty_bytes_returns_422_corrupt(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={
                "file": ("empty.txt", b"   \n\n  \n", "text/plain"),
            },
            data={"conversation_id": "conv_u1"},
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["detail"]["error"] == "corrupt_document"


class TestScannedPages:
    def _upload(self, client: TestClient, name: str) -> httpx.Response:
        fixtures = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures"
        data = (fixtures / "documents" / name).read_bytes()
        return client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("lease.pdf", data, "application/pdf")},
            data={"conversation_id": "conv_u1"},
        )

    def test_a_scan_is_refused_in_plain_words(
        self, client: TestClient, workspace_root: Path
    ) -> None:
        resp = self._upload(client, "scanned-like.pdf")

        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error"] == "corrupt_document"
        assert detail["context"]["reason"] == "scan"
        assert detail["detail"] == (
            "This PDF is a scan, so there is no text in it to read. Attach a version with "
            "text, or pictures of the pages you need."
        )
        assert [p for p in workspace_root.rglob("*") if p.is_file()] == []

    def test_scans_among_other_pages_are_named(self, client: TestClient) -> None:
        resp = self._upload(client, "partly-scanned.pdf")

        assert resp.status_code == 201
        assert resp.json()["pages_without_text"] == "2, 4-5"


def _read_in_this_process(data: bytes, *, extension: str, filename: str) -> parsers.ParseResult:
    """Read as the child process does, where a test can lower a limit."""
    with tempfile.TemporaryDirectory() as folder:
        document = Path(folder, f"{Path(filename).stem}{extension}")
        document.write_bytes(data)
        return parsers.parse_document(document)


class TestTheWorkIsBounded:
    def test_a_file_over_the_size_limit_is_refused(
        self, client: TestClient, workspace_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(image_service, "MAX_UPLOAD_BYTES", 10)

        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("memo.txt", b"The lease runs for a year.", "text/plain")},
            data={"conversation_id": "conv_u1"},
        )

        assert resp.status_code == 413
        assert resp.json()["detail"]["error"] == "document_too_large"
        assert [p for p in workspace_root.rglob("*") if p.is_file()] == []

    @pytest.mark.asyncio
    async def test_an_upload_waits_for_a_place_and_is_told_when_there_is_none(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(uploads, "DOCUMENT_WAIT_SECONDS", 0.05)
        slots = client.app.state.document_slots  # type: ignore[attr-defined]
        for _ in range(uploads.MAX_DOCUMENTS_AT_A_TIME):
            await slots.acquire()

        refused = await _upload_in_this_loop(client)

        assert refused.status_code == 503
        assert refused.headers["Retry-After"] == "60"
        assert refused.json()["detail"]["error"] == "documents_busy"

        slots.release()
        assert [(await _upload_in_this_loop(client)).status_code for _ in range(2)] == [201, 201]

    @pytest.mark.asyncio
    async def test_a_refused_upload_gives_its_place_back(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for _ in range(uploads.MAX_DOCUMENTS_AT_A_TIME):
            assert (await _upload_in_this_loop(client, data=b" ")).status_code == 422

        monkeypatch.setattr(uploads, "DOCUMENT_WAIT_SECONDS", 0.05)
        assert (await _upload_in_this_loop(client)).status_code == 201

    @pytest.mark.asyncio
    async def test_the_files_of_one_person_do_not_take_the_places_of_others(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        read: list[str] = []
        first_is_read, go_on = threading.Event(), threading.Event()
        real_upload = document_service.upload

        def _upload(**kwargs: Any) -> document_service.DocumentRef:  # noqa: ANN401
            read.append(kwargs["owner_id"])
            if kwargs["owner_id"] == "u1":
                first_is_read.set()
                assert go_on.wait(30), "the other person was not served"
            return real_upload(**kwargs)

        monkeypatch.setattr(document_service, "upload", _upload)
        many = [asyncio.create_task(_upload_in_this_loop(client)) for _ in range(3)]
        try:
            assert await asyncio.to_thread(first_is_read.wait, 10)
            async with asyncio.timeout(10):
                other = await _upload_in_this_loop(client, user_id="u2")
            assert other.status_code == 201
            assert read == ["u1", "u2"]
        finally:
            go_on.set()
            done = await asyncio.gather(*many)

        assert [response.status_code for response in done] == [201, 201, 201]
        gc.collect()
        assert len(client.app.state.document_locks) == 0  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_the_wait_for_ones_own_files_and_for_a_place_is_one_wait(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(uploads, "DOCUMENT_WAIT_SECONDS", 0.2)
        state = client.app.state  # type: ignore[attr-defined]
        for _ in range(uploads.MAX_DOCUMENTS_AT_A_TIME):
            await state.document_slots.acquire()
        own = state.document_locks.setdefault("u1", asyncio.Lock())
        await own.acquire()
        loop = asyncio.get_running_loop()
        loop.call_later(0.1, own.release)
        loop.call_later(0.25, state.document_slots.release)

        with pytest.raises(HTTPException) as info:
            async with uploads._document_slot(SimpleNamespace(app=client.app), "u1"):  # type: ignore[arg-type]
                pass

        assert info.value.status_code == 503
        assert not own.locked()

    def test_a_document_over_a_limit_is_refused_and_not_stored(
        self, client: TestClient, workspace_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(document_service, "read_document", _read_in_this_process)
        monkeypatch.setattr(parsers, "MAX_DOCUMENT_CHARS", 10)

        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("memo.txt", b"The lease runs for a year.", "text/plain")},
            data={"conversation_id": "conv_u1"},
        )

        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "document_too_long"
        assert resp.json()["detail"]["context"]["reason"] == "text"
        assert [p for p in workspace_root.rglob("*") if p.is_file()] == []

    def test_a_format_whose_library_is_missing_is_refused(
        self, client: TestClient, workspace_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _no_library(*_args: Any, **_kw: Any) -> None:  # noqa: ANN401
            raise MissingDependencyError("pypdf is not installed", context={"format": "pdf"})

        monkeypatch.setattr(document_service, "read_document", _no_library)

        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("lease.pdf", b"%PDF-1.4", "application/pdf")},
            data={"conversation_id": "conv_u1"},
        )

        assert resp.status_code == 503
        assert resp.json()["detail"]["error"] == "missing_dependency"
        assert [p for p in workspace_root.rglob("*") if p.is_file()] == []


class TestReadingRunsOffTheEventLoop:
    @pytest.mark.asyncio
    async def test_other_requests_are_answered_while_a_document_is_read(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other_answered = threading.Event()
        real_upload = document_service.upload

        def _slow_upload(**kwargs: Any) -> document_service.DocumentRef:  # noqa: ANN401
            assert other_answered.wait(10), "no other request was answered meanwhile"
            return real_upload(**kwargs)

        monkeypatch.setattr(document_service, "upload", _slow_upload)
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            upload = asyncio.create_task(
                http.post(
                    f"/v1/personas/{_PID}/uploads",
                    headers=_auth(),
                    files={"file": ("memo.txt", b"The lease runs for a year.", "text/plain")},
                    data={"conversation_id": "conv_u1"},
                )
            )
            await asyncio.sleep(0.1)  # the upload is being read now
            assert (await http.get("/livez")).status_code == 200
            other_answered.set()
            assert (await upload).status_code == 201

    def test_a_conversation_deleted_meanwhile_leaves_nothing_behind(
        self, client: TestClient, workspace_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_upload = document_service.upload

        def _gone(**_kw: Any) -> dict[str, Any]:  # noqa: ANN401
            raise ConversationNotFoundError("conversation not found", context={})

        def _upload_then_delete(**kwargs: Any) -> document_service.DocumentRef:  # noqa: ANN401
            ref = real_upload(**kwargs)
            monkeypatch.setattr(chat_service, "get_conversation", _gone)
            return ref

        monkeypatch.setattr(document_service, "upload", _upload_then_delete)
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("memo.txt", b"The lease runs for a year.", "text/plain")},
            data={"conversation_id": "conv_u1"},
        )

        assert resp.status_code == 404
        assert [p for p in workspace_root.rglob("*") if p.is_file()] == []

    def test_a_conversation_deleted_before_the_text_was_stored_is_not_found(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _refused(**_kw: Any) -> None:  # noqa: ANN401
            raise MemoryOwnerMissingError("gone", context={})

        monkeypatch.setattr(document_service, "upload", _refused)
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            headers=_auth(),
            files={"file": ("memo.txt", b"The lease runs for a year.", "text/plain")},
            data={"conversation_id": "conv_u1"},
        )

        assert resp.status_code == 404


class TestAuthRequired:
    def test_unauthenticated_returns_401(self, client: TestClient) -> None:
        resp = client.post(
            f"/v1/personas/{_PID}/uploads",
            files={"file": ("memo.txt", b"hi", "text/plain")},
            data={"conversation_id": "conv_u1"},
        )
        assert resp.status_code == 401
