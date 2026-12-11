"""The answer to the one-time sensitive-data question, and every answer before it (ruling 8).

D-OWNER-12-10-b ruling 8: personas process what a user shares to run the conversation, and
some of it can be special-category data under GDPR Article 9 (health, beliefs, sexual life,
ethnicity and the like). Before the first message the web asks once for explicit consent:
agree, or not now. This adds the latest answer to ``users``:

- ``sensitive_data_consent``: ``agreed`` or ``declined`` (a CHECK keeps it to those two);
  NULL until the user answers, which is what makes the web ask;
- ``sensitive_data_consent_at``: when the answer was given (the server's clock);
- ``sensitive_data_consent_version``: the id of the wording shown.

and ``sensitive_data_consent_history``, every answer in order (owner, choice, wording id,
time), written in the same transaction as the ``users`` columns. The latest answer alone
cannot show what the user had agreed to between two answers; the history can (Article 7(1)).
It is append-only for the app: RLS gives the owner SELECT and INSERT policies and nothing
else, so ``persona_app`` updates or deletes no row (blanket DML is granted on every table;
the policies are what refuse it). The row is owner scoped like every tenant table (ENABLE +
FORCE, missing-ok GUC, so an unset owner sees nothing).

Both go with the account: the account erasure deletes the ``users`` row, and the history's
``owner_id`` cascades from it (a referential action is not subject to RLS).

Idempotent split-home: on a fresh database ``001_initial``'s ``metadata.create_all`` already
built the columns, the CHECK and the table from the canonical model; the RLS is (re)applied
here either way.

Locking (as 057, 058, 069, 070 and 071): ``lock_timeout`` is 5 s, so on a busy table the migration
fails fast and can be retried. Nullable columns with no default are a catalog-only change; the
CHECK is added ``NOT VALID`` (every existing row is NULL, so there is nothing to scan) and then
validated, which takes only a light lock.

Downgrade drops the history table, the CHECK and the three columns, so every recorded answer
is lost; code before 072 neither reads nor writes them.

Revision ID: 072_sensitive_data_consent
Revises: 071_auto_topup_consent
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from persona_api.db.models import sensitive_data_consent_history
from sqlalchemy import inspect

revision = "072_sensitive_data_consent"
down_revision = "071_auto_topup_consent"
branch_labels = None
depends_on = None

_TABLE = "users"
_CHECK = "users_sensitive_data_consent_check"
_COLUMNS = (
    ("sensitive_data_consent", sa.Text()),
    ("sensitive_data_consent_at", sa.DateTime(timezone=True)),
    ("sensitive_data_consent_version", sa.Text()),
)


_HISTORY = "sensitive_data_consent_history"

# The missing-ok ``current_setting(..., true)`` form fails CLOSED: an unset GUC yields NULL,
# which matches no row.
_PREDICATE = "owner_id = current_setting('app.current_user_id', true)"

#: SELECT and INSERT for the owner, and no UPDATE or DELETE policy: append-only for the app.
#: The read policy keeps the name every tenant table's isolation policy has (``test_migration``
#: asks for a ``user_isolation`` policy on each); here it is scoped to SELECT.
POLICIES = (
    (
        "user_isolation",
        f"CREATE POLICY user_isolation ON {_HISTORY} FOR SELECT USING ({_PREDICATE})",
    ),
    (
        "owner_appends",
        f"CREATE POLICY owner_appends ON {_HISTORY} FOR INSERT WITH CHECK ({_PREDICATE})",
    ),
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
    sensitive_data_consent_history.create(op.get_bind(), checkfirst=True)
    op.execute(f"ALTER TABLE {_HISTORY} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_HISTORY} FORCE ROW LEVEL SECURITY")
    for name, create in POLICIES:
        op.execute(f"DROP POLICY IF EXISTS {name} ON {_HISTORY}")
        op.execute(create)
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    sensitive_data_consent_history.drop(op.get_bind(), checkfirst=True)
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_CHECK}")
    existing = _existing()
    for name, _type in reversed(_COLUMNS):
        if name in existing:
            op.drop_column(_TABLE, name)
    op.execute("RESET lock_timeout")
