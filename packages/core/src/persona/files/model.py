"""A file's identity and its versions (Spec FV0, D-FV0-01, 19 and 20).

A file has a stable id. Each version's bytes are content-addressed and never change; the
file's head is its newest version. An edit names the version it was based on and is applied
only if that is still the head (compare-and-set, D-FV0-19); a rollback is a new version with
an old version's bytes.

These are the shapes the api returns and the persona's tools and FV1's viewers read. They
carry no owner id: every call is already scoped to its owner.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - pydantic reads it at runtime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from persona.files.kinds import FileKind  # noqa: TC001 - pydantic reads it at runtime
from persona.files.limits import MAX_LISTED_FILES

__all__ = [
    "FILE_EDIT_UPLOADS_CAPABILITY",
    "ContentHash",
    "EditResult",
    "FileListing",
    "FileOrigin",
    "FileRef",
    "FileVersion",
    "ResolvedRef",
    "VersionContent",
    "VersionSource",
]

#: The catalog capability that lets a persona edit a file the user uploaded (D-FV0-24).
#: Granted through the existing tool-consent path; never composed as a tool.
FILE_EDIT_UPLOADS_CAPABILITY: str = "file_edit_uploads"

#: How a file came to exist: a persona produced it, or the user uploaded it.
FileOrigin = Literal["produced", "uploaded"]

#: Who made a version (D-FV0-20), mirroring ``persona.schema.chunks.WriteSource``.
VersionSource = Literal["persona_self", "user", "system"]

#: A version's content hash: ``blake2b(bytes, digest_size=16)`` as 32 lowercase hex digits.
ContentHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]

_FileId = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class FileRef(_Frozen):
    """A file, at its head.

    ``conversation_id`` is the conversation the file came from, if any. ``document_ref`` is
    set for a conversation document: one the user uploaded, or one made for the
    conversation (Turn-into-file, ruling U3 of 2026-10-22). It is that document's doc
    ref, which its chunks, its index and the turn know it by.
    """

    file_id: _FileId
    persona_id: str = Field(min_length=1)
    conversation_id: str | None = None
    origin: FileOrigin
    kind: FileKind
    display_name: str = Field(min_length=1, max_length=255)
    media_type: str = Field(min_length=1)
    head_version: int = Field(ge=1)
    document_ref: str | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _a_document_belongs_to_a_conversation(self) -> FileRef:
        if self.document_ref is not None and self.conversation_id is None:
            msg = "only a document in a conversation has a document_ref"
            raise ValueError(msg)
        return self


class VersionContent(_Frozen):
    """Where a version's bytes were put, before the version is recorded (D-FV0-19): the
    bytes are stored first, content-addressed, and the store records them."""

    workspace_path: str = Field(min_length=1)
    content_hash: ContentHash
    size_bytes: int = Field(ge=0)


class FileVersion(_Frozen):
    """One version of a file: where its bytes are, who made it, and how.

    ``operations`` is the edit that made it, as the operations' JSON (empty for version 1).
    ``restored_from`` is set when the version is a rollback to an earlier one.
    """

    file_id: _FileId
    version: int = Field(ge=1)
    workspace_path: str = Field(min_length=1)
    content_hash: ContentHash
    size_bytes: int = Field(ge=0)
    source: VersionSource
    actor: str = Field(min_length=1)
    conversation_id: str | None = None
    operations: tuple[dict[str, Any], ...] = ()
    restored_from: int | None = Field(default=None, ge=1)
    created_at: datetime

    @model_validator(mode="after")
    def _a_restore_names_an_earlier_version(self) -> FileVersion:
        if self.restored_from is not None and self.restored_from >= self.version:
            msg = "a version can only be restored from an earlier one"
            raise ValueError(msg)
        return self


class FileListing(_Frozen):
    """The files a persona can see, newest first, at most :data:`MAX_LISTED_FILES`."""

    files: tuple[FileRef, ...] = Field(max_length=MAX_LISTED_FILES)
    truncated: bool = False


class ResolvedRef(_Frozen):
    """What a workspace ref names (D-FV0-03): the file, the version it is, and the head.

    A card in chat history keeps the ref it was given, so it opens the version it showed;
    ``file.head_version`` says whether a newer one exists.
    """

    file: FileRef
    version: int = Field(ge=1)

    @model_validator(mode="after")
    def _a_ref_is_never_newer_than_the_head(self) -> ResolvedRef:
        if self.version > self.file.head_version:
            msg = "a ref cannot name a version newer than the file's head"
            raise ValueError(msg)
        return self


class EditResult(_Frozen):
    """The outcome of an edit or a rollback: the file at its new head, and that version.

    ``changed`` is false when the operations left the bytes as they were; no version is
    made then, and ``version`` is the unchanged head.
    """

    file: FileRef
    version: FileVersion
    changed: bool

    @model_validator(mode="after")
    def _the_version_is_the_head(self) -> EditResult:
        if self.version.file_id != self.file.file_id or (
            self.version.version != self.file.head_version
        ):
            msg = "an edit result carries the file's head version"
            raise ValueError(msg)
        return self
