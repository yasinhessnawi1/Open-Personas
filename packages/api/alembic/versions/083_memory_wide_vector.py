"""``memory_chunks`` gets room for a second vector, for a search in many languages (R9-504).

- ``embedding_wide``: 768 numbers of the many-language model, beside the 384 of the English one.
- ``embedding_wide_of``: which model made them, from which text (its ``content_hash``). A vector
  counts only while that is true.

Both are empty on every row, and stay so until ``PERSONA_MEMORY_MANY_LANGUAGES`` is set and
the api fills them. Code from before this migration goes on
reading and writing rows without them.

No vector index, although ``embedding`` has one (HNSW, ``idx_memory_embedding``): a search reads the
rows of one persona, which the plain indexes find, and HNSW filters by persona only after it
stopped looking, so it can return too few of them. Building one would also hold the table. Add one
when a single persona has so many memories that reading them is slow.

No rewrite, no backfill, no new table: the table keeps its row level security.

Idempotent: on a fresh database ``001_initial`` already built both from the canonical model.
Downgrade drops both. Only computed numbers are lost, and the api makes them again.

Revision ID: 083_memory_wide_vector
Revises: 082_purchase_withdrawals
Create Date: 2026-12-31
"""

from __future__ import annotations

from alembic import op

revision = "083_memory_wide_vector"
down_revision = "082_purchase_withdrawals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE memory_chunks "
        "ADD COLUMN IF NOT EXISTS embedding_wide vector(768), "
        "ADD COLUMN IF NOT EXISTS embedding_wide_of TEXT"
    )
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE memory_chunks "
        "DROP COLUMN IF EXISTS embedding_wide_of, "
        "DROP COLUMN IF EXISTS embedding_wide"
    )
    op.execute("RESET lock_timeout")
