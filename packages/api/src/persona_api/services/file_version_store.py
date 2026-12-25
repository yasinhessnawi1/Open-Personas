"""A persona's files and their versions, recorded (Spec FV0 T8, D-FV0-19 and D-FV0-20).

:class:`PostgresFileVersionStore` is the api's ``persona.files.ports.FileVersionStore``,
on the owner-scoped engine (the ``PostgresSkillConsentStore`` precedent). It runs on
Postgres in the hosted product, under RLS (migration 079), and on the community SQLite
engine (ruling A, 2026-10-22), where every query's own ``owner_id`` predicate does the
scoping. Every query carries that predicate on Postgres too, beside RLS.

- **Compare-and-set.** An edit is one transaction: the single
  ``UPDATE files SET head_version = head_version + 1 ... WHERE id = :id AND
  head_version = :base RETURNING head_version`` and the new version's insert. Zero rows is
  stale: :class:`~persona.files.errors.StaleFileVersionError` with the current head, and
  nothing is recorded. Under Postgres's read committed, a second writer on the same base
  waits for the first's row lock and then finds the head moved; the primary key
  ``(file_id, version)`` makes a double head impossible whatever the interleaving.
- **Rollback to K** is the same compare-and-set, recording K's bytes (path, hash, size)
  with ``restored_from = K`` and no operations.
- **Provenance** (D-FV0-20): ``source`` and ``actor`` on every version; ``operations``
  holds the edit's operations as JSON, empty for version 1 and for a rollback.
- **Ownership** (ruling on T8 finding 3): ``files.conversation_id`` is a plain foreign
  key, so the database alone would let a file name another owner's conversation.
  :meth:`create_file` first selects the persona and the conversation in the owner's
  session (RLS on Postgres, the owner predicate everywhere) and refuses either one it
  cannot see, or a conversation of another persona, as ``PersonaNotFoundError``.

Anything the owner cannot see is ``PersonaNotFoundError``, which discloses nothing.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from persona.errors import PersonaError, PersonaNotFoundError
from persona.files.errors import StaleFileVersionError
from persona.files.model import EditResult, FileRef, FileVersion
from persona.files.paths import fold
from sqlalchemy import delete, insert, select, text, update

from persona_api.db.engine import aware_utc, rls_connection
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import file_versions as versions_t
from persona_api.db.models import files as files_t
from persona_api.db.models import personas as personas_t

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.files.kinds import FileKind
    from persona.files.model import FileOrigin, VersionContent, VersionSource
    from sqlalchemy import Connection, Engine, Row

__all__ = ["PathInUseError", "PostgresFileVersionStore"]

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

    def versions(self, file_id: str) -> tuple[FileVersion, ...]:
        with rls_connection(self._engine, self._owner) as conn:
            self._file(conn, file_id)
            rows = conn.execute(
                select(versions_t)
                .where(versions_t.c.file_id == file_id, versions_t.c.owner_id == self._owner)
                .order_by(versions_t.c.version)
            ).all()
        return tuple(_version(row) for row in rows)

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
        path is the head of another, non-document file (content addressing shares paths)."""
        with rls_connection(self._engine, self._owner) as conn:
            rows = conn.execute(
                select(
                    versions_t.c.workspace_path,
                    versions_t.c.version,
                    files_t.c.head_version,
                    files_t.c.document_ref,
                )
                .join(
                    files_t,
                    (files_t.c.id == versions_t.c.file_id)
                    & (files_t.c.owner_id == versions_t.c.owner_id),
                )
                .where(files_t.c.owner_id == self._owner, files_t.c.persona_id == persona_id)
            ).all()
        hidden = {r.workspace_path for r in rows if r.version != r.head_version or r.document_ref}
        shown = {
            r.workspace_path for r in rows if r.version == r.head_version and r.document_ref is None
        }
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
        upload there is shown as an upload."""
        with rls_connection(self._engine, self._owner) as conn:
            rows = conn.execute(
                select(versions_t.c.workspace_path, files_t.c.origin, files_t.c.conversation_id)
                .join(
                    files_t,
                    (files_t.c.id == versions_t.c.file_id)
                    & (files_t.c.owner_id == versions_t.c.owner_id),
                )
                .where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.persona_id == persona_id,
                    files_t.c.document_ref.is_(None),
                    versions_t.c.version == files_t.c.head_version,
                )
            ).all()
        facts: dict[str, tuple[set[str], set[str]]] = {}
        for row in rows:
            origins, conversations = facts.setdefault(row.workspace_path, (set(), set()))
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
            self._lock_paths(conn, persona_id, [path])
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
            self._lock_paths(conn, persona_id, [path])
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
        self, conn: Connection, persona_id: str, path: str, *, besides: str | None = None
    ) -> str | None:
        """The file that keeps a persona's write off ``path``, or ``None`` (Review B second
        pass C-3, narrowed by the third pass, D-4): an uploaded file, or a version there that
        is not the persona's own (a user's or a system producer's). The persona's own earlier
        outputs may share a path, since sidecars are write-once and shared bytes are kept
        while any file names them. ``besides`` is the file being edited."""
        for row in self._files_at(conn, persona_id, path):
            if row.file_id == besides:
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
        exclusive_path: bool = False,
    ) -> EditResult:
        """``put`` (an api addition beside the port) stores the version's bytes inside the
        transaction, under the path's lock, so a delete of another file naming the same
        bytes cannot remove them between the put and the row (T10's race ruling).

        ``exclusive_path`` (a persona's write, Review B second pass C-3, third pass D-4):
        when an uploaded file, or a version that is not the persona's own, is already at the
        path, nothing is put or recorded and :class:`PathInUseError` names that file.
        Checked under the same lock.
        """
        file_id = str(uuid.uuid4())
        now = self._clock()
        with rls_connection(self._engine, self._owner) as conn:
            self._lock_paths(conn, persona_id, [content.workspace_path])
            if exclusive_path:
                taken = self._taken_for_persona(conn, persona_id, content.workspace_path)
                if taken is not None:
                    raise PathInUseError(content.workspace_path, taken)
            if put is not None:
                put()
            self._check_home(conn, persona_id, conversation_id)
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
            return EditResult(
                file=self._file(conn, file_id),
                version=self._version(conn, file_id, 1),
                changed=True,
            )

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
    ) -> EditResult:
        """Lazy registration (D-FV0-02): ``INSERT ... ON CONFLICT DO NOTHING`` on the
        unique keys ``(persona_id, legacy_ref)`` and ``(conversation_id, document_ref)``,
        so two first resolves at once converge on one file. Under read committed the
        second insert waits for the first one's transaction, then does nothing; the file
        it then reads is the first one's. The version's path is locked, and ``put`` (when
        the bytes are copied) runs under the lock, as for :meth:`create_file`."""
        file_id = str(uuid.uuid4())
        now = self._clock()
        with rls_connection(self._engine, self._owner) as conn:
            self._lock_paths(conn, persona_id, [content.workspace_path])
            if put is not None:
                put()
            self._check_home(conn, persona_id, conversation_id)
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
        exclusive_path: bool = False,
    ) -> EditResult:
        """``put`` stores the new version's bytes inside the transaction, under the
        path's lock (an api addition beside the port, as for :meth:`create_file`).
        ``exclusive_path`` (a persona's edit, Review B third pass, D-1): as for
        :meth:`create_file`, the file being edited aside."""
        now = self._clock()
        # A file's persona never changes; read it first, so the lock is the
        # transaction's first statement (SQLite's ``BEGIN IMMEDIATE`` must be).
        persona_id = self.get_file(file_id).persona_id
        with rls_connection(self._engine, self._owner) as conn:
            self._lock_paths(conn, persona_id, [content.workspace_path])
            if exclusive_path:
                taken = self._taken_for_persona(
                    conn, persona_id, content.workspace_path, besides=file_id
                )
                if taken is not None:
                    raise PathInUseError(content.workspace_path, taken)
            if put is not None:
                put()
            version = self._advance(conn, file_id, base_version, now)
            self._insert_version(
                conn,
                file_id,
                version,
                content=(content.workspace_path, content.content_hash, content.size_bytes),
                source=source,
                actor=actor,
                conversation_id=conversation_id,
                operations=operations,
                restored_from=None,
                now=now,
            )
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

    def _lock_paths(self, conn: Connection, persona_id: str, paths: list[str]) -> None:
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

    def _check_home(self, conn: Connection, persona_id: str, conversation_id: str | None) -> None:
        """The persona, and the conversation if any, must be this owner's (and the
        conversation that persona's): a plain foreign key would not stop either."""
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
            document_ref=row.document_ref,
            created_at=_instant(row.created_at),
            updated_at=_instant(row.updated_at),
        )

    def _version(self, conn: Connection, file_id: str, version: int) -> FileVersion:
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
        return _version(row)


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


def _instant(value: datetime | str) -> datetime:
    """A stored instant, tz-aware UTC (community SQLite hands it back naive)."""
    instant = aware_utc(value)
    if instant is None:  # pragma: no cover - the columns are NOT NULL
        msg = "a stored instant is missing"
        raise ValueError(msg)
    return instant


def _version(row: Row[Any]) -> FileVersion:
    return FileVersion(
        file_id=row.file_id,
        version=row.version,
        workspace_path=row.workspace_path,
        content_hash=row.content_hash,
        size_bytes=row.size_bytes,
        source=row.source,
        actor=row.actor,
        conversation_id=row.conversation_id,
        operations=tuple(row.operations or ()),
        restored_from=row.restored_from,
        created_at=_instant(row.created_at),
    )
