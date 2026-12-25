"""One row per email that was taken for an answer: ``connector_received_emails`` + RLS (R9-415).

The email webhook answers Postmark before the turn runs, so that Postmark does not send the
same mail again while the turn takes its time. This table is what makes that safe: a mail is
written down first, a second copy of it finds the row, and a row that is still open after a
restart names a mail that got no answer. An open row holds the address and the subject to
write back to; a closed one holds neither.

Owner-scoped under RLS like every tenant table: ENABLE + FORCE + a ``user_isolation`` policy
with USING and WITH CHECK, created ENTIRELY here, deliberately NOT in
``persona_api.db.rls._POLICIES``. No GRANTs: ``release.py`` re-applies them on every deploy.
``Table.create(checkfirst=True)`` no-ops on a fresh DB, where ``001_initial``'s
``metadata.create_all`` already built it from the canonical model.

Revision ID: 077_connector_received_emails
Revises: 076_background_limit
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op
from persona_api.db.models import connector_received_emails

revision = "077_connector_received_emails"
down_revision = "076_background_limit"
branch_labels = None
depends_on = None

_TABLE = "connector_received_emails"

# The missing-ok ``current_setting(..., true)`` form fails CLOSED: an unset GUC yields NULL,
# which matches no row.
_PREDICATE = "owner_id = current_setting('app.current_user_id', true)"


def upgrade() -> None:
    connector_received_emails.create(op.get_bind(), checkfirst=True)
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS user_isolation ON {_TABLE}")
    op.execute(
        f"CREATE POLICY user_isolation ON {_TABLE} USING ({_PREDICATE}) WITH CHECK ({_PREDICATE})"
    )


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS user_isolation ON {_TABLE}")
    connector_received_emails.drop(op.get_bind(), checkfirst=True)
