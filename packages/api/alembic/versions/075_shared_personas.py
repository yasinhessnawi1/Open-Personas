"""Shared personas: who may use whose persona, and the copy each member gets.

An owner shares a persona with named people, who use it through the Claude connector. Each
member gets a copy: a ``personas`` row of their own, so what they say is stored under their own
``owner_id`` and every policy already in place holds unchanged. This adds:

- ``persona_shares``: a persona that is shared, and the share id a page recognises it by;
- ``persona_share_members``: who joined, when, and which copy is theirs;
- ``persona_share_invites``: open invites. The token is kept as a hash only;
- ``personas.shared_from`` and ``personas.shared_revision``: which share a copy came from, and
  the fingerprint of the definition it holds (NULL once the share has ended).

Row level security: ENABLE + FORCE on the three tables, and one ``user_isolation`` policy each,
for SELECT only. The owner reads their shares and invites, a member reads their own membership,
and nobody writes any of them through the app role: the platform role does, after its checks. A
membership row is not visible to the owner of the share, because it names the member's account
and copy; the owner is shown a name and a date by the service.

The trigger on ``personas`` holds two things no policy can say. ``shared_from`` never changes
once set, for any role: a copy cannot be turned into an ordinary persona and keep what the
owner has taken back. And a role that row level security applies to can neither create a copy
nor change one, whatever route it comes through. It has a WHEN clause, so a write of an ordinary
persona does not run it.

No cascade from a persona to its share, or from a share to its members, on purpose: Postgres
then refuses to delete a shared persona whose copies are still open
(``services.shared_persona_service.close_share`` closes them first).

Existing rows are untouched, and every ``shared_from`` is NULL, so nothing changes for anyone
until ``PERSONA_API_SHARED_PERSONAS_ENABLED`` is on and somebody shares. Locking as in 057 and
later: a 5 s ``lock_timeout``; both columns are nullable, so adding them is a catalog change,
and the index covers no row yet.

Downgrade closes every copy first (the definition goes, the name stays, and so do the member's
memories), because code before 075 would show a copy as the member's own persona. Who shared
with whom is lost.

Idempotent split-home: on a fresh database ``001_initial``'s ``metadata.create_all`` already
built the tables, the columns, the CHECK and the index from the canonical model.

Revision ID: 075_shared_personas
Revises: 074_approval_asked_in
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
import yaml
from alembic import op
from persona_api.db.models import (
    persona_share_invites,
    persona_share_members,
    persona_shares,
)
from sqlalchemy import inspect

revision = "075_shared_personas"
down_revision = "074_approval_asked_in"
branch_labels = None
depends_on = None

_CHECK = "ck_personas_shared_revision"
_INDEX = "uq_personas_shared_copy"
_COLUMNS = ("shared_from", "shared_revision")
_FUNCTION = "personas_shared_copy_guard"

ROLE_SEES_ALL = "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"

#: In the order they are created; each refers to the one before it.
_TABLES = (persona_shares, persona_share_members, persona_share_invites)

# The missing-ok ``current_setting(..., true)`` form fails CLOSED: an unset GUC yields NULL,
# which matches no row.
_CUR = "current_setting('app.current_user_id', true)"

#: Who may read a row. There is no policy for any other command, so the app role writes none.
READERS = {
    "persona_shares": f"owner_id = {_CUR}",
    "persona_share_members": f"member_id = {_CUR}",
    "persona_share_invites": f"owner_id = {_CUR}",
}

# The messages name no id: they reach logs.
GUARD = f"""
CREATE OR REPLACE FUNCTION {_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.shared_from IS NOT NULL
        AND NEW.shared_from IS DISTINCT FROM OLD.shared_from THEN
        RAISE EXCEPTION '{_FUNCTION}: a copy of a shared persona stays one'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF row_security_active('public.personas') THEN
        RAISE EXCEPTION '{_FUNCTION}: a copy of a shared persona cannot be changed here'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$$
"""

TRIGGERS = {
    "personas_shared_copy_insert": (
        "BEFORE INSERT ON personas FOR EACH ROW WHEN (NEW.shared_from IS NOT NULL)"
    ),
    "personas_shared_copy_update": (
        "BEFORE UPDATE ON personas FOR EACH ROW "
        "WHEN (OLD.shared_from IS NOT NULL OR NEW.shared_from IS NOT NULL)"
    ),
}


def _existing() -> set[str]:
    return {c["name"] for c in inspect(op.get_bind()).get_columns("personas")}


def _has_check() -> bool:
    checks = inspect(op.get_bind()).get_check_constraints("personas")
    return any(c["name"] == _CHECK for c in checks)


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    existing = _existing()
    for name in _COLUMNS:
        if name not in existing:
            op.add_column("personas", sa.Column(name, sa.Text(), nullable=True))
    if not _has_check():
        op.execute(
            f"ALTER TABLE personas ADD CONSTRAINT {_CHECK} "
            "CHECK (shared_revision IS NULL OR shared_from IS NOT NULL) NOT VALID"
        )
        op.execute(f"ALTER TABLE personas VALIDATE CONSTRAINT {_CHECK}")
    op.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {_INDEX} ON personas (shared_from, owner_id) "
        "WHERE shared_from IS NOT NULL"
    )
    for table in _TABLES:
        table.create(op.get_bind(), checkfirst=True)
    for name, readable in READERS.items():
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS user_isolation ON {name}")
        op.execute(f"CREATE POLICY user_isolation ON {name} FOR SELECT USING ({readable})")
    op.execute(GUARD)
    for name, when in TRIGGERS.items():
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON personas")
        op.execute(f"CREATE TRIGGER {name} {when} EXECUTE FUNCTION {_FUNCTION}()")
    op.execute("RESET lock_timeout")


def closed_document(document: str) -> str:
    """What is left of a copy: the persona's name, in a document older code can still load."""
    try:
        name = str(yaml.safe_load(document)["identity"]["name"])
    except (yaml.YAMLError, KeyError, TypeError):
        name = "Shared persona"
    return yaml.safe_dump(
        {
            "schema_version": "1.0",
            "identity": {
                "name": name,
                "role": "No longer shared",
                "background": "This persona is no longer shared.",
            },
        },
        sort_keys=False,
        allow_unicode=True,
    )


def _close_copies() -> None:
    conn = op.get_bind()
    if not conn.execute(sa.text(ROLE_SEES_ALL)).scalar():
        msg = "075 downgrade needs a role that sees every row, to close the shared copies"
        raise RuntimeError(msg)
    copies = conn.execute(
        sa.text("SELECT id, yaml FROM personas WHERE shared_from IS NOT NULL FOR UPDATE")
    ).all()
    for copy_id, document in copies:
        conn.execute(
            sa.text("UPDATE personas SET yaml = :y, avatar_url = NULL WHERE id = :p"),
            {"y": closed_document(str(document)), "p": copy_id},
        )
        conn.execute(
            sa.text(
                "DELETE FROM memory_chunks WHERE persona_id = :p "
                "AND kind IN ('identity', 'self_facts', 'worldview')"
            ),
            {"p": copy_id},
        )


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    existing = _existing()
    if "shared_from" in existing:
        _close_copies()
    for name in TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON personas")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    for table in reversed(_TABLES):
        table.drop(op.get_bind(), checkfirst=True)
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
    op.execute(f"ALTER TABLE personas DROP CONSTRAINT IF EXISTS {_CHECK}")
    for name in reversed(_COLUMNS):
        if name in existing:
            op.drop_column("personas", name)
    op.execute("RESET lock_timeout")
