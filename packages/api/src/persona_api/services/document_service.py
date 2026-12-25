"""Document upload + lifecycle service (spec 14 T13).

Composes the per-format parsers (T11 dispatcher) + the size-aware ingest
strategy (T12) + the conversation-scoped :class:`DocumentStore` (T03) +
the persona workspace (Spec 03 sandbox-path resolver) into a clean
upload-on-the-API-boundary contract.

**Workspace layout** (v0.1 — workspace-only, no DB migration):

::

    {sandbox_root}/{owner_id}/{persona_id}/conversations/{conversation_id}/documents/
        {doc_ref}.{ext}           original bytes
        {doc_ref}.{ext}.meta.json DocumentRef sidecar (strategy, token_count,
                                  format, title, page_count, sheet_names, ...)
        {doc_ref}.{ext}.text.json the extracted text, as the parse worker returned it
                                  at upload (D-FV0-31): every document with text
        {doc_ref}.{ext}.index.json a retrieval document's index progress, written by the
                                  background index job (D-FV0-31): state, chunks
                                  stored, and where the job resumes
        {doc_ref}.{ext}.text.f5.json, {doc_ref}.page-NNNN.png
                                  what earlier versions stored: a small document's text,
                                  and pictures of a scan's pages. Read, and removed.

Every file of a document is found by its exact name, built from the document's
``.meta.json`` (``workspace_path``) or matched by an exact pattern, never by a
``{doc_ref}.`` prefix: another upload's name can start with that prefix (third
security review, finding 8). New doc refs contain no dot.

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

**Scanned PDFs** are refused: there is no text in them, and nothing of them is
stored. A PDF where only some pages are scans is stored like any other, and
``pages_without_text`` names those pages, to the person and to the persona. An
earlier version stored a scan with a picture of each page beside it
(``{doc_ref}.page-NNNN.png``): it is still listed, and removed with its pictures.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import tempfile
import unicodedata
import uuid
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from persona.documents.chunker import iter_document_chunks
from persona.documents.ingest import MAX_DOCUMENT_CHUNKS, IngestStrategy, decide_strategy
from persona.documents.parsers import (
    FLAG_PARTIAL_EXTRACTION,
    FLAG_ROW_CAP_TRUNCATED,
    SUPPORTED_EXTENSIONS,
)
from persona.errors import PersonaError, SandboxViolationError
from persona.logging import get_logger
from persona.schema.documents import DocumentSection
from persona.tools._sandbox import (
    delete_regular_file_nofollow,
    is_regular_file_nofollow,
    read_nofollow_bytes,
    require_path_segment,
    resolve_sandbox_path,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from persona_api.errors import DocumentReadError
from persona_api.services.artifact_metadata import (
    DOCUMENT_INDEX_SIDECAR_SUFFIX,
    DOCUMENT_TEXT_SIDECAR_SUFFIX,
    SIDECAR_SUFFIX,
    SPEC_14_SIDECAR_SUFFIX,
    WorkspaceArtifactMetadata,
    utcnow,
)
from persona_api.services.artifact_storage import write_sidecar
from persona_api.services.image_service import MAX_UPLOAD_BYTES
from persona_api.workspace_paths import persona_key, persona_prefix, persona_root

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from persona.documents.parsers import ParseResult
    from persona.stores.document_store import DocumentStore
    from persona_runtime.prompt import DocumentContext
    from sqlalchemy import Engine

    from persona_api.services.document_index import DocumentIndexScheduler
    from persona_api.services.document_parsing import DocumentParser
    from persona_api.services.file_registry import FileRegistrar
    from persona_api.storage import FileStorage

__all__ = [
    "DOCUMENT_DIR_NAME",
    "MAX_DOCUMENT_BYTES",
    "DocumentRef",
    "DocumentTooLargeError",
    "validate_upload",
    "build_document_context",
    "conversation_documents_prefix",
    "get_document_text",
    "is_staged_copy",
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

#: The largest document an upload may carry (D-FV0-08). The same ceiling an uploaded image
#: and a task attachment get, and the one the web composer already enforces before sending
#: (``packages/web/src/lib/api/limits.ts``). One cap, one number to change.
MAX_DOCUMENT_BYTES: int = MAX_UPLOAD_BYTES


class DocumentTooLargeError(PersonaError):
    """An uploaded document is larger than :data:`MAX_DOCUMENT_BYTES`.

    Raised before anything is parsed or stored. ``context`` carries ``size_bytes`` and
    ``max_bytes`` (decimal strings).
    """


#: What a turn's document context says, in the document's place, when its text could
#: not be read this turn.
UNREADABLE_DOCUMENT_SENTENCE: str = (
    "The attached document {title} could not be read this turn, so its text is not included here."
)

#: Where the version before the background index kept the text of a small document (R9-401),
#: as ``{"text": ...}``. Still read, and removed with its document.
_FORMER_TEXT_SUFFIX: str = f".text{SIDECAR_SUFFIX}"

#: Version of the extracted-text sidecar's JSON shape. Version 2 keeps the parser's
#: sections (text plus page, section and sheet), which the index needs; version 1 kept
#: only the joined text and is still read.
_TEXT_SIDECAR_VERSION: int = 2


#: Characters a filename-derived doc_ref slug may keep: no ``::`` delimiter
#: (make_document_chunk_id) and, since the third security review (finding 8), no dot,
#: so no doc ref followed by a dot is the start of another's name.
_DOC_REF_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")

#: The longest doc ref :func:`is_doc_ref_shape` accepts. No stored document has a longer
#: one: an object key is at most 1,024 bytes and a local file name at most 255, and a
#: document's names are its ref plus an extension. Uploads make ``{slug}-{8 hex}`` from
#: the file name's stem, generated files ``{slug of at most 60}-{8 hex}``.
MAX_DOC_REF_CHARS: int = 1_024

_DOC_REF_SLUG_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
_DOC_REF_HEX_CHARS = frozenset("0123456789abcdef")


def is_doc_ref_shape(doc_ref: str) -> bool:
    """Whether ``doc_ref`` has the shape of every doc ref ever made: a slug, ``-``, 8 hex.

    The slug is any run of ASCII letters, digits, ``.``, ``_`` and ``-``. Exactly the
    language of ``[A-Za-z0-9._-]*-[0-9a-f]{8}`` (fullmatch), up to
    :data:`MAX_DOC_REF_CHARS`, but checked in one linear pass: that regular expression
    backtracks polynomially on a run of dashes, because its starred class also holds the
    ``-`` that follows it (CodeQL, polynomial regular expression on uncontrolled data).
    """
    if not 9 <= len(doc_ref) <= MAX_DOC_REF_CHARS or doc_ref[-9] != "-":
        return False
    return _DOC_REF_HEX_CHARS.issuperset(doc_ref[-8:]) and _DOC_REF_SLUG_CHARS.issuperset(
        doc_ref[:-9]
    )


#: A document's original is ``{doc_ref}`` plus one extension of letters and digits.
_EXTENSION_PATTERN = r"\.[A-Za-z0-9]+"

#: How far a document's index has got. ``not_needed`` for a document that is not
#: searched by chunks (whole-inject, scanned); ``pending`` and ``indexing`` while its
#: chunks are being written; ``ready`` when all are; ``partial`` when the document was
#: longer than the per-document chunk limit; ``failed`` when indexing gave up.
IndexState = Literal["not_needed", "pending", "indexing", "ready", "partial", "failed"]


class DocumentRef(BaseModel):
    """Reference to an attached document — the API-boundary type.

    Persisted alongside the original file as a ``{doc_ref}.meta.json``
    sidecar in the workspace. Returned by :func:`upload`,
    :func:`list_for_conversation`, and (via JSON) the API GET endpoint
    (T18). Carries the metadata T14/T15/T16 need to render the prompt
    sections + the synopsis.
    """

    # ``ignore``: a stored sidecar can have a field that is gone (``images``), or, after a
    # rollback, one that this version does not know.
    model_config = ConfigDict(frozen=True, extra="ignore")

    doc_ref: str
    """Stable identifier within the conversation; URL-safe, no ``::``."""

    filename: str
    """The uploaded filename (control-char-stripped for safety)."""

    title: str
    """Display title — defaults to the filename; future v0.2 may allow
    a user-supplied override. Always clean (:func:`clean_document_title`), on store and
    on read: it is written into the prompt."""

    @field_validator("title")
    @classmethod
    def _title_is_clean(cls, value: str) -> str:
        return clean_document_title(value)

    format: str
    """One of ``"pdf"`` / ``"docx"`` / ``"xlsx"`` / ``"csv"`` /
    ``"txt"`` / ``"md"`` / ``"code"``."""

    workspace_path: str
    """Path under ``sandbox_root`` (e.g.
    ``<owner>/persona_X/conversations/conv_Y/documents/doc.pdf``)."""

    strategy: IngestStrategy
    """The ingestion path taken. ``WHOLE_INJECT`` means T14 reads the
    full text; ``RETRIEVAL`` means T15 queries the
    :class:`DocumentStore`; ``VISION_HANDOFF`` is a scan that an earlier
    version stored, of which there is no text."""

    token_count: int = Field(ge=0)
    """cl100k_base estimate of the full document text."""

    page_count: int | None = None
    """For PDF/docx — total pages."""

    pages_without_text: str | None = None
    """For PDF: the pages with little or no text, scans and pictures, as
    ``2, 5-7``. What is on them is not known."""

    sheet_names: tuple[str, ...] | None = None
    """For xlsx — sheet names in workbook order."""

    size_bytes: int | None = None
    """Original file size."""

    text_stored: bool = False
    """``True`` when the upload stored the extracted text beside the document (a
    ``.text.json`` sidecar, D-FV0-31). Every upload with text stores it. A turn reads
    that text; if it is missing, the document is unreadable this turn, never re-parsed.
    ``False`` for a document stored before the sidecar existed: only those are
    re-parsed, and the first re-parse that succeeds stores the text, so it happens once
    (third security review, finding 12)."""

    text_partial: bool = False
    """``True`` when the parse kept only part of the document's text: a spreadsheet passed
    its row cap, or a part could not be read (third security review, finding 3). The turn
    says so, and so does the web chip."""

    index_state: IndexState
    """How far the document's chunk index has got (:data:`IndexState`). A ``.meta.json``
    written before this field existed reads ``ready`` for a retrieval document (it was
    indexed during its upload) and ``not_needed`` for any other."""

    chunks_indexed: int | None = Field(default=None, ge=0)
    """How many chunks of the document are in the store. ``None`` when not recorded
    (a document stored before this field existed)."""

    file_id: str | None = None
    """The document's file (Spec FV0 T11), written by an edit. ``None`` until the
    document is first edited."""

    file_version: int | None = Field(default=None, ge=1)
    """The file version this document's working copy, text and index are (Spec FV0 T11).
    ``None`` until the document is first edited (it is then at version 1). Once set, the
    index tags each chunk with it and retrieval reads only chunks of this version."""

    chunks_total: int | None = Field(default=None, ge=0)
    """How many chunks an edited retrieval document's new text makes, at most the
    document cap (Spec FV0 T11), for the turn's "N of M parts" while it is re-indexed.
    ``None`` before any edit."""

    @model_validator(mode="before")
    @classmethod
    def _index_state_of_an_older_document(cls, data: Any) -> Any:  # noqa: ANN401
        """An older ``.meta.json`` has no index state; derive the one it really has.

        An uploaded retrieval document was indexed during its upload: ``ready``. A file
        ``file_extract`` generated was never indexed at all, though it is a retrieval
        document: ``pending``, so the index job picks it up. Such a file is named after
        its own doc ref (``filename`` is the stored name), which an upload's never is: an
        upload keeps its own name and gets a doc ref with a random ending.
        """
        if isinstance(data, dict) and "index_state" not in data:
            retrieval = data.get("strategy") in (IngestStrategy.RETRIEVAL, "retrieval")
            stored_name = str(data.get("workspace_path", "")).rsplit("/", 1)[-1]
            generated = retrieval and data.get("filename") == stored_name
            state = "pending" if generated else "ready" if retrieval else "not_needed"
            data = {**data, "index_state": state}
        return data

    def to_sidecar(self) -> bytes:
        """This reference as its ``.meta.json`` holds it.

        A field without a value is left out: an api of an earlier version does not list a
        document with a field it does not know, and it can run again after a rollback.
        """
        return self.model_dump_json(exclude_none=True).encode("utf-8")


#: Parse flags that mean only part of the document's text was kept.
_PARTIAL_FLAGS = frozenset({FLAG_PARTIAL_EXTRACTION, FLAG_ROW_CAP_TRUNCATED})


def _parts(count: int) -> str:
    return "1 part" if count == 1 else f"{count} parts"


#: The longest a document title may be, in characters.
MAX_DOCUMENT_TITLE_CHARS: int = 120

#: Characters a title never keeps (fourth security review finding 6): controls (with
#: U+0085, the C1 next-line), format characters, and the line and paragraph separators;
#: and (fifth review) lone surrogates, private-use and unassigned code points, which a
#: title has no use for and a lone surrogate cannot even be encoded.
#: A title is written into the turn's synopsis and notes, so a name holding a line break
#: could otherwise start a line of its own there.
_TITLE_DROPPED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def clean_document_title(name: str) -> str:
    """``name`` as a document title: one line, no control or format characters, capped.

    Every dropped character becomes a space, runs of whitespace become one space, and the
    result is cut to :data:`MAX_DOCUMENT_TITLE_CHARS`. An empty result is ``document``.
    """
    kept = "".join(" " if unicodedata.category(c) in _TITLE_DROPPED_CATEGORIES else c for c in name)
    collapsed = " ".join(kept.split())
    return collapsed[:MAX_DOCUMENT_TITLE_CHARS].rstrip() or "document"


def quoted_title(title: str) -> str:
    """A title as a turn quotes it: clean, in double quotes, inner quotes escaped."""
    return json.dumps(clean_document_title(title), ensure_ascii=False)


def document_note(ref: DocumentRef) -> str | None:
    """What a turn must say about how much of ``ref`` the model can use, or ``None``.

    One short sentence per condition (D-FV0-31, third security review findings 3 and 4):
    the index state of a retrieval document, then a cut text. A scanned document has no
    text, so its one sentence says that and nothing else. A whole document that is ready
    gets none. The title is quoted (fourth security review finding 6).
    """
    title = quoted_title(ref.title)
    if ref.strategy == IngestStrategy.VISION_HANDOFF:
        return f"{title} is a scanned document whose pages are images you cannot see here."
    sentences: list[str] = []
    if ref.strategy == IngestStrategy.RETRIEVAL:
        done = ref.chunks_indexed or 0
        edited = ref.file_version is not None and ref.chunks_total is not None
        if edited and ref.index_state in ("pending", "indexing"):
            sentences.append(
                f"{title} was edited; its new text is being indexed "
                f"({done} of {_parts(ref.chunks_total or 0)} searchable)."
            )
        elif ref.index_state == "pending" or (ref.index_state == "indexing" and done == 0):
            sentences.append(
                f"{title} is still waiting to be indexed, so none of its text can be searched yet."
            )
        elif ref.index_state == "indexing":
            sentences.append(
                f"{title} is still being indexed, so only its first {_parts(done)} can be "
                "searched this turn."
            )
        elif ref.index_state == "partial":
            verb = "was" if done == 1 else "were"
            sentences.append(
                f"Only the first {_parts(done)} of {title} {verb} indexed, because it is "
                "longer than a document may be."
            )
        elif ref.index_state == "failed":
            sentences.append(f"{title} could not be indexed, so its text cannot be searched.")
    if ref.text_partial:
        sentences.append(
            f"Only part of {title} could be read, so the rest of its text is not available."
        )
    return " ".join(sentences) or None


def validate_upload(*, file_bytes: bytes, filename: str) -> str:
    """Refuse an upload before anything parses it; return its lower-cased extension.

    Raises:
        DocumentTooLargeError: ``file_bytes`` is larger than :data:`MAX_DOCUMENT_BYTES`.
        UnsupportedFormatError: Extension not in
            :data:`persona.documents.parsers.SUPPORTED_EXTENSIONS`.
    """
    if len(file_bytes) > MAX_DOCUMENT_BYTES:
        raise DocumentTooLargeError(
            "document exceeds the upload size limit",
            context={
                "size_bytes": str(len(file_bytes)),
                "max_bytes": str(MAX_DOCUMENT_BYTES),
            },
        )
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
    return extension


def upload(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    file_bytes: bytes,
    filename: str,
    parse_result: ParseResult,
    admit_retrieval: Callable[[], None] | None = None,
    registrar: FileRegistrar | None = None,
) -> DocumentRef:
    """Store an upload that has already been parsed. Returns the reference.

    The parse itself happened elsewhere, through the :class:`DocumentParser` port, so this
    function never reads the untrusted bytes as a document. It decides how the text is
    used and persists the original, the extracted text and the sidecars, all through the
    storage backend, and only after the parse succeeded. A retrieval document is NOT
    indexed here: it is stored ``pending`` and the caller schedules the background index job
    (D-FV0-31, third security review: embedding inside the request had no bound).

    Args:
        file_storage: The storage backend.
        owner_id: The authenticated owner.
        persona_id: The persona the document is uploaded to.
        conversation_id: The conversation scope for the document attachment.
        file_bytes: The raw uploaded bytes (persisted as the original).
        filename: The uploaded filename (no path components).
        parse_result: What the parse of these bytes returned.
        admit_retrieval: Called before anything is stored when the document will be
            indexed (retrieval); it raises to refuse the upload (the owner's index
            backlog is full, fourth review finding 1).
        registrar: Records the upload as a file (Spec FV0 T9a, D-FV0-02): version 1 at
            ``files/<hash>/<name>``, ``origin='uploaded'``, linked by ``document_ref``.
            The document directory stays the head's working copy. Done after the
            original and its text are stored and before the ``.meta.json`` that lists
            the document, so a listed document always has its file.

    Returns:
        :class:`DocumentRef` with the strategy and metadata.

    Raises:
        DocumentTooLargeError, UnsupportedFormatError: As :func:`validate_upload`.
        DocumentTooLongError: The document holds more than is read of one document.
            Nothing of it is stored.

    When it cannot be stored, the part that was stored is removed and the error is raised.
    """
    extension = validate_upload(file_bytes=file_bytes, filename=filename)
    filename = upload_name(filename) or filename  # validated: it has a name

    doc_ref = _make_doc_ref(filename)
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    key = f"{prefix}/{doc_ref}{extension}"
    document_format = _format_for_extension(extension)
    title = clean_document_title(filename)
    ingest_result = decide_strategy(parse_result, doc_ref=doc_ref)
    if ingest_result.strategy == IngestStrategy.RETRIEVAL and admit_retrieval is not None:
        admit_retrieval()

    if ingest_result.strategy == IngestStrategy.RETRIEVAL:
        index_state: IndexState = "pending"
        chunks_indexed: int | None = 0
    else:
        index_state, chunks_indexed = "not_needed", None
    ref = DocumentRef(
        doc_ref=doc_ref,
        filename=_safe_filename(filename),
        title=title,
        format=document_format,
        workspace_path=key,
        strategy=ingest_result.strategy,
        token_count=ingest_result.token_count,
        page_count=parse_result.page_count,
        pages_without_text=parse_result.pages_without_text,
        sheet_names=parse_result.sheet_names,
        size_bytes=parse_result.size_bytes,
        text_stored=True,
        text_partial=bool(_PARTIAL_FLAGS.intersection(parse_result.flags)),
        index_state=index_state,
        chunks_indexed=chunks_indexed,
    )

    try:
        # R5-D-4: durable writes through the backend (local byte-identical / S3 object),
        # AFTER a successful parse so a bad upload never persists.
        file_storage.put(key, file_bytes)
        # D-FV0-31: keep the text the worker extracted, so every later turn (and the
        # index) reads it instead of parsing the untrusted original again. Written
        # before the ``.meta.json`` that lists the document, so a listed document has
        # its text.
        _store_text(file_storage, key, parse_result.sections)
        if registrar is not None:
            registrar.register_new(
                file_bytes,
                name=_safe_filename(filename),
                origin="uploaded",
                source="user",
                actor=owner_id,
                conversation_id=conversation_id,
                document_ref=doc_ref,
            )
        # The ``.meta.json`` DocumentRef sidecar: a SIBLING object (list works on S3).
        file_storage.put(f"{key}{SPEC_14_SIDECAR_SUFFIX}", ref.to_sidecar())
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
    except Exception:
        # Part of it can be stored by now, and no list shows it.
        try:
            if registrar is not None:
                registrar.forget_document(conversation_id, doc_ref)
            _delete_meta_first(file_storage, _document_keys(file_storage, prefix, doc_ref))
        except Exception:  # noqa: BLE001 - the first error is the one to raise
            _log.exception("a document that was not stored left something behind", ref=doc_ref)
        raise

    _log.info(
        "document uploaded persona={} conv={} ref={} strategy={} tokens={}",
        persona_id,
        conversation_id,
        doc_ref,
        ingest_result.strategy.value,
        ingest_result.token_count,
    )

    return ref


def rewrite_after_edit(  # noqa: PLR0913 - the document, and the version that replaces it
    *,
    file_storage: FileStorage,
    document_store: DocumentStore | None,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str,
    file_id: str,
    file_version: int,
    file_bytes: bytes,
    media_type: str,
    parse_result: ParseResult | None,
) -> tuple[DocumentRef, list[str]] | None:
    """Make an edited document's directory its new head's (Spec FV0 T11, re-plan 2(a), 2(c)).

    In this order, all through the storage backend: the working copy; the extracted text
    the worker re-extracted (``.text.json``); what an earlier version stored of the old
    text and pages, removed (U4: an edit makes them stale); the index, restarted (the older
    versions' chunks deleted, and the progress ``pending`` for this version, or removed when
    the document is now whole); then the ``.meta.json``, with ``file_id``, ``file_version``, the
    strategy decided again from the new text, and the parts the new text makes. The
    caller holds the document's index fence and checks after this that the file still
    exists (the resurrection guard).

    Returns the new reference and the keys written, or ``None`` when the document is
    gone (nothing is written then).
    """
    ref = find_document(
        file_storage=file_storage,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
        doc_ref=doc_ref,
    )
    key = (
        document_original_key(
            ref, owner_id=owner_id, persona_id=persona_id, conversation_id=conversation_id
        )
        if ref is not None
        else None
    )
    if ref is None or key is None:
        return None
    written = [key]
    file_storage.put(key, file_bytes, content_type=media_type)
    update: dict[str, Any] = {
        "file_id": file_id,
        "file_version": file_version,
        "size_bytes": len(file_bytes),
    }
    if parse_result is None:
        # No text came back: none is kept, so no turn reads the old version's; a turn
        # then re-parses the original once (``text_stored`` false), as for an older file.
        update["text_stored"] = False
    else:
        ingest = decide_strategy(parse_result, doc_ref=doc_ref)
        retrieval = ingest.strategy == IngestStrategy.RETRIEVAL
        update |= {
            "strategy": ingest.strategy,
            "token_count": ingest.token_count,
            "page_count": parse_result.page_count,
            "pages_without_text": parse_result.pages_without_text,
            "sheet_names": parse_result.sheet_names,
            "text_stored": True,
            "text_partial": bool(_PARTIAL_FLAGS.intersection(parse_result.flags)),
            "index_state": "pending" if retrieval else "not_needed",
            "chunks_indexed": 0 if retrieval else None,
            "chunks_total": _chunks_total(parse_result.sections, ref) if retrieval else None,
        }
    new = DocumentRef.model_validate({**ref.model_dump(), **update})
    text_key = f"{key}{DOCUMENT_TEXT_SIDECAR_SUFFIX}"
    if new.text_stored and parse_result is not None:
        _store_text(file_storage, key, parse_result.sections)
        written.append(text_key)
    else:
        file_storage.delete(text_key)
    file_storage.delete(f"{key}{_FORMER_TEXT_SUFFIX}")
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    page = re.compile(re.escape(doc_ref) + r"\.page-\d{4}\.png")
    for obj in list(file_storage.list(prefix)):
        if page.fullmatch(obj.key[len(prefix) + 1 :]):
            file_storage.delete(obj.key)
    if document_store is not None:
        document_store.delete_document(conversation_id, doc_ref)
    progress_key = f"{key}{DOCUMENT_INDEX_SIDECAR_SUFFIX}"
    if new.strategy == IngestStrategy.RETRIEVAL:
        write_index_progress(
            file_storage,
            key,
            IndexProgress(state="pending", chunks_indexed=0, file_version=file_version),
        )
        written.append(progress_key)
    else:
        file_storage.delete(progress_key)
    meta_key = f"{key}{SPEC_14_SIDECAR_SUFFIX}"
    file_storage.put(meta_key, new.to_sidecar())
    written.append(meta_key)
    return new, written


def _chunks_total(sections: Sequence[DocumentSection], ref: DocumentRef) -> int:
    """How many chunks ``sections`` make, counted without embedding, up to the cap."""
    total = 0
    for _ in iter_document_chunks(
        sections,
        conversation_id="count",
        doc_ref=ref.doc_ref,
        document_format=ref.format,
        title=ref.title,
    ):
        total += 1
        if total >= MAX_DOCUMENT_CHUNKS:
            break
    return total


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
    objects = sorted(file_storage.list(prefix), key=lambda o: o.key)
    keys = {obj.key for obj in objects}
    for obj in objects:
        if not obj.key.endswith(SPEC_14_SIDECAR_SUFFIX):
            continue
        try:
            ref = DocumentRef.model_validate_json(file_storage.get(obj.key).decode("utf-8"))
        except Exception:  # noqa: BLE001 - sidecar may be corrupt; skip
            _log.warning("skipping unreadable sidecar {}", obj.key)
            continue
        original = obj.key[: -len(SPEC_14_SIDECAR_SUFFIX)]
        if f"{original}{DOCUMENT_INDEX_SIDECAR_SUFFIX}" in keys:
            progress = read_index_progress(file_storage, original)
            # A superseded slice's progress (another file version's, Spec FV0 T11)
            # says nothing about this version's index.
            if progress is not None and progress.file_version == ref.file_version:
                ref = ref.model_copy(
                    update={
                        "index_state": progress.state,
                        "chunks_indexed": progress.chunks_indexed,
                    }
                )
        refs.append(ref)
    return refs


class IndexProgress(BaseModel):
    """A retrieval document's index progress: the ``.index.json`` the index job writes.

    Kept apart from the ``.meta.json``, which only the upload and an edit write (an edit
    checks after writing that its file still exists, Spec FV0 T11): a job that wrote the
    ``.meta.json`` could race a delete and list a deleted document again. A stray
    ``.index.json`` lists nothing.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = 1
    state: IndexState
    chunks_indexed: int = Field(ge=0)
    section: int = Field(default=0, ge=0)
    offset: int = Field(default=0, ge=0)
    restarts: int = Field(default=0, ge=0)
    #: The file version this progress is for (Spec FV0 T11), as the document's
    #: ``.meta.json`` named it when the slice started. Progress for another version is a
    #: superseded slice's, and means nothing for the head.
    file_version: int | None = Field(default=None, ge=1)


def read_index_progress(file_storage: FileStorage, original_key: str) -> IndexProgress | None:
    """The index progress beside the original at ``original_key``, or ``None``."""
    try:
        return IndexProgress.model_validate_json(
            file_storage.get(f"{original_key}{DOCUMENT_INDEX_SIDECAR_SUFFIX}").decode("utf-8")
        )
    except Exception:  # noqa: BLE001 - absent or unreadable both mean "no progress recorded"
        return None


def write_index_progress(
    file_storage: FileStorage, original_key: str, progress: IndexProgress
) -> None:
    """Write the index progress beside the original at ``original_key``."""
    file_storage.put(
        f"{original_key}{DOCUMENT_INDEX_SIDECAR_SUFFIX}",
        progress.model_dump_json().encode("utf-8"),
        content_type="application/json",
    )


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


def is_staged_copy(*, file_storage: FileStorage, owner_id: str, persona_id: str, ref: str) -> bool:
    """Whether the persona-relative ``ref`` is a document's copy, staged for the file tools.

    A copy is never a file of its own (D-FV0-02): it is rewritten each turn. Besides the
    place a turn stages to now, ``uploads/<name>`` counts, where earlier versions staged:
    there only a file with exactly the bytes of a document of that name, and without an
    ``.f5.json``, is one (as in :func:`_older_copy`).
    """
    parts = PurePosixPath(ref).parts
    if not parts or parts[0] != "uploads":
        return False
    if len(parts) == 3:  # noqa: PLR2004 - uploads/<conversation>/<name>
        return ref in staged_copies(
            file_storage=file_storage,
            owner_id=owner_id,
            persona_id=persona_id,
            conversation_id=parts[1],
        )
    key = persona_key(owner_id, persona_id, ref)
    if len(parts) != 2 or file_storage.exists(f"{key}{SIDECAR_SUFFIX}"):  # noqa: PLR2004
        return False
    data: bytes | None = None
    for original_key, document in _persona_documents(file_storage, owner_id, persona_id):
        if upload_name(document.filename) != parts[1]:
            continue
        data = file_storage.get(key) if data is None else data
        if file_storage.exists(original_key) and file_storage.get(original_key) == data:
            return True
    return False


def _persona_documents(
    file_storage: FileStorage, owner_id: str, persona_id: str
) -> Iterator[tuple[str, DocumentRef]]:
    """Every document of every conversation of the persona, with its original's key."""
    prefix = persona_prefix(owner_id, persona_id) + "conversations/"
    for obj in file_storage.list(prefix):
        parts = obj.key[len(prefix) :].split("/")
        if len(parts) != 3 or parts[1] != DOCUMENT_DIR_NAME:  # noqa: PLR2004
            continue
        if not parts[2].endswith(SPEC_14_SIDECAR_SUFFIX):
            continue
        try:
            ref = DocumentRef.model_validate_json(file_storage.get(obj.key).decode("utf-8"))
        except Exception:  # noqa: BLE001 - an unreadable .meta.json lists nothing
            continue
        yield obj.key[: -len(SPEC_14_SIDECAR_SUFFIX)], ref


def _content_hash(data: bytes) -> str:
    """The contract's content hash (``file_registry.content_hash``)."""
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def find_document(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str,
) -> DocumentRef | None:
    """The document ``doc_ref`` names, read from its ``.meta.json`` by exact name.

    ``None`` when there is none (deleted, never stored, or a ref of another shape).
    """
    if not is_doc_ref_shape(doc_ref):
        return None
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    meta = re.compile(re.escape(doc_ref) + _EXTENSION_PATTERN + re.escape(SPEC_14_SIDECAR_SUFFIX))
    for obj in file_storage.list(prefix):
        relative = obj.key[len(prefix) + 1 :] if obj.key.startswith(f"{prefix}/") else ""
        if not meta.fullmatch(relative):
            continue
        try:
            ref = DocumentRef.model_validate_json(file_storage.get(obj.key).decode("utf-8"))
        except Exception:  # noqa: BLE001 - an unreadable .meta.json lists nothing either
            return None
        return ref if ref.doc_ref == doc_ref and _original_name(ref) is not None else None
    return None


def document_original_key(
    ref: DocumentRef, *, owner_id: str, persona_id: str, conversation_id: str
) -> str | None:
    """The exact storage key of ``ref``'s original, or ``None`` if its name is not its own."""
    original = _original_name(ref)
    if original is None:
        return None
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    return f"{prefix}/{original}"


def load_stored_sections(
    file_storage: FileStorage, original_key: str
) -> tuple[DocumentSection, ...] | None:
    """The stored text of the original at ``original_key``, as its sections.

    A version-1 sidecar (joined text only) reads as one section. ``None`` when there is
    no readable text sidecar.
    """
    try:
        payload = json.loads(
            file_storage.get(f"{original_key}{DOCUMENT_TEXT_SIDECAR_SUFFIX}").decode("utf-8")
        )
    except Exception:  # noqa: BLE001 - absent or unreadable both mean "no stored text"
        return None
    if isinstance(payload, dict) and isinstance(payload.get("sections"), list):
        try:
            return tuple(DocumentSection.model_validate(item) for item in payload["sections"])
        except ValueError:
            return None
    text = _stored_full_text(payload)
    return (DocumentSection(text=text),) if text is not None else None


def text_sidecar_bytes(sections: Sequence[DocumentSection]) -> bytes:
    """The extracted-text sidecar for ``sections`` (version 2), as stored."""
    payload = {
        "version": _TEXT_SIDECAR_VERSION,
        "sections": [
            section.model_dump(mode="json", exclude_none=True)
            for section in sections
            if section.text.strip()
        ],
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


async def build_document_context(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    user_message: str,
    document_store: DocumentStore | None,
    parser: DocumentParser,
    retrieval_top_k: int = 5,
    index_scheduler: DocumentIndexScheduler | None = None,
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
        parser: The port an older whole-inject document (one without an
            extracted-text sidecar) is re-parsed through: the same worker pool, with
            the same bounds, that parsed the upload (D-FV0-31).
        retrieval_top_k: Per-doc cap on RETRIEVAL chunks. Defaults to 5;
            T22's D-14-X-prompt-bound-target asserts < 30 000 tokens
            even at high retrieval volume.
        index_scheduler: The document index's scheduler. Each turn hands it the
            documents still waiting to be indexed, so a document whose job was never
            scheduled (a request cancelled after its store, an older generated file)
            is picked up. ``None`` skips that.

    Returns:
        A :class:`DocumentContext` populated with:
          - ``whole_inject_docs``: every doc with
            ``strategy == WHOLE_INJECT`` (small enough for full-text
            injection per D-14-1's 3000-token threshold). A document whose text
            could not be read this turn carries :data:`UNREADABLE_DOCUMENT_SENTENCE`
            in its place, never a silent gap;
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

    # Storage listing and retrieval are synchronous I/O and embedding; they run on a
    # thread so the event loop keeps serving while a turn is prepared.
    refs = await asyncio.to_thread(
        list_for_conversation,
        file_storage=file_storage,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
    )
    if not refs:
        return DocumentContext()
    if index_scheduler is not None:
        await index_scheduler.pick_up(
            owner_id=owner_id, persona_id=persona_id, conversation_id=conversation_id, refs=refs
        )

    whole_inject: list[DocumentInjection] = []
    retrieved: list[Any] = []
    descriptors: list[DocumentDescriptor] = []

    for ref in refs:
        descriptors.append(
            DocumentDescriptor(
                title=ref.title,
                format=ref.format,
                page_count=ref.page_count,
                pages_without_text=ref.pages_without_text,
                sheet_names=ref.sheet_names,
                size_bytes=ref.size_bytes,
                note=document_note(ref),
            )
        )
        if ref.strategy == IngestStrategy.WHOLE_INJECT:
            try:
                text = await get_document_text(
                    file_storage=file_storage,
                    owner_id=owner_id,
                    persona_id=persona_id,
                    conversation_id=conversation_id,
                    ref=ref,
                    parser=parser,
                )
            except DocumentReadError as exc:
                # Never a silent gap: the turn says the document could not be read, and
                # the log says why.
                _log.warning(
                    "document text unavailable this turn ref={} reason={}",
                    ref.doc_ref,
                    exc.context.get("reason", "unknown"),
                )
                text = UNREADABLE_DOCUMENT_SENTENCE.format(title=quoted_title(ref.title))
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
            # An edited document's chunks carry their file version (Spec FV0 T11): only
            # the head's are read, so a slice of an older version that wrote after the
            # edit (in another process, past this one's fence) is never searched.
            filters: dict[str, str] = {"doc_ref": ref.doc_ref}
            if ref.file_version is not None:
                filters["file_version"] = str(ref.file_version)
            try:
                chunks = await asyncio.to_thread(
                    document_store.query,
                    conversation_id,
                    user_message,
                    top_k=retrieval_top_k,
                    **filters,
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


async def get_document_text(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    ref: DocumentRef,
    parser: DocumentParser,
) -> str:
    """Read the full text for a small whole-inject document.

    Used by T14's :class:`PromptBuilder` extension for the small-doc whole-injection
    section. Reads the extracted-text sidecar the upload wrote (D-FV0-31). An older
    document has no sidecar; its stored original is parsed again through ``parser``,
    the same worker pool and bounds an upload gets, as a re-parse: it waits for a busy
    pool only briefly and is exempt from the one-upload-per-user limit. The first
    re-parse that succeeds stores the text, so later turns read it (finding 12).

    Args:
        file_storage: The storage backend.
        owner_id: Owner scope.
        persona_id: Persona scope.
        conversation_id: Conversation scope.
        ref: The document, as its ``.meta.json`` lists it. Its files are found by
            exact name from it. When its :attr:`DocumentRef.text_stored` is set, a
            missing or unreadable sidecar makes the document unreadable this turn; the
            untrusted original is never parsed again for it (F3).
        parser: The document parser port.

    Returns:
        The full extracted text (empty when the document has none).

    Raises:
        DocumentReadError: The original is missing, or the re-parse failed or was
            refused. The caller says so in the turn rather than dropping the document.
    """
    doc_ref = ref.doc_ref
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    stored, original = await asyncio.to_thread(
        _load_document_text, file_storage=file_storage, prefix=prefix, ref=ref
    )
    if stored is not None:
        return stored
    if ref.text_stored:
        msg = "the document's stored text is missing"
        raise DocumentReadError(msg, context={"doc_ref": doc_ref, "reason": "stored_text_missing"})
    if original is None:
        msg = "the document's original file is missing"
        raise DocumentReadError(msg, context={"doc_ref": doc_ref, "reason": "original_missing"})
    name, data = original
    with tempfile.TemporaryDirectory(prefix="persona-doc-") as scratch:
        path = Path(scratch) / f"document{Path(name).suffix.lower()}"
        await asyncio.to_thread(path.write_bytes, data)
        try:
            parsed = await parser.parse(path, owner_id=owner_id, purpose="reparse")
        except Exception as exc:  # noqa: BLE001 (every failure becomes a stated gap)
            reason = (exc.context.get("reason") if isinstance(exc, PersonaError) else None) or type(
                exc
            ).__name__
            msg = "the document could not be parsed this turn"
            raise DocumentReadError(msg, context={"doc_ref": doc_ref, "reason": reason}) from exc
    await asyncio.to_thread(
        _backfill_text,
        file_storage=file_storage,
        original_key=f"{prefix}/{name}",
        sections=parsed.sections,
    )
    return parsed.full_text


def _store_text(
    file_storage: FileStorage, original_key: str, sections: Sequence[DocumentSection]
) -> None:
    """Write the extracted-text sidecar beside the original at ``original_key``."""
    file_storage.put(
        f"{original_key}{DOCUMENT_TEXT_SIDECAR_SUFFIX}",
        text_sidecar_bytes(sections),
        content_type="application/json",
    )


def _backfill_text(
    *, file_storage: FileStorage, original_key: str, sections: Sequence[DocumentSection]
) -> None:
    """Store an older document's text after its first successful re-parse (finding 12).

    Only the text sidecar is written; the ``.meta.json`` is left as it is, so a delete
    racing this never finds its document listed again. If the ``.meta.json`` is gone
    once the text is written, the document was deleted meanwhile and the text is
    removed again. A failure here costs only the saving: the turn already has its text.
    """
    try:
        _store_text(file_storage, original_key, sections)
        if not file_storage.exists(f"{original_key}{SPEC_14_SIDECAR_SUFFIX}"):
            file_storage.delete(f"{original_key}{DOCUMENT_TEXT_SIDECAR_SUFFIX}")
    except Exception:  # noqa: BLE001 - the turn has its text; only the saving failed
        _log.warning("could not store the re-parsed text of {}", original_key)


def _stored_full_text(payload: object) -> str | None:
    """The joined text of a text sidecar's payload; ``None`` when it is not one.

    Version 2 holds sections, joined as :attr:`ParseResult.full_text` joins them; version 1
    held the joined text itself, and so does what an earlier version stored
    (:data:`_FORMER_TEXT_SUFFIX`).
    """
    if not isinstance(payload, dict):
        return None
    sections = payload.get("sections")
    if isinstance(sections, list):
        texts: list[str] = []
        for section in sections:
            text = section.get("text") if isinstance(section, dict) else None
            if not isinstance(text, str):
                return None
            if text.strip():
                texts.append(text)
        return "\n\n".join(texts)
    text = payload.get("full_text", payload.get("text"))
    return text if isinstance(text, str) else None


def _original_name(ref: DocumentRef) -> str | None:
    """The exact base name of ``ref``'s original: the last part of its ``workspace_path``.

    ``None`` unless it is ``{doc_ref}`` plus one extension, so a ``.meta.json`` can
    never point a read or a delete at another document's file.
    """
    name = ref.workspace_path.rsplit("/", 1)[-1]
    if re.fullmatch(re.escape(ref.doc_ref) + _EXTENSION_PATTERN, name):
        return name
    return None


def _document_file_names(doc_ref: str) -> re.Pattern[str]:
    """Every name a document's files can have, exactly, and no other document's.

    The original ``{doc_ref}.<ext>``, its ``.meta.json``, ``.f5.json``, ``.text.json``,
    ``.text.f5.json`` and ``.index.json`` sidecars, and its ``{doc_ref}.page-NNNN.png``
    pages (finding 9: a name that merely contains ``.page-`` is not a page).

    For a ``doc_ref`` of :func:`is_doc_ref_shape`, no other document's name matches.
    Another document's ref ``d`` also ends in ``-`` and eight hex digits. If ``d``
    is longer and starts with ``{doc_ref}.``, what follows that dot in its names holds
    the ``-`` of ``d``'s ending, which an extension, a sidecar suffix and
    ``page-NNNN.png`` cannot. If ``d`` is shorter, ``doc_ref`` would have to end inside
    ``d``'s extension, sidecar suffix or page name, none of which holds ``-`` and eight
    hex digits.
    """
    sidecars = "|".join(
        re.escape(suffix)
        for suffix in (
            SPEC_14_SIDECAR_SUFFIX,
            SIDECAR_SUFFIX,
            DOCUMENT_TEXT_SIDECAR_SUFFIX,
            _FORMER_TEXT_SUFFIX,
            DOCUMENT_INDEX_SIDECAR_SUFFIX,
        )
    )
    escaped = re.escape(doc_ref)
    return re.compile(rf"{escaped}{_EXTENSION_PATTERN}(?:{sidecars})?|{escaped}\.page-\d{{4}}\.png")


def _load_document_text(
    *,
    file_storage: FileStorage,
    prefix: str,
    ref: DocumentRef,
) -> tuple[str | None, tuple[str, bytes] | None]:
    """The stored extracted text for ``ref``, else its original's name and bytes.

    ``(text, None)`` when the text sidecar is there and readable; ``(None, (name,
    bytes))`` for an older document without one (or an unreadable one); ``(None,
    None)`` when the original is missing too.
    """
    original = _original_name(ref)
    names = {obj.key.rsplit("/", 1)[-1] for obj in file_storage.list(prefix)}
    if original is None or original not in names:
        return None, None
    for suffix in (DOCUMENT_TEXT_SIDECAR_SUFFIX, _FORMER_TEXT_SUFFIX):
        if f"{original}{suffix}" not in names:
            continue
        try:
            payload = json.loads(file_storage.get(f"{prefix}/{original}{suffix}").decode("utf-8"))
        except (OSError, ValueError):
            payload = None
        text = _stored_full_text(payload)
        if text is not None:
            return text, None
        _log.warning("unreadable text sidecar for ref {}; parsing the original", ref.doc_ref)
    try:
        return None, (original, file_storage.get(f"{prefix}/{original}"))
    except OSError:
        _log.warning("get_document_text failed for ref {}", ref.doc_ref)
        return None, None


def read_document_bytes(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    ref: DocumentRef,
) -> bytes | None:
    """Read the raw, original bytes for an attached document.

    Returns the ORIGINAL uploaded file's bytes (not the parsed text), so the
    document-workspace cascade can stage the actual file into the sandbox input
    mount where ``code_execution`` / a sandbox ``file_read`` can read it. The
    original is found by its exact name, from ``ref``'s ``workspace_path``.

    Args:
        file_storage: The storage backend.
        owner_id: Owner scope.
        persona_id: Persona scope.
        conversation_id: Conversation scope (documents are conversation-scoped).
        ref: The document, as its ``.meta.json`` lists it.

    Returns:
        The raw file bytes, or ``None`` when the document is missing/unreadable
        (the caller skips it — a partial staging beats a hard turn failure).
    """
    original = _original_name(ref)
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    if original is None or not file_storage.exists(f"{prefix}/{original}"):
        return None
    try:
        # LocalFileStorage reads via the O_NOFOLLOW opener (symlink-swap safe →
        # OSError → skip); S3 returns the object bytes.
        return file_storage.get(f"{prefix}/{original}")
    except OSError:
        _log.warning("read_document_bytes failed for ref {}", ref.doc_ref)
        return None


def remove_document(  # noqa: PLR0913 - the document, and every place it is kept in
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str,
    document_store: DocumentStore,
    workspace_root: Path | None = None,
    rls_engine: Engine | None = None,
) -> None:
    """Remove a single document: the tools' copy, its chunks, its file and its objects.

    Idempotent: removing a non-existent ref is a no-op. Only this document's objects go:
    each is matched by its exact name (:func:`_document_file_names`), never by a
    ``{doc_ref}.`` prefix, which another upload's name could share (finding 8).

    What can fail goes first, so that a failed delete leaves the document listed, to be
    deleted again: the tools' copies, then the chunks.

    Args:
        file_storage: The storage backend.
        owner_id: Owner scope.
        persona_id: Persona scope.
        conversation_id: Conversation scope.
        doc_ref: Document reference to remove.
        document_store: The conversation-scoped store: its chunks for this ``doc_ref`` are
            removed via the 4-component chunk-ID prefix-match (D-14-X-document-chunk-id).
        workspace_root: Where the file tools' copy was staged. ``None`` only where no
            file tools run (CLI, tests), so there is no copy.
        rls_engine: The document's file and all its versions go too (Spec FV0 T9b), before
            its objects: an edit that lands meanwhile then finds its file gone and removes
            what it wrote. ``None`` where the caller has done that, or there are no files.

    Raises:
        OSError: a copy could not be removed. Nothing else is gone then.
    """
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    if not is_doc_ref_shape(doc_ref):
        # No document has this ref; and a ref of another shape could name another
        # document's file (``x.txt.meta`` names ``x.txt.meta.json``).
        document_store.delete_document(conversation_id, doc_ref)
        return
    _remove_staged_copies(
        file_storage=file_storage,
        workspace_root=workspace_root,
        rls_engine=rls_engine,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
        doc_ref=doc_ref,
    )
    document_store.delete_document(conversation_id, doc_ref)
    _delete_files(
        file_storage=file_storage,
        rls_engine=rls_engine,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
        doc_ref=doc_ref,
    )
    _delete_meta_first(file_storage, _document_keys(file_storage, prefix, doc_ref))
    # An index slice that ran meanwhile checked for the ``.meta.json`` before it went. The
    # chunks it wrote go now, and so does the ``.index.json`` it wrote after the listing
    # above (fourth review finding 9). A slice that writes after this sees the document
    # gone and removes its own.
    document_store.delete_document(conversation_id, doc_ref)
    for key in _document_keys(file_storage, prefix, doc_ref):
        file_storage.delete(key)


def remove_all_for_conversation(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    document_store: DocumentStore,
    workspace_root: Path | None = None,
    rls_engine: Engine | None = None,
) -> None:
    """Cascade-delete helper: removes every document for a conversation.

    **T19 reuses this helper** when a conversation is deleted (per
    D-14-X-cascade-coordination: co-landing with Spec 13's T12 in one
    DELETE-handler refactor). Removes the entire
    ``persona_{id}/conversations/{conv}/documents/`` sub-tree from the
    workspace AND wipes the :class:`DocumentStore` chunks for the
    conversation, the documents' files, and the copies staged for the file tools
    (``workspace_root`` and ``rls_engine``, and the order, as in :func:`remove_document`).

    Idempotent: removing an empty / non-existent set is a no-op.
    """
    _remove_staged_copies(
        file_storage=file_storage,
        workspace_root=workspace_root,
        rls_engine=rls_engine,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
    )
    document_store.delete(conversation_id)
    _delete_files(
        file_storage=file_storage,
        rls_engine=rls_engine,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
    )
    prefix = conversation_documents_prefix(owner_id, persona_id, conversation_id)
    _delete_meta_first(file_storage, [obj.key for obj in file_storage.list(prefix)])
    document_store.delete(conversation_id)  # the second pass, as in remove_document
    for obj in file_storage.list(prefix):
        file_storage.delete(obj.key)


def _document_keys(file_storage: FileStorage, prefix: str, doc_ref: str) -> list[str]:
    """The keys of everything stored of one document under ``prefix``, by exact name."""
    names = _document_file_names(doc_ref)
    keys = []
    for obj in file_storage.list(prefix):
        relative = obj.key[len(prefix) + 1 :] if obj.key.startswith(f"{prefix}/") else ""
        if names.fullmatch(relative):
            keys.append(obj.key)
    return keys


def _delete_files(
    *,
    file_storage: FileStorage,
    rls_engine: Engine | None,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str | None = None,
) -> None:
    """Delete the files of the conversation's documents (or of one), every version."""
    if rls_engine is None:
        return
    from persona_api.services import file_lifecycle  # noqa: PLC0415 - no import cycle

    file_lifecycle.delete_document_files(
        rls_engine=rls_engine,
        file_storage=file_storage,
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
        doc_ref=doc_ref,
    )


def _delete_meta_first(file_storage: FileStorage, keys: list[str]) -> None:
    """Delete ``keys``, every ``.meta.json`` first: a listed document is then gone at once.

    The index checks for the ``.meta.json`` after each slice (D-FV0-31), so removing it
    first is what tells a running slice the document is being deleted.
    """
    for key in sorted(keys, key=lambda k: not k.endswith(SPEC_14_SIDECAR_SUFFIX)):
        file_storage.delete(key)


def _remove_staged_copies(
    *,
    file_storage: FileStorage,
    workspace_root: Path | None,
    rls_engine: Engine | None,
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
        original = read_document_bytes(
            file_storage=file_storage,
            owner_id=owner_id,
            persona_id=persona_id,
            conversation_id=conversation_id,
            ref=ref,
        )
        # An edited document's copy can be of any version it had.
        known = {_content_hash(original)} if original is not None else set()
        known |= _version_hashes(rls_engine, owner_id, conversation_id, ref.doc_ref)
        older = _older_copy(root, ref.filename, known)
        if older is not None:
            _delete_copy(older, root=root)


def _older_copy(root: Path, filename: str, known: set[str]) -> Path | None:
    """The copy of a document at ``uploads/<name>``, where earlier versions staged it.

    All conversations shared that folder, and the person's and the persona's files are in it
    too. So only a file with exactly the document's bytes (``known`` has their hashes) is the
    copy, and only without an
    ``.f5.json`` sidecar: staging wrote none, and a file listed as somebody's own has one.
    """
    name = upload_name(filename)
    if name is None or not known:
        return None
    try:
        target = resolve_sandbox_path(root, f"uploads/{name}")
        sidecar = resolve_sandbox_path(root, f"uploads/{name}{SIDECAR_SUFFIX}")
    except SandboxViolationError:
        return None
    # A link in the sidecar's place counts as none: the file list does not read one either.
    if is_regular_file_nofollow(sidecar, root=root):
        return None
    if not is_regular_file_nofollow(target, root=root):
        return None
    return target if _content_hash(read_nofollow_bytes(target, root=root)) in known else None


def _version_hashes(
    rls_engine: Engine | None, owner_id: str, conversation_id: str, doc_ref: str
) -> set[str]:
    """The content hash of every version of the document's file."""
    if rls_engine is None:
        return set()
    from persona_api.services.file_version_store import (  # noqa: PLC0415 - no import cycle
        PostgresFileVersionStore,
    )

    store = PostgresFileVersionStore(rls_engine, owner_id)
    return {
        version.content_hash
        for file_id in store.document_files(conversation_id, doc_ref)
        for version in store.versions(file_id)
    }


def _delete_copy(target: Path, *, root: Path) -> None:
    """Delete one copy, or raise ``OSError`` if the file is still there.

    On Windows a file that is open in another program is not deleted, and that is reported
    by the return value only.
    """
    if delete_regular_file_nofollow(target, root=root):
        return
    if is_regular_file_nofollow(target, root=root):
        raise PermissionError("the file tools' copy could not be removed")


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
