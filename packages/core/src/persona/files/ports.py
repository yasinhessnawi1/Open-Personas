"""The two seams of the file contract (Spec FV0, sections 2 and 3 of the re-plan).

- :class:`FileEngine`: one per editable kind. Bytes in, a read, a render or new bytes out.
  Engines run only inside the document worker process, never in the api (re-plan 2(b)).
- :class:`FileEditGateway`: the one door both actors use. The api implements it
  (``FileEditService``); the persona's tools and the web's routes call it. An instance is
  bound to one owner, one persona, one conversation and one actor, so no call names them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from persona.files.model import FileRef  # noqa: TC001 - pydantic reads it at runtime
from persona.files.reads import FileRead, RenderedText  # noqa: TC001 - pydantic reads them

if TYPE_CHECKING:
    from persona.files.kinds import EditableKind
    from persona.files.model import EditResult, FileListing, FileVersion, ResolvedRef
    from persona.files.operations import FileEdit, Rollback
    from persona.files.windows import ReadWindow

__all__ = [
    "EngineOutput",
    "FileEditGateway",
    "FileEngine",
    "FileInspection",
    "FileRendering",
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
