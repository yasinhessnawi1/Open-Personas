"""What a persona's own file name means now (Spec FV0).

A persona names a file as it wrote it (``report.md``, ``out/report.md``). Its tools write
that path in place, and ``file_write`` records each write as a produced file without
saying where it wrote. So the name is tied to its file when it is next used:

- to the newest produced file of that name made from the bytes there now, if it came after
  the last change of the file the name meant before;
- else still to that one, if the bytes there are one of its versions;
- else to none: another tool wrote them, and they are recorded as a new file.

The tie is the file's ``legacy_ref``. After an edit, the bytes at the name become the new
head's (:meth:`PersonaFileNames.update`), so ``file_read`` reads what was saved.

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
from persona_api.services.file_version_store import stored_instant

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.files.model import FileRef
    from sqlalchemy import Connection, Engine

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

    def file_for(
        self, persona_id: str, ref: str, *, display_name: str, content_hash: str
    ) -> str | None:
        """The file the name ``ref`` means, given the hash of the bytes there now, or
        ``None`` when no file has them yet. The name is tied to it from here on."""
        with rls_connection(self._engine, self._owner) as conn:
            self._store.lock_paths(conn, persona_id, [ref])
            tied, meant = self._meaning(conn, persona_id, ref, display_name, content_hash)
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
            _, meant = self._meaning(conn, file.persona_id, ref, file.display_name, there)
            if meant != file.file_id:
                return False
            write(ref)
            return True

    def _tie(self, conn: Connection, file_id: str, ref: str | None) -> None:
        conn.execute(
            update(files_t)
            .where(files_t.c.id == file_id, files_t.c.owner_id == self._owner)
            .values(legacy_ref=ref)
        )

    def _meaning(
        self, conn: Connection, persona_id: str, ref: str, display_name: str, content_hash: str
    ) -> tuple[str | None, str | None]:
        """The file tied to ``ref``, and the one it means now (the module's rule)."""
        mine = (files_t.c.owner_id == self._owner, files_t.c.persona_id == persona_id)
        written = conn.execute(
            select(files_t.c.id, files_t.c.created_at)
            .join(
                versions_t,
                (versions_t.c.file_id == files_t.c.id)
                & (versions_t.c.owner_id == files_t.c.owner_id),
            )
            .where(
                *mine,
                files_t.c.origin == "produced",
                files_t.c.document_ref.is_(None),
                files_t.c.legacy_ref.is_(None),
                files_t.c.display_name == display_name,
                versions_t.c.version == 1,
                versions_t.c.source == "persona_self",
                versions_t.c.content_hash == content_hash,
            )
            .order_by(files_t.c.created_at.desc(), files_t.c.id.desc())
            .limit(1)
        ).first()
        newest = None if written is None else str(written.id)
        tied = conn.execute(
            select(files_t.c.id, files_t.c.head_version, files_t.c.updated_at).where(
                *mine, files_t.c.legacy_ref == ref
            )
        ).first()
        if tied is None:
            return None, newest
        versions = set(
            conn.execute(
                select(versions_t.c.version).where(
                    versions_t.c.owner_id == self._owner,
                    versions_t.c.file_id == tied.id,
                    versions_t.c.content_hash == content_hash,
                )
            ).scalars()
        )
        if tied.head_version in versions:
            return str(tied.id), str(tied.id)
        if written is not None and stored_instant(written.created_at) >= stored_instant(
            tied.updated_at
        ):
            return str(tied.id), newest
        return str(tied.id), str(tied.id) if versions else None
