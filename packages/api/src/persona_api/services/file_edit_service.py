"""Editing a persona's file: the one entry point for both actors (Spec FV0 T10).

The persona's ``file_edit`` tool (T15) and the REST edit and rollback routes (T13) both call
:class:`FileEditService`. An edit runs in this order:

1. **Resolve** the file by id, or by a workspace ref (D-FV0-23's rule when a path is shared).
   A ref no file names yet registers lazily (D-FV0-02): a file from before FV0 in place, a
   pre-FV0 document with its bytes copied to ``files/`` first.
2. **Refuse before any worker starts** (D-FV0-08): a kind with no engine, an edit of another
   kind, a head larger than the kind's edit cap (from the row, before its bytes are read),
   a base that is not the head (D-FV0-19), and then the consent gate (T12's seam).
3. **Read** the head's bytes through ``FileStorage`` (D-FV0-18).
4. **Edit** in the worker pool, under the owner's admission and budget (T2's job contract,
   which also validates the reply). A refusal comes back as the contract's error, untouched.
   An edit that changed nothing records nothing.
5. **Put** the new bytes at ``files/<hash>/<name>``, with the head's F5 sidecar carried over
   (D-FV0-04), under the path's race lock, then **compare-and-set** the head and record the
   version with its provenance (D-FV0-20), in one transaction.
6. **The working copy** of a conversation document (re-plan 2(a)) is written through
   ``FileStorage``, only while this version is still the head.
7. **Audit** a user's edit (``file.edit``, D-FV0-20); a persona's edit is audited by its
   tool (T15).
8. **Publish** after commit, through the ``on_version`` hook (T14 attaches the
   ``file.version`` event, D-FV0-21). Nothing publishes on a stale base, a refusal or an
   edit that changed nothing.

A rollback (D-FV0-19) is the same path without the worker: the store's rollback, then the
working copy at version K's bytes, the audit and the publish.

The store and storage calls are synchronous (R9-122) and run off the event loop.
"""

from __future__ import annotations

import asyncio
import posixpath
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, Protocol

from persona.errors import PersonaNotFoundError, SandboxViolationError
from persona.files.errors import (
    FileTooLargeError,
    StaleFileVersionError,
    UnsupportedFileOperationError,
)
from persona.files.kinds import EDITABLE_KINDS
from persona.files.limits import edit_byte_cap
from persona.files.model import EditResult
from persona.logging import get_logger

from persona_api.services import audit_service, document_service
from persona_api.services.artifact_metadata import is_any_sidecar
from persona_api.services.artifact_storage import artifact_key, read_sidecar, write_sidecar
from persona_api.services.file_registry import VERSIONS_PREFIX, FileRegistrar, version_path
from persona_api.services.file_version_store import PostgresFileVersionStore

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.files.model import FileRef, FileVersion
    from persona.files.operations import FileEdit, Rollback
    from sqlalchemy import Engine

    from persona_api.document_worker.pool import FileEditOutcome
    from persona_api.storage import FileStorage

__all__ = [
    "REGISTRATION_ACTOR",
    "FileActor",
    "FileEditService",
    "FileEditor",
    "FileVersionNotice",
    "file_edit_service_for",
]

_log = get_logger("api.file_edit")

#: The component a lazy registration is recorded as (D-FV0-20, ``source='system'``).
REGISTRATION_ACTOR = "file_resolver"

#: The audit action of a user's edit or rollback (D-FV0-20, the upload route's precedent).
AUDIT_ACTION = "file.edit"


@dataclass(frozen=True)
class FileActor:
    """Who edits, for provenance (D-FV0-20): the user (``actor_id`` the user id) or the
    persona itself (``actor_id`` the persona id), and the conversation the edit came from."""

    source: Literal["user", "persona_self"]
    actor_id: str
    conversation_id: str | None = None


@dataclass(frozen=True)
class FileVersionNotice:
    """A new version, committed: what the ``file.version`` event carries (D-FV0-21)."""

    file_id: str
    version: int
    persona_id: str
    conversation_id: str | None


class FileEditor(Protocol):
    """The worker pool's edit job (T2): ``ProcessDocumentParser.edit_file``."""

    async def edit_file(
        self, data: bytes, *, edit: FileEdit, owner_id: str, extract_text: bool = False
    ) -> FileEditOutcome: ...


def _no_consent_gate(file: FileRef, actor: FileActor) -> None:
    """Until T12: every actor may edit. T12 refuses a persona's edit of an uploaded file
    without the ``file_edit_uploads`` grant (D-FV0-24) by passing its gate here."""
    _ = (file, actor)


class FileEditService:
    """Edits and rollbacks of a persona's files, for any owner (passed per call)."""

    def __init__(  # noqa: PLR0913 - the seams the edit runs through
        self,
        *,
        rls_engine: Engine,
        file_storage: FileStorage,
        editor: FileEditor,
        consent_gate: Callable[[FileRef, FileActor], None] = _no_consent_gate,
        on_version: Callable[[FileVersionNotice], None] | None = None,
    ) -> None:
        self._engine = rls_engine
        self._storage = file_storage
        self._editor = editor
        self._consent_gate = consent_gate
        self._on_version = on_version

    # ----- the entry points -----------------------------------------------------------------

    async def edit(
        self, *, owner_id: str, persona_id: str, file: str, edit: FileEdit, actor: FileActor
    ) -> EditResult:
        """Apply ``edit`` to the head of ``file`` (an id or a workspace ref).

        Returns the new head, or the unchanged head with ``changed`` false when the edit
        changed nothing (no version is recorded then).

        Raises:
            PersonaNotFoundError: No such file for this owner and persona.
            StaleFileVersionError: ``edit.base_version`` is not the head (carries it).
            FileTooLargeError: The head is larger than the kind's edit cap.
            UnsupportedFileOperationError, FileEditWouldDamageError: Refused (the
                worker's refusals come back as the contract's errors, untouched).
            FileEditConsentRequiredError: Refused by the consent gate (T12).
            DocumentParserUnavailableError, DocumentParserBusyError: As the pool's jobs.
        """
        target, head = await asyncio.to_thread(self._prepare, owner_id, persona_id, file, actor)
        if target.kind not in EDITABLE_KINDS:
            raise UnsupportedFileOperationError(kind=target.kind, reason="not_editable_kind")
        if edit.kind != target.kind:
            raise UnsupportedFileOperationError(kind=target.kind, reason="unknown_operation")
        if head.size_bytes > edit_byte_cap(target.kind):
            raise FileTooLargeError(kind=target.kind, size_bytes=head.size_bytes)
        if edit.base_version != target.head_version:
            raise StaleFileVersionError(
                file_id=target.file_id,
                base_version=edit.base_version,
                head_version=target.head_version,
            )
        self._consent_gate(target, actor)
        data = await asyncio.to_thread(
            self._storage.get, artifact_key(owner_id, persona_id, head.workspace_path)
        )
        outcome = await self._editor.edit_file(data, edit=edit, owner_id=owner_id)
        if not outcome.changed or outcome.data is None:
            return EditResult(file=target, version=head, changed=False)
        new_data = outcome.data
        result = await asyncio.to_thread(
            self._commit_edit, owner_id, persona_id, target, head, edit, new_data, actor
        )
        await asyncio.to_thread(self._after_commit, owner_id, result, new_data, actor, edit.kind)
        self._publish(result)
        return result

    async def rollback(
        self,
        *,
        owner_id: str,
        persona_id: str,
        file: str,
        rollback: Rollback,
        actor: FileActor,
    ) -> EditResult:
        """Make a new head with version ``rollback.to_version``'s bytes (D-FV0-19).

        Raises:
            PersonaNotFoundError: No such file, or no such earlier version.
            StaleFileVersionError: ``rollback.base_version`` is not the head.
            FileEditConsentRequiredError: Refused by the consent gate (T12).
        """
        target, _ = await asyncio.to_thread(self._prepare, owner_id, persona_id, file, actor)
        self._consent_gate(target, actor)
        result = await asyncio.to_thread(
            self._commit_rollback, owner_id, persona_id, target, rollback, actor
        )
        data = (
            await asyncio.to_thread(
                self._storage.get,
                artifact_key(owner_id, persona_id, result.version.workspace_path),
            )
            if result.file.document_ref is not None
            else None
        )
        await asyncio.to_thread(self._after_commit, owner_id, result, data, actor, "rollback")
        self._publish(result)
        return result

    def resolve(
        self, *, owner_id: str, persona_id: str, file: str, conversation_id: str | None = None
    ) -> FileRef:
        """The file ``file`` names (an id or a workspace ref), registering a ref no file
        names yet (D-FV0-02). Synchronous: T13's resolve route calls it off the loop.

        Raises:
            PersonaNotFoundError: Nothing this owner and persona can see.
        """
        store = PostgresFileVersionStore(self._engine, owner_id)
        if _is_file_id(file):
            found = store.get_file(file)
            if found.persona_id != persona_id:
                raise _not_found(file)
            return found
        ref = _normalised(file)
        file_id = store.file_for_ref(persona_id, ref, conversation_id)
        if file_id is None:
            file_id = self._register(owner_id, persona_id, ref)
        return store.get_file(file_id)

    # ----- the steps ------------------------------------------------------------------------

    def _prepare(
        self, owner_id: str, persona_id: str, file: str, actor: FileActor
    ) -> tuple[FileRef, FileVersion]:
        target = self.resolve(
            owner_id=owner_id,
            persona_id=persona_id,
            file=file,
            conversation_id=actor.conversation_id,
        )
        store = PostgresFileVersionStore(self._engine, owner_id)
        return target, store.version(target.file_id, target.head_version)

    def _commit_edit(  # noqa: PLR0913 - the edit and what it is recorded with
        self,
        owner_id: str,
        persona_id: str,
        target: FileRef,
        head: FileVersion,
        edit: FileEdit,
        data: bytes,
        actor: FileActor,
    ) -> EditResult:
        """Put the new bytes (and the head's sidecar) under the path's lock, then the
        compare-and-set and the version row, in one transaction."""
        registrar = self._registrar(owner_id, persona_id)
        content = registrar.content_at(version_path(data, target.display_name), data)
        put_bytes = registrar.putter(content.workspace_path, data, media_type=target.media_type)
        sidecar = read_sidecar(
            self._storage, artifact_key(owner_id, persona_id, head.workspace_path)
        )
        new_key = artifact_key(owner_id, persona_id, content.workspace_path)

        def put() -> None:
            put_bytes()
            if sidecar is not None:  # the head's sidecar, with each new version (D-FV0-04)
                write_sidecar(self._storage, new_key, sidecar)

        return registrar.store.append_version(
            target.file_id,
            base_version=edit.base_version,
            content=content,
            source=actor.source,
            actor=actor.actor_id,
            conversation_id=registrar.home(actor.conversation_id),
            operations=tuple(op.model_dump(mode="json") for op in edit.operations),
            put=put,
        )

    def _commit_rollback(
        self,
        owner_id: str,
        persona_id: str,
        target: FileRef,
        rollback: Rollback,
        actor: FileActor,
    ) -> EditResult:
        registrar = self._registrar(owner_id, persona_id)
        return registrar.store.rollback(
            target.file_id,
            base_version=rollback.base_version,
            to_version=rollback.to_version,
            source=actor.source,
            actor=actor.actor_id,
            conversation_id=registrar.home(actor.conversation_id),
        )

    def _after_commit(
        self,
        owner_id: str,
        result: EditResult,
        data: bytes | None,
        actor: FileActor,
        what: str,
    ) -> None:
        """The working copy, then the audit row. Both after commit: a stale or refused
        edit never reaches here."""
        if data is not None:
            self._write_working_copy(owner_id, result, data)
        if actor.source == "user":
            metadata = {
                "persona_id": result.file.persona_id,
                "version": str(result.version.version),
                "kind": result.file.kind,
                "edit": what,
            }
            if result.version.restored_from is not None:
                metadata["restored_from"] = str(result.version.restored_from)
            audit_service.record(
                engine=self._engine,
                user_id=owner_id,
                action=AUDIT_ACTION,
                target=result.file.file_id,
                metadata=metadata,
            )

    def _write_working_copy(self, owner_id: str, result: EditResult, data: bytes) -> None:
        """A conversation document's working copy (re-plan 2(a)): its original's exact name,
        found from its ``.meta.json``. Written only while this version is the head, so
        two edits leave it at the later one's bytes. A document deleted meanwhile has
        none. Its text and ``.meta.json`` follow the edit in T11."""
        file = result.file
        if file.document_ref is None or file.conversation_id is None:
            return
        document = document_service.find_document(
            file_storage=self._storage,
            owner_id=owner_id,
            persona_id=file.persona_id,
            conversation_id=file.conversation_id,
            doc_ref=file.document_ref,
        )
        key = (
            document_service.document_original_key(
                document,
                owner_id=owner_id,
                persona_id=file.persona_id,
                conversation_id=file.conversation_id,
            )
            if document is not None
            else None
        )
        if key is None:
            return
        prefix = artifact_key(owner_id, file.persona_id, "")
        PostgresFileVersionStore(self._engine, owner_id).write_if_head(
            file.persona_id,
            file.file_id,
            result.version.version,
            key.removeprefix(prefix),
            lambda: self._storage.put(key, data, content_type=file.media_type),
        )

    def _publish(self, result: EditResult) -> None:
        """After commit only. A failing hook never undoes or fails the edit."""
        if self._on_version is None:
            return
        notice = FileVersionNotice(
            file_id=result.file.file_id,
            version=result.version.version,
            persona_id=result.file.persona_id,
            conversation_id=result.file.conversation_id,
        )
        try:
            self._on_version(notice)
        except Exception:  # noqa: BLE001 - the version is committed; the event is a ping
            _log.warning("could not publish file version {} of {}", notice.version, notice.file_id)

    # ----- lazy registration ----------------------------------------------------------------

    def _register(self, owner_id: str, persona_id: str, ref: str) -> str:
        """Register the file a ref names that no file names yet (D-FV0-02), or refuse."""
        if ref.split("/", 1)[0] == VERSIONS_PREFIX or is_any_sidecar(Path(ref)):
            raise _not_found(ref)  # version bytes no row names, or a sidecar: no file
        registrar = self._registrar(owner_id, persona_id)
        if document := _document_parts(ref):
            return self._register_document(owner_id, persona_id, ref, *document)
        key = artifact_key(owner_id, persona_id, ref)
        try:
            present = self._storage.exists(key)
        except SandboxViolationError:
            present = False
        if not present:
            raise _not_found(ref)
        meta = read_sidecar(self._storage, key)
        # Without a sidecar the origin is unknown: ``uploaded`` is the one the consent gate
        # guards (D-FV0-24), so an unknown file is never treated as the persona's own.
        origin: Literal["produced", "uploaded"] = (
            "produced" if meta is not None and meta.source == "generated" else "uploaded"
        )
        return registrar.register_legacy(
            ref,
            name=PurePosixPath(ref).name,
            origin=origin,
            source="system",
            actor=REGISTRATION_ACTOR,
            conversation_id=registrar.home(meta.conversation_id if meta is not None else None),
        ).file.file_id

    def _register_document(
        self, owner_id: str, persona_id: str, ref: str, conversation_id: str, name: str
    ) -> str:
        """A conversation document: found by its document key (its working copy is not a
        version path), or, from before FV0, registered with its bytes copied to ``files/``.
        Only the document's own original is its file; a page image or another name in the
        directory is not."""
        doc_ref = name.split(".", 1)[0]
        document = document_service.find_document(
            file_storage=self._storage,
            owner_id=owner_id,
            persona_id=persona_id,
            conversation_id=conversation_id,
            doc_ref=doc_ref,
        )
        original = (
            document_service.document_original_key(
                document,
                owner_id=owner_id,
                persona_id=persona_id,
                conversation_id=conversation_id,
            )
            if document is not None
            else None
        )
        if document is None or original != artifact_key(owner_id, persona_id, ref):
            raise _not_found(ref)
        store = PostgresFileVersionStore(self._engine, owner_id)
        found = store.file_for_document(persona_id, conversation_id, doc_ref)
        if found is not None:
            return found
        return (
            self._registrar(owner_id, persona_id)
            .register_legacy(
                ref,
                name=document.filename,
                origin="uploaded",
                source="system",
                actor=REGISTRATION_ACTOR,
                conversation_id=conversation_id,
                document_ref=doc_ref,
                copy=True,
            )
            .file.file_id
        )

    def _registrar(self, owner_id: str, persona_id: str) -> FileRegistrar:
        return FileRegistrar(
            rls_engine=self._engine,
            file_storage=self._storage,
            owner_id=owner_id,
            persona_id=persona_id,
        )


def file_edit_service_for(
    state: object,
    *,
    consent_gate: Callable[[FileRef, FileActor], None] = _no_consent_gate,
    on_version: Callable[[FileVersionNotice], None] | None = None,
) -> FileEditService | None:
    """The edit service over an app's ``state`` (its owner-scoped engine, storage and
    worker pool), or ``None`` when the app has no engine (as :func:`registrar_for`)."""
    engine = getattr(state, "rls_engine", None)
    storage = getattr(state, "file_storage", None)
    editor = getattr(state, "document_parser", None)
    if engine is None or storage is None or editor is None:
        return None
    return FileEditService(
        rls_engine=engine,
        file_storage=storage,
        editor=editor,
        consent_gate=consent_gate,
        on_version=on_version,
    )


def _is_file_id(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _normalised(ref: str) -> str:
    """A workspace-relative ref with ``.``, ``..``, doubled and backward slashes resolved,
    so every spelling of one path is one legacy ref; nothing above the workspace."""
    if "\x00" in ref:
        raise _not_found(ref)
    normalised = posixpath.normpath("/" + ref.replace("\\", "/")).lstrip("/")
    if normalised in {"", "."}:
        raise _not_found(ref)
    return normalised


def _document_parts(ref: str) -> tuple[str, str] | None:
    """``(conversation id, name)`` for ``conversations/<id>/documents/<name>``, else
    ``None``. The two directory names are compared case-folded, as the artifact routes do
    (third security review, finding 16), and any spelling but the exact one is refused, so
    no case variant reaches a document's bytes as a plain file."""
    parts = ref.split("/")
    if not (
        len(parts) >= 3  # noqa: PLR2004 - conversations/<id>/documents
        and parts[0].casefold() == "conversations"
        and parts[2].casefold() == "documents"
    ):
        return None
    if len(parts) != 4 or parts[0] != "conversations" or parts[2] != "documents":  # noqa: PLR2004
        raise _not_found(ref)
    return parts[1], parts[3]


def _not_found(ref: str) -> PersonaNotFoundError:
    return PersonaNotFoundError("That file was not found.", context={"ref": ref[:120]})
