"""Withdrawing from a purchase within 14 days: ``purchase_withdrawals`` + RLS (R9-456).

One row for each purchase a person withdrew from: what it was, when they asked, what was not
used then and what is refunded. The refund is made by hand at Stripe, and the operator then
sets ``refunded_at``.

RLS gives the person SELECT and INSERT on their own rows and nothing else, so the app can store
a request and never change one (as ``sensitive_data_consent_history``, 072). ENABLE + FORCE,
missing-ok GUC, so an unset user sees nothing. No GRANTs: ``release.py`` re-applies them on
every deploy.

The row goes with the account (``user_id`` cascades from ``users``), after the account erasure
copied it to ``retained_billing_records``, as the other paid rows. That table names the tables
it may hold in a CHECK, which gets this one added.

Idempotent split-home: on a fresh database ``001_initial``'s ``metadata.create_all`` already
built the table and the wider CHECK from the canonical model.

Locking (as 057 and later): ``lock_timeout`` is 5 s, so on a busy table the migration fails fast
and can be retried. ``retained_billing_records`` holds a few rows for each erased account, so
checking them again is brief.

Downgrade drops the table with every stored request, and narrows the CHECK, which fails
(correctly) while a retained withdrawal exists.

The numbers 078 to 081 are in other pull requests. Whichever merges second changes its
``down_revision`` to the head it finds.

Revision ID: 082_purchase_withdrawals
Revises: 077_connector_received_emails
Create Date: 2026-12-27
"""

from __future__ import annotations

from alembic import op
from persona_api.db.models import purchase_withdrawals

revision = "082_purchase_withdrawals"
down_revision = "077_connector_received_emails"
branch_labels = None
depends_on = None

_TABLE = "purchase_withdrawals"

# The missing-ok ``current_setting(..., true)`` form fails CLOSED: an unset GUC yields NULL,
# which matches no row.
_PREDICATE = "user_id = current_setting('app.current_user_id', true)"

#: SELECT and INSERT for the person, and no UPDATE or DELETE policy.
POLICIES = (
    (
        "user_isolation",
        f"CREATE POLICY user_isolation ON {_TABLE} FOR SELECT USING ({_PREDICATE})",
    ),
    (
        "user_appends",
        f"CREATE POLICY user_appends ON {_TABLE} FOR INSERT WITH CHECK ({_PREDICATE})",
    ),
)

_RETAINED = "retained_billing_records"
_SOURCE_CHECK = "retained_billing_records_source_check"
_OLD_SOURCES = "('credit_transactions', 'payg_grants', 'subscription')"
_NEW_SOURCES = "('credit_transactions', 'payg_grants', 'purchase_withdrawals', 'subscription')"


def _set_sources(sources: str) -> None:
    op.execute(f"ALTER TABLE {_RETAINED} DROP CONSTRAINT IF EXISTS {_SOURCE_CHECK}")
    op.execute(
        f"ALTER TABLE {_RETAINED} ADD CONSTRAINT {_SOURCE_CHECK} CHECK (source_table IN {sources})"
    )


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    purchase_withdrawals.create(op.get_bind(), checkfirst=True)
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    for name, create in POLICIES:
        op.execute(f"DROP POLICY IF EXISTS {name} ON {_TABLE}")
        op.execute(create)
    _set_sources(_NEW_SOURCES)
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _set_sources(_OLD_SOURCES)
    purchase_withdrawals.drop(op.get_bind(), checkfirst=True)
    op.execute("RESET lock_timeout")
