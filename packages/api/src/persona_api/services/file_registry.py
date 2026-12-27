"""Registering a file's version 1 where it comes in (Spec FV0 T9a, D-FV0-01 and D-FV0-02).

Every producer that brings a file into a persona's world records it here, through the T8
store (:class:`~persona_api.services.file_version_store.PostgresFileVersionStore`), so
ownership and RLS hold the same way for all of them:

- **Bytes that already sit at a content-addressed, immutable path** (``uploads/<hash><ext>``,
  written by ``WorkspaceDirPersister``, the image upload and image generation) are
  recorded where they are (:meth:`FileRegistrar.register_at`): nothing is copied.
- **Bytes that sit at a mutable or by-name path** (a document's working copy, a
  code-execution file, a task attachment, a Turn-into-file document) are put at
  ``files/<blake2b-16>/<name>`` through ``FileStorage`` (D-FV0-18) and recorded
  (:meth:`FileRegistrar.register_new`). The 32-hex directory makes the path unique per
  content; the name keeps the card's human name.
- **Files from before FV0** register the first time they are resolved, inspected or edited
  (:meth:`FileRegistrar.register_legacy`): version 1 is the existing path, recorded once
  however many first resolves race.

Every put runs inside the store's transaction, under the path's race lock (T10's ruling):
take the lock, check, insert the rows, put the bytes, commit. A refused file stores nothing,
and one that fails after its put is taken back (:class:`VersionBytes`). A delete of another
file that named the same content-addressed bytes takes the same lock to check and remove
them, so it either sees this file's row (and keeps the bytes) or ran first (and this put
restores them).

A version's bytes are written once: a path that already holds them is left alone, and
anything else goes in whole or not at all
(:func:`~persona_api.services.artifact_storage.put_once`), so no later write, crash or full
disk damages a stored version.
"""

from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from persona.errors import PersonaError, SandboxViolationError
from persona.files.kinds import kind_for_name
from persona.files.model import VersionContent
from persona.files.paths import (
    PROTECTED_PATH_SENTENCE,
    NonCanonicalRefError,
    canonical_ref,
    protected_name_reason,
)
from persona.media_types import media_type_for

from persona_api.services.artifact_metadata import SIDECAR_SUFFIX
from persona_api.services.artifact_storage import (
    artifact_key,
    put_once,
    read_sidecar,
    write_sidecar,
)
from persona_api.services.file_version_store import PostgresFileVersionStore

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.files.model import EditResult, FileOrigin, VersionSource
    from sqlalchemy import Engine

    from persona_api.storage import FileStorage

__all__ = [
    "VERSIONS_PREFIX",
    "FileRegistrar",
    "ProtectedNameError",
    "VersionBytes",
    "clean_name",
    "content_hash",
    "registrar_for",
    "stored_hash",
    "version_path",
]

#: Where versioned bytes live in a persona's workspace (D-FV0-01).
VERSIONS_PREFIX = "files"

_MAX_NAME = 255


def content_hash(data: bytes) -> str:
    """``blake2b(data, digest_size=16)`` as 32 lowercase hex digits (the contract's hash)."""
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def stored_hash(storage: FileStorage, key: str) -> str | None:
    """The :func:`content_hash` of the object at ``key``, or ``None`` when there is none."""
    try:
        return content_hash(storage.get(key)) if storage.exists(key) else None
    except SandboxViolationError:
        return None


def clean_name(name: str) -> str:
    """The display name a version's path ends in: the last path segment, with no control
    character, at most 255 characters, never empty."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(c for c in base if ord(c) >= 32 and c != "\x7f").strip()
    if cleaned in {"", ".", ".."}:
        cleaned = "file"
    if len(cleaned) > _MAX_NAME:
        suffix = PurePosixPath(cleaned).suffix[:16]
        cleaned = cleaned[: _MAX_NAME - len(suffix)] + suffix
    return cleaned


class ProtectedNameError(PersonaError):
    """A persona's file would be saved under a name only ``file_edit`` may write: the
    name the version path really ends in, after cleaning, is a sidecar's (Review B second
    pass, C-2), or not a plain ref. Nothing was put or recorded."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(PROTECTED_PATH_SENTENCE, context={"reason": reason, "ref": path[:120]})
        self.reason = reason


def _persona_path_refusal(path: str) -> str | None:
    """Why a persona's new version may not be saved at ``path``, its final storage key
    relative to the workspace, or ``None``."""
    try:
        canonical_ref(path)
    except NonCanonicalRefError as exc:
        return exc.reason
    return protected_name_reason(PurePosixPath(path).name)


def version_path(data: bytes, name: str) -> str:
    """The workspace-relative path of a version: ``files/<hash>/<name>``."""
    return f"{VERSIONS_PREFIX}/{content_hash(data)}/{clean_name(name)}"


class VersionBytes:
    """One version's bytes on their way into storage: what the version store runs, under
    the path's lock, to :meth:`put` them, and to :meth:`discard` them if the version is not
    recorded after all. ``then`` runs right after the put (a sidecar's write)."""

    def __init__(
        self,
        storage: FileStorage,
        key: str,
        data: bytes,
        *,
        media_type: str,
        then: Callable[[], object] | None = None,
    ) -> None:
        self._storage = storage
        self._key = key
        self._data = data
        self._media_type = media_type
        self._then = then
        self._created = False

    def put(self) -> None:
        """Store the bytes, unless they are there already."""
        self._created = put_once(
            self._storage, self._key, self._data, content_type=self._media_type
        )
        if self._then is not None:
            self._then()

    def discard(self) -> None:
        """Remove what :meth:`put` stored, never bytes that were there before it."""
        if self._created:
            self._storage.delete(self._key)
            self._storage.delete(self._key + SIDECAR_SUFFIX)


class FileRegistrar:
    """Registers files for one owner and persona, through the T8 store."""

    def __init__(
        self, *, rls_engine: Engine, file_storage: FileStorage, owner_id: str, persona_id: str
    ) -> None:
        self._engine = rls_engine
        self._store = PostgresFileVersionStore(rls_engine, owner_id)
        self._storage = file_storage
        self._owner = owner_id
        self._persona = persona_id

    @property
    def store(self) -> PostgresFileVersionStore:
        return self._store

    def home(self, conversation_id: str | None) -> str | None:
        """The conversation a produced file belongs to: ``conversation_id`` if it is this
        persona's conversation, else none (a background run's context names the run)."""
        return self._store.conversation_of(self._persona, conversation_id)

    def forget_document(self, conversation_id: str, doc_ref: str) -> None:
        """Delete the file recorded for a document that could not be stored after all."""
        from persona_api.services import file_lifecycle  # noqa: PLC0415 - no import cycle

        file_lifecycle.delete_document_files(
            rls_engine=self._engine,
            file_storage=self._storage,
            owner_id=self._owner,
            persona_id=self._persona,
            conversation_id=conversation_id,
            doc_ref=doc_ref,
        )

    def put_version(
        self, data: bytes, name: str, *, media_type: str | None = None
    ) -> VersionContent:
        """Put ``data`` at ``files/<hash>/<name>`` through ``FileStorage`` (D-FV0-18), now.
        Registration hands :meth:`bytes_for` to the store instead, under the race lock."""
        content = self.content_at(version_path(data, name), data)
        media = media_type or _media_type(name)
        self.bytes_for(content.workspace_path, data, media_type=media).put()
        return content

    @staticmethod
    def content_at(relative: str, data: bytes) -> VersionContent:
        """The version content of ``data`` at the workspace-relative ``relative``."""
        return VersionContent(
            workspace_path=relative, content_hash=content_hash(data), size_bytes=len(data)
        )

    def bytes_for(
        self,
        relative: str,
        data: bytes,
        *,
        media_type: str,
        then: Callable[[], object] | None = None,
    ) -> VersionBytes:
        """``data`` for the version path ``relative``, for the store to put inside its
        transaction, under the path's lock."""
        key = artifact_key(self._owner, self._persona, relative)
        return VersionBytes(self._storage, key, data, media_type=media_type, then=then)

    def register_new(  # noqa: PLR0913 - a file's identity and provenance
        self,
        data: bytes,
        *,
        name: str,
        origin: FileOrigin,
        source: VersionSource,
        actor: str,
        media_type: str | None = None,
        conversation_id: str | None = None,
        document_ref: str | None = None,
        kind_other: bool = False,
        then: Callable[[str], object] | None = None,
    ) -> EditResult:
        """Put ``data`` at ``files/<hash>/<name>`` and record it as a new file. ``then``
        gets the version's workspace path and runs right after the put, under the same
        lock (a producer's F5 sidecar)."""
        content = self.content_at(version_path(data, name), data)
        return self._create(
            content,
            data,
            name=name,
            origin=origin,
            source=source,
            actor=actor,
            media_type=media_type,
            conversation_id=conversation_id,
            document_ref=document_ref,
            kind_other=kind_other,
            then=None if then is None else (lambda: then(content.workspace_path)),
        )

    def register_at(  # noqa: PLR0913 - a file's identity and provenance
        self,
        relative: str,
        data: bytes,
        *,
        name: str,
        origin: FileOrigin,
        source: VersionSource,
        actor: str,
        media_type: str | None = None,
        conversation_id: str | None = None,
        kind_other: bool = False,
        then: Callable[[], object] | None = None,
    ) -> EditResult:
        """Record bytes at a content-addressed, immutable ``relative`` path. They are put
        there under the race lock (the same bytes at the same path), so a racing delete
        that removed them cannot leave this file's version without them. ``then`` runs
        right after that put, under the same lock (a producer's F5 sidecar)."""
        return self._create(
            self.content_at(relative, data),
            data,
            name=name,
            origin=origin,
            source=source,
            actor=actor,
            media_type=media_type,
            conversation_id=conversation_id,
            document_ref=None,
            kind_other=kind_other,
            then=then,
        )

    def register_legacy(  # noqa: PLR0913 - a file's identity and provenance
        self,
        ref: str,
        *,
        name: str,
        origin: FileOrigin,
        source: VersionSource,
        actor: str,
        media_type: str | None = None,
        conversation_id: str | None = None,
        document_ref: str | None = None,
        copy: bool = False,
        exclusive_path: bool = False,
    ) -> EditResult:
        """Register a file from before FV0 the first time it is met (D-FV0-02).

        ``ref`` is its existing workspace-relative path. Version 1 points at it, unless
        ``copy`` (a pre-FV0 T0 document, whose path is the head's working copy and will be
        overwritten by an edit, or any by-name path, which may change: Review B, B-M1):
        then its bytes are put at ``files/<hash>/<name>`` first.
        Idempotent and race-safe: the store's ``register_legacy``. Under the race lock the
        copy is put; a path recorded in place is content-addressed, and is put back only if
        a racing delete removed it. ``exclusive_path`` is as for the store's.
        """
        key = artifact_key(self._owner, self._persona, ref)
        data = self._storage.get(key)
        media = media_type or _media_type(name)
        content = self.content_at(version_path(data, name) if copy else ref, data)
        # A copied file keeps its F5 sidecar beside version 1, so the Files list still
        # shows it in its conversation (D-FV0-04). Listing only: origin never comes
        # from a sidecar (Review B, B-H2).
        sidecar = read_sidecar(self._storage, key) if copy and document_ref is None else None
        sidecar_key = artifact_key(self._owner, self._persona, content.workspace_path)
        stored = self.bytes_for(
            content.workspace_path,
            data,
            media_type=media,
            then=None
            if sidecar is None
            else (lambda: write_sidecar(self._storage, sidecar_key, sidecar)),
        )
        return self._store.register_legacy(
            persona_id=self._persona,
            legacy_ref=ref,
            origin=origin,
            kind=kind_for_name(name),
            display_name=clean_name(name),
            media_type=media,
            content=content,
            source=source,
            actor=actor,
            conversation_id=conversation_id,
            document_ref=document_ref,
            put=stored.put,
            discard=stored.discard,
            exclusive_path=exclusive_path,
        )

    def _create(  # noqa: PLR0913 - a file's identity and provenance
        self,
        content: VersionContent,
        data: bytes,
        *,
        name: str,
        origin: FileOrigin,
        source: VersionSource,
        actor: str,
        media_type: str | None,
        conversation_id: str | None,
        document_ref: str | None,
        kind_other: bool,
        then: Callable[[], object] | None = None,
    ) -> EditResult:
        """Every new file is recorded here. A persona's own write (``persona_self``) is
        judged on its final storage key (Review B second pass): its name is never a
        sidecar's (C-2), and it never lands on a path another file's version uses (C-3,
        :class:`~persona_api.services.file_version_store.PathInUseError`)."""
        persona_write = source == "persona_self"
        if persona_write:
            refused = _persona_path_refusal(content.workspace_path)
            if refused is not None:
                raise ProtectedNameError(content.workspace_path, refused)
        media = media_type or _media_type(name)
        stored = self.bytes_for(content.workspace_path, data, media_type=media, then=then)
        return self._store.create_file(
            persona_id=self._persona,
            origin=origin,
            kind="other" if kind_other else kind_for_name(name),
            display_name=clean_name(name),
            media_type=media,
            content=content,
            source=source,
            actor=actor,
            conversation_id=conversation_id,
            document_ref=document_ref,
            put=stored.put,
            discard=stored.discard,
            exclusive_path=persona_write,
        )


def _media_type(name: str) -> str:
    return media_type_for(name)


def registrar_for(state: object, *, owner_id: str, persona_id: str) -> FileRegistrar | None:
    """The registrar for an app's ``state`` (its owner-scoped engine and storage), or
    ``None`` when the app has no engine (a unit test that set ``rls_engine`` to ``None``;
    a served app always has one, Postgres or the community SQLite)."""
    engine = getattr(state, "rls_engine", None)
    storage = getattr(state, "file_storage", None)
    if engine is None or storage is None:
        return None
    return FileRegistrar(
        rls_engine=engine, file_storage=storage, owner_id=owner_id, persona_id=persona_id
    )
