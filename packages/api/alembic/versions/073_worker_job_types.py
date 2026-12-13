"""Which job types a live worker can run, for voice to read before it enqueues (R9-347).

Voice enqueues a durable ``delegated_turn`` job from its own process and could not tell
whether any worker would run it: with no worker the job stays queued for ever while the caller
was told the work is under way. ``worker_job_types`` holds one row per job type a worker's
registry carries, with ``last_seen_at``. The worker upserts its rows at startup and refreshes
them about once a minute from its poll loop; voice's ``DelegationDispatcher`` asks whether
``delegated_turn`` was seen within five minutes and, when not, says at once that the task could
not be set up. The statements are in ``persona.jobs.worker_presence`` (core), because voice
cannot import persona_api.

No user data: job type names and a timestamp. So:

- no row level security (no owner, user or persona column; ``test_migration``'s discovery and
  ``RLS_EXEMPT_TABLES`` are about tables that name a user), like ``request_telemetry`` and
  ``platform_controls``;
- nothing for the persona or account erasure to remove (no persona column and no JSON, so the
  erasure's schema walk passes it by), and nothing a backup must treat apart (``backup.sh``
  dumps the whole database);
- cloud-only: the community SQLite store leaves it out (``db.community._CLOUD_ONLY_TABLES``).

Grants (D-07-5, roles are provisioned outside migrations): ``persona_app`` holds blanket DML
from ``release.py`` on every deploy, and ``persona_voice`` inherits it as a member of
``persona_app`` (``deploy/server/sql/voice_role.sql``), so voice can read the table with no
change there. The worker writes on its dispatch engine (``persona_platform`` on the server,
also covered by ``release.py``); when the least-privilege ``job_dispatcher`` role exists it is
granted what the upsert needs, as 012 and 014 do for the jobs and schedules tables.

No data is read or moved, so unlike 063, 064 and 071 the migrating role need not see every
row (no ``ROLE_SEES_ALL`` guard). A new empty table takes no lock on any existing table.
Idempotent split-home: on a fresh database ``001_initial``'s ``metadata.create_all`` already
built it from the canonical model.

Downgrade drops the table. Code before 073 neither writes nor reads it; voice after 073 meets
a missing table by enqueuing as before (it fails open).

Revision ID: 073_worker_job_types
Revises: 072_sensitive_data_consent
Create Date: 2026-12-11
"""

from __future__ import annotations

from alembic import op
from persona_api.db.models import worker_job_types

revision = "073_worker_job_types"
down_revision = "072_sensitive_data_consent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    worker_job_types.create(op.get_bind(), checkfirst=True)
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'job_dispatcher') THEN
                GRANT SELECT, INSERT, UPDATE ON worker_job_types TO job_dispatcher;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    worker_job_types.drop(op.get_bind(), checkfirst=True)
