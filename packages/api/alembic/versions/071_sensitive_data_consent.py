"""The answer to the one-time sensitive-data question, on the user's row (ruling 8).

D-OWNER-12-10-b ruling 8: personas process what a user shares to run the conversation, and
some of it can be special-category data under GDPR Article 9 (health, beliefs, sexual life,
ethnicity and the like). Before the first message the web asks once for explicit consent:
agree, or not now. This adds the record to ``users``:

- ``sensitive_data_consent``: ``agreed`` or ``declined`` (a CHECK keeps it to those two);
  NULL until the user answers, which is what makes the web ask;
- ``sensitive_data_consent_at``: when the answer was given (the server's clock);
- ``sensitive_data_consent_version``: the id of the wording shown.

On ``users`` deliberately: the account erasure deletes that row, so the record goes with the
account and no other table needs an erasure step for it.

Idempotent split-home: on a fresh database ``001_initial``'s ``metadata.create_all`` already
built the columns and the CHECK from the canonical model.

Locking (as 057, 058, 069 and 070): ``lock_timeout`` is 5 s, so on a busy table the migration
fails fast and can be retried. Nullable columns with no default are a catalog-only change; the
CHECK is added ``NOT VALID`` (every existing row is NULL, so there is nothing to scan) and then
validated, which takes only a light lock.

Downgrade drops the CHECK and the three columns. Code before 071 neither reads nor writes them.

Revision ID: 071_sensitive_data_consent
Revises: 070_inflight_op_boot
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "071_sensitive_data_consent"
down_revision = "070_inflight_op_boot"
branch_labels = None
depends_on = None

_TABLE = "users"
_CHECK = "users_sensitive_data_consent_check"
_COLUMNS = (
    ("sensitive_data_consent", sa.Text()),
    ("sensitive_data_consent_at", sa.DateTime(timezone=True)),
    ("sensitive_data_consent_version", sa.Text()),
)


def _existing() -> set[str]:
    return {c["name"] for c in inspect(op.get_bind()).get_columns(_TABLE)}


def _has_check() -> bool:
    checks = inspect(op.get_bind()).get_check_constraints(_TABLE)
    return any(c["name"] == _CHECK for c in checks)


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    existing = _existing()
    for name, type_ in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, type_, nullable=True))
    if not _has_check():
        op.execute(
            f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CHECK} "
            "CHECK (sensitive_data_consent IN ('agreed', 'declined')) NOT VALID"
        )
        op.execute(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_CHECK}")
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_CHECK}")
    existing = _existing()
    for name, _type in reversed(_COLUMNS):
        if name in existing:
            op.drop_column(_TABLE, name)
    op.execute("RESET lock_timeout")
