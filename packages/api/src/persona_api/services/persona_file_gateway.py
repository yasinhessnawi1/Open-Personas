"""The persona's door to its files: the api's :class:`~persona.files.ports.FileEditGateway`
(Spec FV0 T15, D-FV0-13 and D-FV0-26).

One instance is bound to one owner, one persona and one conversation, with the persona as
the actor (``source='persona_self'``, the persona id as actor, D-FV0-20). It is built per
tool dispatch from the request's sandbox context, so a cached toolbox stays scoped.

- **Resolve** goes through :meth:`FileEditService.open_ref`: a file id, or a workspace ref
  under the shared rule (an uploaded file first, then the conversation's, then the most
  recent, D-FV0-23 as amended), registering a ref no file names yet. The copy of a
  conversation document that a turn stages for the tools means the document: that path is
  the one the prompt names.
- **Reads** (inspect, render) read the named version's bytes and run the kind's engine in
  the worker pool, bounded by the contract. A file with no engine is described, never read.
  Reads are not audited (D-03-21) and need no grant.
- **Edits and rollbacks** go through ``FileEditService`` as the persona: the consent gate,
  the exclusive path rule, the version row, the index and the ``file.version`` event all
  apply, exactly as for the routes.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Literal, cast

from persona.errors import PersonaNotFoundError
from persona.files.errors import UnsupportedFileOperationError
from persona.files.kinds import EDITABLE_KINDS
from persona.files.limits import MAX_LISTED_FILES
from persona.files.model import FileListing
from persona.files.ports import FileInspection, FileRendering
from persona.files.reads import OtherRead

from persona_api.services import document_service
from persona_api.services.artifact_storage import artifact_key
from persona_api.services.file_edit_service import FileActor, file_edit_service_for
from persona_api.services.file_version_store import PostgresFileVersionStore
from persona_api.workspace_paths import persona_prefix

if TYPE_CHECKING:
    from persona.files.kinds import EditableKind
    from persona.files.model import EditResult, FileRef, FileVersion, ResolvedRef
    from persona.files.operations import FileEdit, Rollback
    from persona.files.windows import ReadWindow
    from sqlalchemy import Engine

    from persona_api.document_worker.pool import ProcessDocumentParser
    from persona_api.services.file_edit_service import FileEditService
    from persona_api.storage import FileStorage

__all__ = ["PersonaFileGateway", "build_persona_file_gateway"]


class PersonaFileGateway:
    """:class:`~persona.files.ports.FileEditGateway` for one owner, persona and conversation,
    acting as the persona."""

    def __init__(  # noqa: PLR0913 - the scope, and what it reads and edits through
        self,
        *,
        service: FileEditService,
        parser: ProcessDocumentParser,
        rls_engine: Engine,
        file_storage: FileStorage,
        owner_id: str,
        persona_id: str,
        conversation_id: str | None,
    ) -> None:
        self._service = service
        self._parser = parser
        self._engine = rls_engine
        self._storage = file_storage
        self._owner = owner_id
        self._persona = persona_id
        self._conversation = conversation_id
        self._actor = FileActor(
            source="persona_self", actor_id=persona_id, conversation_id=conversation_id
        )

    @property
    def _store(self) -> PostgresFileVersionStore:
        return PostgresFileVersionStore(self._engine, self._owner)

    async def list_files(
        self, *, scope: Literal["conversation", "persona"] = "conversation"
    ) -> FileListing:
        conversation = self._conversation if scope == "conversation" else None
        files, more = await asyncio.to_thread(
            self._store.list_files, self._persona, conversation, limit=MAX_LISTED_FILES
        )
        return FileListing(files=tuple(files), truncated=more)

    async def resolve(self, ref: str) -> ResolvedRef:
        return await self._service.open_ref(
            owner_id=self._owner,
            persona_id=self._persona,
            ref=await asyncio.to_thread(self._document_of, ref),
            conversation_id=self._conversation,
        )

    def _document_of(self, ref: str) -> str:
        """The document's own path when ``ref`` is its staged copy, else ``ref`` unchanged."""
        parts = ref.split("/")
        if len(parts) != 3 or parts[0] != "uploads":  # noqa: PLR2004 - uploads/<conversation>/<name>
            return ref
        scope: dict[str, Any] = {
            "file_storage": self._storage,
            "owner_id": self._owner,
            "persona_id": self._persona,
            "conversation_id": parts[1],
        }
        doc_ref = document_service.staged_copies(**scope).get(ref)
        document = doc_ref and document_service.find_document(**scope, doc_ref=doc_ref)
        if not document:
            return ref
        original = document_service.document_original_key(
            document, owner_id=self._owner, persona_id=self._persona, conversation_id=parts[1]
        )
        return (
            original.removeprefix(persona_prefix(self._owner, self._persona)) if original else ref
        )

    def _version(self, file_id: str, version: int | None) -> tuple[FileRef, FileVersion]:
        store = self._store
        file = store.get_file(file_id)
        if file.persona_id != self._persona:
            raise PersonaNotFoundError("That file was not found.", context={"file_id": file_id})
        return file, store.version(file_id, version or file.head_version)

    def _bytes(self, version: FileVersion) -> bytes:
        return self._storage.get(artifact_key(self._owner, self._persona, version.workspace_path))

    async def inspect(
        self, file_id: str, *, window: ReadWindow | None = None, version: int | None = None
    ) -> FileInspection:
        file, at = await asyncio.to_thread(self._version, file_id, version)
        kind = _editable(file)
        if kind is None:
            other = OtherRead(media_type=file.media_type, size_bytes=at.size_bytes)
            return FileInspection(file=file, version=at.version, read=other)
        data = await asyncio.to_thread(self._bytes, at)
        read = await self._parser.inspect_file(data, kind=kind, window=window, owner_id=self._owner)
        return FileInspection(file=file, version=at.version, read=read)

    async def render(
        self, file_id: str, *, window: ReadWindow | None = None, version: int | None = None
    ) -> FileRendering:
        file, at = await asyncio.to_thread(self._version, file_id, version)
        kind = _editable(file)
        if kind is None:
            raise UnsupportedFileOperationError(kind=file.kind, reason="not_editable_kind")
        data = await asyncio.to_thread(self._bytes, at)
        rendered = await self._parser.render_file(
            data, kind=kind, window=window, owner_id=self._owner
        )
        return FileRendering(file=file, version=at.version, rendered=rendered)

    async def edit(self, file_id: str, edit: FileEdit) -> EditResult:
        return await self._service.edit(
            owner_id=self._owner,
            persona_id=self._persona,
            file=file_id,
            edit=edit,
            actor=self._actor,
        )

    async def rollback(self, file_id: str, rollback: Rollback) -> EditResult:
        return await self._service.rollback(
            owner_id=self._owner,
            persona_id=self._persona,
            file=file_id,
            rollback=rollback,
            actor=self._actor,
        )

    async def versions(self, file_id: str) -> tuple[FileVersion, ...]:
        file, _ = await asyncio.to_thread(self._version, file_id, None)
        return await asyncio.to_thread(self._store.versions, file.file_id)


def _editable(file: FileRef) -> EditableKind | None:
    """The file's kind when an engine reads it, else ``None`` (it is described, not read)."""
    return cast("EditableKind", file.kind) if file.kind in EDITABLE_KINDS else None


def build_persona_file_gateway(
    state: object, *, owner_id: str, persona_id: str, conversation_id: str | None
) -> PersonaFileGateway | None:
    """The gateway over an app's ``state`` (its edit service, with the ``file.version``
    publisher the app composed, and its worker pool), or ``None`` when the app has no
    engine, storage or pool (the tools then refuse)."""
    service = file_edit_service_for(state)
    if service is None:
        return None
    return PersonaFileGateway(
        service=service,
        parser=state.document_parser,  # type: ignore[attr-defined]
        rls_engine=state.rls_engine,  # type: ignore[attr-defined]
        file_storage=state.file_storage,  # type: ignore[attr-defined]
        owner_id=owner_id,
        persona_id=persona_id,
        conversation_id=conversation_id,
    )
