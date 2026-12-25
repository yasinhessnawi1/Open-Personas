"""Image upload + fetch routes (spec 13 T11, §5.4).

Thin routes over :mod:`persona_api.services.image_service` (T10a/T10b own all
validation, magic-byte checks, decompression-bomb defence, downscale, and
EXIF strip). The route layer's job is the four standard concerns the
:mod:`personas` / :mod:`conversations` routes already model:

1. **Authentication** — :func:`get_current_user` sets the RLS contextvar
   (D-08-1) so every DB access is structurally tenant-scoped.
2. **Rate limiting** — D-13-X-rate-limit-bucket: reuse the existing
   ``default`` bucket at v0.1 (no new bucket category until upload traffic
   warrants its own knob).
3. **Pre-flight RLS persona check** — mirrors
   :func:`persona_api.routes.conversations.post_message`: a SELECT against
   the RLS-scoped engine returns 0 rows for any cross-tenant persona id,
   which surfaces as :class:`PersonaNotFoundError` (→ 404). This blocks
   cross-tenant uploads at the route boundary before any workspace I/O.
4. **Audit** — every successful upload records ``upload.create`` in the
   API ``audit_log`` (spec-08 §8.2). Reads (``GET``) are NOT audited per
   the spec-08 pattern (only state-changing operations).

Cross-tenant ``GET`` returns ``404`` by design — the image service maps
``PersonaError(reason="not_found")`` to :exc:`PersonaError`, which the
route remaps to :exc:`PersonaNotFoundError` so the existing 404 handler
fires. This is *existence-disclosure-safe*: A user cannot distinguish
"no such ref" from "ref belongs to another tenant" from the response.

T12 owns workspace cascade-delete on persona/conversation deletion — out
of scope here.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import Response
from persona.documents.errors import (
    CorruptDocumentError,
    DocumentTooLongError,
    MissingDependencyError,
    UnsupportedFormatError,
)
from persona.documents.parsers import SUPPORTED_EXTENSIONS
from persona.errors import MemoryOwnerMissingError, PersonaError, PersonaNotFoundError

from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.errors import ConversationNotFoundError
from persona_api.middleware.rate_limit import rate_limit
from persona_api.routes._params import PersonaIdPath
from persona_api.services import (
    audit_service,
    chat_service,
    document_service,
    image_service,
    task_attachment_service,
)

router = APIRouter(prefix="/v1/personas", tags=["uploads"])

#: A content-addressed workspace file name: ``blake2b(bytes, digest_size=16)``
#: rendered as 32 hex characters (services/image_service.py, imagegen/service.py,
#: services/workspace_persister.py all mint refs this way).
_CONTENT_ADDRESSED_STEM = re.compile(r"^[0-9a-f]{32}$")

#: How many documents are read and stored at a time (``app.state.document_slots``). Each may
#: take a gigabyte in the process that reads it, and a processor for minutes to embed.
MAX_DOCUMENTS_AT_A_TIME: int = 2

#: How long an upload waits for the documents before it.
DOCUMENT_WAIT_SECONDS: float = 60.0

#: One year, the longest value HTTP caches honour, plus ``immutable`` so a
#: reload does not even send a revalidation request.
_IMMUTABLE_CACHE_CONTROL = "private, max-age=31536000, immutable"


def is_content_addressed_ref(ref: str) -> bool:
    """Whether ``ref`` names a file whose bytes can never change.

    Content-addressed refs are named after a hash of their own bytes, so a new
    portrait (an avatar regeneration, a re-upload) is a NEW ref and the old one
    keeps serving exactly the bytes it always served. That is what makes a
    year-long ``immutable`` response safe, and why no cache invalidation exists
    anywhere: there is nothing to invalidate.

    Anything else (a human-named upload, say) gets no caching promise.
    """
    return bool(_CONTENT_ADDRESSED_STEM.match(PurePosixPath(ref).stem))


# Reasons the image service raises that map to 422 (validation failures).
# Anything else (e.g. ``decode_failed``, ``malformed_image``) maps to 422 too —
# the route surface treats all upload-input failures as client validation errors.
# ``not_found`` is the sole 404 path (existence-disclosure-safe).
_NOT_FOUND_REASONS: frozenset[str] = frozenset({"not_found"})


def _download_name(ref: str) -> str:
    """The plain ``filename=`` value to offer for a downloaded artifact.

    Takes the ref's last path segment and keeps only ASCII characters that
    cannot break the quoted parameter (quotes, backslashes, control characters
    and newlines are dropped). ASCII-only is not fussiness: header values are
    encoded latin-1, so a model-chosen name like ``rapport_日本.xlsx`` would
    turn a working download into a 500. The full name still reaches the browser
    through the ``filename*`` parameter the caller adds beside this one.

    Args:
        ref: The workspace-relative ref the caller asked for.

    Returns:
        A quoted-string-safe filename, or ``download`` if nothing survives.
    """
    base = PurePosixPath(ref).name
    cleaned = "".join(c for c in base if c.isascii() and c.isprintable() and c not in '"\\')[:120]
    return cleaned or "download"


def _ensure_persona_visible(request: Request, persona_id: str) -> None:
    """Pre-flight RLS check: persona must be visible under the caller's scope.

    Mirrors the per-endpoint RLS pattern used by
    :func:`persona_api.routes.conversations.post_message`. The RLS-scoped
    engine returns 0 rows for any cross-tenant persona id, which surfaces
    as :class:`PersonaNotFoundError` (→ 404 via the existing handler).
    This blocks cross-tenant uploads before any workspace I/O occurs.
    """
    from persona_api.services import persona_service

    # Raises PersonaNotFoundError → 404 if the persona is not the caller's.
    persona_service.get_persona(rls_engine=request.app.state.rls_engine, persona_id=persona_id)


def _remap_image_error(exc: PersonaError) -> Exception:
    """Translate an image-service :class:`PersonaError` into the right HTTP shape.

    The image service raises bare :class:`PersonaError` with a ``reason``
    in ``context`` (e.g. ``unsupported_media_type``, ``oversize``,
    ``magic_bytes_mismatch``, ``malformed_header``, ``decompression_bomb``,
    ``image_too_large``, ``malformed_image``, ``decode_failed``,
    ``not_found``). The two cases the route handles distinctly are:

    * ``not_found`` → :class:`PersonaNotFoundError` (→ 404 via the existing
      handler, existence-disclosure-safe; cross-tenant fetch lands here).
    * Everything else → :class:`HTTPException` (422) with a structured
      body matching the rest of the API's validation-error shape. We don't
      add a new domain exception per the spec brief; ``HTTPException``
      bypasses the generic ``_domain_500`` handler.
    """
    reason = exc.context.get("reason", "")
    if reason in _NOT_FOUND_REASONS:
        not_found: Exception = PersonaNotFoundError(exc.message or "not found", context=exc.context)
        return not_found
    payload: dict[str, object] = {
        "error": "image_validation_error",
        "detail": exc.message or "image validation failed",
    }
    if exc.context:
        payload["context"] = dict(exc.context)
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=payload,
    )


def _is_document_filename(filename: str) -> bool:
    """Whether the filename's extension is in
    :data:`persona.documents.parsers.SUPPORTED_EXTENSIONS`.

    Falls back on the extension when ``Content-Type`` is missing or
    ambiguous (common from non-browser clients). The dispatcher only
    needs to distinguish *image* from *document* — Spec 13's image route
    already owns image validation, and Spec 14's
    :func:`persona.documents.parsers.parse_document` owns document
    validation. Anything that's neither lands in 415.
    """
    if not filename:
        return False
    return Path(filename).suffix.lower() in SUPPORTED_EXTENSIONS


@router.post(
    "/{persona_id}/uploads",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("default"))],
)
async def create_upload(
    persona_id: PersonaIdPath,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    file: UploadFile = File(...),
    conversation_id: str | None = Form(None),
    scope: str = Form("conversation"),
) -> dict[str, Any]:
    """Validate + store an upload under the caller's persona.

    Dispatches by content-type per CSA-2 + D-14-X-uploads-coordination:

    - ``image/*`` (PNG / JPEG / WebP / GIF) → :func:`image_service.upload`
      (Spec 13). Returns ``{"workspace_path", "media_type", "size_bytes"}``.
    - **Document MIME types** (PDF / DOCX / XLSX / CSV / TXT / MD / code)
      → :func:`document_service.upload` (Spec 14). Requires a
      ``conversation_id`` form field (documents are conversation-scoped per
      Dominant Concern #1; the conversation existence + ownership are
      verified via :func:`chat_service.get_conversation`). Returns the
      :class:`document_service.DocumentRef` as JSON.
    - Anything else → 415 Unsupported Media Type.

    Cross-tenant persona id → 404 (persona pre-flight); cross-tenant
    conversation_id → 404 (chat_service.get_conversation under RLS).
    Validation errors → 422 with structured body. A scanned PDF is not one of
    them: T21 rasterises its pages and the returned
    :class:`document_service.DocumentRef` carries them as ``ImageContent``
    references for the vision tier (Spec 13's PDF contract).
    """
    _ensure_persona_visible(request, persona_id)

    declared_media_type = file.content_type or ""
    filename = file.filename or ""

    # Content-type dispatch — image first (Spec 13's shipped surface),
    # then document (Spec 14 extension), then 415.
    if declared_media_type.startswith("image/"):
        return _handle_image_upload(
            request=request,
            user=user,
            persona_id=persona_id,
            file_bytes=await file.read(),
            declared_media_type=declared_media_type,
            conversation_id=conversation_id,
            filename=filename or None,
        )

    if _is_document_filename(filename) or declared_media_type == "application/pdf":
        # Issue #16: a task or routine hand-off has no conversation, so its attachment is
        # stored persona-scoped and named on the task contract instead of being ingested
        # into a conversation's document store. Explicit scope, never an inferred one: a
        # chat upload that forgot its conversation_id still gets the 422 below.
        if scope == "task":
            return _handle_task_attachment_upload(
                request=request,
                user=user,
                persona_id=persona_id,
                file_bytes=await file.read(),
                filename=filename,
                declared_media_type=declared_media_type,
            )
        if conversation_id is None or not conversation_id.strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "error": "conversation_id_required",
                    "detail": (
                        "Document uploads must carry a 'conversation_id' form "
                        "field (documents are conversation-scoped per Spec 14 §4)."
                    ),
                },
            )
        return await _handle_document_upload(
            request=request,
            user=user,
            persona_id=persona_id,
            conversation_id=conversation_id,
            file=file,
        )

    raise HTTPException(
        status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        detail={
            "error": "unsupported_media_type",
            "detail": f"Unsupported upload format: {declared_media_type or filename!r}",
        },
    )


def _remap_attachment_error(exc: PersonaError) -> Exception:
    """Translate a task-attachment failure into a 422 that says what went wrong.

    The attachment service raises ``unsupported_media_type`` (a format the document
    parsers do not know) or ``oversize``. Same structured body shape as the rest of the
    API, under its own error code so a client never has to read a document failure as an
    image one.
    """
    payload: dict[str, object] = {
        "error": "attachment_validation_error",
        "detail": exc.message or "that file could not be attached",
    }
    if exc.context:
        payload["context"] = dict(exc.context)
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=payload)


def _handle_task_attachment_upload(
    *,
    request: Request,
    user: AuthenticatedUser,
    persona_id: str,
    file_bytes: bytes,
    filename: str,
    declared_media_type: str,
) -> dict[str, Any]:
    """Store a document attached to a task or routine hand-off (issue #16).

    Persona-scoped, no parse, no ingest: the bytes land in the same ``uploads/`` directory
    a chat image does, and the returned ``workspace_path`` is what the task contract
    carries so every leg can open it with ``file_read``.
    """
    try:
        ref = task_attachment_service.upload(
            file_storage=request.app.state.file_storage,
            owner_id=user.id,
            persona_id=persona_id,
            file_bytes=file_bytes,
            filename=filename,
            declared_media_type=declared_media_type,
        )
    except PersonaError as exc:
        raise _remap_attachment_error(exc) from exc

    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="upload.create",
        target=persona_id,
        metadata={
            "workspace_path": ref.workspace_path,
            "media_type": ref.media_type,
            "size_bytes": str(ref.size_bytes),
        },
    )
    return {
        "workspace_path": ref.workspace_path,
        "filename": ref.filename,
        "media_type": ref.media_type,
        "size_bytes": ref.size_bytes,
    }


def _handle_image_upload(
    *,
    request: Request,
    user: AuthenticatedUser,
    persona_id: str,
    file_bytes: bytes,
    declared_media_type: str,
    conversation_id: str | None = None,
    filename: str | None = None,
) -> dict[str, Any]:
    """The Spec 13 image path. Behaviour unchanged from before T17.

    Spec F5 T04 — forwards ``conversation_id`` and ``filename`` so
    ``image_service.upload`` can write the F5 sidecar
    (``WorkspaceArtifactMetadata``) alongside the bytes for the
    artifact-list endpoint (D-F5-X-artifact-metadata-convention).
    """
    try:
        ref = image_service.upload(
            file_storage=request.app.state.file_storage,
            owner_id=user.id,
            persona_id=persona_id,
            file_bytes=file_bytes,
            declared_media_type=declared_media_type,
            conversation_id=conversation_id,
            original_name=filename,
        )
    except PersonaError as exc:
        raise _remap_image_error(exc) from exc

    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="upload.create",
        target=persona_id,
        metadata={
            "workspace_path": ref.workspace_path,
            "media_type": ref.media_type,
            "size_bytes": str(ref.size_bytes),
        },
    )

    return {
        "workspace_path": ref.workspace_path,
        "media_type": ref.media_type,
        "size_bytes": ref.size_bytes,
    }


@asynccontextmanager
async def _document_slot(request: Request) -> AsyncIterator[None]:
    """Hold one of the :data:`MAX_DOCUMENTS_AT_A_TIME` places, or answer 503 when none is free."""
    slots: asyncio.Semaphore = request.app.state.document_slots
    try:
        async with asyncio.timeout(DOCUMENT_WAIT_SECONDS):
            await slots.acquire()
    except TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error": "documents_busy",
                "detail": "Other documents are being read right now. Try again in a minute.",
            },
            headers={"Retry-After": "60"},
        ) from exc
    try:
        yield
    finally:
        slots.release()


async def _handle_document_upload(
    *,
    request: Request,
    user: AuthenticatedUser,
    persona_id: str,
    conversation_id: str,
    file: UploadFile,
) -> dict[str, Any]:
    """The Spec 14 document path. Calls :func:`document_service.upload`.

    Conversation ownership is verified via
    :func:`chat_service.get_conversation` (404 if not the caller's). Then
    the document service runs the parse and ingest pipeline and returns a
    :class:`DocumentRef`. That runs in a thread: other requests go on while a file is read.

    A scanned PDF is not rejected here. T21 wired the real vision handoff, so
    the document service rasterises the pages and the returned
    :class:`DocumentRef` carries them as ``ImageContent`` references (Spec 13's
    PDF contract); the interim exception and the catch that translated it to a
    422 are both gone, as the comment further down records.
    """
    # 404 on cross-tenant conversation_id (RLS-scoped via chat_service).
    chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine,
        conversation_id=conversation_id,
    )

    builder = getattr(request.app.state, "build_document_store", None)
    if builder is None:
        msg = (
            "DocumentStore builder not wired in app.state — composition root "
            "needs to set app.state.build_document_store"
        )
        raise RuntimeError(msg)

    if (file.size or 0) > image_service.MAX_UPLOAD_BYTES:
        megabytes = image_service.MAX_UPLOAD_BYTES // (1024 * 1024)
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail={
                "error": "document_too_large",
                "detail": f"This file is larger than {megabytes} MB. Split it into smaller "
                "files and upload each one.",
            },
        )

    try:
        async with _document_slot(request):
            ref = await asyncio.to_thread(
                document_service.upload,
                file_storage=request.app.state.file_storage,
                owner_id=user.id,
                persona_id=persona_id,
                conversation_id=conversation_id,
                file_bytes=await file.read(),
                filename=file.filename or "",
                document_store=builder(),
            )
    except MemoryOwnerMissingError as exc:
        # The conversation was deleted while its file was being read. Nothing was stored.
        raise ConversationNotFoundError(
            "conversation not found", context={"id": conversation_id}
        ) from exc
    except UnsupportedFormatError as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={
                "error": "unsupported_format",
                "detail": exc.message or "unsupported document format",
                "context": dict(exc.context),
            },
        ) from exc
    except CorruptDocumentError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error": "corrupt_document",
                "detail": exc.message or "document is corrupt or unreadable",
                "context": dict(exc.context),
            },
        ) from exc
    except MissingDependencyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error": "missing_dependency",
                "detail": exc.message or "parser library not installed",
                "context": dict(exc.context),
            },
        ) from exc
    except DocumentTooLongError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error": "document_too_long",
                "detail": exc.message,
                "context": dict(exc.context),
            },
        ) from exc
    # T21 — VisionHandoffRequiredError is GONE; scanned PDFs succeed via
    # rasterisation + ImageContent (Spec 13 D-13-X-pdf-contract). The
    # TODO(T21) catch-block + the interim exception class have been removed
    # per the close-out discipline. The returned DocumentRef carries the
    # rasterised page images for the runtime's vision-tier routing.

    # The conversation can be deleted while its file is being read, and the delete could not
    # see files that were not written yet: remove them here, so nothing is left behind.
    try:
        chat_service.get_conversation(
            rls_engine=request.app.state.rls_engine,
            conversation_id=conversation_id,
        )
    except ConversationNotFoundError:
        document_service.remove_all_for_conversation(
            file_storage=request.app.state.file_storage,
            owner_id=user.id,
            persona_id=persona_id,
            conversation_id=conversation_id,
            document_store=builder(),
            workspace_root=getattr(request.app.state, "workspace_root", None),
        )
        raise

    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="upload.create",
        target=f"{conversation_id}/{ref.doc_ref}",
        metadata={
            "workspace_path": ref.workspace_path,
            "format": ref.format,
            "strategy": ref.strategy.value,
            "token_count": str(ref.token_count),
        },
    )

    return ref.model_dump(mode="json")


@router.get(
    "/{persona_id}/uploads/{ref:path}",
    dependencies=[Depends(rate_limit("default"))],
)
async def get_upload(
    persona_id: PersonaIdPath,
    ref: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    """Read an uploaded or generated file by its workspace-relative ref.

    Serves every artifact the workspace holds, whatever produced it: uploads,
    generated images, charts, the Spec 28 rich-output set, and the office
    documents Spec 24 generates (R9-149).

    Cross-tenant access returns 404 by design (existence-disclosure-safe).
    Path-traversal attempts (``..``) reject as 404 via the sandbox resolver.

    The response always carries ``X-Content-Type-Options: nosniff``. Office
    documents (docx / pptx / xlsx) additionally come back as an attachment: no
    browser renders them inline, so a download is the only honest offer. A
    content-addressed ref also carries a year-long ``immutable`` Cache-Control
    (see :func:`is_content_addressed_ref`), so the browser stops re-downloading
    persona avatars on every navigation.
    """
    _ensure_persona_visible(request, persona_id)

    try:
        file_bytes, media_type = image_service.fetch(
            file_storage=request.app.state.file_storage,
            owner_id=user.id,
            persona_id=persona_id,
            ref=ref,
        )
    except PersonaError as exc:
        raise _remap_image_error(exc) from exc

    # Copy rate-limit headers from the stashed decision so the binary response
    # carries the standard X-RateLimit-* surface (same pattern as the SSE
    # response in routes/conversations.py).
    headers: dict[str, str] = {}
    decision = getattr(request.state, "rate_limit_decision", None)
    if decision is not None:
        headers = decision.headers()

    # The served type is derived from the extension, so tell the browser to
    # trust it rather than sniff the bytes into something executable.
    headers["X-Content-Type-Options"] = "nosniff"
    if is_content_addressed_ref(ref):
        # The bytes behind a hashed ref are immutable, so let the browser keep
        # them: the web fetches these with a Bearer token (a plain <img> cannot
        # send one), and without this every persona avatar was re-downloaded on
        # every navigation. Deliberately NO ``Vary: Authorization``: the token
        # rotates every few minutes, so varying on it would key the cache to a
        # value that is always new and nothing would ever be reused. ``private``
        # keeps shared caches out of it, and a ref is only reachable by the
        # owner whose persona it belongs to (cross-tenant reads 404).
        headers["Cache-Control"] = _IMMUTABLE_CACHE_CONTROL
    if media_type in image_service.ATTACHMENT_MEDIA_TYPES:
        # Both parameters per RFC 6266: the quoted ASCII name every client
        # understands, and the percent-encoded UTF-8 name modern browsers
        # prefer, so a non-ASCII filename survives the download intact.
        headers["Content-Disposition"] = (
            f'attachment; filename="{_download_name(ref)}"; '
            f"filename*=UTF-8''{quote(PurePosixPath(ref).name, safe='')}"
        )

    return Response(content=file_bytes, media_type=media_type, headers=headers)


__all__ = ["is_content_addressed_ref", "router"]
