"""``credit_transactions`` says where a hold came from and what of it was given back (R9-487).

Two columns, for the rows of credits that are held before the work is done:

- ``taken_from``: how much came from the monthly amount, how much from which pack, and the day
  it was counted toward the daily limit. NULL on every other row and on every row from before,
  which then goes back to the monthly amount as it always did.
- ``given_back``: how many of its credits came back, so that it never gives more than it took.

No index, no backfill, no new table: the table keeps its row level security, and code from
before this migration can go on writing rows without either column. A constant default is only
noted in the catalogue, so no row is rewritten. Run it before the new code starts.

Idempotent: on a fresh database ``001_initial`` already built both from the canonical model.
Downgrade drops both; holds that are open then go back to the monthly amount.

Revision ID: 081_credit_hold_source
Revises: 077_connector_received_emails
Create Date: 2026-12-27
"""

from __future__ import annotations

from alembic import op

revision = "081_credit_hold_source"
down_revision = "077_connector_received_emails"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE credit_transactions "
        "ADD COLUMN IF NOT EXISTS taken_from JSONB, "
        "ADD COLUMN IF NOT EXISTS given_back INTEGER NOT NULL DEFAULT 0"
    )
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE credit_transactions "
        "DROP COLUMN IF EXISTS given_back, "
        "DROP COLUMN IF EXISTS taken_from"
    )
    op.execute("RESET lock_timeout")
