"""What the Files list needs to know about a persona's files (Spec FV0, D-FV0-04).

The list walks the stored objects and shows each file once, at its head. One query gives
what the rows say about them:

- **Skipped** (:attr:`ListedFiles.hidden`): every version that is not its file's head, and
  every version of a conversation document, whose working copy is what the list shows,
  unless the same path is the head of another, non-document file (content addressing
  shares paths).
- **Skipped while it is the same thing** (:meth:`ListedFiles.is_copy`): the by-name path a
  file was registered from or is tied to, as long as the bytes there are one of the file's
  versions. Another tool may write something else there; that is listed, so what a persona
  can read is never out of the user's sight.
- **Who and where** (:attr:`ListedFiles.facts`), per listed path: the origins and home
  conversations of every file there. A shared path has one write-once sidecar, so the list
  takes these from the rows: each conversation whose file is there lists it, and an upload
  there is shown as an upload. A file registered from a by-name path counts as uploaded only
  for the consent gate, since who made it is not known: it gives no origin here, and is
  shown as its sidecar says.

Objects no file names (from before versions, not yet registered) are listed as before.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from persona_api.db.engine import rls_connection
from persona_api.db.models import file_versions as versions_t
from persona_api.db.models import files as files_t
from persona_api.services.artifact_storage import artifact_key
from persona_api.services.file_registry import content_hash
from persona_api.services.file_version_store import is_document

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy import Engine

    from persona_api.storage import FileStorage

__all__ = ["ListedFiles", "listed_files"]


@dataclass(frozen=True)
class ListedFiles:
    """What the rows say about one persona's stored objects."""

    owner_id: str = ""
    persona_id: str = ""
    hidden: frozenset[str] = frozenset()
    #: By-name path to the hash and size of each version of its file.
    names: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    facts: Mapping[str, tuple[set[str], set[str]]] = field(default_factory=dict)

    def is_copy(self, storage: FileStorage, ref: str, size: int) -> bool:
        """Whether the object of ``size`` at ``ref`` is a file's by-name copy: one of the
        file's versions, byte for byte. Reads the object only when a version has its size."""
        versions = self.names.get(ref, {})
        if size not in versions.values():
            return False
        try:
            return content_hash(storage.get(self._key(ref))) in versions
        except OSError:  # gone or unreadable: shown rather than hidden
            return False

    def _key(self, ref: str) -> str:
        return artifact_key(self.owner_id, self.persona_id, ref)


def listed_files(*, rls_engine: Engine, owner_id: str, persona_id: str) -> ListedFiles:
    """The persona's files as the Files list needs them, in one query."""
    with rls_connection(rls_engine, owner_id) as conn:
        rows = conn.execute(
            select(
                versions_t.c.workspace_path,
                versions_t.c.version,
                versions_t.c.content_hash,
                versions_t.c.size_bytes,
                files_t.c.head_version,
                files_t.c.legacy_ref,
                files_t.c.origin,
                files_t.c.conversation_id,
                is_document().label("document"),
            )
            .join(
                files_t,
                (files_t.c.id == versions_t.c.file_id)
                & (files_t.c.owner_id == versions_t.c.owner_id),
            )
            .where(files_t.c.owner_id == owner_id, files_t.c.persona_id == persona_id)
        ).all()
    hidden: set[str] = set()
    names: dict[str, dict[str, int]] = {}
    facts: dict[str, tuple[set[str], set[str]]] = {}
    for row in rows:
        if not row.document and row.legacy_ref is not None:
            names.setdefault(row.legacy_ref, {})[row.content_hash] = row.size_bytes
        if row.document or row.version != row.head_version:
            hidden.add(row.workspace_path)
            continue
        origins, conversations = facts.setdefault(row.workspace_path, (set(), set()))
        if row.legacy_ref is None:
            origins.add(str(row.origin))
        if row.conversation_id is not None:
            conversations.add(str(row.conversation_id))
    return ListedFiles(
        owner_id=owner_id,
        persona_id=persona_id,
        hidden=frozenset(hidden - facts.keys()),
        names={ref: versions for ref, versions in names.items() if ref not in facts},
        facts=facts,
    )
