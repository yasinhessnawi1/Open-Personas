"""Files you can open and change: the contract (Spec FV0).

One model per kind, one door per actor. This package is the contract that the api, the
persona's tools, the document worker and FV1's viewers all read:

- :mod:`.kinds`: what kind a file is (from its name);
- :mod:`.limits`: every bound;
- :mod:`.model`: a file's identity and versions;
- :mod:`.windows`: which part of a file a read returns;
- :mod:`.reads`: what a read and a render return, per kind;
- :mod:`.operations`: the closed operation unions, per kind, and a rollback;
- :mod:`.refusals`: why an edit is refused, with one sentence per reason;
- :mod:`.errors`: the domain errors;
- :mod:`.ports`: the engine, the gateway and the version store;
- :mod:`.jobs`: the document worker's jobs and replies.

Every position a person or persona sees counts from 1 (lines, rows, columns, pages,
paragraphs, runs, tables, slides, sheets); only a JSON Pointer's array index counts from 0,
as RFC 6901 defines it. Engines convert at their boundary, inside the worker.

Nothing here imports a document library; the engines that do live beside it and are
imported only by the document worker.
"""

from __future__ import annotations

from persona.files.errors import (
    FileEditConsentRequiredError,
    FileEditWouldDamageError,
    FileTooLargeError,
    StaleFileVersionError,
    UnsupportedFileOperationError,
)
from persona.files.kinds import EDITABLE_KINDS, FILE_KINDS, EditableKind, FileKind, kind_for_name
from persona.files.model import (
    FILE_EDIT_UPLOADS_CAPABILITY,
    EditResult,
    FileListing,
    FileOrigin,
    FileRef,
    FileVersion,
    ResolvedRef,
    VersionContent,
    VersionSource,
)
from persona.files.operations import FileEdit, Rollback
from persona.files.ports import (
    EngineOutput,
    FileEditGateway,
    FileEngine,
    FileInspection,
    FileRendering,
    FileVersionStore,
)
from persona.files.reads import FileRead, RenderedText
from persona.files.windows import ReadWindow

__all__ = [
    "EDITABLE_KINDS",
    "FILE_EDIT_UPLOADS_CAPABILITY",
    "FILE_KINDS",
    "EditResult",
    "EditableKind",
    "EngineOutput",
    "FileEdit",
    "FileEditConsentRequiredError",
    "FileEditGateway",
    "FileEditWouldDamageError",
    "FileEngine",
    "FileInspection",
    "FileKind",
    "FileListing",
    "FileOrigin",
    "FileRead",
    "FileRef",
    "FileRendering",
    "FileTooLargeError",
    "FileVersion",
    "FileVersionStore",
    "ReadWindow",
    "RenderedText",
    "ResolvedRef",
    "Rollback",
    "StaleFileVersionError",
    "UnsupportedFileOperationError",
    "VersionContent",
    "VersionSource",
    "kind_for_name",
]
