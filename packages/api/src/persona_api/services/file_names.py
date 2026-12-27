"""What a persona's own file name means now (Spec FV0).

A persona names a file as it wrote it (``report.md``, ``out/report.md``). Its tools write
that path in place, and ``file_write`` records each write as a produced file without
saying where it wrote. So the name is tied to its file when it is next used:

- still to the file it meant before, if the bytes there are its head;
- else to a produced file of that name made from the bytes there now, if it came after the
  last change of the file the name meant before;
- else still to that one, if the bytes there are one of its versions;
- else to such a produced file whatever its age;
- else to none: another tool wrote them, and they are recorded as a new file.

Of several such files, the newest made in the conversation that asks, else the newest: the
same text may have been written under one name in two conversations.

The tie is the file's ``legacy_ref``. After an edit, the bytes at the name become the new
head's (:meth:`PersonaFileNames.update`), so ``file_read`` reads what was saved. When a file
is deleted, the copies of it at the names it was written under go too, tied or not
(:meth:`PersonaFileNames.remove_copy`), so the persona cannot read what the user deleted.

**Never an upload.** Only a path outside the folders the product writes is a persona's name
(:func:`is_persona_name`): everything a user gives is stored in those, whoever writes there
later, so no file there counts as the persona's. And a name is tied only to a file recorded
as produced by the persona, so no file's origin changes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from persona.files.paths import fold
from sqlalchemy import select, update

from persona_api.db.engine import rls_connection
from persona_api.db.models import file_versions as versions_t
from persona_api.db.models import files as files_t
from persona_api.services.file_registry import clean_name
from persona_api.services.file_version_store import is_document, stored_instant

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import Any

    from persona.files.model import FileRef
    from sqlalchemy import Connection, Engine, Row

    from persona_api.services.file_version_store import PostgresFileVersionStore

__all__ = ["PersonaFileNames", "is_persona_name"]

#: The workspace folders the product stores a user's files, documents and versions in.
_PRODUCT_FOLDERS = frozenset({"uploads", "conversations", "files"})


def is_persona_name(ref: str) -> bool:
    """Whether only the persona's own tools write the canonical ``ref``.

    The first folder is compared as a disk may read it (case, trailing dots and spaces).
    """
    first = fold(ref.split("/", 1)[0]).rstrip(" .")
    return first not in _PRODUCT_FOLDERS and "~" not in first  # ``CONVER~1``, a short name


class PersonaFileNames:
    """The names one owner's personas gave their files."""

    def __init__(self, rls_engine: Engine, owner_id: str, store: PostgresFileVersionStore) -> None:
        self._engine = rls_engine
        self._owner = owner_id
        self._store = store

    def file_for(  # noqa: PLR0913 - the name, what is there, and who asks
        self,
        persona_id: str,
        ref: str,
        *,
        display_name: str,
        content_hash: str,
        conversation_id: str | None = None,
    ) -> str | None:
        """The file the name ``ref`` means in ``conversation_id``, given the hash of the
        bytes there now, or ``None`` when no file has them yet. The name is tied to it from
        here on."""
        with rls_connection(self._engine, self._owner) as conn:
            self._store.lock_paths(conn, persona_id, [ref])
            tied, meant = self._meaning(
                conn, persona_id, ref, display_name, content_hash, conversation_id
            )
            if tied != meant:
                if tied is not None:
                    self._tie(conn, tied, None)
                if meant is not None:
                    self._tie(conn, meant, ref)
            return meant

    def update(
        self,
        file: FileRef,
        hash_there: Callable[[str], str | None],
        write: Callable[[str], object],
    ) -> bool:
        """Under the lock of the persona's name for ``file``: ``write(ref)``, when ``file``
        is still at its head and the name still means it. ``hash_there(ref)`` is the hash of
        the bytes there now, ``None`` for none."""
        ref, _ = self._store.names([file.file_id]).get(file.file_id, (None, None))
        if ref is None or not is_persona_name(ref):
            return False
        with rls_connection(self._engine, self._owner) as conn:
            self._store.lock_paths(conn, file.persona_id, [ref])
            head = conn.execute(
                select(files_t.c.head_version).where(
                    files_t.c.id == file.file_id, files_t.c.owner_id == self._owner
                )
            ).scalar_one_or_none()
            there = hash_there(ref)
            if head != file.head_version or there is None:
                return False
            _, meant = self._meaning(
                conn, file.persona_id, ref, file.display_name, there, file.conversation_id
            )
            if meant != file.file_id:
                return False
            write(ref)
            return True

    def give_up(self, persona_id: str, file_id: str, ref: str, *, content_hash: str) -> None:
        """``ref`` no longer names ``file_id``, unless the file has a version with the bytes
        there now, whose hash is ``content_hash``."""
        with rls_connection(self._engine, self._owner) as conn:
            self._store.lock_paths(conn, persona_id, [ref])
            tied = self._tied(conn, persona_id, ref)
            if (
                tied is not None
                and str(tied.id) == file_id
                and not self._versions_with(conn, file_id, content_hash)
            ):
                self._tie(conn, file_id, None)

    def contents(self, file_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """The files' names, each with the hash and size of every version of the files so
        named. A conversation document is left out: its copies go with the document."""
        with rls_connection(self._engine, self._owner) as conn:
            rows = conn.execute(
                select(files_t.c.display_name, versions_t.c.content_hash, versions_t.c.size_bytes)
                .join(versions_t, _SAME_FILE)
                .where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.id.in_(file_ids),
                    ~is_document(),
                )
            ).all()
        found: dict[str, dict[str, int]] = {}
        for row in rows:
            found.setdefault(str(row.display_name), {})[str(row.content_hash)] = row.size_bytes
        return found

    def remove_copy(
        self,
        persona_id: str,
        ref: str,
        deleted: Mapping[str, int],
        hash_there: Callable[[str], str | None],
        remove: Callable[[], object],
    ) -> bool:
        """Under the lock of ``ref``: ``remove()``, when the bytes there are one of the
        ``deleted`` versions and no file that is left has them under that name."""
        with rls_connection(self._engine, self._owner) as conn:
            self._store.lock_paths(conn, persona_id, [ref])
            there = hash_there(ref)
            if there is None or there not in deleted:
                return False
            kept = conn.execute(
                select(files_t.c.id)
                .join(versions_t, _SAME_FILE)
                .where(
                    files_t.c.owner_id == self._owner,
                    files_t.c.persona_id == persona_id,
                    ~is_document(),
                    versions_t.c.content_hash == there,
                    (files_t.c.legacy_ref == ref) | (files_t.c.display_name == clean_name(ref)),
                )
                .limit(1)
            ).first()
            if kept is not None:
                return False
            remove()
            return True

    def _tie(self, conn: Connection, file_id: str, ref: str | None) -> None:
        conn.execute(
            update(files_t)
            .where(files_t.c.id == file_id, files_t.c.owner_id == self._owner)
            .values(legacy_ref=ref)
        )

    def _tied(self, conn: Connection, persona_id: str, ref: str) -> Row[Any] | None:
        return conn.execute(
            select(files_t.c.id, files_t.c.head_version, files_t.c.updated_at).where(
                files_t.c.owner_id == self._owner,
                files_t.c.persona_id == persona_id,
                files_t.c.legacy_ref == ref,
            )
        ).first()

    def _versions_with(self, conn: Connection, file_id: str, content_hash: str) -> set[int]:
        return set(
            conn.execute(
                select(versions_t.c.version).where(
                    versions_t.c.owner_id == self._owner,
                    versions_t.c.file_id == file_id,
                    versions_t.c.content_hash == content_hash,
                )
            ).scalars()
        )

    def _written(
        self, conn: Connection, persona_id: str, display_name: str, content_hash: str
    ) -> Sequence[Row[Any]]:
        """The files the persona made as ``display_name`` from these bytes that no name is
        tied to, newest first."""
        return conn.execute(
            select(files_t.c.id, files_t.c.created_at, files_t.c.conversation_id)
            .join(versions_t, _SAME_FILE)
            .where(
                files_t.c.owner_id == self._owner,
                files_t.c.persona_id == persona_id,
                files_t.c.origin == "produced",
                files_t.c.document_ref.is_(None),
                files_t.c.legacy_ref.is_(None),
                files_t.c.display_name == display_name,
                versions_t.c.version == 1,
                versions_t.c.source == "persona_self",
                versions_t.c.content_hash == content_hash,
            )
            .order_by(files_t.c.created_at.desc(), files_t.c.id.desc())
        ).all()

    def _meaning(  # noqa: PLR0913 - the name, what is there, and who asks
        self,
        conn: Connection,
        persona_id: str,
        ref: str,
        display_name: str,
        content_hash: str,
        conversation_id: str | None,
    ) -> tuple[str | None, str | None]:
        """The file tied to ``ref``, and the one it means now (the module's rule)."""
        written = self._written(conn, persona_id, display_name, content_hash)
        tied = self._tied(conn, persona_id, ref)
        if tied is None:
            return None, _nearest(written, conversation_id)
        tied_id = str(tied.id)
        versions = self._versions_with(conn, tied_id, content_hash)
        if tied.head_version in versions:
            return tied_id, tied_id
        changed = stored_instant(tied.updated_at)
        later = [row for row in written if stored_instant(row.created_at) >= changed]
        if later:
            return tied_id, _nearest(later, conversation_id)
        return tied_id, tied_id if versions else _nearest(written, conversation_id)


#: A file joined to its versions.
_SAME_FILE = (versions_t.c.file_id == files_t.c.id) & (versions_t.c.owner_id == files_t.c.owner_id)


def _nearest(files: Sequence[Row[Any]], conversation_id: str | None) -> str | None:
    """The first of ``files`` made in ``conversation_id``, else the first, if any."""
    here = [
        f for f in files if conversation_id is not None and f.conversation_id == conversation_id
    ]
    first = next(iter(here or files), None)
    return None if first is None else str(first.id)
