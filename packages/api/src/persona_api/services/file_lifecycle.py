"""Deleting files (Spec FV0 T9b, D-FV0-04, the owner's option A).

- **Deleting a file** (:func:`delete_files`) deletes it whole: its rows (the versions
  cascade) in one transaction, then the bytes (and F5 sidecar) of every version that no
  other file of the persona still has a version at. Bytes shared through content addressing
  are kept. The object at the by-name path the file was registered from goes too, while it
  still holds one of the file's versions, and so do the copies at the names the persona
  wrote it under, unless another file left has the same bytes under that name: what a user
  deleted is not there for the persona to read. Rows go first: a byte object whose delete then
  fails is listed as an object no file names, and can be deleted there; it is never a
  version whose bytes are gone. Each path's check and removal run under the path's
  race lock (T10's ruling), the lock a producer holds from its put to its version row, so
  a producer registering the same bytes meanwhile never loses them.
- **The delete paths**, each calling :func:`delete_files`: an artifact delete whose ref
  names a file (:func:`delete_file_for_ref`; a ref no file names keeps today's behaviour),
  a document delete (:func:`delete_document_files`), a conversation delete (every
  document's file, uploaded or produced, before the conversation row, whose delete would
  only clear the file's home; produced files without a
  doc ref keep D-FV0-04 and lose only their home). A persona delete is not one of them:
  the persona erasure (:mod:`persona_api.services.erasure_service`) removes everything
  stored under the persona, every version included, and the rows cascade.

Every query runs through the T8 store in the owner's session (RLS on Postgres, the owner
predicate everywhere).
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Literal

from persona.files.paths import NonCanonicalRefError, canonical_ref, protected_path_reason
from persona.logging import get_logger

from persona_api.services.artifact_metadata import SIDECAR_SUFFIX
from persona_api.services.artifact_storage import artifact_key
from persona_api.services.file_names import PersonaFileNames, is_persona_name
from persona_api.services.file_registry import clean_name, stored_hash
from persona_api.services.file_version_store import PostgresFileVersionStore
from persona_api.workspace_paths import persona_prefix

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy import Engine

    from persona_api.storage import FileStorage

__all__ = [
    "delete_document_files",
    "delete_file_for_ref",
    "delete_files",
]

_log = get_logger("api.file_lifecycle")


def delete_files(
    *,
    rls_engine: Engine,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    file_ids: list[str],
) -> set[str]:
    """Delete whole files: rows first, then the bytes no other file references. Returns
    the paths whose bytes were removed."""
    store = PostgresFileVersionStore(rls_engine, owner_id)
    names = dict(store.names(file_ids).values())
    persona_names = PersonaFileNames(rls_engine, owner_id, store)
    contents = persona_names.contents(file_ids)
    # A name the persona wrote is looked at below with the copies: another file may have it.
    removes: dict[str, Callable[[], None]] = {
        ref: partial(_remove_named, file_storage, owner_id, persona_id, ref, hashes)
        for ref, hashes in names.items()
        if not is_persona_name(ref)
    }
    removes |= {
        path: partial(_remove_bytes, file_storage, owner_id, persona_id, path)
        for path in store.delete_files(persona_id, file_ids)
    }
    removed: set[str] = set()
    for path, remove in sorted(removes.items()):
        try:
            if store.remove_if_unreferenced(persona_id, path, remove):
                removed.add(path)
        except Exception:  # noqa: BLE001 - listed as an object no file names; the rows are gone
            _log.warning("could not check a deleted file's bytes at {}", path)
    if contents:
        try:
            removed |= _remove_copies(persona_names, file_storage, owner_id, persona_id, contents)
        except Exception:  # noqa: BLE001 - listed as objects no file names; the rows are gone
            _log.warning("could not look for the copies of a deleted file")
    return removed


def _remove_copies(
    names: PersonaFileNames,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    contents: dict[str, dict[str, int]],
) -> set[str]:
    """Remove the copies of deleted files (``contents``: their names and versions) at the
    names the persona wrote them under. A write does not record its path, so they are found
    by their name and their bytes; an object is read only when both its name and its size
    are a deleted file's."""
    prefix = persona_prefix(owner_id, persona_id)
    copies = [
        (obj.key.removeprefix(prefix), contents[name])
        for obj in file_storage.list(prefix)
        if (name := clean_name(obj.key)) in contents and obj.size in contents[name].values()
    ]
    removed: set[str] = set()
    for ref, deleted in copies:
        try:
            if _is_written_by_name(file_storage, owner_id, persona_id, ref) and names.remove_copy(
                persona_id,
                ref,
                deleted,
                partial(_hash_at, file_storage, owner_id, persona_id),
                partial(_remove_bytes, file_storage, owner_id, persona_id, ref),
            ):
                removed.add(ref)
        except Exception:  # noqa: BLE001 - one that stays never keeps the others
            _log.warning("could not remove a deleted file's copy at {}", ref)
    return removed


def _is_written_by_name(
    file_storage: FileStorage, owner_id: str, persona_id: str, ref: str
) -> bool:
    """Whether ``ref`` is a path the persona's own tools write in place: no version's, no
    document's, not the copy of a document a turn makes for the tools, and among the
    uploads none with an F5 sidecar, which a persona's write never makes: that is a file
    somebody put there, from before versions, and is deleted only when it is asked for."""
    from persona_api.services import document_service  # noqa: PLC0415 - no import cycle

    if is_persona_name(ref):
        return True
    try:
        if protected_path_reason(ref) is not None:
            return False
    except NonCanonicalRefError:
        return False
    if file_storage.exists(artifact_key(owner_id, persona_id, ref) + SIDECAR_SUFFIX):
        return False
    return not document_service.is_staged_copy(
        file_storage=file_storage, owner_id=owner_id, persona_id=persona_id, ref=ref
    )


def _hash_at(file_storage: FileStorage, owner_id: str, persona_id: str, ref: str) -> str | None:
    return stored_hash(file_storage, artifact_key(owner_id, persona_id, ref))


def _remove_named(
    file_storage: FileStorage, owner_id: str, persona_id: str, ref: str, hashes: frozenset[str]
) -> None:
    """Remove the object at a by-name path while it still holds a deleted version's bytes:
    another tool may have written something else there."""
    if _hash_at(file_storage, owner_id, persona_id, ref) in hashes:
        _remove_bytes(file_storage, owner_id, persona_id, ref)


def _remove_bytes(file_storage: FileStorage, owner_id: str, persona_id: str, path: str) -> None:
    """Remove a version's bytes and its F5 sidecar, each on its own: an object whose
    delete fails is one no file names, listed and deletable."""
    key = artifact_key(owner_id, persona_id, path)
    for each in (key, key + SIDECAR_SUFFIX):
        try:
            file_storage.delete(each)
        except Exception:  # noqa: BLE001 - listed as an object no file names; the rows are gone
            _log.warning("could not remove a deleted file's bytes at {}", path)


def delete_file_for_ref(
    *,
    rls_engine: Engine,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    ref: str,
    conversation_id: str | None = None,
) -> Literal["deleted", "not_a_file", "document"]:
    """Delete the file ``ref`` names, if any (D-FV0-23's rule when a path is shared): by a
    version's path, or by the by-name path it was registered from, while that holds one of
    its versions. Something else there is an object of its own, listed as one, and the file
    is not what was asked to go.

    ``"not_a_file"`` when no file names it: the caller keeps today's behaviour.
    ``"document"`` when it names a conversation document's file: nothing is deleted, as
    for any document ref, since the document (its working copy, text and chunks) goes
    only with the document delete.
    """
    store = PostgresFileVersionStore(rls_engine, owner_id)
    # Review B, B-H3: looked up by the one canonical spelling the caller then deletes by.
    ref = canonical_ref(ref)
    file_id = store.file_for_ref(persona_id, ref, conversation_id)
    if file_id is None:
        file_id = store.file_for_legacy_ref(persona_id, ref)
    if file_id is None:
        return "not_a_file"
    if store.get_file(file_id).document_ref is not None:
        return "document"
    named = store.names([file_id]).get(file_id)
    if named is not None and named[0] == ref:
        there = _hash_at(file_storage, owner_id, persona_id, ref)
        if there is not None and there not in named[1]:
            return "not_a_file"
    delete_files(
        rls_engine=rls_engine,
        file_storage=file_storage,
        owner_id=owner_id,
        persona_id=persona_id,
        file_ids=[file_id],
    )
    return "deleted"


def delete_document_files(
    *,
    rls_engine: Engine,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    conversation_id: str,
    doc_ref: str | None = None,
) -> set[str]:
    """Delete the files of a conversation's documents (or of one), uploaded or produced."""
    store = PostgresFileVersionStore(rls_engine, owner_id)
    return delete_files(
        rls_engine=rls_engine,
        file_storage=file_storage,
        owner_id=owner_id,
        persona_id=persona_id,
        file_ids=store.document_files(conversation_id, doc_ref),
    )
