"""Unit tests for ``persona_api.services.document_service`` (spec 14 T13).

Covers the workspace+sidecar layout, the upload → parse → ingest pipeline,
scanned PDFs (no orphans), per-document removal,
the cascade-helper for T19, and the criterion-#11 workspace-layout
assertion (Refinement #3: workspace path matches resolve_sandbox_path
semantics; Spec 12 runtime NOT required).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona.documents.errors import CorruptDocumentError, UnsupportedFormatError
from persona.documents.ingest import IngestStrategy
from persona.stores.document_store import DocumentStore
from persona_api.errors import DocumentReadError
from persona_api.services import document_service
from persona_api.services.document_service import (
    DOCUMENT_DIR_NAME,
    DocumentRef,
    build_document_context,
    get_document_text,
    list_for_conversation,
    remove_all_for_conversation,
    remove_document,
    upload,
)
from persona_api.storage import LocalFileStorage, StorageObject

if TYPE_CHECKING:
    from persona.schema.chunks import PersonaChunk

FIXTURE_DIR = (
    Path(__file__).resolve().parents[3] / ".." / "core" / "tests" / "fixtures" / "documents"
)
FIXTURE_DIR = FIXTURE_DIR.resolve()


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
def document_store() -> DocumentStore:
    return DocumentStore(backend=_InMemoryBackend())  # type: ignore[arg-type]


@pytest.fixture
def sandbox_root(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


class TestUploadSmallDoc:
    def test_returns_whole_inject_ref(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        text = b"The lease is for twelve months."
        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=text,
            filename="memo.txt",
            document_store=document_store,
        )
        assert ref.strategy == IngestStrategy.WHOLE_INJECT
        assert ref.format == "txt"
        assert ref.token_count > 0

    def test_original_bytes_in_workspace_at_resolve_sandbox_path_location(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        # Refinement #3 — criterion #11 workspace-layout assertion. The
        # original bytes land at the path Spec 12's sandbox WOULD resolve
        # under resolve_sandbox_path semantics. Spec 12 runtime NOT
        # required to pass.
        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hello",
            filename="memo.txt",
            document_store=document_store,
        )
        absolute = sandbox_root / ref.workspace_path
        assert absolute.exists()
        assert absolute.read_bytes() == b"hello"

    def test_workspace_path_is_relative_under_sandbox_root(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hi",
            filename="memo.txt",
            document_store=document_store,
        )
        # The DocumentRef carries a RELATIVE path (relative to sandbox_root),
        # not an absolute one — the API never leaks workspace absolute paths.
        assert not Path(ref.workspace_path).is_absolute()
        # Spec 35: owner-scoped structure {owner}/{persona}/conversations/{conv}/documents/...
        assert ref.workspace_path.startswith("owner/astrid/")
        assert "conv1" in ref.workspace_path
        assert DOCUMENT_DIR_NAME in ref.workspace_path

    def test_sidecar_written_for_listing(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hi",
            filename="memo.txt",
            document_store=document_store,
        )
        refs = list_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
        )
        assert len(refs) == 1
        assert refs[0].format == "txt"
        # An api of an earlier version refuses a field it does not know, even an empty one.
        [sidecar] = sandbox_root.rglob("*.meta.json")
        assert None not in json.loads(sidecar.read_bytes()).values()

    def test_upload_registers_conversation_artifact(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        # Spec 35: the upload ALSO writes an F5 artifact sidecar (source=
        # "upload", scoped to the conversation) so it surfaces in the unified
        # Files viewer alongside persona-generated artifacts.
        from persona_api.services.artifact_metadata import read_artifact_sidecar

        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hi",
            filename="memo.txt",
            document_store=document_store,
        )
        meta = read_artifact_sidecar(sandbox_root / ref.workspace_path, root=sandbox_root)
        assert meta is not None
        assert meta.source == "upload"
        assert meta.conversation_id == "conv1"
        assert meta.original_name == "memo.txt"
        assert meta.producing_spec == "14"

    def test_doc_ref_is_url_safe_and_no_delimiter(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        # ``::`` would break the chunk-ID format; spaces / unicode get
        # slug-stripped.
        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hi",
            filename="My Tenancy Memo (Final).txt",
            document_store=document_store,
        )
        assert "::" not in ref.doc_ref
        assert " " not in ref.doc_ref


class TestUploadLargeDoc:
    def test_returns_retrieval_ref_and_writes_chunks(
        self, sandbox_root: Path, document_store: DocumentStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Force a low threshold so a small fixture triggers retrieval.
        monkeypatch.setenv("PERSONA_DOC_INJECT_THRESHOLD", "100")
        text = ("Paragraph content. " * 200).encode("utf-8")
        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=text,
            filename="report.txt",
            document_store=document_store,
        )
        assert ref.strategy == IngestStrategy.RETRIEVAL
        # Chunks landed in the store under the conversation scope.
        chunks = document_store.get_all("conv1")
        assert len(chunks) >= 1


class TestAWriteThatFails:
    @pytest.mark.parametrize(
        ("inject_threshold", "ending"),
        [
            ("100", ".txt"),
            ("100", ".meta.json"),
            ("100000", ".txt.text.f5.json"),  # the text of a small document
            ("100000", ".meta.json"),
        ],
    )
    def test_nothing_of_the_document_stays(
        self,
        inject_threshold: str,
        ending: str,
        sandbox_root: Path,
        document_store: DocumentStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PERSONA_DOC_INJECT_THRESHOLD", inject_threshold)

        class _Full(LocalFileStorage):
            def put(self, key: str, data: bytes) -> None:
                if key.endswith(ending):
                    raise OSError("no space left")
                super().put(key, data)

        with pytest.raises(OSError, match="no space left"):
            upload(
                file_storage=_Full(sandbox_root),
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                file_bytes=("Paragraph content. " * 200).encode("utf-8"),
                filename="report.txt",
                document_store=document_store,
            )

        assert document_store.get_all("conv1") == []
        assert [p for p in sandbox_root.rglob("*") if p.is_file()] == []

    def test_the_first_error_is_raised_when_the_clean_up_fails_too(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        class _Gone(LocalFileStorage):
            def put(self, key: str, data: bytes) -> None:  # noqa: ARG002
                raise OSError("no space left")

            def list(self, prefix: str) -> list[StorageObject]:  # noqa: ARG002
                raise OSError("gone")

        with pytest.raises(OSError, match="no space left"):
            upload(
                file_storage=_Gone(sandbox_root),
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                file_bytes=b"The lease runs for twelve months.",
                filename="memo.txt",
                document_store=document_store,
            )


class TestUploadUnsupportedFormat:
    def test_unsupported_extension_raises_and_does_not_write(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        with pytest.raises(UnsupportedFormatError):
            upload(
                file_storage=LocalFileStorage(sandbox_root),
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                file_bytes=b"junk",
                filename="archive.rar",
                document_store=document_store,
            )
        # Nothing landed in the workspace.
        refs = list_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
        )
        assert refs == []


class TestUploadCorruptFile:
    def test_corrupt_file_raises_and_cleans_workspace(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        with pytest.raises(CorruptDocumentError):
            upload(
                file_storage=LocalFileStorage(sandbox_root),
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                file_bytes=b"   \n\n  \n",  # empty extraction
                filename="memo.txt",
                document_store=document_store,
            )
        # Nothing of a document that cannot be read is stored.
        assert [p for p in sandbox_root.rglob("*") if p.is_file()] == []


class TestScannedPages:
    """There is no text in a scan, so nobody may take it for a document that was read."""

    def test_a_scan_is_refused_and_nothing_of_it_is_stored(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        with pytest.raises(CorruptDocumentError) as info:
            upload(
                file_storage=LocalFileStorage(sandbox_root),
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                file_bytes=(FIXTURE_DIR / "scanned-like.pdf").read_bytes(),
                filename="scan.pdf",
                document_store=document_store,
            )

        assert info.value.context["reason"] == "scan"
        assert [p for p in sandbox_root.rglob("*") if p.is_file()] == []

    def test_scans_among_other_pages_are_named_to_the_person_and_the_persona(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        storage = LocalFileStorage(sandbox_root)
        ref = upload(
            file_storage=storage,
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=(FIXTURE_DIR / "partly-scanned.pdf").read_bytes(),
            filename="lease.pdf",
            document_store=document_store,
        )
        where = {"owner_id": "owner", "persona_id": "astrid", "conversation_id": "conv1"}
        [listed] = list_for_conversation(file_storage=storage, **where)
        context = build_document_context(
            file_storage=storage,
            user_message="what does it say?",
            document_store=document_store,
            **where,
        )

        assert ref.pages_without_text == listed.pages_without_text == "2, 4-5"
        assert context.attached_documents[0].pages_without_text == "2, 4-5"
        assert "twelve months" in context.whole_inject_docs[0].full_text

    def test_a_scan_from_an_earlier_version_is_listed_and_can_be_removed(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        storage = LocalFileStorage(sandbox_root)
        where = {"owner_id": "owner", "persona_id": "astrid", "conversation_id": "conv1"}
        key = f"owner/astrid/conversations/conv1/{DOCUMENT_DIR_NAME}/scan-1a2b3c4d"
        page = {"type": "image", "workspace_path": f"{key}.page-0001.png"}
        sidecar = {
            "doc_ref": "scan-1a2b3c4d",
            "filename": "scan.pdf",
            "title": "scan.pdf",
            "format": "pdf",
            "workspace_path": f"{key}.pdf",
            "strategy": "vision_handoff",
            "token_count": 0,
            "page_count": 1,
            "images": [{**page, "media_type": "image/png"}],
        }
        storage.put(f"{key}.pdf", b"%PDF")
        storage.put(f"{key}.page-0001.png", b"picture")
        storage.put(f"{key}.pdf.meta.json", json.dumps(sidecar).encode())

        [listed] = list_for_conversation(file_storage=storage, **where)
        assert listed.filename == "scan.pdf"

        remove_document(
            file_storage=storage,
            doc_ref=listed.doc_ref,
            document_store=document_store,
            **where,
        )
        assert [p for p in sandbox_root.rglob("*") if p.is_file()] == []


class TestListForConversation:
    def test_empty_when_no_uploads(self, sandbox_root: Path) -> None:
        refs = list_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
        )
        assert refs == []

    def test_returns_uploaded_documents(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hi",
            filename="memo.txt",
            document_store=document_store,
        )
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hi 2",
            filename="memo2.txt",
            document_store=document_store,
        )
        refs = list_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
        )
        assert len(refs) == 2

    def test_returns_document_ref_type(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hi",
            filename="memo.txt",
            document_store=document_store,
        )
        refs = list_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
        )
        assert all(isinstance(r, DocumentRef) for r in refs)


def _stored_before_its_text_was(storage: LocalFileStorage, ref: DocumentRef) -> None:
    """Make ``ref`` a document from before the text was stored with the upload."""
    assert storage.delete(f"{ref.workspace_path}.text.f5.json")


class TestGetDocumentText:
    def test_returns_full_text_for_small_doc(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"The lease runs for twelve months.",
            filename="memo.txt",
            document_store=document_store,
        )
        text = get_document_text(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            doc_ref=ref.doc_ref,
        )
        assert "twelve months" in text

    @pytest.mark.parametrize("text_is_stored", [True, False])
    def test_only_a_document_from_before_its_text_was_stored_is_parsed_again(
        self,
        text_is_stored: bool,
        sandbox_root: Path,
        document_store: DocumentStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        storage = LocalFileStorage(sandbox_root)
        scope = {
            "file_storage": storage,
            "owner_id": "owner",
            "persona_id": "astrid",
            "conversation_id": "conv1",
        }
        text = "Leien er på tolv måneder.\n\nOne \U0001f600 more."
        ref = upload(
            **scope,
            file_bytes=text.encode("utf-8"),
            filename="memo.txt",
            document_store=document_store,
        )
        if not text_is_stored:
            _stored_before_its_text_was(storage, ref)
        parsed: list[Path] = []
        real_parse = document_service.parse_document

        def _parse(path: Path) -> Any:  # noqa: ANN401
            parsed.append(path)
            return real_parse(path)

        monkeypatch.setattr(document_service, "parse_document", _parse)

        assert get_document_text(**scope, doc_ref=ref.doc_ref) == text
        assert len(parsed) == (0 if text_is_stored else 1)

    def test_a_missing_document_fails_loudly(self, sandbox_root: Path) -> None:
        """Spec WIN T2: never an empty string that would look like an empty document."""
        with pytest.raises(DocumentReadError) as info:
            get_document_text(
                file_storage=LocalFileStorage(sandbox_root),
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                doc_ref="does-not-exist",
            )
        assert info.value.context["reason"] == "not_found"

    def test_a_stored_document_that_no_longer_parses_fails_loudly(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        storage = LocalFileStorage(sandbox_root)
        ref = upload(
            file_storage=storage,
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"The lease runs for twelve months.",
            filename="memo.txt",
            document_store=document_store,
        )
        _stored_before_its_text_was(storage, ref)
        storage.put(ref.workspace_path, b"")  # the original is now empty: unparseable
        with pytest.raises(DocumentReadError) as info:
            get_document_text(
                file_storage=storage,
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                doc_ref=ref.doc_ref,
            )
        assert info.value.context["reason"] == "unreadable"

    def test_a_storage_error_fails_loudly(
        self, sandbox_root: Path, document_store: DocumentStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage = LocalFileStorage(sandbox_root)
        ref = upload(
            file_storage=storage,
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"The lease runs for twelve months.",
            filename="memo.txt",
            document_store=document_store,
        )

        def broken(_key: str) -> bytes:
            raise OSError("disk gone")

        monkeypatch.setattr(storage, "get", broken)
        with pytest.raises(DocumentReadError) as info:
            get_document_text(
                file_storage=storage,
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                doc_ref=ref.doc_ref,
            )
        assert info.value.context["reason"] == "storage_error"

    def test_the_prompt_is_told_when_a_document_cannot_be_read(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        storage = LocalFileStorage(sandbox_root)
        ref = upload(
            file_storage=storage,
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"The lease runs for twelve months.",
            filename="memo.txt",
            document_store=document_store,
        )
        _stored_before_its_text_was(storage, ref)
        storage.put(ref.workspace_path, b"")
        context = build_document_context(
            file_storage=storage,
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            user_message="what does it say?",
            document_store=document_store,
        )
        [injection] = context.whole_inject_docs
        assert "could not be read (unreadable)" in injection.full_text
        assert "has to upload it again" in injection.full_text

    def test_staged_temp_files_are_always_removed(
        self, sandbox_root: Path, document_store: DocumentStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The node-local copy the parsers read is closed while they read it (a held-open
        temp file is locked on Windows) and removed afterwards, even on a parse error."""
        import tempfile

        created: list[str] = []
        real = tempfile.mkstemp

        def recording(suffix: str | None = None) -> tuple[int, str]:
            handle, name = real(suffix=suffix)
            created.append(name)
            return handle, name

        monkeypatch.setattr(tempfile, "mkstemp", recording)
        storage = LocalFileStorage(sandbox_root)
        ref = upload(
            file_storage=storage,
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"The lease runs for twelve months.",
            filename="memo.txt",
            document_store=document_store,
        )
        _stored_before_its_text_was(storage, ref)
        get_document_text(
            file_storage=storage,
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            doc_ref=ref.doc_ref,
        )
        storage.put(ref.workspace_path, b"")
        with pytest.raises(DocumentReadError):
            get_document_text(
                file_storage=storage,
                owner_id="owner",
                persona_id="astrid",
                conversation_id="conv1",
                doc_ref=ref.doc_ref,
            )
        assert len(created) == 2
        assert not any(Path(name).exists() for name in created)


class TestRemoveDocument:
    def test_removes_workspace_files(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"hi",
            filename="memo.txt",
            document_store=document_store,
        )
        remove_document(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            doc_ref=ref.doc_ref,
            document_store=document_store,
        )
        assert [p for p in sandbox_root.rglob("*") if p.is_file()] == []

    def test_removes_document_store_chunks(
        self, sandbox_root: Path, document_store: DocumentStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PERSONA_DOC_INJECT_THRESHOLD", "100")
        ref = upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=("Paragraph. " * 200).encode("utf-8"),
            filename="report.txt",
            document_store=document_store,
        )
        assert len(document_store.get_all("conv1")) >= 1
        remove_document(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            doc_ref=ref.doc_ref,
            document_store=document_store,
        )
        assert document_store.get_all("conv1") == []

    def test_a_failure_in_the_store_leaves_the_document_for_another_try(
        self, sandbox_root: Path, document_store: DocumentStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scope = {
            "file_storage": LocalFileStorage(sandbox_root),
            "owner_id": "owner",
            "persona_id": "astrid",
            "conversation_id": "conv1",
        }
        ref = upload(**scope, file_bytes=b"text", filename="a.txt", document_store=document_store)

        def _down(*_a: Any) -> None:  # noqa: ANN401
            raise ConnectionError("the store is down")

        with monkeypatch.context() as patch:
            patch.setattr(document_store, "delete_document", _down)
            with pytest.raises(ConnectionError):
                remove_document(**scope, doc_ref=ref.doc_ref, document_store=document_store)
        assert [r.doc_ref for r in list_for_conversation(**scope)] == [ref.doc_ref]

        remove_document(**scope, doc_ref=ref.doc_ref, document_store=document_store)
        assert list_for_conversation(**scope) == []

    def test_idempotent_on_unknown_ref(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        # Removing a non-existent document is a no-op (no error).
        remove_document(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            doc_ref="not-here",
            document_store=document_store,
        )


class TestRemoveAllForConversation:
    """T19's cascade-helper — used when a conversation is deleted."""

    def test_clears_all_workspace_files(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"a",
            filename="a.txt",
            document_store=document_store,
        )
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=b"b",
            filename="b.txt",
            document_store=document_store,
        )
        remove_all_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            document_store=document_store,
        )
        refs = list_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
        )
        assert refs == []

    def test_clears_all_document_store_chunks(
        self, sandbox_root: Path, document_store: DocumentStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PERSONA_DOC_INJECT_THRESHOLD", "100")
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            file_bytes=("Paragraph. " * 200).encode("utf-8"),
            filename="big.txt",
            document_store=document_store,
        )
        remove_all_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="conv1",
            document_store=document_store,
        )
        assert document_store.get_all("conv1") == []

    def test_idempotent_on_empty_conversation(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        remove_all_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="never-existed",
            document_store=document_store,
        )

    def test_does_not_touch_other_conversations(
        self, sandbox_root: Path, document_store: DocumentStore
    ) -> None:
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="convA",
            file_bytes=b"a",
            filename="a.txt",
            document_store=document_store,
        )
        upload(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="convB",
            file_bytes=b"b",
            filename="b.txt",
            document_store=document_store,
        )
        remove_all_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="convA",
            document_store=document_store,
        )
        # convB still has its document.
        refs_b = list_for_conversation(
            file_storage=LocalFileStorage(sandbox_root),
            owner_id="owner",
            persona_id="astrid",
            conversation_id="convB",
        )
        assert len(refs_b) == 1


class TestCsa2DispatcherCompatibility:
    """Architectural contract: T17's content-type dispatcher (gated on
    Spec 13's T11) calls this service for document MIME types. The
    signature is workspace-scoped and conversation-scoped — naturally
    different from Spec 13's persona-scoped image_service.upload — but
    both fit a content-type dispatcher that branches on mime."""

    def test_upload_signature_has_minimal_dispatch_inputs(self) -> None:
        # Documents the contract: ``(file_storage, persona_id,
        # conversation_id, file_bytes, filename, document_store)`` is the
        # CSA-2-compliant call shape. T17 builds this from the request +
        # injected dependencies.
        import inspect

        sig = inspect.signature(upload)
        expected = {
            "file_storage",
            "owner_id",
            "persona_id",
            "conversation_id",
            "file_bytes",
            "filename",
            "document_store",
        }
        assert set(sig.parameters) == expected
