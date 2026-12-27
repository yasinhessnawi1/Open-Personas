"""A persona's files and every version of each (Spec FV0, D-FV0-30 and the re-plan's 3).

``files`` holds one row per file; its ``head_version`` moves only by a compare-and-set
(D-FV0-19). ``file_versions`` is append-only, keyed ``(file_id, version)``, so two heads of
one version cannot both be written whatever the interleaving. A conversation document links
to its file by ``document_ref``, one file per (conversation, document): an uploaded T0
document, or one made for the conversation (Turn-into-file).

**The code before this migration can run on it**, as after a rollback. It knows no files: it
deletes a conversation's or a persona's row alone. The foreign keys then clear a file's
conversation or take the file, and no constraint refuses it. That a document's file has a
conversation when it is recorded is the version store's rule, not a constraint here.

Split-home (the 009 / 011 / 079 pattern): both tables are declared on the canonical
``persona_api.db.models`` metadata, so on a fresh database ``001_initial``'s
``metadata.create_all`` already builds them and the ``checkfirst`` creates below are
no-ops; on a deployed Postgres they genuinely create them. RLS lives entirely here: ENABLE
and FORCE with the direct ``owner_id`` predicate, ``user_isolation`` on both tables, which
fails closed when ``app.current_user_id`` is unset. The composite foreign keys keep the
direct predicate honest: a file cannot name another owner's persona, and a version cannot
claim another owner's file. A community SQLite database builds both tables from the same
metadata (no RLS there: one owner).

No data is copied: files made before FV0 register lazily (D-FV0-02).

Numbering: written as 061; FV0 took in main twice, which had that number by then.

Revision ID: 080_file_versions
Revises: 079_document_index_backlog
Create Date: 2026-10-22
"""

from __future__ import annotations

from alembic import op
from persona_api.db.models import file_versions, files

revision = "080_file_versions"
down_revision = "079_document_index_backlog"
branch_labels = None
depends_on = None

# Direct owner-scoped predicate; an unset GUC yields NULL and matches no row (fails closed).
_RLS_PREDICATE = "owner_id = current_setting('app.current_user_id', true)"
_TABLES = ("files", "file_versions")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute("SET lock_timeout = '5s'")
    files.create(bind, checkfirst=True)
    file_versions.create(bind, checkfirst=True)
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS user_isolation ON {table}")
        op.execute(
            f"CREATE POLICY user_isolation ON {table} "
            f"USING ({_RLS_PREDICATE}) WITH CHECK ({_RLS_PREDICATE})"
        )
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    """The stated order: the policies, NO FORCE, DISABLE, then file_versions, then files."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute("SET lock_timeout = '5s'")
    for table in _TABLES:
        op.execute(f"DROP POLICY IF EXISTS user_isolation ON {table}")
    for table in _TABLES:
        op.execute(f"ALTER TABLE IF EXISTS {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE IF EXISTS {table} DISABLE ROW LEVEL SECURITY")
    file_versions.drop(bind, checkfirst=True)
    files.drop(bind, checkfirst=True)
    op.execute("RESET lock_timeout")
