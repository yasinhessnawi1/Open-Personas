"""Editing a persona's file: the one entry point for both actors (Spec FV0 T10).

The persona's ``file_edit`` tool (T15) and the REST edit and rollback routes (T13) both call
:class:`FileEditService`. An edit runs in this order:

1. **Resolve** the file by id, or by a workspace ref (D-FV0-23's rule when a path is shared).
   A ref no file names yet registers lazily (D-FV0-02): a file from before FV0 in place, a
   pre-FV0 document with its bytes copied to ``files/`` first. A name the persona's own
   tools write names what is there now (:mod:`~persona_api.services.file_names`).
2. **Refuse before any worker starts** (D-FV0-08): a kind with no engine, an edit of another
   kind, a head larger than the kind's edit cap (from the row, before its bytes are read),
   a base that is not the head (D-FV0-19), and then the consent gate (T12, D-FV0-24:
   a persona's edit of an uploaded file needs the ``file_edit_uploads`` grant).
3. **Read** the head's bytes through ``FileStorage`` (D-FV0-18).
4. **Edit** in the worker pool, under the owner's admission and budget (T2's job contract,
   which also validates the reply). A refusal comes back as the contract's error, untouched.
   An edit that changed nothing records nothing.
5. **Compare-and-set** the head and record the version with its provenance (D-FV0-20), then
   **put** the new bytes at ``files/<hash>/<name>``, with the head's F5 sidecar carried over
   (D-FV0-04), in one transaction under the path's race lock: a stale edit stores nothing.
6. **The working copy** of a conversation document (re-plan 2(a)), or the persona's own name
   for a file it wrote, is written through ``FileStorage``, only while this version is still
   the head.
7. **Audit** a user's edit (``file.edit``, D-FV0-20); a persona's edit is audited by its
   tool (T15).
8. **Publish** after commit, through the ``on_version`` hook (T14 attaches the
   ``file.version`` event, D-FV0-21). Nothing publishes on a stale base, a refusal or an
   edit that changed nothing.

**From the commit on, the edit is saved** and is followed through: steps 5 to 8 finish even
when the caller is cancelled, and a failure after the commit is logged, never reported as a
failed edit. A document left behind its file's head that way is brought to it the next time
its ref is resolved (:meth:`FileEditService.open_ref`).

A rollback (D-FV0-19) is the same path without the worker: the store's rollback, then the
working copy at version K's bytes, the audit and the publish.

The store and storage calls are synchronous (R9-122) and run off the event loop.
"""

from __future__ import annotations

import asyncio
import functools
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, Protocol

from persona.documents.ingest import IngestStrategy, decide_strategy
from persona.errors import PersonaError, PersonaNotFoundError, SandboxViolationError
from persona.files.errors import (
    FileTooLargeError,
    StaleFileVersionError,
    UnsupportedFileOperationError,
)
from persona.files.kinds import EDITABLE_KINDS
from persona.files.limits import edit_byte_cap
from persona.files.model import EditResult, ResolvedRef
from persona.files.paths import canonical_ref, fold
from persona.logging import get_logger

from persona_api.middleware.rls_context import current_user_id
from persona_api.services import audit_service, document_service
from persona_api.services.artifact_metadata import is_any_sidecar
from persona_api.services.artifact_storage import artifact_key, read_sidecar, write_sidecar
from persona_api.services.document_index import run_fenced
from persona_api.services.file_edit_consent import UploadEditConsent
from persona_api.services.file_names import PersonaFileNames, is_persona_name
from persona_api.services.file_registry import (
    VERSIONS_PREFIX,
    FileRegistrar,
    clean_name,
    content_hash,
    version_path,
)
from persona_api.services.file_version_store import PathInUseError, PostgresFileVersionStore
from persona_api.workspace_paths import persona_prefix

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from persona.documents.parsers import ParseResult
    from persona.files.model import FileRef, FileVersion
    from persona.files.operations import FileEdit, Rollback
    from persona.stores.document_store import DocumentStore
    from sqlalchemy import Engine

    from persona_api.document_worker.admission import UploadLease
    from persona_api.document_worker.pool import FileEditOutcome, ParsePurpose
    from persona_api.services.document_index import DocumentIndexScheduler
    from persona_api.services.document_service import DocumentRef
    from persona_api.storage import FileStorage

__all__ = [
    "StagedCopyError",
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

#: How long a cancelled caller waits for a saved edit to be followed through. Past it the
#: work goes on by itself; a cancel is not held for as long as a stuck storage call.
FINISH_WAIT_SECONDS: float = 10.0


class StagedCopyError(PersonaError):
    """A ref naming the copy of a conversation document a turn stages for the tools: a
    working copy, never a file (D-FV0-02)."""

    def __init__(self, ref: str) -> None:
        super().__init__(
            "That path is a copy of a conversation document made for this persona's tools, "
            "not a file of its own: open or edit the document itself.",
            context={"reason": "staged_copy", "ref": ref[:120]},
        )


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
    #: Whose channel the event goes to (T14); not part of the event.
    owner_id: str = ""


class FileEditor(Protocol):
    """The worker pool (T2): its edit job, and its parse for a rolled-back document's
    text (``ProcessDocumentParser``)."""

    async def edit_file(
        self, data: bytes, *, edit: FileEdit, owner_id: str, extract_text: bool = False
    ) -> FileEditOutcome: ...

    async def parse(
        self,
        path: Path,
        *,
        owner_id: str,
        purpose: ParsePurpose,
        lease: UploadLease | None = None,
    ) -> ParseResult: ...


class _NoChunks:
    """The chunk store of an app without one: nothing to delete."""

    def delete_document(self, conversation_id: str, doc_ref: str) -> None:
        _ = (conversation_id, doc_ref)


def _refuse_too_long(parse_result: ParseResult | None) -> None:
    """Refuse a document's new text when an upload of it would be refused as too long.

    Before anything is committed: afterwards the document could not be stored as what its
    file now is.

    Raises:
        DocumentTooLongError: It holds more than is read of one document.
    """
    if parse_result is not None:
        decide_strategy(parse_result, doc_ref="")


class FileEditService:
    """Edits and rollbacks of a persona's files, for any owner (passed per call)."""

    def __init__(  # noqa: PLR0913 - the seams the edit runs through
        self,
        *,
        rls_engine: Engine,
        file_storage: FileStorage,
        editor: FileEditor,
        consent_gate: Callable[[str, FileRef, FileActor], None] | None = None,
        on_version: Callable[[FileVersionNotice], None] | None = None,
        document_store: Callable[[], DocumentStore] | None = None,
        index_scheduler: DocumentIndexScheduler | None = None,
    ) -> None:
        self._engine = rls_engine
        self._storage = file_storage
        self._editor = editor
        # The consent gate (T12, D-FV0-24): always the real one in the app
        # (:func:`file_edit_service_for` takes no other); a test may pass its own.
        self._consent_gate = consent_gate or UploadEditConsent(rls_engine)
        self._on_version = on_version
        self._document_store = document_store
        self._index_scheduler = index_scheduler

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
            DocumentTooLongError: A document would hold more than is read of one.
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
        await asyncio.to_thread(self._consent_gate, owner_id, target, actor)
        data = await asyncio.to_thread(
            self._storage.get, artifact_key(owner_id, persona_id, head.workspace_path)
        )
        # A document's new text comes back from the same job (re-plan 2(b)), for its index.
        outcome = await self._editor.edit_file(
            data, edit=edit, owner_id=owner_id, extract_text=target.document_ref is not None
        )
        if not outcome.changed or outcome.data is None:
            return EditResult(file=target, version=head, changed=False)
        new_data = outcome.data
        await asyncio.to_thread(_refuse_too_long, outcome.parse_result)
        return await _to_its_end(
            self._save(
                owner_id,
                functools.partial(
                    self._commit_edit, owner_id, persona_id, target, head, edit, new_data, actor
                ),
                data=new_data,
                parse_result=outcome.parse_result,
                actor=actor,
                what=edit.kind,
            )
        )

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
        await asyncio.to_thread(self._consent_gate, owner_id, target, actor)
        data: bytes | None = None
        parse_result: ParseResult | None = None
        if target.document_ref is not None:
            # A document's text is version K's again: parsed through the worker pool
            # before anything is committed, so a refused parse records nothing.
            earlier = await asyncio.to_thread(
                PostgresFileVersionStore(self._engine, owner_id).version,
                target.file_id,
                rollback.to_version,
            )
            data = await asyncio.to_thread(
                self._storage.get, artifact_key(owner_id, persona_id, earlier.workspace_path)
            )
            parse_result = await self._reparse(owner_id, data, target.display_name)
            await asyncio.to_thread(_refuse_too_long, parse_result)
        return await _to_its_end(
            self._save(
                owner_id,
                functools.partial(
                    self._commit_rollback, owner_id, persona_id, target, rollback, actor
                ),
                data=data,
                parse_result=parse_result,
                actor=actor,
                what="rollback",
            )
        )

    def resolve(
        self, *, owner_id: str, persona_id: str, file: str, conversation_id: str | None = None
    ) -> FileRef:
        """The file ``file`` names (an id or a workspace ref), registering a ref no file
        names yet (D-FV0-02). Synchronous: T13's resolve route calls it off the loop.

        Raises:
            PersonaNotFoundError: Nothing this owner and persona can see.
        """
        return self._resolve_ref(owner_id, persona_id, file, conversation_id)[0]

    def _resolve_ref(
        self, owner_id: str, persona_id: str, file: str, conversation_id: str | None
    ) -> tuple[FileRef, bool]:
        """The file, and whether it was found by its legacy ref (a by-name path from
        before FV0, recorded once and copied, Review B B-M1). A name only the persona's
        tools write is not one: it names the file at its head.

        Raises:
            NonCanonicalRefError: A ref not in its one canonical spelling (Review B, B-H3).
        """
        store = PostgresFileVersionStore(self._engine, owner_id)
        if _is_file_id(file):
            found = store.get_file(file)
            if found.persona_id != persona_id:
                raise _not_found(file)
            return found, False
        ref = canonical_ref(file)
        file_id = store.file_for_ref(persona_id, ref, conversation_id)
        if file_id is not None:
            return store.get_file(file_id), False
        if is_persona_name(ref):
            return self._named_by_the_persona(owner_id, persona_id, ref), False
        file_id = store.file_for_legacy_ref(persona_id, ref)
        if file_id is None:
            file_id = self._register(owner_id, persona_id, ref)
        return store.get_file(file_id), True

    def resolved(
        self, *, owner_id: str, persona_id: str, ref: str, conversation_id: str | None = None
    ) -> ResolvedRef:
        """What a workspace ref names (D-FV0-03): the file (registered lazily if need be),
        and the version the ref is, the latest one stored at that path; a document's
        working copy or a persona's own name, which is no version's path, is the head.
        Synchronous.

        Raises:
            PersonaNotFoundError: Nothing this owner and persona can see.
        """
        file, by_legacy_ref = self._resolve_ref(owner_id, persona_id, ref, conversation_id)
        at_path = PostgresFileVersionStore(self._engine, owner_id).version_at(file.file_id, ref)
        if at_path is not None:
            version = at_path
        elif by_legacy_ref and file.document_ref is None:
            version = 1  # a by-name ref from before FV0 is what version 1 copied
        else:
            version = file.head_version  # a working copy follows the head
        return ResolvedRef(file=file, version=version)

    async def open_ref(
        self, *, owner_id: str, persona_id: str, ref: str, conversation_id: str | None = None
    ) -> ResolvedRef:
        """:meth:`resolved`, and a document whose directory an earlier edit could not bring
        to its file's head is brought there now."""
        found = await asyncio.to_thread(
            functools.partial(
                self.resolved,
                owner_id=owner_id,
                persona_id=persona_id,
                ref=ref,
                conversation_id=conversation_id,
            )
        )
        if found.file.document_ref is not None:
            try:
                await self._repair_document(owner_id, found.file)
            except Exception:  # noqa: BLE001 - the file is found; its document stays behind
                _log.warning("could not bring a document to the head of {}", found.file.file_id)
        return found

    # ----- the steps ------------------------------------------------------------------------

    async def _save(
        self,
        owner_id: str,
        commit: Callable[[], EditResult],
        *,
        data: bytes | None,
        parse_result: ParseResult | None,
        actor: FileActor,
        what: str,
    ) -> EditResult:
        """Commit, then everything a committed version brings. Only ``commit`` can fail it."""
        result = await asyncio.to_thread(commit)
        rewritten = await asyncio.to_thread(
            self._after_commit, owner_id, result, data, parse_result, actor, what
        )
        await self._requeue(owner_id, result, rewritten)
        self._publish(owner_id, result)
        return result

    async def _repair_document(self, owner_id: str, file: FileRef) -> None:
        """Bring a document's directory to its file's head, if it is behind it."""
        if not await asyncio.to_thread(self._is_behind, owner_id, file):
            return
        store = PostgresFileVersionStore(self._engine, owner_id)
        head = await asyncio.to_thread(store.version, file.file_id, file.head_version)
        data = await asyncio.to_thread(
            self._storage.get, artifact_key(owner_id, file.persona_id, head.workspace_path)
        )
        parse_result = await self._reparse(owner_id, data, file.display_name)
        result = EditResult(file=file, version=head, changed=True)
        rewritten = await asyncio.to_thread(
            self._rewrite_document, owner_id, result, data, parse_result
        )
        await self._requeue(owner_id, result, rewritten)

    def _is_behind(self, owner_id: str, file: FileRef) -> bool:
        """Whether the document's ``.meta.json``, which a rewrite writes last, names an
        earlier version than the head (none is version 1, before any edit)."""
        document = document_service.find_document(
            file_storage=self._storage,
            owner_id=owner_id,
            persona_id=file.persona_id,
            conversation_id=str(file.conversation_id),
            doc_ref=str(file.document_ref),
        )
        return document is not None and (document.file_version or 1) < file.head_version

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
        """The compare-and-set and the version row, then the new bytes (and the head's
        sidecar), in one transaction under the path's lock."""
        registrar = self._registrar(owner_id, persona_id)
        content = registrar.content_at(version_path(data, target.display_name), data)
        sidecar = read_sidecar(
            self._storage, artifact_key(owner_id, persona_id, head.workspace_path)
        )
        new_key = artifact_key(owner_id, persona_id, content.workspace_path)

        def carry_sidecar() -> None:
            if sidecar is not None:  # the head's sidecar, with each new version (D-FV0-04)
                write_sidecar(self._storage, new_key, sidecar)

        stored = registrar.bytes_for(
            content.workspace_path, data, media_type=target.media_type, then=carry_sidecar
        )
        return registrar.store.append_version(
            target.file_id,
            base_version=edit.base_version,
            content=content,
            source=actor.source,
            actor=actor.actor_id,
            conversation_id=registrar.home(actor.conversation_id),
            operations=tuple(op.model_dump(mode="json") for op in edit.operations),
            put=stored.put,
            discard=stored.discard,
            # Review B third pass, D-1: a persona's edit never lands on a path an upload
            # or another producer's version uses.
            exclusive_path=actor.source == "persona_self",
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

    def _after_commit(  # noqa: PLR0913 - the committed version and what it brought
        self,
        owner_id: str,
        result: EditResult,
        data: bytes | None,
        parse_result: ParseResult | None,
        actor: FileActor,
        what: str,
    ) -> DocumentRef | None:
        """The working copy (a document's directory, or the persona's name for its file),
        then the audit row. Both after commit: a stale or refused edit never reaches here,
        and neither failure undoes the version or stops the other. Returns the rewritten
        document, if any."""
        rewritten: DocumentRef | None = None
        try:
            if result.file.document_ref is None:
                self._update_name(owner_id, result.file, result.version)
            elif data is not None:
                rewritten = self._rewrite_document(owner_id, result, data, parse_result)
        except Exception:  # noqa: BLE001 - the version is saved; the next resolve repairs this
            _log.exception("a saved version's working copy was not updated", what=what)
        try:
            self._audit(owner_id, result, actor, what)
        except Exception:  # noqa: BLE001 - the version is saved, with its own provenance
            _log.exception("a saved version was not audited", what=what)
        return rewritten

    def _audit(self, owner_id: str, result: EditResult, actor: FileActor, what: str) -> None:
        """The audit row of a user's edit; a persona's is its tool's."""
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

    def _update_name(self, owner_id: str, file: FileRef, head: FileVersion) -> None:
        """Write the head's bytes at the persona's own name for ``file``, if it has one and
        that still means this file, so ``file_read`` reads there what was saved."""
        store = PostgresFileVersionStore(self._engine, owner_id)

        def _write(ref: str) -> None:
            data = self._storage.get(artifact_key(owner_id, file.persona_id, head.workspace_path))
            self._storage.put_atomic(
                artifact_key(owner_id, file.persona_id, ref), data, content_type=file.media_type
            )

        PersonaFileNames(self._engine, owner_id, store).update(
            file, functools.partial(self._hash_at, owner_id, file.persona_id), _write
        )

    def _hash_at(self, owner_id: str, persona_id: str, ref: str) -> str | None:
        """The hash of the bytes at ``ref``, or ``None`` when there is no file there."""
        key = artifact_key(owner_id, persona_id, ref)
        try:
            return content_hash(self._storage.get(key)) if self._storage.exists(key) else None
        except SandboxViolationError:
            return None

    def _rewrite_document(
        self,
        owner_id: str,
        result: EditResult,
        data: bytes,
        parse_result: ParseResult | None,
    ) -> DocumentRef | None:
        """A conversation document's directory becomes the new head's (re-plan 2(a) and
        2(c), Spec FV0 T11): working copy, text, pages, index and ``.meta.json``
        (:func:`document_service.rewrite_after_edit`), under the document's index fence.
        Written only while this version is the head, so two edits leave it at the later
        one's. A document deleted before has none.

        **The resurrection guard** (T0's check-after-write): after the ``.meta.json`` is
        written, the file must still exist. A document delete removes the file's rows
        before the document's objects, so a delete that ran meanwhile is seen here, and
        what this wrote is removed with the rest of the document.
        """
        file = result.file
        if file.document_ref is None or file.conversation_id is None:
            return None
        # The chunk store's RLS scope is the owner's, as in their own request or job.
        token = current_user_id.set(owner_id)
        try:
            return self._rewrite_document_as_owner(owner_id, result, data, parse_result)
        finally:
            current_user_id.reset(token)

    def _rewrite_document_as_owner(
        self,
        owner_id: str,
        result: EditResult,
        data: bytes,
        parse_result: ParseResult | None,
    ) -> DocumentRef | None:
        file = result.file
        doc_ref, conversation_id = str(file.document_ref), str(file.conversation_id)
        document = document_service.find_document(
            file_storage=self._storage,
            owner_id=owner_id,
            persona_id=file.persona_id,
            conversation_id=conversation_id,
            doc_ref=doc_ref,
        )
        key = (
            document_service.document_original_key(
                document,
                owner_id=owner_id,
                persona_id=file.persona_id,
                conversation_id=conversation_id,
            )
            if document is not None
            else None
        )
        if key is None:
            return None
        store = PostgresFileVersionStore(self._engine, owner_id)
        chunks = self._document_store() if self._document_store is not None else None
        rewrite = functools.partial(
            document_service.rewrite_after_edit,
            file_storage=self._storage,
            document_store=chunks,
            owner_id=owner_id,
            persona_id=file.persona_id,
            conversation_id=conversation_id,
            doc_ref=doc_ref,
            file_id=file.file_id,
            file_version=result.version.version,
            file_bytes=data,
            media_type=file.media_type,
            parse_result=parse_result,
        )
        outcome: list[tuple[DocumentRef, list[str]] | None] = []
        store.write_if_head(
            file.persona_id,
            file.file_id,
            result.version.version,
            key.removeprefix(persona_prefix(owner_id, file.persona_id)),
            lambda: outcome.append(
                run_fenced(owner_id, file.persona_id, conversation_id, doc_ref, rewrite)
            ),
        )
        rewritten = outcome[0] if outcome else None
        if rewritten is None:
            return None
        try:
            store.get_file(file.file_id)
        except PersonaNotFoundError:
            _log.info("a document deleted during its edit; removing what the edit wrote")
            document_service.remove_document(
                file_storage=self._storage,
                owner_id=owner_id,
                persona_id=file.persona_id,
                conversation_id=conversation_id,
                doc_ref=doc_ref,
                document_store=chunks if chunks is not None else _NoChunks(),  # type: ignore[arg-type]
            )
            return None
        return rewritten[0]

    async def _reparse(self, owner_id: str, data: bytes, name: str) -> ParseResult | None:
        """``data``'s text through the worker pool's parse, or ``None`` if it has none."""
        with tempfile.TemporaryDirectory(prefix="persona-rollback-") as scratch:
            path = Path(scratch) / f"document{PurePosixPath(name).suffix.lower()}"
            await asyncio.to_thread(path.write_bytes, data)
            return await self._editor.parse(path, owner_id=owner_id, purpose="reparse")

    async def _requeue(
        self, owner_id: str, result: EditResult, rewritten: DocumentRef | None
    ) -> None:
        """An edited retrieval document waits to be indexed again (Spec FV0 T11). A full
        backlog leaves it ``pending`` for a later pick-up; nothing here fails the edit."""
        if (
            rewritten is None
            or rewritten.strategy != IngestStrategy.RETRIEVAL
            or self._index_scheduler is None
            or result.file.conversation_id is None
        ):
            return
        try:
            queued = await self._index_scheduler.requeue(
                owner_id=owner_id,
                persona_id=result.file.persona_id,
                conversation_id=result.file.conversation_id,
                doc_ref=rewritten.doc_ref,
            )
        except Exception:  # noqa: BLE001 - picked up again on the next turn
            _log.warning("could not schedule the re-index of {}", rewritten.doc_ref)
            return
        if not queued:
            _log.info("index backlog full; {} stays pending for a later pick-up", rewritten.doc_ref)

    def _publish(self, owner_id: str, result: EditResult) -> None:
        """After commit only. A failing hook never undoes or fails the edit."""
        if self._on_version is None:
            return
        notice = FileVersionNotice(
            file_id=result.file.file_id,
            version=result.version.version,
            persona_id=result.file.persona_id,
            conversation_id=result.file.conversation_id,
            owner_id=owner_id,
        )
        try:
            self._on_version(notice)
        except Exception:  # noqa: BLE001 - the version is committed; the event is a ping
            _log.warning("could not publish file version {} of {}", notice.version, notice.file_id)

    # ----- lazy registration ----------------------------------------------------------------

    def _named_by_the_persona(self, owner_id: str, persona_id: str, ref: str) -> FileRef:
        """The file a name the persona's own tools write means now, recorded if no file has
        those bytes yet. A name an edit could not update is brought to its file's head."""
        store = PostgresFileVersionStore(self._engine, owner_id)
        there = self._hash_at(owner_id, persona_id, ref)
        if there is None:
            raise _not_found(ref)
        file_id = PersonaFileNames(self._engine, owner_id, store).file_for(
            persona_id, ref, display_name=clean_name(ref), content_hash=there
        )
        if file_id is None:
            return store.get_file(self._register(owner_id, persona_id, ref))
        file = store.get_file(file_id)
        head = store.version(file_id, file.head_version)
        if head.content_hash != there:
            try:
                self._update_name(owner_id, file, head)
            except OSError:
                _log.warning("could not bring a persona's name to the head of {}", file_id)
        return file

    def _register(self, owner_id: str, persona_id: str, ref: str) -> str:
        """Register the file a canonical ref names that no file names yet (D-FV0-02), or
        refuse.

        - **Origin, fail closed** (Review B, B-H2): a file in the folders the product
          stores a user's files in is ``uploaded``, whatever its F5 sidecar says. The
          sidecar sits in the persona's own workspace, so a persona could have written it;
          the consent gate's answer is never taken from it. A persona needs the grant to
          edit its own files there from before FV0. Everywhere else only the persona's
          tools write (:func:`~persona_api.services.file_names.is_persona_name`), so such
          a file is one it produced. When an upload already has these bytes under this
          name, the name means the upload, as for any persona's write (C-3).
        - **Version 1 is immutable** (Review B, B-M1): the bytes are copied to
          ``files/<hash>/<name>`` unless the path is already content-addressed (an
          ``uploads/<32 hex><ext>`` whose bytes hash to its name), so a by-name path
          that changes later never changes version 1.
        - **The staged document mirror never registers** (D-FV0-02): a document's copy is
          staged for the tools each turn (:func:`document_service.is_staged_copy`).
        """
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
        if document_service.is_staged_copy(
            file_storage=self._storage, owner_id=owner_id, persona_id=persona_id, ref=ref
        ):
            raise StagedCopyError(ref)
        meta = read_sidecar(self._storage, key)
        own = is_persona_name(ref)
        try:
            return registrar.register_legacy(
                ref,
                name=PurePosixPath(ref).name,
                origin="produced" if own else "uploaded",
                source="persona_self" if own else "system",
                actor=persona_id if own else REGISTRATION_ACTOR,
                conversation_id=registrar.home(meta.conversation_id if meta is not None else None),
                copy=not self._content_addressed(key, ref),
                exclusive_path=own,
            ).file.file_id
        except PathInUseError as exc:
            return exc.file_id

    def _content_addressed(self, key: str, ref: str) -> bool:
        """Whether ``ref`` is ``uploads/<32 hex><ext>`` holding the bytes its name hashes."""
        path = PurePosixPath(ref)
        if len(path.parts) != 2 or path.parts[0] != "uploads":  # noqa: PLR2004
            return False
        if re.fullmatch(r"[0-9a-f]{32}", path.stem) is None:
            return False
        return content_hash(self._storage.get(key)) == path.stem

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
        # T14 (D-FV0-21): the app composes the ``file.version`` publisher over its
        # channel; every service it builds publishes through it.
        on_version=on_version or getattr(state, "on_file_version", None),
        document_store=getattr(state, "build_document_store", None),
        index_scheduler=getattr(state, "document_index_scheduler", None),
    )


async def _to_its_end(work: Coroutine[Any, Any, EditResult]) -> EditResult:
    """Await ``work``, which goes on to its end when the caller is cancelled. The cancel
    waits for it up to :data:`FINISH_WAIT_SECONDS`, then is raised."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            await asyncio.wait({task}, timeout=FINISH_WAIT_SECONDS)
        if task.done() and not task.cancelled() and task.exception() is not None:
            _log.info("a cancelled edit was not saved: {}", type(task.exception()).__name__)
        raise


def _is_file_id(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _document_parts(ref: str) -> tuple[str, str] | None:
    """``(conversation id, name)`` for ``conversations/<id>/documents/<name>``, else
    ``None``. The two directory names are compared case-folded, as the artifact routes do
    (third security review, finding 16), and any spelling but the exact one is refused, so
    no case variant reaches a document's bytes as a plain file."""
    parts = ref.split("/")
    if not (
        len(parts) >= 3  # noqa: PLR2004 - conversations/<id>/documents
        and fold(parts[0]) == "conversations"
        and fold(parts[2]) == "documents"
    ):
        return None
    if len(parts) != 4 or parts[0] != "conversations" or parts[2] != "documents":  # noqa: PLR2004
        raise _not_found(ref)
    return parts[1], parts[3]


def _not_found(ref: str) -> PersonaNotFoundError:
    return PersonaNotFoundError("That file was not found.", context={"ref": ref[:120]})
