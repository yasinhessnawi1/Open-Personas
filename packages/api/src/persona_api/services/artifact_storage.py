"""Workspace-artifact I/O through the FileStorage seam (Spec R5, R5-D-4).

The producer families (imagegen / image_service / document upload /
workspace_persister) and the serve/list paths used to resolve a path under the
per-persona sandbox root and write/read bytes inline with ``O_NOFOLLOW``. R5
routes them through ``app.state.file_storage`` instead, so an S3 backend lifts
the Fly-volume single-Machine pin. This module is the thin adapter:

- ``artifact_key`` builds the logical key ``{owner}/{persona}/{relative}`` — the
  key the ``LocalFileStorage`` resolves under the workspace root (byte-identical
  to the old ``sandbox_root / relative``) and the ``S3FileStorage`` uses as the
  object key.
- ``write_sidecar`` / ``read_sidecar`` route the ``.f5.json`` F5 sidecar through
  the SAME backend as a **sibling object** (R5-D-4), so artifact-listing works on
  S3. Writes are best-effort (a sidecar failure never fails the persist — the
  bytes are the deliverable) and write-once (Review B third pass, D-1); reads treat
  a missing sidecar as ``None``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona_api.services.artifact_metadata import (
    SIDECAR_SUFFIX,
    WorkspaceArtifactMetadata,
)
from persona_api.workspace_paths import persona_key

if TYPE_CHECKING:
    from persona_api.storage import FileStorage

__all__ = ["artifact_key", "put_once", "read_sidecar", "write_sidecar"]


def artifact_key(owner_id: str, persona_id: str, relative: str) -> str:
    """The logical storage key for a persona-scoped workspace-relative path.

    Refuses (``SandboxViolationError``) a relative path that would leave the persona, an
    owner or persona that is not one name: see :func:`persona_api.workspace_paths.persona_key`.
    """
    return persona_key(owner_id, persona_id, relative)


def put_once(
    storage: FileStorage, key: str, data: bytes, *, content_type: str | None = None
) -> bool:
    """Store ``data`` at a path named by its content, unless it is there already. Returns
    whether it was stored now.

    Such a path may be a file's version, and those bytes the only copy. So they are never
    written over by the same bytes, and anything else there (what a crash left) is replaced
    whole: a full disk or a crash in the middle leaves what was there."""
    if storage.exists(key) and storage.get(key) == data:
        return False
    storage.put_atomic(key, data, content_type=content_type)
    return True


def write_sidecar(storage: FileStorage, key: str, meta: WorkspaceArtifactMetadata) -> bool:
    """Create the F5 ``.f5.json`` sidecar of ``key`` as a sibling object, **only when it
    has none** (Review B third pass, D-1). Every F5 sidecar write goes through here.

    Sidecars are write-once: nothing rewrites an existing one. A path is content-
    addressed or by-name and owned by its first writer; a changed version gets a new
    path, so it never needs to rewrite one. The create is atomic in the backend
    (``O_EXCL`` locally, a conditional put on S3), so two writers racing on one path
    cannot both write. Returns whether this call created it. A failure is suppressed
    and reads as ``False``: the sidecar is enrichment, not the deliverable."""
    sidecar_key = key + SIDECAR_SUFFIX
    payload = meta.model_dump_json().encode("utf-8")
    create = getattr(storage, "put_if_absent", None)
    try:
        if create is not None:
            return bool(create(sidecar_key, payload, content_type="application/json"))
        # A storage without an atomic create (a test double): the same rule, checked.
        if storage.exists(sidecar_key):
            return False
        storage.put(sidecar_key, payload, content_type="application/json")
    except Exception:  # noqa: BLE001 - enrichment; the bytes are the deliverable
        return False
    return True


def read_sidecar(storage: FileStorage, key: str) -> WorkspaceArtifactMetadata | None:
    """Read the F5 sidecar for ``key``; ``None`` when absent.

    Raises ``pydantic.ValidationError`` on a malformed sidecar (surfacing the
    bug, as the Path-based ``read_artifact_sidecar`` does)."""
    sidecar_key = key + SIDECAR_SUFFIX
    if not storage.exists(sidecar_key):
        return None
    return WorkspaceArtifactMetadata.model_validate_json(storage.get(sidecar_key).decode("utf-8"))
