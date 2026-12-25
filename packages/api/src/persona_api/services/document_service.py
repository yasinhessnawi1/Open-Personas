"""Document upload + lifecycle service (spec 14 T13).

Composes the per-format parsers (T11 dispatcher) + the size-aware ingest
strategy (T12) + the conversation-scoped :class:`DocumentStore` (T03) +
the persona workspace (Spec 03 sandbox-path resolver) into a clean
upload-on-the-API-boundary contract.

**Workspace layout** (v0.1 — workspace-only, no DB migration):

::

    {sandbox_root}/{owner_id}/{persona_id}/conversations/{conversation_id}/documents/
        {doc_ref}.{ext}           original bytes
        {doc_ref}.meta.json       DocumentRef sidecar (strategy, token_count,
                                  format, title, page_count, sheet_names, ...)

Why workspace + sidecar (not a DB column at v0.1): adding a
``conversations.documents JSONB`` column is a separate Alembic migration
(equivalent to Spec 13's D-13-X-now ``messages.images``). T13 does not
own that migration; the workspace + sidecar pattern lets T14/T15/T16 read
attached documents without a schema change, and a v0.2 refactor can
promote the sidecar to a DB column when the API surface grows. The
runtime impact is one ``os.listdir`` per turn (bounded by a small
document count per conversation — typically 0–10).

**Public surface:**

- :func:`upload` — validate format/size, store original bytes, parse +
  ingest, write the sidecar, return the :class:`DocumentRef`.
- :func:`list_for_conversation` — enumerate attached documents for the
  T14/T15/T16 prompt-builder extensions + the GET endpoint (T18).
- :func:`get_document_text` — read full text of a small whole-inject
  document for T14's prompt injection.
- :func:`remove_document` — per-document delete (T18 DELETE endpoint).
  Removes the workspace files (original + sidecar) AND walks the
  :class:`DocumentStore` to delete the doc's chunks (retrieval path).
- :func:`remove_all_for_conversation` — **the cascade-delete helper
  T19 reuses** when a conversation is deleted (co-landing with Spec 13's
  T12 in one DELETE-handler refactor per D-14-X-cascade-coordination).

**CSA-2 (cross-spec upload-route extension):** the route layer (T17,
gated on Spec 13's T11) dispatches by content-type to either
:func:`upload` (this module) or :func:`persona_api.services.image_service.upload`
(Spec 13's T10, not yet shipped). The signatures differ naturally —
documents are conversation-scoped, images are persona-scoped per Spec 13
§7 — but the dispatcher boundary is uniform.

**Scanned PDFs (T21, Spec 13's PDF contract):** when
:class:`~persona.documents.ingest.IngestStrategy.VISION_HANDOFF_REQUIRED`
fires (``parse_result.needs_vision_handoff=True``, so there is no text to
extract), this service rasterises the pages, persists each page PNG through
the storage backend, and returns a :class:`DocumentRef` whose ``images``
carry them as :class:`~persona.schema.content.ImageContent` references with
``strategy=VISION_HANDOFF``. The upload succeeds; the conversation message
carries the page images so the router sends the turn to a vision-capable
tier. The interim exception this path used to raise no longer exists.
"""

from __future__ import annotations

import io
import math
import os
import re
import tempfile
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from persona.documents.ingest import IngestStrategy, ingest_document
from persona.documents.parsers import SUPPORTED_EXTENSIONS, parse_document
from persona.errors import SandboxViolationError
from persona.logging import get_logger
from persona.schema.content import ImageContent
from persona.tools._sandbox import (
    delete_regular_file_nofollow,
    is_regular_file_nofollow,
    read_nofollow_bytes,
    require_path_segment,
    resolve_sandbox_path,
)
from pydantic import BaseModel, ConfigDict, Field

from persona_api.errors import DocumentReadError, DocumentTooLongError
from persona_api.services.artifact_metadata import (
    SIDECAR_SUFFIX,
    WorkspaceArtifactMetadata,
    utcnow,
)
from persona_api.services.artifact_storage import write_sidecar
from persona_api.workspace_paths import persona_key, persona_root

if TYPE_CHECKING:
    from persona.stores.document_store import DocumentStore
    from persona_runtime.prompt import DocumentContext

    from persona_api.storage import FileStorage

__all__ = [
    "DOCUMENT_DIR_NAME",
    "DocumentRef",
    "build_document_context",
    "conversation_documents_prefix",
    "get_document_text",
    "list_for_conversation",
    "remove_all_for_conversation",
    "remove_document",
    "staged_copies",
    "staged_document_path",
    "staged_documents_folder",
    "upload",
    "upload_name",
]

_log = get_logger("api.documents")

#: Workspace sub-directory holding a conversation's attached documents.
DOCUMENT_DIR_NAME: str = "documents"

#: Pattern for filename-derived doc_ref slugs (matches the make_document_chunk_id
#: discipline: no ``::`` delimiter, alphanumerics + dashes + dots safe).
_DOC_REF_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


class DocumentRef(BaseModel):
    """Reference to an attached document — the API-boundary type.

    Persisted alongside the original file as a ``{doc_ref}.meta.json``
    sidecar in the workspace. Returned by :func:`upload`,
    :func:`list_for_conversation`, and (via JSON) the API GET endpoint
    (T18). Carries the metadata T14/T15/T16 need to render the prompt
    sections + the synopsis.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    doc_ref: str
    """Stable identifier within the conversation; URL-safe, no ``::``."""

    filename: str
    """The uploaded filename (control-char-stripped for safety)."""

    title: str
    """Display title — defaults to the filename; future v0.2 may allow
    a user-supplied override."""

    format: str
    """One of ``"pdf"`` / ``"docx"`` / ``"xlsx"`` / ``"csv"`` /
    ``"txt"`` / ``"md"`` / ``"code"``."""

    workspace_path: str
    """Path under ``sandbox_root`` (e.g.
    ``<owner>/persona_X/conversations/conv_Y/documents/doc.pdf``)."""

    strategy: IngestStrategy
    """The ingestion path taken. ``WHOLE_INJECT`` means T14 reads the
    full text; ``RETRIEVAL`` means T15 queries the
    :class:`DocumentStore`; ``VISION_HANDOFF`` means the pages were
    rasterised and are carried on :attr:`images`. A persisted ref never
    reads ``VISION_HANDOFF_REQUIRED``: :func:`upload` completes the handoff
    and records the outcome."""

    token_count: int = Field(ge=0)
    """cl100k_base estimate of the full document text."""

    page_count: int | None = None
    """For PDF/docx — total pages."""

    sheet_names: tuple[str, ...] | None = None
    """For xlsx — sheet names in workbook order."""

    size_bytes: int | None = None
    """Original file size."""

    images: tuple[ImageContent, ...] = ()
    """T21 — scanned-PDF rasterised pages as
    :class:`persona.schema.content.ImageContent` references. Empty for
    text-extracted documents; populated when ``strategy ==
    VISION_HANDOFF`` (a scanned PDF whose pages were rasterised and
    routed through Spec 13's vision-capable backends per D-13-X-pdf-contract).
    The conversation message that references this document carries these
    images in its ``content: list[MessageContent]`` so the router's
    vision pre-filter (Spec 13 T09) routes the turn to a vision-capable
    tier."""


def upload(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    file_bytes: bytes,
    filename: str,
    document_store: DocumentStore,
) -> DocumentRef:
    """Validate, store, parse, ingest. Returns the persisted reference.

    Args:
        sandbox_root: Workspace root (typically ``./.persona_work``;
            D-03-23). The per-persona / per-conversation sub-tree lives
            beneath this.
        persona_id: The persona this document is uploaded to (RLS scope
            at the workspace level — a cross-tenant attempt resolves
            to a different ``sandbox_root/{persona_id}/...`` path, which
            the resolver guards via
            :func:`~persona.tools._sandbox.resolve_sandbox_path`).
        conversation_id: The conversation scope for the document
            attachment.
        file_bytes: The raw uploaded bytes.
        filename: The uploaded filename (no path components — strip at
            the route boundary).
        document_store: The conversation-scoped store for the retrieval
            path (T03).

    Returns:
        :class:`DocumentRef` with the strategy + metadata. A scanned PDF
        returns like any other document: its pages are rasterised and carried
        on ``images`` with ``strategy=VISION_HANDOFF`` (Spec 13's PDF
        contract), never raised as an error.

    Raises:
        UnsupportedFormatError: Extension not in
            :data:`persona.documents.parsers.SUPPORTED_EXTENSIONS`.
        CorruptDocumentError: Parser couldn't read the file.
        MissingDependencyError: A parser library isn't installed
            (for the ``[documents]`` extra interim state).
        DocumentTooLongError: A scanned PDF with more than
            :data:`MAX_SCANNED_PAGES` pages. Nothing of it is stored.
    """
    # The name is a name, never a path: only its last part is kept (``upload_name``).
    name = upload_name(filename)
    extension = Path(name).suffix.lower() if name is not None else ""
    if name is None or extension not in SUPPORTED_EXTENSIONS:
        from persona.documents.errors import UnsupportedFormatError  # noqa: PLC0415

        raise UnsupportedFormatError(
            "unsupported document format",
            context={
                "format": extension or "unknown",
                "filename": _safe_filename(filename),
            },
        )
    filename = name

    doc_ref = _make_doc_ref(filename)
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    key = f"{prefix}/{doc_ref}{extension}"
    document_format = _format_for_extension(extension)

    # R5-D-4: parse + rasterise need a real local path (pypdfium2 + the parsers
    # read from disk), so stage the bytes in a NODE-LOCAL temp file — transient
    # scratch, NOT the durable copy. The durable bytes go to ``file_storage``
    # (local byte-identical / S3 object) only AFTER a successful parse, so a parse
    # failure leaves NO orphan (the temp auto-deletes; nothing was persisted).
    with _staged_file(file_bytes, extension) as tmp_path:
        parse_result = parse_document(tmp_path)
        title = filename
        ingest_result = ingest_document(
            parse_result=parse_result,
            conversation_id=conversation_id,
            doc_ref=doc_ref,
            title=title,
            document_format=document_format,
            document_store=document_store,
        )

        images: tuple[ImageContent, ...] = ()
        if ingest_result.strategy == IngestStrategy.VISION_HANDOFF_REQUIRED:
            # T21 vision handoff: rasterise pages via pypdfium2 + Pillow (from the
            # local temp), persist each page PNG through the backend, and produce
            # ImageContent references (Spec 13 option (c): workspace_path-only).
            images = _rasterise_and_persist_pages(
                file_storage=file_storage,
                owner_id=owner_id,
                persona_id=persona_id,
                conversation_id=conversation_id,
                doc_ref=doc_ref,
                pdf_path=tmp_path,
            )
            ingest_result = ingest_result.model_copy(
                update={"strategy": IngestStrategy.VISION_HANDOFF}
            )

    ref = DocumentRef(
        doc_ref=doc_ref,
        filename=_safe_filename(filename),
        title=title,
        format=document_format,
        workspace_path=key,
        strategy=ingest_result.strategy,
        token_count=ingest_result.token_count,
        page_count=parse_result.page_count,
        sheet_names=parse_result.sheet_names,
        size_bytes=parse_result.size_bytes,
        images=images,
    )

    # R5-D-4: durable writes through the backend (local byte-identical / S3 object),
    # AFTER a successful parse so a bad upload never persists.
    file_storage.put(key, file_bytes)
    # The ``.meta.json`` DocumentRef sidecar — a SIBLING object (list works on S3).
    file_storage.put(f"{key}.meta.json", ref.model_dump_json().encode("utf-8"))
    # Spec 35: ALSO register the upload as a conversation ARTIFACT via the distinct
    # ``.f5.json`` sidecar so it surfaces in the unified Files viewer; routed as a
    # sibling object through the SAME backend.
    write_sidecar(
        file_storage,
        key,
        WorkspaceArtifactMetadata(
            source="upload",
            type="doc",
            producing_spec="14",
            conversation_id=conversation_id,
            created_at=utcnow(),
            original_name=_safe_filename(filename),
        ),
    )

    _log.info(
        "document uploaded persona={} conv={} ref={} strategy={} tokens={}",
        persona_id,
        conversation_id,
        doc_ref,
        ingest_result.strategy.value,
        ingest_result.token_count,
    )

    return ref


def list_for_conversation(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
) -> list[DocumentRef]:
    """List attached documents in workspace order.

    Returns an empty list if the conversation directory doesn't exist
    (no documents uploaded yet).
    """
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    refs: list[DocumentRef] = []
    for obj in sorted(file_storage.list(prefix), key=lambda o: o.key):
        if not obj.key.endswith(".meta.json"):
            continue
        try:
            ref = DocumentRef.model_validate_json(file_storage.get(obj.key).decode("utf-8"))
        except Exception:  # noqa: BLE001 — sidecar may be corrupt; skip
            _log.warning("skipping unreadable sidecar {}", obj.key)
            continue
        refs.append(ref)
    return refs


def build_document_context(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    user_message: str,
    document_store: DocumentStore | None,
    retrieval_top_k: int = 5,
) -> DocumentContext:
    """Build the per-turn :class:`persona_runtime.prompt.DocumentContext`.

    F3 follow-up — closes the third Spec 14 integration gap (after
    ``build_document_store`` wiring and the ``memory_chunks`` RLS aux
    policy). The chat path needs to thread attached documents into
    the prompt-builder; this helper is the boundary that reads from
    the workspace sidecars + queries the DocumentStore and produces
    the typed runtime shape.

    Args:
        sandbox_root: Workspace root.
        persona_id: Persona scope.
        conversation_id: Conversation scope (documents are
            conversation-scoped per Spec 14 §6).
        user_message: This turn's user message (drives RETRIEVAL ranking).
        document_store: The conversation-scoped store (returned from
            ``app.state.build_document_store``). ``None`` skips the
            RETRIEVAL path — whole-inject docs still inject their full
            text since they're sidecar-backed.
        retrieval_top_k: Per-doc cap on RETRIEVAL chunks. Defaults to 5;
            T22's D-14-X-prompt-bound-target asserts < 30 000 tokens
            even at high retrieval volume.

    Returns:
        A :class:`DocumentContext` populated with:
          - ``whole_inject_docs``: every doc with
            ``strategy == WHOLE_INJECT`` (small enough for full-text
            injection per D-14-1's 3000-token threshold);
          - ``retrieved_chunks``: per-doc top-K query results for docs
            with ``strategy == RETRIEVAL``;
          - ``attached_documents``: the synopsis row for every attached
            doc regardless of strategy (T16 structural defence).
        Empty ``DocumentContext`` when no docs are attached.
    """
    # Lazy import — runtime is api's downstream, but the runtime types are
    # safe to import at call time (api already depends on persona_runtime).
    from persona_runtime.prompt import (  # noqa: PLC0415
        DocumentContext,
        DocumentDescriptor,
        DocumentInjection,
    )

    refs = list_for_conversation(
        file_storage=file_storage,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
    )
    if not refs:
        return DocumentContext()

    whole_inject: list[DocumentInjection] = []
    retrieved: list[Any] = []
    descriptors: list[DocumentDescriptor] = []

    for ref in refs:
        descriptors.append(
            DocumentDescriptor(
                title=ref.title,
                format=ref.format,
                page_count=ref.page_count,
                sheet_names=ref.sheet_names,
                size_bytes=ref.size_bytes,
            )
        )
        if ref.strategy == IngestStrategy.WHOLE_INJECT:
            try:
                text = get_document_text(
                    file_storage=file_storage,
                    owner_id=owner_id,
                    persona_id=persona_id,
                    conversation_id=conversation_id,
                    doc_ref=ref.doc_ref,
                )
            except DocumentReadError as exc:
                # Loud, not silent: logged as an error, and the model is told the
                # document could not be read instead of it silently disappearing.
                _log.error(
                    "an attached document could not be read",
                    doc_ref=ref.doc_ref,
                    reason=exc.context.get("reason", "unknown"),
                )
                text = (
                    f"[This document could not be read "
                    f"({exc.context.get('reason', 'unknown')}), so its text is not "
                    f"included. Tell the user and ask them to upload it again.]"
                )
            if text:
                whole_inject.append(
                    DocumentInjection(
                        title=ref.title,
                        format=ref.format,
                        full_text=text,
                    )
                )
        elif ref.strategy == IngestStrategy.RETRIEVAL and document_store is not None:
            # Per-doc retrieval scoped by metadata.doc_ref so each doc's
            # chunks compete only within their own document (avoids one
            # noisy long doc swamping the top-K).
            try:
                chunks = document_store.query(
                    conversation_id,
                    user_message,
                    top_k=retrieval_top_k,
                    doc_ref=ref.doc_ref,
                )
            except Exception:  # noqa: BLE001 — RETRIEVAL is best-effort
                _log.warning(
                    "document retrieval failed for ref {} — skipping",
                    ref.doc_ref,
                )
                continue
            retrieved.extend(chunks)

    return DocumentContext(
        whole_inject_docs=tuple(whole_inject),
        retrieved_chunks=tuple(retrieved),
        attached_documents=tuple(descriptors),
        files_folder=staged_documents_folder(conversation_id),
    )


def get_document_text(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str,
) -> str:
    """Read the full text for a small whole-inject document.

    Used by T14's :class:`PromptBuilder` extension for the small-doc
    whole-injection section. Re-parses the workspace original — the
    parsers are idempotent and fast for the small-doc threshold.

    Args:
        sandbox_root: Workspace root.
        persona_id: Persona scope.
        conversation_id: Conversation scope.
        doc_ref: Document reference.

    Returns:
        The full extracted text.

    Raises:
        DocumentReadError: the original is missing, the storage read failed, or it
            no longer parses (Spec WIN T2: never an empty string that would look, to
            the model, like an empty document).
    """
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    for obj in file_storage.list(prefix):
        name = obj.key.rsplit("/", 1)[-1]
        if not _is_original_name(name, doc_ref):
            continue
        try:
            data = file_storage.get(obj.key)
        except OSError as exc:
            raise DocumentReadError(
                "the stored document could not be read",
                context={"reason": "storage_error", "doc_ref": doc_ref},
            ) from exc
        # parse_document needs a local path; stage the bytes in a node-local temp.
        with _staged_file(data, Path(name).suffix) as staged:
            try:
                return parse_document(staged).full_text
            except Exception as exc:
                raise DocumentReadError(
                    "the stored document no longer parses",
                    context={"reason": "unreadable", "doc_ref": doc_ref},
                ) from exc
    raise DocumentReadError(
        "the stored document is missing",
        context={"reason": "not_found", "doc_ref": doc_ref},
    )


@contextmanager
def _staged_file(data: bytes, suffix: str) -> Iterator[Path]:
    """Stage ``data`` in a node-local temp file that is CLOSED while the parsers read it.

    A ``NamedTemporaryFile`` held open is locked on Windows, so reopening it by name
    (which every parser does) fails there (Spec WIN T2). ``mkstemp`` creates the file
    owner-only, the bytes are written and the handle closed, and the file is always
    removed afterwards, on every platform.
    """
    handle, name = tempfile.mkstemp(suffix=suffix)
    path = Path(name)
    try:
        with os.fdopen(handle, "wb") as staged:
            staged.write(data)
        yield path
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            _log.warning("could not remove a staged document", exc_type=type(exc).__name__)


def _is_original_name(name: str, doc_ref: str) -> bool:
    """Whether object base-name ``name`` is the ORIGINAL uploaded file for ``doc_ref``.

    Matches the ``{doc_ref}.<ext>`` original while excluding BOTH co-located
    sidecars: the ``.meta.json`` DocumentRef sidecar AND the ``.f5.json`` artifact
    sidecar (Spec 35), and the rasterised ``{doc_ref}.page-NNNN.png`` pages. Without
    these exclusions the listing could pick the sidecar (it also starts with
    ``{doc_ref}.``) and parse JSON metadata as the document body."""
    return (
        name.startswith(f"{doc_ref}.")
        and not name.endswith(".meta.json")
        and not name.endswith(SIDECAR_SUFFIX)
        and ".page-" not in name
    )


def read_document_bytes(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str,
) -> bytes | None:
    """Read the raw, original bytes for an attached document.

    Returns the ORIGINAL uploaded file's bytes (not the parsed text), so the
    document-workspace cascade can stage the actual file into the sandbox input
    mount where ``code_execution`` / a sandbox ``file_read`` can read it. The
    original is found by ``doc_ref`` prefix under the conversation's documents
    directory (the upload extension is preserved; the ``.meta.json`` sidecar is
    skipped).

    Args:
        sandbox_root: Workspace root.
        persona_id: Persona scope.
        conversation_id: Conversation scope (documents are conversation-scoped).
        doc_ref: Document reference.

    Returns:
        The raw file bytes, or ``None`` when the document is missing/unreadable
        (the caller skips it — a partial staging beats a hard turn failure).
    """
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    for obj in file_storage.list(prefix):
        name = obj.key.rsplit("/", 1)[-1]
        if not _is_original_name(name, doc_ref):
            continue
        try:
            # LocalFileStorage reads via the O_NOFOLLOW opener (symlink-swap safe →
            # OSError → skip); S3 returns the object bytes.
            return file_storage.get(obj.key)
        except OSError:
            _log.warning("read_document_bytes failed for ref {}", doc_ref)
            return None
    return None


def remove_document(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str,
    document_store: DocumentStore,
    workspace_root: Path | None = None,
) -> None:
    """Remove a single document: workspace files, staged copy, DocumentStore chunks.

    Idempotent: removing a non-existent ref is a no-op.

    Args:
        sandbox_root: Workspace root.
        persona_id: Persona scope.
        conversation_id: Conversation scope.
        doc_ref: Document reference to remove.
        document_store: The conversation-scoped store — its chunks for
            this ``doc_ref`` are removed via the 4-component
            chunk-ID prefix-match (D-14-X-document-chunk-id).
        workspace_root: Where the file tools' copy was staged. ``None`` only where no
            file tools run (CLI, tests), so there is no copy.
    """
    _remove_staged_copies(
        file_storage=file_storage,
        workspace_root=workspace_root,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
        doc_ref=doc_ref,
    )
    # The chunks go before the files: if this fails, the file is still there to delete again.
    document_store.delete_document(conversation_id, doc_ref)
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    for obj in file_storage.list(prefix):
        name = obj.key.rsplit("/", 1)[-1]
        # Matches the original ``{doc_ref}.pdf``, both sidecars
        # (``.meta.json`` / ``.f5.json``), and the ``{doc_ref}.page-NNNN.png``
        # rasterised pages — all start with ``{doc_ref}.``.
        if name.startswith(f"{doc_ref}."):
            file_storage.delete(obj.key)


def remove_all_for_conversation(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    document_store: DocumentStore,
    workspace_root: Path | None = None,
) -> None:
    """Cascade-delete helper — removes every document for a conversation.

    **T19 reuses this helper** when a conversation is deleted (per
    D-14-X-cascade-coordination — co-landing with Spec 13's T12 in one
    DELETE-handler refactor). Removes the entire
    ``persona_{id}/conversations/{conv}/documents/`` sub-tree from the
    workspace AND wipes the :class:`DocumentStore` chunks for the
    conversation, and the copies staged for the file tools (``workspace_root``,
    as in :func:`remove_document`).

    Idempotent: removing an empty / non-existent set is a no-op.
    """
    _remove_staged_copies(
        file_storage=file_storage,
        workspace_root=workspace_root,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
    )
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    for obj in file_storage.list(prefix):
        file_storage.delete(obj.key)
    document_store.delete(conversation_id)


def staged_documents_folder(conversation_id: str) -> str:
    """The persona-relative folder one conversation's documents are staged in for the file tools.

    One folder per conversation, so two conversations with the same file name do not
    share a copy, and each copy can be removed with its own document.
    """
    return f"uploads/{require_path_segment(conversation_id, what='conversation id')}"


def staged_document_path(conversation_id: str, filename: str) -> str | None:
    """Where a document named ``filename`` is staged, or ``None`` if the name is no name.

    Staging (chat_service) and removal both ask here. The stored name is reduced to its
    last part again: a document recorded before uploads did that can still carry a path.
    """
    name = upload_name(filename)
    return None if name is None else f"{staged_documents_folder(conversation_id)}/{name}"


def staged_copies(
    *, file_storage: FileStorage, owner_id: str, persona_id: str, conversation_id: str
) -> dict[str, str]:
    """Where each attached document of a conversation is staged, and the ``doc_ref`` it is of.

    Of two documents with the same name the later one has the copy, as in staging. Empty for
    a ``conversation_id`` that cannot be one (it can come from a folder the persona made).
    """
    copies: dict[str, str] = {}
    try:
        for ref in list_for_conversation(
            file_storage=file_storage,
            owner_id=owner_id,
            persona_id=persona_id,
            conversation_id=conversation_id,
        ):
            path = staged_document_path(conversation_id, ref.filename)
            if path is not None:
                copies[path] = ref.doc_ref
    except SandboxViolationError:
        return {}
    return copies


def _remove_staged_copies(
    *,
    file_storage: FileStorage,
    workspace_root: Path | None,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str | None = None,
) -> None:
    """Delete the file tools' copies of a conversation's documents (or of ``doc_ref`` only).

    Only the exact paths staging writes are deleted, never the folder: the persona can
    keep its own files beside them. The copy an earlier version staged is deleted too
    (:func:`_older_copy`). Runs BEFORE the documents are removed, because their
    sidecars hold the names, so a failure here can be retried.

    Raises:
        OSError: a copy could not be removed.
    """
    if workspace_root is None:
        return
    root = persona_root(workspace_root, owner_id, persona_id)
    for ref in list_for_conversation(
        file_storage=file_storage,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
    ):
        path = staged_document_path(conversation_id, ref.filename)
        if path is None or (doc_ref is not None and ref.doc_ref != doc_ref):
            continue
        try:
            target = resolve_sandbox_path(root, path)
        except SandboxViolationError:
            continue  # a name the staging refused too, so there is no copy
        _delete_copy(target, root=root)
        older = _older_copy(
            root,
            ref.filename,
            read_document_bytes(
                file_storage=file_storage,
                owner_id=owner_id,
                persona_id=persona_id,
                conversation_id=conversation_id,
                doc_ref=ref.doc_ref,
            ),
        )
        if older is not None:
            _delete_copy(older, root=root)


def _older_copy(root: Path, filename: str, original: bytes | None) -> Path | None:
    """The copy of a document at ``uploads/<name>``, where earlier versions staged it.

    All conversations shared that folder, and the person's and the persona's files are in it
    too. So only a file with exactly the document's bytes is the copy, and only without an
    ``.f5.json`` sidecar: staging wrote none, and a file listed as somebody's own has one.
    """
    name = upload_name(filename)
    if name is None or original is None:
        return None
    try:
        target = resolve_sandbox_path(root, f"uploads/{name}")
        sidecar = resolve_sandbox_path(root, f"uploads/{name}{SIDECAR_SUFFIX}")
    except SandboxViolationError:
        return None
    if sidecar.exists() or not is_regular_file_nofollow(target, root=root):
        return None
    return target if read_nofollow_bytes(target, root=root) == original else None


def _delete_copy(target: Path, *, root: Path) -> None:
    """Delete one copy, or raise ``OSError`` if the file is still there.

    On Windows a file that is open in another program is not deleted, and that is reported
    by the return value only.
    """
    if delete_regular_file_nofollow(target, root=root):
        return
    if target.is_file() and not target.is_symlink():
        raise PermissionError("the file tools' copy could not be removed")


#: T21 — DPI for PDF page rasterisation (R-14-2 lean: 150 — sweet spot for
#: Anthropic + GPT-4o-class vision per the research; Spec 13's downscale
#: D-13-1 reduces effective post-downscale resolution to ~1568 px long edge).
#: Overridable via ``PERSONA_DOC_PDF_RASTER_DPI`` (R-14-2 + D-14-2 sub).
DEFAULT_RASTER_DPI: int = 150

#: Env var for operators tuning the rasterisation DPI (operates at the
#: rasterisation stage, NOT after Spec 13's downscale — see D-14-2 sub).
RASTER_DPI_ENV_VAR: str = "PERSONA_DOC_PDF_RASTER_DPI"

#: The most pages of a scanned PDF that are rendered; a longer one is refused before its
#: first page. An ordinary scan (a contract, a report, a slide deck) is well under it.
MAX_SCANNED_PAGES: int = 100

#: The most pixels one rendered page may have, and the most along one side. The file states
#: its own page size, so the size is not trusted: A4 at 300 DPI, the highest setting, is 8.7
#: million pixels and is rendered in full, and a larger page is rendered at a lower scale.
MAX_PAGE_PIXELS: int = 10_000_000
MAX_PAGE_SIDE_PX: int = 10_000

#: PDFium is not thread safe, and uploads run in worker threads: one document at a time.
_PDFIUM_LOCK = threading.Lock()


def _resolve_raster_dpi() -> int:
    """Resolve the rasterisation DPI from env override (range 100–300)."""
    raw = os.environ.get(RASTER_DPI_ENV_VAR)
    if not raw:
        return DEFAULT_RASTER_DPI
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_RASTER_DPI
    if parsed < 100 or parsed > 300:
        return DEFAULT_RASTER_DPI
    return parsed


def _page_scale(width: float, height: float, dpi: int) -> float:
    """The scale a page of ``width`` by ``height`` points is rendered at.

    ``dpi`` unless that would pass :data:`MAX_PAGE_PIXELS` or :data:`MAX_PAGE_SIDE_PX`.
    """
    width, height = max(width, 1.0), max(height, 1.0)
    return min(
        dpi / 72.0,
        math.sqrt(MAX_PAGE_PIXELS / (width * height)),
        MAX_PAGE_SIDE_PX / max(width, height),
    )


def _rasterise_and_persist_pages(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str,
    pdf_path: Path,
) -> tuple[ImageContent, ...]:
    """T21 — rasterise PDF pages to PNG and persist under the workspace.

    Uses ``pypdfium2`` (BSD-3 / Apache-2.0, license-stack-clean per
    D-14-X-pdf-library-license) for rendering. Each page lands at
    ``{sandbox_root}/persona_{id}/conversations/{conv}/documents/
    {doc_ref}.page-{N:04d}.png``. Returns a tuple of
    :class:`~persona.schema.content.ImageContent` (workspace-path
    references; Spec 13 D-13-X-now option (c) shape — no inlined bytes).

    The conversation message that references this document carries these
    ``ImageContent`` instances so the Spec 13 T09 router pre-filter
    routes the turn to a vision-capable tier (D-13-X-pdf-contract).

    Raises:
        DocumentTooLongError: More than :data:`MAX_SCANNED_PAGES` pages, before any is
            rendered or stored.
    """
    import pypdfium2  # noqa: PLC0415 — lazy import (optional pypdfium2 dep)

    dpi = _resolve_raster_dpi()

    base_relative = conversation_documents_prefix(owner_id, persona_id, conversation_id)

    images: list[ImageContent] = []
    with _PDFIUM_LOCK:
        pdf = pypdfium2.PdfDocument(str(pdf_path))
        try:
            page_count = len(pdf)
            if page_count > MAX_SCANNED_PAGES:
                raise DocumentTooLongError(
                    f"This scanned PDF has {page_count} pages. A scanned PDF can have at most "
                    f"{MAX_SCANNED_PAGES}. Split it into smaller files and upload each one.",
                    context={"pages": str(page_count), "max_pages": str(MAX_SCANNED_PAGES)},
                )
            for page_index in range(page_count):
                page = pdf[page_index]
                try:
                    width, height = page.get_size()
                    pil_image = page.render(scale=_page_scale(width, height, dpi)).to_pil()
                    buf = io.BytesIO()
                    pil_image.save(buf, format="PNG")
                    png_bytes = buf.getvalue()
                finally:
                    page.close()

                page_key = f"{base_relative}/{doc_ref}.page-{page_index + 1:04d}.png"
                # R5-D-4: persist the page PNG through the backend (local byte-identical
                # / S3 object) instead of an inline O_NOFOLLOW write.
                file_storage.put(page_key, png_bytes, content_type="image/png")

                images.append(
                    ImageContent(
                        workspace_path=page_key,
                        media_type="image/png",
                    )
                )
        finally:
            pdf.close()

    return tuple(images)


# ----- helpers (private) -----------------------------------------------------


def conversation_documents_prefix(owner_id: str, persona_id: str, conversation_id: str) -> str:
    """The FileStorage key prefix for a conversation's documents (R5-D-4).

    Owner-scoped layout (matches image_service + the F5 artifacts walk:
    ``<owner_id>/<persona_id>/...``). This is the ``list`` prefix + the stem every
    document/sidecar/page key is built under. Backend-agnostic (the local backend
    still resolves it under the workspace root via ``resolve_sandbox_path``).

    Built through :func:`persona_api.workspace_paths.persona_key`, with the conversation id
    held to one name: the routes look the conversation up before any of this, but a key
    is only as safe as the door that builds it.

    Raises:
        SandboxViolationError: an owner, persona or conversation id that is not one name.
    """
    conversation = require_path_segment(conversation_id, what="conversation id")
    return persona_key(owner_id, persona_id, f"conversations/{conversation}/{DOCUMENT_DIR_NAME}")


def _make_doc_ref(filename: str) -> str:
    """Derive a stable, URL-safe doc_ref from the filename.

    Strategy: take the stem (no extension), strip unsafe chars, append a
    short uuid suffix for uniqueness within the conversation. The result
    is delimiter-free (no ``::``) per
    :func:`persona.schema.documents.make_document_chunk_id` validation.
    """
    stem = Path(filename).stem
    safe = _DOC_REF_SAFE_RE.sub("-", stem).strip("-") or "doc"
    suffix = uuid.uuid4().hex[:8]
    return f"{safe}-{suffix}"


def upload_name(filename: str) -> str | None:
    """The name an uploaded file is recorded and staged under, or ``None`` if it has none.

    Only the last part of what the client sent is kept, with either slash as a separator, so
    ``../../conversations/c2/documents/x.md`` is ``x.md``: the name is staged at
    ``uploads/<conversation>/<name>`` (:func:`staged_document_path`), where a path would land
    somewhere else inside the persona's folder. Control characters are stripped, and a name
    longer than 120 characters is shortened in its stem, so it keeps its extension (the
    format check reads it). Empty, ``.`` and ``..`` are not names.
    """
    last = filename.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _strip_control(last)
    if cleaned in ("", ".", ".."):
        return None
    if len(cleaned) <= _MAX_NAME_LENGTH:
        return cleaned
    extension = PurePosixPath(cleaned).suffix
    if not extension or len(extension) >= _MAX_NAME_LENGTH // 2:
        return cleaned[:_MAX_NAME_LENGTH]
    return cleaned[: _MAX_NAME_LENGTH - len(extension)] + extension


#: The longest name an upload is recorded under (also the audit-log preview length).
_MAX_NAME_LENGTH = 120


def _strip_control(text: str) -> str:
    """``text`` without control characters (a tab is kept)."""
    return "".join(c for c in text if c == "\t" or ord(c) >= 32)


def _safe_filename(filename: str) -> str:
    """Strip control chars + truncate filenames for audit-log + ref safety."""
    return _strip_control(filename)[:_MAX_NAME_LENGTH]


def _format_for_extension(extension: str) -> str:
    """Map a file extension to the format string used in :class:`DocumentRef`."""
    code_extensions = {
        ".py",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".rs",
        ".go",
        ".java",
        ".kt",
        ".swift",
        ".rb",
        ".php",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".scala",
        ".sh",
        ".bash",
        ".zsh",
        ".sql",
        ".html",
        ".css",
        ".scss",
        ".yaml",
        ".yml",
        ".toml",
        ".json",
        ".xml",
    }
    if extension == ".pdf":
        return "pdf"
    if extension == ".docx":
        return "docx"
    if extension == ".xlsx":
        return "xlsx"
    if extension == ".csv":
        return "csv"
    if extension == ".md":
        return "md"
    if extension == ".txt":
        return "txt"
    if extension in code_extensions:
        return "code"
    return "unknown"
