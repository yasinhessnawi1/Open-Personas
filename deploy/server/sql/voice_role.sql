-- Open Persona: persona_voice, the voice host's database role (ruling D6, task T13).
--
-- Run as the superuser `persona` by bin/restore.sh (with --roles-only on a live database,
-- and inside every full restore) when postgres.env holds PERSONA_VOICE_DB_PASSWORD. Never
-- run by hand with a password typed on a command line. psql variables, set by restore.sh
-- on stdin ahead of this file:
--   voice_pw           the password, hex, generated on the core host (bin/fill_generated.sh)
--   voice_conn_limit   hosts/oracle.env OP_VOICE_DB_CONNECTION_LIMIT
--
-- The role is exactly the api's request path under its own credential: a LOGIN role that is
-- a member of persona_app (inheriting its grants, which packages/api/release.py keeps whole
-- on every deploy), not a superuser, not the table owner, NOBYPASSRLS. Every RLS policy in
-- the schema is written without a `TO` clause, so each applies to every role that is not the
-- owner, persona_voice as much as persona_app: voice reads what the api's request path reads
-- for the same user, no more. Its password rotates without touching persona_app's.
--
-- Not an alembic migration: migrations run in CI, development and the community edition,
-- where no voice host exists, and a role's password is a host secret no migration may
-- carry. Roles are provisioned outside the migrations (D-07-5), like persona_app and
-- persona_platform in restore.sh.

-- A failing statement must never reach the server log with the password in it.
SET log_min_error_statement = panic;
SET log_statement = 'none';

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'persona_voice') THEN
    CREATE ROLE persona_voice;
  END IF;
END
$$;

ALTER ROLE persona_voice WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB
  NOREPLICATION INHERIT CONNECTION LIMIT :voice_conn_limit PASSWORD :'voice_pw';

-- Membership with INHERIT: persona_app's table privileges apply to persona_voice directly.
-- SET FALSE: persona_voice can never become persona_app with SET ROLE (it has no need to).
GRANT persona_app TO persona_voice WITH INHERIT TRUE, SET FALSE;
