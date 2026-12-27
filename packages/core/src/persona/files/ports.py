"""The two seams of the file contract (Spec FV0, sections 2 and 3 of the re-plan).

- :class:`FileEngine`: one per editable kind. Bytes in, a read, a render or new bytes out.
  Engines run only inside the document worker process, never in the api (re-plan 2(b)).
- :class:`FileEditGateway`: the one door both actors use. The api implements it
  (``FileEditService``); the persona's tools and the web's routes call it. An instance is
  bound to one owner, one persona, one conversation and one actor, so no call names them.
- :class:`FileVersionStore`: where files and their versions are recorded (T8, a contract
  addition ruled 2026-10-22). The api implements it on its owner-scoped engine
  (``PostgresFileVersionStore``, Postgres in the hosted product and SQLite in community);
  the gateway's service uses it. An instance is bound to one owner.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from persona.files.model import FileRef  # noqa: TC001 - pydantic reads it at runtime
from persona.files.reads import FileRead, RenderedText  # noqa: TC001 - pydantic reads them

if TYPE_CHECKING:
    from typing import Any

    from persona.files.kinds import EditableKind, FileKind
    from persona.files.model import (
        EditResult,
        FileListing,
        FileOrigin,
        FileVersion,
        ResolvedRef,
        VersionContent,
        VersionSource,
    )
    from persona.files.operations import FileEdit, Rollback
    from persona.files.windows import ReadWindow

__all__ = [
    "EngineOutput",
    "FileEditGateway",
    "FileEngine",
    "FileInspection",
    "FileRendering",
    "FileVersionStore",
]


class FileInspection(BaseModel):
    """``file_inspect``: one version of a file, read through one window."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: FileRef
    version: int = Field(ge=1)
    read: FileRead


class FileRendering(BaseModel):
    """``file_render``: one version of a file, as readable text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: FileRef
    version: int = Field(ge=1)
    rendered: RenderedText


class EngineOutput(BaseModel):
    """An engine's edit: the new bytes, or ``changed`` false and the bytes as they were."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data: bytes
    changed: bool


@runtime_checkable
class FileEngine(Protocol):
    """Reads and edits one kind of file, from bytes, with no I/O of its own.

    Every method raises :class:`~persona.files.errors.FileEditWouldDamageError` or
    :class:`~persona.files.errors.UnsupportedFileOperationError` to refuse, and
    ``persona.documents.errors.CorruptDocumentError`` for bytes that are not this kind.
    An edit is all or nothing: on any refusal no bytes are returned.
    """

    kind: EditableKind

    def inspect(self, data: bytes, window: ReadWindow | None) -> FileRead:
        """The read shape of ``data`` through ``window`` (the kind's default if None)."""
        ...

    def render(self, data: bytes, window: ReadWindow | None) -> RenderedText:
        """``data`` through ``window`` as readable text."""
        ...

    def apply(self, data: bytes, edit: FileEdit) -> EngineOutput:
        """Apply every operation of ``edit`` to ``data``, in order."""
        ...


@runtime_checkable
class FileEditGateway(Protocol):
    """The door to a persona's files, for one owner, persona, conversation and actor.

    Reads always read the head unless a ``version`` is named; edits are applied only to the
    head and only if ``base_version`` is still the head.

    Raises (any method that names a file):
        PersonaNotFoundError: No such file for this owner and persona.
        StaleFileVersionError: An edit or rollback whose ``base_version`` is not the head.
        UnsupportedFileOperationError, FileEditWouldDamageError: An edit refused.
        FileTooLargeError: A file larger than an edit or read opens.
        FileEditConsentRequiredError: A persona editing an uploaded file without the grant.
    """

    async def list_files(
        self, *, scope: Literal["conversation", "persona"] = "conversation"
    ) -> FileListing:
        """The files this conversation (or the whole persona) can see, newest first."""
        ...

    async def resolve(self, ref: str) -> ResolvedRef:
        """The file and version a workspace ref names (registering a legacy ref first)."""
        ...

    async def inspect(
        self, file_id: str, *, window: ReadWindow | None = None, version: int | None = None
    ) -> FileInspection:
        """Read a file (its head, or ``version``) through ``window``."""
        ...

    async def render(
        self, file_id: str, *, window: ReadWindow | None = None, version: int | None = None
    ) -> FileRendering:
        """Render a file (its head, or ``version``) as text through ``window``."""
        ...

    async def edit(self, file_id: str, edit: FileEdit) -> EditResult:
        """Apply ``edit`` to the head; a new version if anything changed."""
        ...

    async def rollback(self, file_id: str, rollback: Rollback) -> EditResult:
        """Make a new head with an earlier version's bytes."""
        ...

    async def versions(self, file_id: str) -> tuple[FileVersion, ...]:
        """Every version of a file, oldest first."""
        ...


@runtime_checkable
class FileVersionStore(Protocol):
    """A persona's files and their versions, for one owner (D-FV0-19, D-FV0-20).

    The head moves only by compare-and-set: an edit names the version it was based on and
    is recorded only if that is still the head, in one transaction with the new version's
    row. Versions are never changed or removed by an edit; a rollback is a new version with
    an earlier version's bytes. The bytes are put before a version is recorded
    (content-addressed, so a put whose version is never recorded is a harmless duplicate).

    Raises (any method that names a file, a persona or a conversation):
        PersonaNotFoundError: Not visible to this owner (another owner's, or none).
        StaleFileVersionError: ``base_version`` is not the head; nothing was recorded.
    """

    def create_file(  # noqa: PLR0913 - a file's identity, and its first version's provenance
        self,
        *,
        persona_id: str,
        origin: FileOrigin,
        kind: FileKind,
        display_name: str,
        media_type: str,
        content: VersionContent,
        source: VersionSource,
        actor: str,
        conversation_id: str | None = None,
        document_ref: str | None = None,
        legacy_ref: str | None = None,
    ) -> EditResult:
        """Record a new file and its version 1. The persona and the conversation must be
        this owner's (and the conversation that persona's)."""
        ...

    def register_legacy(  # noqa: PLR0913 - a file's identity, and its first version's provenance
        self,
        *,
        persona_id: str,
        legacy_ref: str,
        origin: FileOrigin,
        kind: FileKind,
        display_name: str,
        media_type: str,
        content: VersionContent,
        source: VersionSource,
        actor: str,
        conversation_id: str | None = None,
        document_ref: str | None = None,
    ) -> EditResult:
        """Register a file that existed before FV0 (D-FV0-02), the first time it is
        resolved, inspected or edited. Idempotent and safe under a race: when the persona
        already has a file for ``legacy_ref`` (or the conversation one for
        ``document_ref``), that file is returned at its head with ``changed`` false, and
        nothing is recorded."""
        ...

    def get_file(self, file_id: str) -> FileRef:
        """The file at its head."""
        ...

    def head(self, file_id: str) -> int:
        """The file's head version."""
        ...

    def versions(self, file_id: str) -> tuple[FileVersion, ...]:
        """Every version of the file, oldest first."""
        ...

    def version(self, file_id: str, version: int) -> FileVersion:
        """One version of the file."""
        ...

    def append_version(  # noqa: PLR0913 - the compare-and-set, and the version's provenance
        self,
        file_id: str,
        *,
        base_version: int,
        content: VersionContent,
        source: VersionSource,
        actor: str,
        conversation_id: str | None = None,
        operations: tuple[dict[str, Any], ...] = (),
    ) -> EditResult:
        """Make ``base_version + 1`` the head with ``content``, if ``base_version`` is
        still the head."""
        ...

    def rollback(  # noqa: PLR0913 - the compare-and-set, and the version's provenance
        self,
        file_id: str,
        *,
        base_version: int,
        to_version: int,
        source: VersionSource,
        actor: str,
        conversation_id: str | None = None,
    ) -> EditResult:
        """Make ``base_version + 1`` the head with ``to_version``'s bytes and
        ``restored_from = to_version``, if ``base_version`` is still the head."""
        ...
