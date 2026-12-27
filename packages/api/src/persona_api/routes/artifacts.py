"""Workspace artifact list route — Spec F5 T02 (D-F5-1).

Aggregates files from the per-persona workspace tree
(``workspace_root/<owner_id>/<persona_id>/``), reads sidecar metadata
(``<filename>.meta.json``) where present, applies query filters, and
returns a paginated window.

Backend half of the F5 artifact view (T14/T15 are the UI). Pure
filesystem aggregation — no DB changes. Per the four dominant concerns:
backend changes are minimal + justified + on the Spec 08 patterns
(RLS-scoped via the D-08-1 pool listener invariant, paginated,
structured errors).

The companion DELETE route is added at F5 T15 (D-F5-X-artifact-delete-shape)
alongside the UI delete flow.
"""

from __future__ import annotations

import asyncio
import posixpath
import re
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from persona.errors import PersonaError, PersonaNotFoundError, SandboxViolationError
from persona.files.paths import (
    canonical_ref,
    fold,
    protected_name_reason,
    protected_path_reason,
)
from persona.logging import get_logger
from pydantic import ValidationError

from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.middleware.rate_limit import rate_limit
from persona_api.routes._params import PersonaIdPath
from persona_api.schemas import (
    ArtifactItem,
    ArtifactListResponse,
    ArtifactMetadataView,
)
from persona_api.services import document_service, file_lifecycle, file_listing, persona_service
from persona_api.services.artifact_metadata import (
    SIDECAR_SUFFIX,
    SPEC_14_SIDECAR_SUFFIX,
    WorkspaceArtifactMetadata,
    is_any_sidecar,
)
from persona_api.services.artifact_storage import artifact_key, read_sidecar
from persona_api.services.file_version_store import PostgresFileVersionStore
from persona_api.services.provenance import ai_generated_from_source
from persona_api.workspace_paths import persona_prefix

if TYPE_CHECKING:
    from persona_api.storage import FileStorage

router = APIRouter(prefix="/v1/personas", tags=["artifacts"])
_log = get_logger("api.artifacts")

# Mirror image_service._EXT_MEDIA_TYPES for content-type derivation. Kept local
# so this route doesn't import a private symbol.
_EXT_MEDIA_TYPES: dict[str, str] = {
    # images
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    # documents
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    # data
    ".json": "application/json",
    ".parquet": "application/vnd.apache.parquet",
}


def _media_type_for(path: Path) -> str:
    """Derive a media type from the file extension.

    Defaults to ``application/octet-stream`` for unknown extensions so the
    response shape is always well-formed (clients can still display by
    filename + size).
    """
    return _EXT_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _ensure_persona_visible(request: Request, persona_id: str) -> None:
    """Pre-flight RLS check: persona must be visible under the caller's scope.

    Mirrors the per-endpoint pattern used by :mod:`routes.uploads` and
    :mod:`routes.conversations`. Cross-tenant persona id → 404 via the
    standard handler. Blocks cross-tenant artifact enumeration before any
    workspace I/O.
    """
    persona_service.get_persona(rls_engine=request.app.state.rls_engine, persona_id=persona_id)


# Sidecar enumeration is delegated to is_any_sidecar (covers both F5 and Spec 14
# sidecars per the Phase 5 discovery — see artifact_metadata module docstring).


def _to_view(meta: WorkspaceArtifactMetadata | None) -> ArtifactMetadataView | None:
    if meta is None:
        return None
    return ArtifactMetadataView(
        source=meta.source,
        # Spec R3 (R3-D-4 / Art. 50): derive the disclosure from the stored source.
        ai_generated=ai_generated_from_source(meta.source),
        type=meta.type,
        producing_spec=meta.producing_spec,
        conversation_id=meta.conversation_id,
        created_at=meta.created_at,
        original_name=meta.original_name,
    )


def _matches_filters(
    *,
    meta: WorkspaceArtifactMetadata | None,
    ref: str,
    source: str | None,
    artifact_type: str | None,
    conversation_id: str | None,
    q: str | None,
) -> bool:
    """Whether an artifact row passes the requested filter combination.

    Filters that require metadata (source / type / conversation_id) skip
    rows with missing sidecars when set — so unmetadata'd legacy files
    appear only in unfiltered or q-only views. ``q`` matches against the
    ref path + the sidecar's ``original_name`` (case-insensitive substring).
    """
    if source is not None and (meta is None or meta.source != source):
        return False
    if artifact_type is not None and (meta is None or meta.type != artifact_type):
        return False
    if conversation_id is not None and (meta is None or meta.conversation_id != conversation_id):
        return False
    if q is not None and q != "":
        needle = q.lower()
        haystack_parts = [ref.lower()]
        if meta is not None and meta.original_name is not None:
            haystack_parts.append(meta.original_name.lower())
        if not any(needle in part for part in haystack_parts):
            return False
    return True


def _sort_key(item: tuple[str, WorkspaceArtifactMetadata | None, int]) -> tuple[float, str]:
    """Sort key for artifact rows: created_at DESC, ref ASC for stability.

    Uses the sidecar ``created_at`` when present; a metadata-less legacy artifact
    (R5-D-4: no mtime available through the backend abstraction) sorts as oldest
    (``0.0``) — such files appear only in unfiltered / q-only views anyway."""
    ref, meta, _size = item
    ts = meta.created_at.timestamp() if meta is not None else 0.0
    # Negate for DESC (Python's tuple sort is ASC); ref ASC ties as secondary.
    return (-ts, ref)


@router.get(
    "/{persona_id}/artifacts",
    response_model=ArtifactListResponse,
    dependencies=[Depends(rate_limit("default"))],
)
async def list_artifacts(
    persona_id: PersonaIdPath,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),  # noqa: ARG001 — RLS via contextvar
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    source: Literal["upload", "generated"] | None = Query(None),
    type: Literal["image", "chart", "doc", "data", "diagram"] | None = Query(None),  # noqa: A002
    conversation_id: str | None = Query(None, max_length=200),
    q: str | None = Query(None, max_length=200),
) -> ArtifactListResponse:
    """List the persona's workspace artifacts (D-F5-1).

    - Walks ``workspace_root/<owner_id>/<persona_id>/**`` for non-sidecar
      files; reads ``.meta.json`` sidecars where present.
    - Filters by source / type / conversation_id / q (all optional).
    - Sorts by ``created_at`` DESC, paginates by ``offset``/``limit``.
    - ``limit`` is hard-capped at 200 via Pydantic ``Query(le=200)`` —
      requesting more returns ``422`` with a structured error (NOT silent
      truncation), per D-F5-X-artifact-list-pagination.

    Cross-tenant persona ids return 404 via the pre-flight RLS check.
    """
    _ensure_persona_visible(request, persona_id)

    # R5-D-4: enumerate through the storage backend (local walk / S3 list_objects_v2)
    # so the Files view works on S3 too. Keys come back as ``{owner}/{persona}/…``;
    # ``ref`` strips that prefix to match the pre-R5 persona-root-relative form.
    file_storage: FileStorage = request.app.state.file_storage
    # Built through the one door for persona keys, ending at the persona's folder.
    strip = persona_prefix(user.id, persona_id)

    # Spec FV0 T9b (D-FV0-04): each file once, at its head. One query names the paths to
    # skip: non-head versions, and a conversation document's versions (its working copy
    # is listed). A by-name copy is skipped while it holds one of its file's versions.
    # Objects no file names (from before FV0) are listed as before.
    rls_engine = getattr(request.app.state, "rls_engine", None)
    files = (
        file_listing.listed_files(rls_engine=rls_engine, owner_id=user.id, persona_id=persona_id)
        if rls_engine is not None
        else file_listing.ListedFiles()
    )
    facts = files.facts
    # The copy of an attached document that is staged for the file tools is left out: the
    # document itself is in the list. Read once per conversation.
    copies: dict[str, dict[str, str]] = {}
    candidates: list[tuple[str, WorkspaceArtifactMetadata | None, int]] = []
    for obj in file_storage.list(strip):
        if is_any_sidecar(Path(obj.key)):
            continue
        ref = obj.key[len(strip) :] if obj.key.startswith(strip) else obj.key
        if ref in files.hidden:
            continue
        if ref in files.names and await asyncio.to_thread(
            files.is_copy, file_storage, ref, obj.size
        ):
            continue
        staged_in = _staging_conversation(ref)
        if staged_in is not None:
            if staged_in not in copies:
                copies[staged_in] = document_service.staged_copies(
                    file_storage=file_storage,
                    owner_id=user.id,
                    persona_id=persona_id,
                    conversation_id=staged_in,
                )
            if ref in copies[staged_in]:
                continue
        try:
            meta = read_sidecar(file_storage, obj.key)
        except (PersonaError, ValidationError):
            # Review B second pass, C-2: one sidecar that does not read never fails the
            # whole list; its object is listed without metadata, as one with none is.
            _log.warning("artifact metadata malformed; listed without it", ref=obj.key[:120])
            meta = None
        origins, homes = facts.get(ref, (set(), set()))
        if meta is not None and "uploaded" in origins and meta.source != "upload":
            # Review B third pass: a write-once sidecar is its path's first writer's. When
            # a user's upload shares the path, the path resolves to the upload, and it is
            # shown as one.
            meta = meta.model_copy(update={"source": "upload"})
        if ref in facts and meta is not None:
            # Each conversation whose file is at the path lists it, and only those (D-4):
            # the sidecar is the first writer's, the rows say where the files are now.
            # A file with no home conversation (a background run's) keeps the sidecar's.
            listed_in: str | None
            if conversation_id in homes:
                listed_in = conversation_id
            elif not homes or meta.conversation_id in homes:
                listed_in = meta.conversation_id
            else:
                listed_in = min(homes)
            meta = meta.model_copy(update={"conversation_id": listed_in})
        candidates.append((ref, meta, obj.size))

    filtered = [
        (ref, meta, size)
        for ref, meta, size in candidates
        if _matches_filters(
            meta=meta,
            ref=ref,
            source=source,
            artifact_type=type,
            conversation_id=conversation_id,
            q=q,
        )
    ]
    filtered.sort(key=_sort_key)

    total = len(filtered)
    window = filtered[offset : offset + limit]

    items = [
        ArtifactItem(
            ref=ref,
            size_bytes=size,
            media_type=_media_type_for(Path(ref)),
            metadata=_to_view(meta),
        )
        for ref, meta, size in window
    ]

    return ArtifactListResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=items,
    )


#: A picture of a scan's page, which an earlier version stored. Files lists each one, and it
#: can be deleted alone: nothing reads it any more. Written exactly as it is stored.
_SCAN_PAGE_REF = re.compile(r"conversations/[A-Za-z0-9_-]+/documents/[^/\\]+\.page-[0-9]{4}\.png")


def is_document_workspace_ref(ref: str) -> bool:
    """Whether ``ref`` points inside a conversation's attached-documents directory.

    ``conversations/<id>/documents/...``, after normalising ``.`` and ``..`` segments
    and doubled or backward slashes, so no spelling of the path slips past. The two
    directory names are compared case-folded (third security review, finding 16): on a
    case-insensitive filesystem, as community installs on macOS and Windows have,
    ``Conversations/c/Documents`` opens the same directory. Case folding is broader
    than any filesystem's case matching (``ſ`` folds to ``s``), so it refuses more,
    never less.
    """
    normalised = posixpath.normpath("/" + ref.replace("\\", "/")).lstrip("/")
    parts = normalised.split("/")
    return len(parts) >= 3 and fold(parts[0]) == "conversations" and fold(parts[2]) == "documents"


def _staging_conversation(ref: str) -> str | None:
    """The conversation whose documents are staged in the folder of ``ref``, if it is one.

    ``uploads/<id>/<name>``: see :func:`document_service.staged_document_path`.
    """
    parts = ref.split("/")
    return parts[1] if len(parts) == 3 and parts[0] == "uploads" else None


def _attached_document(
    file_storage: FileStorage, *, owner_id: str, persona_id: str, ref: str
) -> tuple[str, str] | None:
    """``(conversation_id, doc_ref)`` if ``ref`` is a file of an attached document.

    Either its own, ``conversations/<id>/documents/<doc_ref><ext>`` (its sidecar tells it from
    any other file in that folder, such as a page image), or the copy staged for the file tools.
    """
    staged_in = _staging_conversation(ref)
    if staged_in is not None:
        doc_ref = document_service.staged_copies(
            file_storage=file_storage,
            owner_id=owner_id,
            persona_id=persona_id,
            conversation_id=staged_in,
        ).get(ref)
        return None if doc_ref is None else (staged_in, doc_ref)
    parts = ref.split("/")
    if len(parts) != 4 or parts[0] != "conversations":
        return None
    if parts[2] != document_service.DOCUMENT_DIR_NAME:
        return None
    if not file_storage.exists(artifact_key(owner_id, persona_id, ref) + SPEC_14_SIDECAR_SUFFIX):
        return None
    return parts[1], PurePosixPath(parts[3]).stem


@router.delete(
    "/{persona_id}/artifacts/{ref:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(rate_limit("default"))],
)
async def delete_artifact(
    persona_id: PersonaIdPath,
    ref: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    conversation_id: str | None = Query(None, max_length=200),
) -> None:
    """Delete a workspace artifact (bytes + sidecar) per D-F5-X-artifact-delete-shape.

    Atomic invariant: bytes deleted BEFORE sidecar. A failure at the sidecar
    step surfaces 500 with structured detail so the operator can investigate;
    the bytes are already gone (ghost-sidecar state is recoverable).

    Cross-tenant persona ids return 404 via the pre-flight RLS check.
    """
    _ensure_persona_visible(request, persona_id)
    # Review B, B-H3: one spelling per path. A ref another spelling could alias is
    # refused (404), so the lookup below and the delete after it use the same string.
    ref = canonical_ref(ref)
    file_storage: FileStorage = request.app.state.file_storage
    rls_engine = getattr(request.app.state, "rls_engine", None)

    # An attached document is more than its bytes (text chunks, versions, the file tools'
    # copy), so it goes through the document removal, also when the copy is what was named:
    # on its own the copy would be staged again at the next message.
    document = _attached_document(file_storage, owner_id=user.id, persona_id=persona_id, ref=ref)
    if document is not None:
        document_conversation, doc_ref = document
        await asyncio.to_thread(
            document_service.remove_document,
            file_storage=file_storage,
            owner_id=user.id,
            persona_id=persona_id,
            conversation_id=document_conversation,
            doc_ref=doc_ref,
            document_store=request.app.state.build_document_store(),
            workspace_root=getattr(request.app.state, "workspace_root", None),
            rls_engine=rls_engine,
        )
        return
    if is_document_workspace_ref(ref) and _SCAN_PAGE_REF.fullmatch(ref) is None:
        # F3 (second review): anything else in a documents folder is a part of a document,
        # or a spelling of one that this disk may open. Deleting it alone would leave the
        # rest behind.
        raise HTTPException(
            status_code=409,
            detail={
                "error": "document_managed",
                "detail": "attached documents are removed with the document delete",
                "ref": ref[:120],
            },
        )

    # Spec FV0 T9b (D-FV0-04): a ref that names a file deletes the whole file (its rows,
    # and the bytes of every version no other file references). A ref no file names
    # keeps the behaviour below.
    if rls_engine is not None:
        outcome = file_lifecycle.delete_file_for_ref(
            rls_engine=rls_engine,
            file_storage=file_storage,
            owner_id=user.id,
            persona_id=persona_id,
            ref=ref,
            # The panel's conversation, when it sends one: on a path several files share,
            # the file deleted is that conversation's (D-FV0-23).
            conversation_id=conversation_id,
        )
        if outcome == "document":
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "document_managed",
                    "detail": "attached documents are removed with the document delete",
                    "ref": ref[:120],
                },
            )
        if outcome == "deleted":
            return

    # The key is built through the one door that keeps it inside this persona
    # (``../../<other owner>/...`` stays inside the workspace root, so the backend's own
    # check alone let it through). Then existence through the backend: LocalFileStorage.exists
    # runs resolve_sandbox_path + is_regular_file_nofollow (swapped symlink / missing is
    # False); S3 head_object. A refused ref is a 404, like a missing one.
    try:
        key = artifact_key(user.id, persona_id, ref)
        present = file_storage.exists(key)
    except SandboxViolationError as exc:
        raise PersonaNotFoundError(
            "artifact not found",
            context={"reason": "not_found", "ref": ref[:120]},
        ) from exc
    if not present:
        raise PersonaNotFoundError(
            "artifact not found",
            context={"reason": "not_found", "ref": ref[:120]},
        )

    def _remove() -> None:
        # Bytes-first per the atomicity invariant (D-F5-X-artifact-delete-shape).
        try:
            file_storage.delete(key)
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "workspace_consistency_error",
                    "phase": "delete_bytes",
                    "ref": ref[:120],
                },
            ) from exc
        # The F5 ``.f5.json`` sidecar is a sibling object: remove it after the bytes.
        try:
            file_storage.delete(key + SIDECAR_SUFFIX)
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "workspace_consistency_error",
                    "phase": "delete_sidecar",
                    "ref": ref[:120],
                    "bytes_already_deleted": True,
                },
            ) from exc

    if rls_engine is None:
        _remove()
        return
    # Review B, B-H3: a path a version names is never deleted by its ref here (whole
    # files go above, by the same canonical ref): an object is removed only under the
    # path's lock, after checking that no file references it in any letter case
    # (``remove_if_unreferenced``). An object under ``files/`` that no file names was left
    # by a write or a delete that failed, and goes like any other. A sidecar there is
    # never an object of its own: no row names it, though its version is still there.
    name = ref.rsplit("/", 1)[-1]
    if protected_path_reason(ref) == "version" and protected_name_reason(name) is not None:
        raise _file_managed(ref)
    removed = PostgresFileVersionStore(rls_engine, user.id).remove_if_unreferenced(
        persona_id, ref, _remove
    )
    if not removed:
        raise _file_managed(ref)


def _file_managed(ref: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "error": "file_managed",
            "detail": "these bytes belong to a file's versions; delete the file instead",
            "ref": ref[:120],
        },
    )


__all__ = ["is_document_workspace_ref", "router"]
