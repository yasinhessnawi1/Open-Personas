"""A persona's files and their versions, recorded (Spec FV0 T8, D-FV0-19 and D-FV0-20).

:class:`PostgresFileVersionStore` is the api's ``persona.files.ports.FileVersionStore``,
on the owner-scoped engine (the ``PostgresSkillConsentStore`` precedent). It runs on
Postgres in the hosted product, under RLS (migration 080), and on the community SQLite
engine (ruling A, 2026-10-22), where every query's own ``owner_id`` predicate does the
scoping. Every query carries that predicate on Postgres too, beside RLS.

- **Compare-and-set.** An edit is one transaction: the single
  ``UPDATE files SET head_version = head_version + 1 ... WHERE id = :id AND
  head_version = :base RETURNING head_version`` and the new version's insert. Zero rows is
  stale: :class:`~persona.files.errors.StaleFileVersionError` with the current head, and
  nothing is recorded or stored. Under Postgres's read committed, a second writer on the same base
  waits for the first's row lock and then finds the head moved; the primary key
  ``(file_id, version)`` makes a double head impossible whatever the interleaving.
- **Rollback to K** is the same compare-and-set, recording K's bytes (path, hash, size)
  with ``restored_from = K`` and no operations.
- **Check, record, then store.** Every write checks and inserts its rows first and puts the
  bytes last, in one transaction under the path's lock, so a refused write (a stale base, a
  persona or conversation that is gone) stores nothing. The rows' foreign keys hold the
  persona and the conversation until the commit, so a delete of either waits for the bytes
  and then removes them. If the put or the commit fails, ``discard`` takes the bytes back.
- **Provenance** (D-FV0-20): ``source`` and ``actor`` on every version; ``operations``
  holds the edit's operations as JSON, empty for version 1 and for a rollback, and only
  their names past :data:`MAX_STORED_OPERATIONS_BYTES`. A list of versions leaves the
  operations out; one version read by its number has them.
- **Ownership** (ruling on T8 finding 3): ``files.conversation_id`` is a plain foreign
  key, so the database alone would let a file name another owner's conversation.
  :meth:`create_file` first selects the persona and the conversation in the owner's
  session (RLS on Postgres, the owner predicate everywhere) and refuses either one it
  cannot see, or a conversation of another persona, as ``PersonaNotFoundError``.

Anything the owner cannot see is ``PersonaNotFoundError``, which discloses nothing.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from persona.errors import PersonaError, PersonaNotFoundError
from persona.files.errors import StaleFileVersionError
from persona.files.model import EditResult, FileRef, FileVersion
from persona.files.paths import fold
from persona.logging import get_logger
from sqlalchemy import delete, func, insert, select, text, update

from persona_api.db.engine import aware_utc, rls_connection
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import file_versions as versions_t
from persona_api.db.models import files as files_t
from persona_api.db.models import personas as personas_t

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from persona.files.kinds import FileKind
    from persona.files.model import FileOrigin, VersionContent, VersionSource
    from sqlalchemy import ColumnElement, Connection, Engine, Row

__all__ = [
    "MAX_STORED_OPERATIONS_BYTES",
    "PathInUseError",
    "PostgresFileVersionStore",
    "is_document",
    "stored_instant",
]

_log = get_logger("api.file_versions")

#: The most an edit's operations take in its version's row, as JSON. A larger edit is
#: recorded by its operations' names: its result is the version's bytes, kept whole.
MAX_STORED_OPERATIONS_BYTES: int = 256 * 1024

#: The largest version number the column holds (a Postgres ``integer``).
_MAX_VERSION = 2**31 - 1

#: A content-addressed path, once folded: ``files/<hash>/<name>`` or ``uploads/<hash><ext>``.
_CONTENT_ADDRESSED = re.compile(r"^(?:files/([0-9a-f]{32})/|uploads/([0-9a-f]{32})(?:\.[^/]*)?$)")


class PathInUseError(PersonaError):
    """A persona's write would record a new file at a path another file's version already
    uses (Review B second pass, C-3). Nothing was put or recorded; ``file_id`` names the
    file already there."""

    def __init__(self, path: str, file_id: str) -> None:
        super().__init__(
            "Another file is already saved at that path.",
            context={"reason": "path_in_use", "ref": path[:120], "file_id": file_id},
        )
        self.path = path
        self.file_id = file_id


def _utc_now() -> datetime:
    return datetime.now(UTC)


class PostgresFileVersionStore:
    """The ``FileVersionStore`` for one owner, on the owner-scoped engine."""

    def __init__(
        self, rls_engine: Engine, owner_id: str, *, clock: Callable[[], datetime] = _utc_now
    ) -> None:
        self._engine = rls_engine
        self._owner = owner_id
        self._clock = clock

    # ----- reads ------------------------------------------------------------------------

    def get_file(self, file_id: str) -> FileRef:
        with rls_connection(self._engine, self._owner) as conn:
            return self._file(conn, file_id)

    def head(self, file_id: str) -> int:
        return self.get_file(file_id).head_version

    def versions(
        self, file_id: str, *, after: int = 0, limit: int | None = None
    ) -> tuple[FileVersion, ...]:
        """The file's versions, oldest first, **without their operations**
        (:meth:`version` has them): those after version ``after``, at most ``limit``."""
        columns = [c for c in versions_t.c if c.name != "operations"]
        with rls_connection(self._engine, self._owner) as conn:
            self._file(conn, file_id)
            rows = conn.execute(
                select(*columns)
                .where(
                    versions_t.c.file_id == file_id,
                    versions_t.c.owner_id == self._owner,
                    versions_t.c.version > min(after, _MAX_VERSION),
                )
                .order_by(versions_t.c.version)
                .limit(limit)
            ).all()
        return tuple(_version(row, operations=()) for row in rows)

    def version_at(self, file_id: str, path: str) -> int | None:
        """The file's latest version stored at ``path``, or ``None``."""
        with rls_connection(self._engine, self._owner) as conn:
            found = conn.execute(
                select(func.max(versions_t.c.version)).where(
                    versions_t.c.file_id == file_id,
                    versions_t.c.owner_id == self._owner,
                    versions_t.c.workspace_path == path,
                )
            ).scalar_one()
        return None if found is None else int(found)

    def conversation_of(self, persona_id: str, conversation_id: str | None) -> str | None:
        """``conversation_id`` when it is one of this owner's persona's conversations, else
        ``None``. A producer's request context may name a background run rather than a
        conversation; such a file has no home conversation. (An api helper beside the port.)"""
        if conversation_id is None:
            return None
        with rls_connection(self._engine, self._owner) as conn:
            found = conn.execute(
                select(conversations_t.c.id).where(
                    conversations_t.c.id == conversation_id,
                    conversations_t.c.owner_id == self._owner,
                    conversations_t.c.persona_id == persona_id,
                )
            ).first()
        return conversation_id if found is not None else None

    # ----- api helpers beside the port: the Files list and deletes (T9b, D-FV0-04) ------

    def hidden_listing_paths(self, persona_id: str) -> set[str]:
        """The workspace paths the Files list skips for this persona, in one query
        (D-FV0-04): every version that is not its file's head, and every version of a
        conversation document (its working copy is what the list shows), unless the same
        path is the head of another, non-document file (content addressing shares paths).
        A by-name path a file was registered from is skipped too: the file is listed at
        its head."""
        with rls_connection(self._engine, self._owner) as conn:
            rows = conn.execute(
                select(
                    versions_t.c.workspace_path,
                    versions_t.c.version,
                    files_t.c.head_version,
                    files_t.c.legacy_ref,
                    is_document().label("document"),
                )
                .join(
                    files_t,
                    (files_t.c.id == versions_t.c.file_id)
                    & (files_t.c.owner_id == versions_t.c.owner_id),
                )
                .where(files_t.c.owner_id == self._owner, files_t.c.persona_id == persona_id)
            ).all()
        hidden = {r.workspace_path for r in rows if r.version != r.head_version or r.document}
        hidden |= {r.legacy_ref for r in rows if r.legacy_ref is not None and not r.document}
        shown = {r.workspace_path for r in rows if r.version == r.head_version and not r.document}
        return hidden - shown

    def list_files(
        self, persona_id: str, conversation_id: str | None, *, limit: int
    ) -> tuple[list[FileRef], bool]:
        """The persona's files, most recently changed first, at most ``limit`` of them, and
        whether there were more (``file_inspect``'s listing, D-FV0-13). With a
        ``conversation_id`` only the files whose home is that conversation."""
        query = select(files_t.c.id).where(
            files_t.c.owner_id == self._owner, files_t.c.persona_id == persona_id
        )
        if conversation_id is not None:
            query = query.where(files_t.c.conversation_id == conversation_id)
        query = query.order_by(files_t.c.updated_at.desc(), files_t.c.id.desc()).limit(limit + 1)
        with rls_connection(self._engine, self._owner) as conn:
            ids = [str(r) for r in conn.execute(query).scalars()]
            files = [self._file(conn, file_id) for file_id in ids[:limit]]
        return files, len(ids) > limit

    def listing_facts(self, persona_id: str) -> dict[str, tuple[set[str], set[str]]]:
        """For each path that is the head of a file that is no conversation document: the
        origins and home conversations of every such file there, in one query (Review B
        third pass). A shared path has one write-once sidecar, so the Files list takes who
        and where from the rows: each conversation whose file is there lists it, and an
        upload there is shown as an upload. A file registered from a by-name path counts as
        uploaded only for the consent gate, since who made it is not known: it gives no
        origin here, and is shown as its sidecar says."""
        with rls_connection(self._engine, self._owner) as conn:
            rows = conn.execute(
                select(
                    versions_t.c.workspace_path,
                    files_t.c.origin,
                    files_t.c.conversation_id,
                    files_t.c.legacy_ref,
                )
                .join(
                    files_t,
                    (files_t.c.id == versions_t.c.file_id)
                    & (files_t.c.owner_id == versions_t.c.owner_id),
                )
                .where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.persona_id == persona_id,
                    ~is_document(),
                    versions_t.c.version == files_t.c.head_version,
                )
            ).all()
        facts: dict[str, tuple[set[str], set[str]]] = {}
        for row in rows:
            origins, conversations = facts.setdefault(row.workspace_path, (set(), set()))
            if row.legacy_ref is None:
                origins.add(str(row.origin))
            if row.conversation_id is not None:
                conversations.add(str(row.conversation_id))
        return facts

    def file_for_ref(self, persona_id: str, ref: str, conversation_id: str | None) -> str | None:
        """The file a workspace ref names (D-FV0-23's rule when a path is shared, amended by
        Review B's second pass): an uploaded file first, then one whose home is
        ``conversation_id``, then the most recently created; ``None`` when no file has a
        version at ``ref``."""
        with rls_connection(self._engine, self._owner) as conn:
            rows = conn.execute(
                select(
                    files_t.c.id, files_t.c.conversation_id, files_t.c.origin, files_t.c.created_at
                )
                .where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.persona_id == persona_id,
                    files_t.c.id.in_(
                        select(versions_t.c.file_id).where(
                            versions_t.c.owner_id == self._owner,
                            versions_t.c.workspace_path == ref,
                        )
                    ),
                )
                .order_by(files_t.c.created_at.desc(), files_t.c.id.desc())
            ).all()
        if not rows:
            return None
        # D-FV0-23 as amended by Review B's second pass (C-3): an uploaded file first, so a
        # user's ref never resolves to a file a persona made; then the request's
        # conversation's; then the most recent (``rows`` is newest first; the sort is stable).
        best = min(
            rows,
            key=lambda r: (
                r.origin != "uploaded",
                conversation_id is None or r.conversation_id != conversation_id,
            ),
        )
        return str(best.id)

    def file_for_legacy_ref(self, persona_id: str, legacy_ref: str) -> str | None:
        """The file registered from a path that existed before FV0, by that path (its
        version 1 is a copy, so the path is no version's), or ``None``."""
        with rls_connection(self._engine, self._owner) as conn:
            found = conn.execute(
                select(files_t.c.id).where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.persona_id == persona_id,
                    files_t.c.legacy_ref == legacy_ref,
                )
            ).scalar_one_or_none()
        return None if found is None else str(found)

    def names(self, file_ids: list[str]) -> dict[str, tuple[str, frozenset[str]]]:
        """For each of the files registered from (or tied to) a by-name path: that path, and
        the hashes of its versions. A conversation document's is its working copy, which
        goes with the document, so it is left out."""
        with rls_connection(self._engine, self._owner) as conn:
            rows = conn.execute(
                select(files_t.c.id, files_t.c.legacy_ref, versions_t.c.content_hash)
                .join(
                    versions_t,
                    (versions_t.c.file_id == files_t.c.id)
                    & (versions_t.c.owner_id == files_t.c.owner_id),
                )
                .where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.id.in_(file_ids),
                    files_t.c.legacy_ref.is_not(None),
                    ~is_document(),
                )
            ).all()
        found: dict[str, tuple[str, frozenset[str]]] = {}
        for row in rows:
            _, hashes = found.get(row.id, ("", frozenset()))
            found[str(row.id)] = (str(row.legacy_ref), hashes | {str(row.content_hash)})
        return found

    def file_for_document(self, persona_id: str, conversation_id: str, doc_ref: str) -> str | None:
        """The file of a conversation's document (its working copy is not a version path,
        so :meth:`file_for_ref` does not find it), or ``None``."""
        with rls_connection(self._engine, self._owner) as conn:
            found = conn.execute(
                select(files_t.c.id).where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.persona_id == persona_id,
                    files_t.c.conversation_id == conversation_id,
                    files_t.c.document_ref == doc_ref,
                )
            ).scalar_one_or_none()
        return None if found is None else str(found)

    def write_if_head(
        self, persona_id: str, file_id: str, version: int, path: str, write: Callable[[], object]
    ) -> bool:
        """Under ``path``'s lock: call ``write`` only if ``version`` is still the file's
        head. Two edits that commit one after the other then write a working copy in
        that order whatever order they get here, so it always ends at the head's bytes:
        the earlier one, coming late, finds the head moved and writes nothing."""
        with rls_connection(self._engine, self._owner) as conn:
            self.lock_paths(conn, persona_id, [path])
            head = conn.execute(
                select(files_t.c.head_version).where(
                    files_t.c.id == file_id, files_t.c.owner_id == self._owner
                )
            ).scalar_one_or_none()
            if head != version:
                return False
            write()
            return True

    def document_files(self, conversation_id: str, doc_ref: str | None = None) -> list[str]:
        """The files of a conversation's documents (uploaded or made for it), or of one."""
        query = select(files_t.c.id).where(
            files_t.c.owner_id == self._owner,
            files_t.c.conversation_id == conversation_id,
            files_t.c.document_ref.is_not(None),
        )
        if doc_ref is not None:
            query = query.where(files_t.c.document_ref == doc_ref)
        with rls_connection(self._engine, self._owner) as conn:
            return [str(r) for r in conn.execute(query).scalars()]

    def persona_files(self, persona_id: str) -> list[str]:
        with rls_connection(self._engine, self._owner) as conn:
            return [
                str(r)
                for r in conn.execute(
                    select(files_t.c.id).where(
                        files_t.c.owner_id == self._owner, files_t.c.persona_id == persona_id
                    )
                ).scalars()
            ]

    def delete_files(self, persona_id: str, file_ids: list[str]) -> set[str]:
        """Delete whole files (D-FV0-04): their rows go (the versions cascade), in one
        transaction. Returns the workspace paths their versions had: each may now be
        unreferenced, which :meth:`remove_if_unreferenced` decides under the path's lock."""
        if not file_ids:
            return set()
        with rls_connection(self._engine, self._owner) as conn:
            paths = set(
                conn.execute(
                    select(versions_t.c.workspace_path).where(
                        versions_t.c.owner_id == self._owner,
                        versions_t.c.file_id.in_(file_ids),
                    )
                ).scalars()
            )
            conn.execute(
                delete(files_t).where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.persona_id == persona_id,
                    files_t.c.id.in_(file_ids),
                )
            )
        return paths

    def remove_if_unreferenced(
        self, persona_id: str, path: str, remove: Callable[[], object]
    ) -> bool:
        """Under the path's lock: when no file of the persona has a version at ``path``,
        call ``remove`` (which deletes its bytes) before the lock is released. A producer
        registering the same bytes takes the same lock, so it either committed first (the
        bytes are referenced, and kept) or puts them again after (T10's race ruling)."""
        with rls_connection(self._engine, self._owner) as conn:
            self.lock_paths(conn, persona_id, [path])
            if self._file_at(conn, persona_id, path) is not None:
                return False
            remove()
            return True

    def _files_at(self, conn: Connection, persona_id: str, path: str) -> list[Row[Any]]:
        """The persona's versions at ``path``, with their file's origin, compared through
        :func:`~persona.files.paths.fold` (Review B second pass C-4, third pass D-3): on a
        case-insensitive disk any spelling that folds to a version's path opens its bytes.
        A content-addressed path is narrowed to its hash first, which every version at
        such a path has; any other path is compared against all the persona's versions."""
        folded = fold(path)
        query = (
            select(
                versions_t.c.file_id,
                versions_t.c.workspace_path,
                versions_t.c.source,
                files_t.c.origin,
            )
            .join(
                files_t,
                (files_t.c.id == versions_t.c.file_id)
                & (files_t.c.owner_id == versions_t.c.owner_id),
            )
            .where(files_t.c.owner_id == self._owner, files_t.c.persona_id == persona_id)
        )
        hashed = _CONTENT_ADDRESSED.match(folded)
        if hashed is not None:
            query = query.where(versions_t.c.content_hash == (hashed[1] or hashed[2]))
        return [r for r in conn.execute(query).all() if fold(r.workspace_path) == folded]

    def _file_at(self, conn: Connection, persona_id: str, path: str) -> str | None:
        """A file of the persona with a version at ``path``, or ``None``."""
        rows = self._files_at(conn, persona_id, path)
        return str(rows[0].file_id) if rows else None

    def _taken_for_persona(
        self, conn: Connection, persona_id: str, path: str, *, besides: FileRef | None = None
    ) -> str | None:
        """The file that keeps a persona's write off ``path``, or ``None`` (Review B second
        pass C-3, narrowed by the third pass, D-4): an uploaded file, or a version there that
        is not the persona's own (a user's or a system producer's). The persona's own earlier
        outputs may share a path, since sidecars are write-once and shared bytes are kept
        while any file names them. ``besides`` is the file being edited. When it is an
        upload, another upload there keeps nothing off: the path holds these very bytes
        (it is named by their hash), and it names a user's upload either way."""
        for row in self._files_at(conn, persona_id, path):
            if besides is not None and (
                row.file_id == besides.file_id or row.origin == besides.origin == "uploaded"
            ):
                continue
            if row.origin == "uploaded" or row.source != "persona_self":
                return str(row.file_id)
        return None

    def version(self, file_id: str, version: int) -> FileVersion:
        with rls_connection(self._engine, self._owner) as conn:
            return self._version(conn, file_id, version)

    # ----- writes -----------------------------------------------------------------------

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
        put: Callable[[], object] | None = None,
        discard: Callable[[], object] | None = None,
        exclusive_path: bool = False,
    ) -> EditResult:
        """``put`` (an api addition beside the port) stores the version's bytes inside the
        transaction, under the path's lock, so a delete of another file naming the same
        bytes cannot remove them between the put and the row (T10's race ruling). It runs
        last, once nothing can refuse the file; ``discard`` removes what it stored when it
        or the commit fails and no file has a version there.

        ``exclusive_path`` (a persona's write, Review B second pass C-3, third pass D-4):
        when an uploaded file, or a version that is not the persona's own, is already at the
        path, nothing is put or recorded and :class:`PathInUseError` names that file.
        Checked under the same lock.
        """
        file_id = str(uuid.uuid4())
        now = self._clock()
        with self._recording(persona_id, content.workspace_path, discard) as conn:
            if exclusive_path:
                taken = self._taken_for_persona(conn, persona_id, content.workspace_path)
                if taken is not None:
                    raise PathInUseError(content.workspace_path, taken)
            self._check_home(conn, persona_id, conversation_id, document_ref)
            conn.execute(
                insert(files_t).values(
                    id=file_id,
                    owner_id=self._owner,
                    persona_id=persona_id,
                    conversation_id=conversation_id,
                    origin=origin,
                    kind=kind,
                    display_name=display_name,
                    media_type=media_type,
                    head_version=1,
                    legacy_ref=legacy_ref,
                    document_ref=document_ref,
                    created_at=now,
                    updated_at=now,
                )
            )
            self._insert_version(
                conn,
                file_id,
                1,
                content=(content.workspace_path, content.content_hash, content.size_bytes),
                source=source,
                actor=actor,
                conversation_id=conversation_id,
                operations=(),
                restored_from=None,
                now=now,
            )
            if put is not None:
                put()
            return EditResult(
                file=self._file(conn, file_id),
                version=self._version(conn, file_id, 1),
                changed=True,
            )

    @contextmanager
    def _recording(
        self, persona_id: str, path: str, discard: Callable[[], object] | None
    ) -> Iterator[Connection]:
        """One transaction that records a version at ``path``, holding its lock. When it
        fails, ``discard`` runs after the rollback, unless a file has a version there."""
        try:
            with rls_connection(self._engine, self._owner) as conn:
                self.lock_paths(conn, persona_id, [path])
                yield conn
        except BaseException:
            if discard is not None:
                try:
                    self.remove_if_unreferenced(persona_id, path, discard)
                except Exception:  # noqa: BLE001 - the first error is the one to raise
                    _log.warning("could not take back the bytes of a version not recorded")
            raise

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
        put: Callable[[], object] | None = None,
        discard: Callable[[], object] | None = None,
        exclusive_path: bool = False,
    ) -> EditResult:
        """Lazy registration (D-FV0-02): ``INSERT ... ON CONFLICT DO NOTHING`` on the
        unique keys ``(persona_id, legacy_ref)`` and ``(conversation_id, document_ref)``,
        so two first resolves at once converge on one file. Under read committed the
        second insert waits for the first one's transaction, then does nothing; the file
        it then reads is the first one's, and nothing is put. ``put``, ``discard`` and
        ``exclusive_path`` are as for :meth:`create_file`."""
        file_id = str(uuid.uuid4())
        now = self._clock()
        with self._recording(persona_id, content.workspace_path, discard) as conn:
            if exclusive_path:
                taken = self._taken_for_persona(conn, persona_id, content.workspace_path)
                if taken is not None:
                    raise PathInUseError(content.workspace_path, taken)
            self._check_home(conn, persona_id, conversation_id, document_ref)
            inserted = conn.execute(
                _insert_ignoring_conflicts(conn)(files_t)
                .values(
                    id=file_id,
                    owner_id=self._owner,
                    persona_id=persona_id,
                    conversation_id=conversation_id,
                    origin=origin,
                    kind=kind,
                    display_name=display_name,
                    media_type=media_type,
                    head_version=1,
                    legacy_ref=legacy_ref,
                    document_ref=document_ref,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing()
                .returning(files_t.c.id)
            ).scalar_one_or_none()
            if inserted is None:
                existing = self._registered(conn, persona_id, legacy_ref, document_ref)
                return EditResult(
                    file=existing,
                    version=self._version(conn, existing.file_id, existing.head_version),
                    changed=False,
                )
            self._insert_version(
                conn,
                file_id,
                1,
                content=(content.workspace_path, content.content_hash, content.size_bytes),
                source=source,
                actor=actor,
                conversation_id=conversation_id,
                operations=(),
                restored_from=None,
                now=now,
            )
            if put is not None:
                put()
            return EditResult(
                file=self._file(conn, file_id),
                version=self._version(conn, file_id, 1),
                changed=True,
            )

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
        put: Callable[[], object] | None = None,
        discard: Callable[[], object] | None = None,
        exclusive_path: bool = False,
    ) -> EditResult:
        """``put`` stores the new version's bytes inside the transaction, under the
        path's lock (an api addition beside the port, as for :meth:`create_file`), after the
        compare-and-set: a stale edit stores nothing.
        ``exclusive_path`` (a persona's edit, Review B third pass, D-1): as for
        :meth:`create_file`, the file being edited aside."""
        now = self._clock()
        # A file's persona never changes; read it first, so the lock is the
        # transaction's first statement (SQLite's ``BEGIN IMMEDIATE`` must be).
        file = self.get_file(file_id)
        with self._recording(file.persona_id, content.workspace_path, discard) as conn:
            if exclusive_path:
                taken = self._taken_for_persona(
                    conn, file.persona_id, content.workspace_path, besides=file
                )
                if taken is not None:
                    raise PathInUseError(content.workspace_path, taken)
            version = self._advance(conn, file_id, base_version, now)
            self._insert_version(
                conn,
                file_id,
                version,
                content=(content.workspace_path, content.content_hash, content.size_bytes),
                source=source,
                actor=actor,
                conversation_id=conversation_id,
                operations=_recorded_operations(operations),
                restored_from=None,
                now=now,
            )
            if put is not None:
                put()
            return EditResult(
                file=self._file(conn, file_id),
                version=self._version(conn, file_id, version),
                changed=True,
            )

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
        now = self._clock()
        with rls_connection(self._engine, self._owner) as conn:
            version = self._advance(conn, file_id, base_version, now)
            if not 1 <= to_version < version:
                raise PersonaNotFoundError(
                    "There is no such version of that file to restore.",
                    context={"file_id": file_id, "version": str(to_version)},
                )
            earlier = self._version(conn, file_id, to_version)
            self._insert_version(
                conn,
                file_id,
                version,
                content=(earlier.workspace_path, earlier.content_hash, earlier.size_bytes),
                source=source,
                actor=actor,
                conversation_id=conversation_id,
                operations=(),
                restored_from=to_version,
                now=now,
            )
            return EditResult(
                file=self._file(conn, file_id),
                version=self._version(conn, file_id, version),
                changed=True,
            )

    # ----- the parts --------------------------------------------------------------------

    def _advance(self, conn: Connection, file_id: str, base_version: int, now: datetime) -> int:
        """The compare-and-set: the new head, or stale with the current one."""
        moved = None
        if base_version < _MAX_VERSION:  # past it, no head: the column cannot hold it
            moved = conn.execute(
                update(files_t)
                .where(
                    files_t.c.id == file_id,
                    files_t.c.owner_id == self._owner,
                    files_t.c.head_version == base_version,
                )
                .values(head_version=files_t.c.head_version + 1, updated_at=now)
                .returning(files_t.c.head_version)
            ).scalar_one_or_none()
        if moved is None:
            head = self._file(conn, file_id).head_version  # not visible: not found
            raise StaleFileVersionError(
                file_id=file_id, base_version=base_version, head_version=head
            )
        return int(moved)

    def lock_paths(self, conn: Connection, persona_id: str, paths: list[str]) -> None:
        """The race lock (T10's ruling): held to the end of the transaction, so a put plus
        its version row, and a reference check plus its byte removal, never interleave.
        Postgres: a transaction-scoped advisory lock per (owner, persona, path), taken in a
        fixed order. SQLite (community, one owner): ``BEGIN IMMEDIATE``, the database's
        write lock taken at once, which serializes every writer."""
        if conn.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            return
        # One lock for every spelling that folds to the same path (Review B third pass).
        for path in sorted({fold(each) for each in paths}):
            conn.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _path_key(self._owner, persona_id, path)},
            )

    def _check_home(
        self,
        conn: Connection,
        persona_id: str,
        conversation_id: str | None,
        document_ref: str | None,
    ) -> None:
        """The persona, and the conversation if any, must be this owner's (and the
        conversation that persona's): a plain foreign key would not stop either. A
        document's file must have a conversation: a rule here and not a constraint, which
        would refuse a conversation's delete by the version of the product before files."""
        persona = conn.execute(
            select(personas_t.c.id).where(
                personas_t.c.id == persona_id, personas_t.c.owner_id == self._owner
            )
        ).first()
        if persona is None:
            raise PersonaNotFoundError(
                "That persona was not found.", context={"persona_id": persona_id}
            )
        if conversation_id is None:
            if document_ref is not None:
                raise PersonaNotFoundError(
                    "A document belongs to a conversation.", context={"document_ref": document_ref}
                )
            return
        conversation = conn.execute(
            select(conversations_t.c.id).where(
                conversations_t.c.id == conversation_id,
                conversations_t.c.owner_id == self._owner,
                conversations_t.c.persona_id == persona_id,
            )
        ).first()
        if conversation is None:
            raise PersonaNotFoundError(
                "That conversation was not found.", context={"conversation_id": conversation_id}
            )

    def _insert_version(  # noqa: PLR0913 - one row's columns
        self,
        conn: Connection,
        file_id: str,
        version: int,
        *,
        content: tuple[str, str, int],
        source: VersionSource,
        actor: str,
        conversation_id: str | None,
        operations: tuple[dict[str, Any], ...],
        restored_from: int | None,
        now: datetime,
    ) -> None:
        path, content_hash, size = content
        conn.execute(
            insert(versions_t).values(
                file_id=file_id,
                version=version,
                owner_id=self._owner,
                workspace_path=path,
                content_hash=content_hash,
                size_bytes=size,
                source=source,
                actor=actor,
                conversation_id=conversation_id,
                operations=list(operations),
                restored_from=restored_from,
                created_at=now,
            )
        )

    def _registered(
        self, conn: Connection, persona_id: str, legacy_ref: str, document_ref: str | None
    ) -> FileRef:
        """The file a conflicting registration already made: by its legacy ref, else by its
        document."""
        by_ref = conn.execute(
            select(files_t.c.id).where(
                files_t.c.owner_id == self._owner,
                files_t.c.persona_id == persona_id,
                files_t.c.legacy_ref == legacy_ref,
            )
        ).scalar_one_or_none()
        if by_ref is None and document_ref is not None:
            by_ref = conn.execute(
                select(files_t.c.id).where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.persona_id == persona_id,
                    files_t.c.document_ref == document_ref,
                )
            ).scalar_one_or_none()
        if by_ref is None:  # pragma: no cover - a conflict always names a visible row
            raise PersonaNotFoundError(
                "That file was not found.", context={"legacy_ref": legacy_ref[:120]}
            )
        return self._file(conn, str(by_ref))

    def _file(self, conn: Connection, file_id: str) -> FileRef:
        row = conn.execute(
            select(files_t).where(files_t.c.id == file_id, files_t.c.owner_id == self._owner)
        ).first()
        if row is None:
            raise PersonaNotFoundError("That file was not found.", context={"file_id": file_id})
        return FileRef(
            file_id=row.id,
            persona_id=row.persona_id,
            conversation_id=row.conversation_id,
            origin=row.origin,
            kind=row.kind,
            display_name=row.display_name,
            media_type=row.media_type,
            head_version=row.head_version,
            # A conversation row deleted alone leaves its documents' files without a home:
            # each is a plain file then (:func:`is_document`).
            document_ref=row.document_ref if row.conversation_id is not None else None,
            created_at=stored_instant(row.created_at),
            updated_at=stored_instant(row.updated_at),
        )

    def _version(self, conn: Connection, file_id: str, version: int) -> FileVersion:
        row = None
        if 1 <= version <= _MAX_VERSION:  # any other number overflows the column's type
            row = conn.execute(
                select(versions_t).where(
                    versions_t.c.file_id == file_id,
                    versions_t.c.version == version,
                    versions_t.c.owner_id == self._owner,
                )
            ).first()
        if row is None:
            raise PersonaNotFoundError(
                "That version of the file was not found.",
                context={"file_id": file_id, "version": str(version)},
            )
        return _version(row, operations=tuple(row.operations or ()))


def is_document() -> ColumnElement[bool]:
    """Whether a ``files`` row is a conversation document's: it has a doc ref and still has
    its conversation."""
    return files_t.c.document_ref.is_not(None) & files_t.c.conversation_id.is_not(None)


def _recorded_operations(operations: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
    """An edit's operations as its version keeps them: whole, or only their names when they
    take more than :data:`MAX_STORED_OPERATIONS_BYTES`."""
    if len(json.dumps(operations)) <= MAX_STORED_OPERATIONS_BYTES:
        return operations
    return tuple({"op": each.get("op"), "content_omitted": True} for each in operations)


def _path_key(owner_id: str, persona_id: str, path: str) -> int:
    """A signed 64-bit advisory-lock key for one owner's persona's workspace path."""
    digest = hashlib.blake2b(
        f"{owner_id}\x00{persona_id}\x00{path}".encode(), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big", signed=True)


def _insert_ignoring_conflicts(conn: Connection) -> Callable[..., Any]:
    """The dialect's ``insert`` with ``on_conflict_do_nothing`` (Postgres and SQLite)."""
    if conn.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as postgres_insert  # noqa: PLC0415

        return postgres_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert  # noqa: PLC0415

    return sqlite_insert


def stored_instant(value: datetime | str) -> datetime:
    """A stored instant, tz-aware UTC (community SQLite hands it back naive)."""
    instant = aware_utc(value)
    if instant is None:  # pragma: no cover - the columns are NOT NULL
        msg = "a stored instant is missing"
        raise ValueError(msg)
    return instant


def _version(row: Row[Any], *, operations: tuple[dict[str, Any], ...]) -> FileVersion:
    return FileVersion(
        file_id=row.file_id,
        version=row.version,
        workspace_path=row.workspace_path,
        content_hash=row.content_hash,
        size_bytes=row.size_bytes,
        source=row.source,
        actor=row.actor,
        conversation_id=row.conversation_id,
        operations=operations,
        restored_from=row.restored_from,
        created_at=stored_instant(row.created_at),
    )
