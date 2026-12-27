"""The Files list and deletes, for files (Spec FV0 T9b, D-FV0-04, the owner's option A).

- **Listing** (:func:`hidden_listing_paths`): the Files list shows each file once, at its
  head. It skips every version that is not its file's head, a by-name path a file was
  registered from, and every version of a conversation document, whose working copy is
  what the list shows. One query per listing. Objects no file names (files from before
  FV0, not yet registered) are listed as before, once each.
- **Deleting a file** (:func:`delete_files`) deletes it whole: its rows (the versions
  cascade) in one transaction, then the bytes (and F5 sidecar) of every version that no
  other file of the persona still has a version at. Bytes shared through content addressing
  are kept. The object at the by-name path the file was registered from goes too, while it
  still holds one of the file's versions. Rows go first: a byte object whose delete then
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

from persona.files.paths import canonical_ref
from persona.logging import get_logger

from persona_api.services.artifact_metadata import SIDECAR_SUFFIX
from persona_api.services.artifact_storage import artifact_key
from persona_api.services.file_registry import content_hash
from persona_api.services.file_version_store import PostgresFileVersionStore

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy import Engine

    from persona_api.storage import FileStorage

__all__ = [
    "delete_document_files",
    "delete_file_for_ref",
    "delete_files",
    "hidden_listing_paths",
    "listing_facts",
]

_log = get_logger("api.file_lifecycle")


def hidden_listing_paths(*, rls_engine: Engine, owner_id: str, persona_id: str) -> set[str]:
    """The persona-relative paths the Files list skips (one query)."""
    return PostgresFileVersionStore(rls_engine, owner_id).hidden_listing_paths(persona_id)


def listing_facts(
    *, rls_engine: Engine, owner_id: str, persona_id: str
) -> dict[str, tuple[set[str], set[str]]]:
    """Per listed path: the origins and home conversations of the files there."""
    return PostgresFileVersionStore(rls_engine, owner_id).listing_facts(persona_id)


def delete_files(
    *,
    rls_engine: Engine,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    file_ids: list[str],
    named: str | None = None,
) -> set[str]:
    """Delete whole files: rows first, then the bytes no other file references. Returns
    the paths whose bytes were removed. ``named`` is the by-name path the caller asked to
    delete, if it did: what is there goes whatever it holds."""
    store = PostgresFileVersionStore(rls_engine, owner_id)
    names = dict(store.names(file_ids).values())
    removes: dict[str, Callable[[], None]] = {
        ref: partial(
            _remove_named,
            file_storage,
            owner_id,
            persona_id,
            ref,
            None if ref == named else hashes,
        )
        for ref, hashes in names.items()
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
    return removed


def _remove_named(
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    ref: str,
    hashes: frozenset[str] | None,
) -> None:
    """Remove the object at a by-name path: any (``hashes`` ``None``), or only one that
    still holds a deleted version's bytes, since another tool may have written there."""
    key = artifact_key(owner_id, persona_id, ref)
    if not file_storage.exists(key):
        return
    if hashes is None or content_hash(file_storage.get(key)) in hashes:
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
    version's path, or by the by-name path it was registered from.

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
    delete_files(
        rls_engine=rls_engine,
        file_storage=file_storage,
        owner_id=owner_id,
        persona_id=persona_id,
        file_ids=[file_id],
        named=ref,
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
