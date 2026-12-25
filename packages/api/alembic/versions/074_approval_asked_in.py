"""In which conversation an approval was asked (R9-406).

A task made from the calendar or the New task dialog has no conversation, so its question opens
a new one. Nothing remembered which, so a "yes" there was an ordinary message.
``approval_proposals.asked_in_conversation_id`` is that conversation. It is NULL until the
question has been asked, on every row from before this migration (those keep answering in the
task's own conversation), and again once the conversation is deleted.

The table keeps its forced RLS policy and its cascades, so erasure needs nothing new.

Idempotent split-home: ``001_initial``'s ``metadata.create_all`` builds the column on a fresh
database, so it is added ``IF NOT EXISTS``, which then skips its foreign key too.

Revision ID: 074_approval_asked_in
Revises: 073_worker_job_types
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op

revision = "074_approval_asked_in"
down_revision = "073_worker_job_types"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE approval_proposals ADD COLUMN IF NOT EXISTS asked_in_conversation_id text "
        "REFERENCES conversations (id) ON DELETE SET NULL"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE approval_proposals DROP COLUMN IF EXISTS asked_in_conversation_id")
