"""Which file a reference names, and recording one no file names yet (Spec FV0, D-FV0-02).

A reference is a file's id or a workspace ref. A ref is looked up in this order:

1. a version's own path (D-FV0-23's rule when several files share it);
2. a name the persona's own tools write: what is there now
   (:mod:`~persona_api.services.file_names`);
3. the by-name path a file was registered from, a name in ``uploads/`` for one: that file,
   at the version the bytes there now are. When they are none of its versions, something
   else was written there since. They are recorded as a file of their own, and the name is
   that one's from then on. It counts as uploaded like the first, so a persona still needs
   the grant to edit it, whoever wrote those bytes;
4. a path no file names yet, which is registered.

Everything here is synchronous (R9-122): callers run it off the event loop.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from persona.errors import PersonaError, PersonaNotFoundError, SandboxViolationError
from persona.files.paths import canonical_ref, fold
from persona.logging import get_logger

from persona_api.services import document_service
from persona_api.services.artifact_metadata import is_any_sidecar
from persona_api.services.artifact_storage import artifact_key, read_sidecar
from persona_api.services.file_names import PersonaFileNames, is_persona_name
from persona_api.services.file_registry import (
    VERSIONS_PREFIX,
    FileRegistrar,
    clean_name,
    content_hash,
    stored_hash,
)
from persona_api.services.file_version_store import PathInUseError

if TYPE_CHECKING:
    from persona.files.model import FileRef, FileVersion
    from sqlalchemy import Engine

    from persona_api.storage import FileStorage

__all__ = ["REGISTRATION_ACTOR", "FileResolver", "StagedCopyError"]

_log = get_logger("api.file_resolver")

#: The component a lazy registration is recorded as (D-FV0-20, ``source='system'``).
REGISTRATION_ACTOR = "file_resolver"


class StagedCopyError(PersonaError):
    """A ref naming the copy of a conversation document a turn stages for the tools: a
    working copy, never a file (D-FV0-02)."""

    def __init__(self, ref: str) -> None:
        super().__init__(
            "That path is a copy of a conversation document made for this persona's tools, "
            "not a file of its own: open or edit the document itself.",
            context={"reason": "staged_copy", "ref": ref[:120]},
        )


class FileResolver:
    """Finds the files of one owner's persona."""

    def __init__(
        self, *, rls_engine: Engine, file_storage: FileStorage, owner_id: str, persona_id: str
    ) -> None:
        self._storage = file_storage
        self._owner = owner_id
        self._persona = persona_id
        self._registrar = FileRegistrar(
            rls_engine=rls_engine,
            file_storage=file_storage,
            owner_id=owner_id,
            persona_id=persona_id,
        )
        self._store = self._registrar.store
        self._names = PersonaFileNames(rls_engine, owner_id, self._store)

    def find(self, file: str, conversation_id: str | None) -> tuple[FileRef, int | None]:
        """The file ``file`` names, and the version it names there when it is a by-name path
        a file was registered from (``None`` for any other).

        Raises:
            PersonaNotFoundError: Nothing this owner and persona can see.
            NonCanonicalRefError: A ref not in its one canonical spelling (Review B, B-H3).
            StagedCopyError: A document's copy, made for the tools.
        """
        if _is_file_id(file):
            found = self._store.get_file(file)
            if found.persona_id != self._persona:
                raise _not_found(file)
            return found, None
        ref = canonical_ref(file)
        file_id = self._store.file_for_ref(self._persona, ref, conversation_id)
        if file_id is not None:
            return self._store.get_file(file_id), None
        if is_persona_name(ref):
            return self._named_by_the_persona(ref, conversation_id), None
        return self._registered_from(ref)

    def update_name(self, file: FileRef, head: FileVersion) -> None:
        """Write the head's bytes at the persona's own name for ``file``, if it has one and
        that still means this file, so ``file_read`` reads there what was saved."""

        def _write(ref: str) -> None:
            data = self._storage.get(self._key(head.workspace_path))
            self._storage.put_atomic(self._key(ref), data, content_type=file.media_type)

        self._names.update(file, self._hash_at, _write)

    def _key(self, ref: str) -> str:
        return artifact_key(self._owner, self._persona, ref)

    def _hash_at(self, ref: str) -> str | None:
        """The hash of the bytes at ``ref``, or ``None`` when there is no file there."""
        return stored_hash(self._storage, self._key(ref))

    def _registered_from(self, ref: str) -> tuple[FileRef, int | None]:
        """The file registered from the path ``ref``, now if none was or if none of its
        versions is there any more."""
        file_id = self._store.file_for_legacy_ref(self._persona, ref)
        if file_id is not None and _document_parts(ref) is None:
            there = self._hash_at(ref)
            # With nothing there the path still names what version 1 copied.
            version = 1 if there is None else self._store.version_with(file_id, there)
            if there is None or version is not None:
                return self._store.get_file(file_id), version
            self._names.give_up(self._persona, file_id, ref, content_hash=there)
            file_id = None
        if file_id is None:
            file_id = self._register(ref)
        file = self._store.get_file(file_id)
        return file, (1 if file.document_ref is None else None)

    def _named_by_the_persona(self, ref: str, conversation_id: str | None) -> FileRef:
        """The file a name the persona's own tools write means now, recorded if no file has
        those bytes yet. A name an edit could not update is brought to its file's head."""
        there = self._hash_at(ref)
        if there is None:
            raise _not_found(ref)
        file_id = self._names.file_for(
            self._persona,
            ref,
            display_name=clean_name(ref),
            content_hash=there,
            conversation_id=conversation_id,
        )
        if file_id is None:
            return self._store.get_file(self._register(ref))
        file = self._store.get_file(file_id)
        head = self._store.version(file_id, file.head_version)
        if head.content_hash != there:
            try:
                self.update_name(file, head)
            except OSError:
                _log.warning("could not bring a persona's name to the head of {}", file_id)
        return file

    def _register(self, ref: str) -> str:
        """Register the file a canonical ref names that no file names yet (D-FV0-02), or
        refuse.

        - **Origin, fail closed** (Review B, B-H2): a file in the folders the product
          stores a user's files in is ``uploaded``, whatever its F5 sidecar says. The
          sidecar sits in the persona's own workspace, so a persona could have written it;
          the consent gate's answer is never taken from it. A persona needs the grant to
          edit its own files there. Everywhere else only the persona's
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
        if document := _document_parts(ref):
            return self._register_document(ref, *document)
        key = self._key(ref)
        try:
            present = self._storage.exists(key)
        except SandboxViolationError:
            present = False
        if not present:
            raise _not_found(ref)
        if document_service.is_staged_copy(
            file_storage=self._storage, owner_id=self._owner, persona_id=self._persona, ref=ref
        ):
            raise StagedCopyError(ref)
        meta = read_sidecar(self._storage, key)
        own = is_persona_name(ref)
        try:
            return self._registrar.register_legacy(
                ref,
                name=PurePosixPath(ref).name,
                origin="produced" if own else "uploaded",
                source="persona_self" if own else "system",
                actor=self._persona if own else REGISTRATION_ACTOR,
                conversation_id=self._registrar.home(
                    meta.conversation_id if meta is not None else None
                ),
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

    def _register_document(self, ref: str, conversation_id: str, name: str) -> str:
        """A conversation document: found by its document key (its working copy is not a
        version path), or, from before FV0, registered with its bytes copied to ``files/``.
        Only the document's own original is its file; a page image or another name in the
        directory is not."""
        doc_ref = name.split(".", 1)[0]
        document = document_service.find_document(
            file_storage=self._storage,
            owner_id=self._owner,
            persona_id=self._persona,
            conversation_id=conversation_id,
            doc_ref=doc_ref,
        )
        original = (
            document_service.document_original_key(
                document,
                owner_id=self._owner,
                persona_id=self._persona,
                conversation_id=conversation_id,
            )
            if document is not None
            else None
        )
        if document is None or original != self._key(ref):
            raise _not_found(ref)
        found = self._store.file_for_document(self._persona, conversation_id, doc_ref)
        if found is not None:
            return found
        return self._registrar.register_legacy(
            ref,
            name=document.filename,
            origin="uploaded",
            source="system",
            actor=REGISTRATION_ACTOR,
            conversation_id=conversation_id,
            document_ref=doc_ref,
            copy=True,
        ).file.file_id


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
