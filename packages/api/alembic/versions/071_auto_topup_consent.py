"""Auto top-up keeps the user's request for an immediate start (D-OWNER-12-10-b, ruling 7).

A consumer may withdraw from a digital service within 14 days, and the service may start
inside that window only when the buyer asks it to. Auto top-up buys a pack with nobody
present, so the request is asked once, when the user arms it, and kept on their
``subscription`` row: ``auto_topup_consent_at`` (when) and ``auto_topup_consent_version``
(the id of the wording shown). Every top-up invoice carries both in its metadata.

A row armed before this migration has no request on record. Charging it would be a purchase
nobody asked to start at once, so the upgrade disarms those rows; the Billing page then shows
the switch off, and the user arms it again with the box ticked. The engine refuses an armed
row without a record as well, so the two cannot drift apart.

Idempotent split-home: on a fresh database ``001_initial``'s ``metadata.create_all`` already
built both columns from the canonical model.

Locking (as 057, 058, 069 and 070): ``lock_timeout`` is 5 s, so on a busy table the migration
fails fast and can be retried. Adding a nullable column with no default is a catalog-only
change, and the disarm touches only the few armed rows.

The disarm must see every row: ``subscription`` forces row level security, so a migrating
role that is neither a superuser nor ``BYPASSRLS`` would see no row and disarm none, silently.
The upgrade checks the role first (``ROLE_SEES_ALL``, as 063 and 064) and refuses otherwise.

Downgrade drops both columns, and with them every stored request: the code before 071 never
read them. It does not re-arm the rows the upgrade disarmed: nothing records which they were,
and re-arming without the request is what this migration prevents.

Revision ID: 071_auto_topup_consent
Revises: 070_inflight_op_boot
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect, text

revision = "071_auto_topup_consent"
down_revision = "070_inflight_op_boot"
branch_labels = None
depends_on = None

_TABLE = "subscription"
_COLUMNS = (
    ("auto_topup_consent_at", sa.DateTime(timezone=True)),
    ("auto_topup_consent_version", sa.Text()),
)


#: Whether the migrating role sees every row whatever the row level security (063, 064).
ROLE_SEES_ALL = "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"


def _existing() -> set[str]:
    return {c["name"] for c in inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    bind = op.get_bind()
    # Review L: the table forces row level security, so a role under it would disarm nothing
    # and say nothing. Checked first, before anything is changed.
    if bind.dialect.name == "postgresql" and not bind.execute(text(ROLE_SEES_ALL)).scalar():
        msg = (
            "refusing to upgrade 071: the role does not bypass row level security, so it would "
            "not see the armed auto top-ups it must disarm; run it as the migration superuser"
        )
        raise RuntimeError(msg)
    op.execute("SET lock_timeout = '5s'")
    existing = _existing()
    for name, type_ in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, type_, nullable=True))
    op.execute(
        "UPDATE subscription SET auto_topup_enabled = false, updated_at = now() "
        "WHERE auto_topup_enabled AND auto_topup_consent_at IS NULL"
    )
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    existing = _existing()
    for name, _type in reversed(_COLUMNS):
        if name in existing:
            op.drop_column(_TABLE, name)
    op.execute("RESET lock_timeout")
