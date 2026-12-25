"""What the limit for background work needs in the database (R9-094).

Background work (routines, memory, event watches, a persona that speaks first) may use half of
a month's credits. The gate that asks is behind ``PERSONA_BACKGROUND_LIMIT_ENABLED``, off by
default. This migration only adds what it reads and writes:

- an index on ``credit_transactions (user_id, created_at)``: the gate adds up one person's month
  before a piece of background work starts;
- the kind ``background_limit`` in ``notifications_kind_check``, for the warning and the note;
- two nullable times on ``subscription``: ``background_limit_off_at`` (the person switched the
  limit off) and ``background_continue_month`` (the start of the month they let it go on in).

It also corrects ``tasks.kind``. A booking for one time is work the person asked for (``ad_hoc``),
but the ones made before that was told apart are ``standing``, like a routine. Every unfinished
task whose schedule is for one time is set to ``ad_hoc``, also when it has fired and is still
running. Not the ones a persona started by itself (their id begins with ``itask_``): those are
booked for one time too, and they are background work. Nothing else reads the kind of such a
task, and no charge depends on it.

The correction must see every row: ``tasks`` and ``schedules`` force row level security, so a
migrating role that is neither a superuser nor ``BYPASSRLS`` would correct none, silently. The
upgrade checks the role first (``ROLE_SEES_ALL``, as 063, 064 and 071) and refuses otherwise.

Locking (as 057, 058, 069 to 071): ``lock_timeout`` is 5 s, so on a busy table the migration
fails fast and can be retried. The columns are nullable with no default, a catalog-only change.
The index is not built ``CONCURRENTLY`` (Alembic runs each migration in a transaction), so
charges wait for the build; the ledger is small enough for that to be brief.

Idempotent split-home: on a fresh database ``001_initial``'s ``metadata.create_all`` already
built the index and both columns from the canonical model.

Downgrade drops the index and both columns and narrows the CHECK, which fails (correctly) while
``background_limit`` rows exist. It leaves ``tasks.kind`` as corrected: nothing records which
rows were changed, and the code before 074 knows both kinds.

Revision ID: 074_background_limit
Revises: 073_worker_job_types
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect, text

revision = "074_background_limit"
down_revision = "073_worker_job_types"
branch_labels = None
depends_on = None

_TABLE = "subscription"
_COLUMNS = ("background_limit_off_at", "background_continue_month")
_INDEX = "idx_credit_tx_user_created"

_OLD_KINDS = (
    "('run_terminal', 'persona_ready', 'schedule_executor_missing', "
    "'schedule_fired', 'event_trigger_dropped', 'schedule_deleted_task_paused', "
    "'auto_topup')"
)
_NEW_KINDS = (
    "('run_terminal', 'persona_ready', 'schedule_executor_missing', "
    "'schedule_fired', 'event_trigger_dropped', 'schedule_deleted_task_paused', "
    "'auto_topup', 'background_limit')"
)

#: Whether the migrating role sees every row whatever the row level security (063, 064, 071).
ROLE_SEES_ALL = "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"

#: A booking for one time is work the person asked for. ``left``, not ``LIKE``: an underscore
#: is a wildcard there.
BOOKINGS_ARE_ASKED_FOR = (
    "UPDATE tasks SET kind = 'ad_hoc' FROM schedules "
    "WHERE tasks.schedule_id = schedules.id "
    "AND schedules.recurrence IS NULL "
    "AND tasks.kind = 'standing' "
    "AND tasks.state NOT IN ('completed', 'failed', 'cancelled') "
    "AND left(tasks.id, 6) <> 'itask_'"
)


def _existing() -> set[str]:
    return {c["name"] for c in inspect(op.get_bind()).get_columns(_TABLE)}


def _set_kinds(kinds: str) -> None:
    op.execute("ALTER TABLE notifications DROP CONSTRAINT IF EXISTS notifications_kind_check")
    op.execute(
        f"ALTER TABLE notifications ADD CONSTRAINT notifications_kind_check CHECK (kind IN {kinds})"
    )


def upgrade() -> None:
    bind = op.get_bind()
    # Checked first, before anything is changed.
    if bind.dialect.name == "postgresql" and not bind.execute(text(ROLE_SEES_ALL)).scalar():
        msg = (
            "refusing to upgrade 074: the role does not bypass row level security, so it would "
            "not see the tasks it must correct; run it as the migration superuser"
        )
        raise RuntimeError(msg)
    op.execute("SET lock_timeout = '5s'")
    existing = _existing()
    for name in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.execute(f"CREATE INDEX IF NOT EXISTS {_INDEX} ON credit_transactions (user_id, created_at)")
    _set_kinds(_NEW_KINDS)
    op.execute(BOOKINGS_ARE_ASKED_FOR)
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _set_kinds(_OLD_KINDS)
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
    existing = _existing()
    for name in reversed(_COLUMNS):
        if name in existing:
            op.drop_column(_TABLE, name)
    op.execute("RESET lock_timeout")
