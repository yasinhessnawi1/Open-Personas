"""Canonical SQLAlchemy Core schema for the hosted service (spec 07, T03).

This module is the single source of truth for the production schema's *shape*.
The Alembic ``001_initial`` migration (T04) creates these tables (plus RLS, T06)
via explicit SQL; this ``MetaData`` is wired as Alembic's ``target_metadata`` so
autogenerate stays sane. The ``persona-core`` Postgres transport
(``stores/postgres.py``) defines its own minimal view of ``memory_chunks`` —
core cannot import this api-only module — and a contract test (T07) asserts the
two agree.

Decisions in force here:

- **D-07-2:** SQLAlchemy Core (no ORM). Typed ``Table`` definitions, queried
  with parameterised Core expressions.
- **D-07-4:** ``memory_chunks`` *promotes* the versioning/provenance fields
  (``logical_id``/``version``/``superseded_by`` + ``content_hash`` + the
  ``ChunkProvenance`` fields) to indexed columns; user metadata lives in the
  ``metadata`` JSONB column; identity chunks store NULL provenance. ``decay_t0``
  is dropped — decay anchors on ``created_at`` at query time (D-01-4).
- **D-07-4 / S07-3:** HNSW index with ``vector_cosine_ops`` on ``embedding``;
  a partial index on the current-heads predicate (``superseded_by IS NULL``).
- **Embedding dim:** ``vector(384)`` (bge-small-en-v1.5). v0.1 single-embedder.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    SmallInteger,
    Table,
    Text,
    UniqueConstraint,
    and_,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, REAL, TSVECTOR
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.elements import ColumnElement


def _json() -> JSON:
    """A dialect-neutral JSON column type (Spec 33, D-33-X-json-variant).

    Emits ``JSONB`` on PostgreSQL (cloud — byte-identical to the pre-Spec-33
    DDL, so no migration) and the generic ``JSON`` type on SQLite (community).
    A fresh instance per column keeps each ``Table`` definition independent.
    """
    return JSON().with_variant(JSONB(), "postgresql")


__all__ = [
    "EMBEDDING_DIM",
    "WIDE_DIM",
    "STORE_KINDS",
    "audit_log",
    "conversations",
    "credit_transactions",
    "credits",
    "day_spend",
    "document_index_backlog",
    "file_versions",
    "files",
    "forgotten_conversations",
    "free_model_daily_usage",
    "graph_consolidation_markers",
    "graph_edges",
    "graph_entities",
    "graph_node_entities",
    "graph_node_versions",
    "graph_nodes",
    "inflight_ops",
    "jobs",
    "jobs_archive",
    "memory_chunks",
    "messages",
    "metadata",
    "payg_grants",
    "persona_mcp_assignments",
    "persona_share_invites",
    "persona_share_members",
    "persona_shares",
    "personas",
    "purchase_withdrawals",
    "rate_limit_buckets",
    "subscription",
    "request_telemetry",
    "runs",
    "erasures",
    "schedules",
    "sensitive_data_consent_history",
    "store_audit_events",
    "tool_audit_events",
    "turn_logs",
    "user_mcp_servers",
    "users",
    "wellbeing_disclosures",
    "worker_job_types",
]

# bge-small-en-v1.5 (architecture §4.3). The column is hard-coded to this dim;
# a chunk whose embedding length differs is rejected at write (steer #7).
EMBEDDING_DIM = 384
#: The second vector of a memory, for a search in many languages (R9-504).
WIDE_DIM = 768

STORE_KINDS = ("identity", "self_facts", "worldview", "episodic")

metadata = MetaData()

_uuid_pk = text("gen_random_uuid()::text")


def _new_id() -> str:
    """The id of a new row whose insert names none.

    Only Postgres can run ``_uuid_pk``. Without this, on SQLite every insert that relies on it
    fails with ``NOT NULL constraint failed``.
    """
    return str(uuid.uuid4())


users = Table(
    "users",
    metadata,
    Column("id", Text, primary_key=True),
    Column("email", Text, unique=True, nullable=False),
    # Optional, first-class user identity (Spec K6, K6-D-1). Captured through our
    # OWN app step (``PATCH /v1/me/profile``) into our DB — Clerk stays auth-only
    # (username off; we do not use its required-name fields). Both nullable: a
    # nameless / pre-K6 account is fully valid everywhere (null-safe), and the
    # name is never a hard requirement (signup, persona, graph all tolerate NULL).
    # Split-home (cf. avatar_source / migrations 020 / 023 / 025): declared here so
    # ``001_initial``'s ``metadata.create_all`` builds them on a fresh DB, and
    # migration 028's guarded ``ADD COLUMN IF NOT EXISTS`` adds them to a
    # previously-deployed Postgres. TEXT (not CHECK/ENUM) — the value vocabulary is
    # free-form; validation (length cap, control-char strip) is at the app layer
    # (K6-D-8). ``users`` is NOT RLS-scoped (globally readable; child tables carry
    # the tenant RLS), so a new nullable column needs no policy change.
    Column("first_name", Text),
    Column("last_name", Text),
    # Per-user timezone (Spec A8, A8-D-9). An IANA zone name (e.g. ``Europe/Oslo``),
    # nullable → falls back to ``PERSONA_DEFAULT_TIMEZONE`` when unset
    # (:func:`persona.timezone.resolve_timezone`). Realises the K6 seam A4 named:
    # governs the DEFAULT captured zone for NEW schedules + the RENDERING frame for
    # echoes/calendar; it NEVER silently re-anchors an existing schedule's captured
    # zone (D-A1-4 stability). Same split-home / TEXT posture as the name columns;
    # IANA validity is enforced at the write boundary (:func:`persona.timezone.
    # validate_timezone` → 422), not by a DB CHECK.
    Column("timezone", Text),
    # Per-user quiet hours (Spec A8, A8-D-6): local minutes-of-day [start, end) in the
    # user's timezone; both NULL = OFF (off-until-set). Scheduling into the window warns +
    # offers the nearest edge (never a silent shift). Integer (not a time type) keeps the
    # community SQLite edition byte-identical; range validation is at the app layer.
    Column("quiet_hours_start", Integer),
    Column("quiet_hours_end", Integer),
    # The caller's sticky last-choice model preference (Spec M1, M1-T6). An opaque
    # OpenRouter model id (e.g. ``z-ai/glm-4.6``) the user picked in the web model
    # picker; nullable → falls back to the tier-resolved default (M1-T3) when unset.
    # TEXT (not FK/ENUM): validity against the live catalog (M1-T5) is the WEB
    # picker's concern — the API only stores the preference, never calls the
    # catalog itself. Same split-home / TEXT posture as the name/timezone columns;
    # blank/whitespace-only is rejected at the write boundary (422, the request
    # schema), not by a DB CHECK.
    Column("preferred_model", Text),
    # D-OWNER-12-10-b ruling 8 (migration 072): the LATEST answer to the one-time
    # sensitive-data question (GDPR Article 9), when it was given and the id of the wording
    # shown. Every answer is also appended to ``sensitive_data_consent_history`` in the same
    # write. NULL until the user answers; nothing reads it to gate a channel (connectors
    # never block on it). Both go with the account (this row, and the history's cascade).
    Column("sensitive_data_consent", Text),
    Column("sensitive_data_consent_at", DateTime(timezone=True)),
    Column("sensitive_data_consent_version", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "sensitive_data_consent IN ('agreed', 'declined')",
        name="users_sensitive_data_consent_check",
    ),
)


class PersonaStampAfter(ColumnElement[datetime]):
    """The ``updated_at`` an ``UPDATE`` of ``personas`` sets: now, and past the stored one.

    R9-359: the editor's version check (``expected_updated_at``) compares stamps, so for one
    persona row the stamp must never repeat and never go back, whichever writer runs. Plain
    ``now()`` did not hold that on the community SQLite, where ``CURRENT_TIMESTAMP`` has whole
    seconds: a consent write after a grant set the stamp back to the second an editor had
    loaded, and that editor's stale save was accepted and dropped the grant.

    This is one SQL expression over the row's stored ``updated_at``, computed by the database
    inside the same ``UPDATE`` (so under that statement's row lock, with no read first): the
    database clock to the microsecond, or one microsecond past the stored stamp when that is
    later (a clock that stepped back, or two writes in one clock tick). It is the column's
    ``onupdate``, so every ``update(personas)`` that does not set ``updated_at`` itself gets
    it; no migration, ``onupdate`` is applied by SQLAlchemy when it builds the statement.

    Postgres: ``GREATEST(now(), updated_at + 1 microsecond)``. SQLite stores the stamp as text
    (``YYYY-MM-DD HH:MM:SS[.ffffff]``, whole seconds from ``CURRENT_TIMESTAMP``, or an ISO 8601
    form with a ``T``, a ``Z`` or a zone suffix from another writer); the stored text is first
    normalised to ``YYYY-MM-DD HH:MM:SS.ffffff`` in UTC, one microsecond is added to it as
    text (with the carry into the next second through ``strftime``), and the later of that and
    the clock, which compare in time order as text, is kept.
    """

    inherit_cache = True
    type = DateTime(timezone=True)


#: The SQLite form of :class:`PersonaStampAfter`. The stored stamp is normally
#: ``YYYY-MM-DD HH:MM:SS[.ffffff]`` in UTC, but a writer may have stored it in ISO 8601 form
#: (a ``T``, a ``Z``, a zone suffix such as ``+01:00``). It is normalised first, so the
#: result always parses: the whole seconds go through ``strftime`` (which reads every one of
#: those forms and shifts a zone to UTC) with the fraction cut off, so it cannot round up
#: into the next second; the fraction's digits are kept as text, padded to six. A NULL, which
#: the real column never holds, or text ``strftime`` cannot read, is the earliest stamp, so
#: the clock wins.
_SQLITE_RAW = "coalesce(updated_at, '')"
#: Everything after ``YYYY-MM-DD HH:MM:SS``: ``[.digits][zone]``.
_SQLITE_REST = f"substr({_SQLITE_RAW}, 20)"
_SQLITE_FRACTION_AND_ZONE = (
    f"(CASE WHEN substr({_SQLITE_REST}, 1, 1) = '.' THEN substr({_SQLITE_REST}, 2) ELSE '' END)"
)
#: The fraction and zone with each zone mark turned into a space, so the digits end there.
_SQLITE_MARKED = (
    f"(replace(replace(replace(replace({_SQLITE_FRACTION_AND_ZONE}, '+', ' '), '-', ' '), "
    "'Z', ' '), 'z', ' ') || ' ')"
)
_SQLITE_DIGITS = f"substr({_SQLITE_MARKED}, 1, instr({_SQLITE_MARKED}, ' ') - 1)"
_SQLITE_ZONE = (
    f"(CASE WHEN substr({_SQLITE_REST}, 1, 1) = '.' "
    f"THEN substr({_SQLITE_FRACTION_AND_ZONE}, length({_SQLITE_DIGITS}) + 1) "
    f"ELSE {_SQLITE_REST} END)"
)
_SQLITE_SECONDS = (
    "coalesce(strftime('%Y-%m-%d %H:%M:%S', "
    f"substr({_SQLITE_RAW}, 1, 19) || {_SQLITE_ZONE}), '0000-00-00 00:00:00')"
)
#: The stored stamp as ``YYYY-MM-DD HH:MM:SS.ffffff`` in UTC.
_SQLITE_STORED = f"({_SQLITE_SECONDS} || '.' || substr({_SQLITE_DIGITS} || '000000', 1, 6))"
_N = _SQLITE_STORED
_SQLITE_STAMP_AFTER = (
    "max(strftime('%Y-%m-%d %H:%M:%f', 'now') || '000', "
    f"CASE WHEN substr({_N}, 21, 6) = '999999' "
    f"THEN strftime('%Y-%m-%d %H:%M:%S', substr({_N}, 1, 19), '+1 seconds') || '.000000' "
    f"ELSE substr({_N}, 1, 20) || printf('%06d', CAST(substr({_N}, 21, 6) AS INTEGER) + 1) END)"
)


@compiles(PersonaStampAfter)
def _persona_stamp_after_postgres(
    _element: PersonaStampAfter, _compiler: object, **_kw: object
) -> str:
    return "GREATEST(now(), updated_at + interval '1 microsecond')"


@compiles(PersonaStampAfter, "sqlite")
def _persona_stamp_after_sqlite(
    _element: PersonaStampAfter, compiler: object, **_kw: object
) -> str:
    # The literal ``%`` of strftime must survive the driver's paramstyle.
    if getattr(getattr(compiler, "preparer", None), "_double_percents", False):
        return _SQLITE_STAMP_AFTER.replace("%", "%%")
    return _SQLITE_STAMP_AFTER


def persona_stamp_after() -> PersonaStampAfter:
    """The shared ``updated_at`` for a write of a persona row (see :class:`PersonaStampAfter`)."""
    return PersonaStampAfter()


personas = Table(
    "personas",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("yaml", Text, nullable=False),
    Column("schema_version", Text, nullable=False, server_default=text("'1.0'")),
    # Visual identity for the persona list / chat header (nullable: user-uploaded
    # or auto-generated-from-initials by the frontend). Added by migration 003,
    # pre-spec-09 patch. Not part of the persona YAML schema — a presentation
    # field owned by the API row.
    Column("avatar_url", Text),
    # Synthetic-media provenance for the avatar (Spec R3, R3-D-2 / EU AI Act Art. 50).
    # ``'generated'`` = the avatar bytes were produced by the system's image-gen
    # path (the inline create-hook or the async avatar job); ``'uploaded'`` = a user
    # supplied the bytes via the upload-to-change PATCH; ``NULL`` = unknown (every
    # row that predates this column — the explicit, honest backfill state per
    # R3-D-5: pre-existing avatars cannot be reliably distinguished post-hoc, so
    # they read unknown rather than being mislabelled). The Art. 50 "AI-generated"
    # disclosure is *derived* from this stored signal (``avatar_source == 'generated'``),
    # never guessed. Set in the SAME write as ``avatar_url`` so it is unforgeable
    # (R3-D-3 — no window where the url is set but provenance is NULL). Added by
    # migration 025; nullable TEXT (not an SQL ENUM/CHECK — string keeps the
    # community SQLite edition byte-identical to Postgres; app-layer is the gate).
    # Like ``avatar_url`` this is an API-row presentation field, NOT part of the
    # persona YAML schema, so it does not move ``schema_version``.
    Column("avatar_source", Text),
    # R9-293: false from the create's INSERT until its identity is indexed. A row still
    # false is a create that never finished: hidden from the owner, and erased by the sweep.
    Column("create_complete", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # R9-021: onupdate stamps every Core update(personas_t) that doesn't set the
    # column explicitly; without this the value freezes at INSERT time forever.
    # Client-side SQLAlchemy behavior, both dialects (community SQLite inherits it via
    # the to_metadata() copy in db/community.py); no migration needed. Semantics: ANY
    # persona-row mutation bumps updated_at (yaml save, avatar, consent/dial toggles).
    # R9-359: the value is persona_stamp_after(), never plain now(): for one row the
    # stamp never repeats and never goes back, which the editor's version check needs.
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=persona_stamp_after(),
    ),
    # Spec 21 T09 (D-21-7): tri-state auto-dispatch consent. NULL = never asked /
    # revoked-to-ask, TRUE = granted, FALSE = explicitly declined (stable, never
    # auto-re-prompts — D-21-17). Added by migration 008; nullable so existing
    # rows are unaffected. consent_updated_at stamps the last transition (each
    # transition also emits an AuditEvent at the route).
    Column("consent_to_auto_dispatch", Boolean),
    Column("consent_updated_at", DateTime(timezone=True)),
    # Spec A5 (A5-D-5): the per-persona initiative dial — 'off' | 'propose_only' |
    # 'act_within_envelope'. App-gated TEXT (the avatar_source lesson; the core
    # ``InitiativeDial`` StrEnum is the gate). The server default backfills every
    # existing row to the RATIFIED propose-only default. A user-safety setting on
    # the API row, NOT part of the persona YAML schema (does not move
    # ``schema_version``). ``initiative_dial_updated_at`` NULL = never changed.
    Column("initiative_dial", Text, nullable=False, server_default=text("'propose_only'")),
    Column("initiative_dial_updated_at", DateTime(timezone=True)),
    # Shared personas (migration 075). Set on a member's copy only: the ``persona_shares.id``
    # it came from. Never changed afterwards and set by the platform role alone (a trigger).
    # No foreign key: a copy outlives the share, so its owner keeps what they told it.
    Column("shared_from", Text),
    # The fingerprint of the definition a copy holds; empty until it is first indexed. NULL on
    # a copy means the share has ended: the row then holds the persona's name and nothing else.
    Column("shared_revision", Text),
    CheckConstraint(
        "shared_revision IS NULL OR shared_from IS NOT NULL",
        name="ck_personas_shared_revision",
    ),
    # Lets conversations/runs reference (persona_id, owner_id) as a composite FK
    # so a row can never attach to another tenant's persona (defence-in-depth
    # beyond RLS — see spec-07 closeout / security review finding 1).
    UniqueConstraint("id", "owner_id", name="uq_personas_id_owner"),
    Index("idx_personas_owner", "owner_id"),
    # One copy of a shared persona for each person, whoever races.
    Index(
        "uq_personas_shared_copy",
        "shared_from",
        "owner_id",
        unique=True,
        postgresql_where=text("shared_from IS NOT NULL"),
        sqlite_where=text("shared_from IS NOT NULL"),
    ),
)

#: Every owner-facing read of personas keeps this. It leaves out two kinds of row. R9-293: a
#: create that has not finished (or never will: the process died before its undo) is not the
#: owner's persona yet. And a member's copy of a shared persona, which only the Claude
#: connector can use: chat, voice, tasks, tools, files, schedules and editing all read through
#: this, so for them a copy does not exist unless its own code asks for it (``shared_copy``).
persona_complete = and_(personas.c.create_complete == true(), personas.c.shared_from.is_(None))

#: A member's copy of a shared persona. The opposite of what ``persona_complete`` lets through.
shared_copy = and_(personas.c.create_complete == true(), personas.c.shared_from.is_not(None))

conversations = Table(
    "conversations",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, nullable=False),
    Column("title", Text, nullable=False, server_default=text("''")),
    # Spec V9 D-V9-3 / migration 020: the conversation's IMMUTABLE birth-origin —
    # 'chat' (text-born) or 'call' (voice-born). Set ONCE at creation by whoever
    # starts it; it is the ONLY seam between chat and voice (the chat list excludes
    # 'call'; the Calls surface reads the call-record). DEFAULT 'chat' backfills
    # every pre-V9 row (all chat-born). NOT what a conversation currently CONTAINS
    # — a chat later called stays 'chat' (mixed-case correctness).
    Column("origin", Text, nullable=False, server_default=text("'chat'")),
    Column("compacted_summary", Text, nullable=False, server_default=text("''")),
    Column("compacted_up_to", Integer, nullable=False, server_default=text("0")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Composite FK: the persona must belong to the SAME owner (the DB rejects a
    # conversation attached to another tenant's persona — security finding 1).
    ForeignKeyConstraint(
        ["persona_id", "owner_id"],
        ["personas.id", "personas.owner_id"],
        ondelete="CASCADE",
        name="fk_conversations_persona_owner",
    ),
    CheckConstraint("origin IN ('chat', 'call')", name="conversations_origin_check"),
    Index("idx_conversations_owner", "owner_id"),
    Index("idx_conversations_persona", "persona_id"),
)

messages = Table(
    "messages",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column(
        "conversation_id",
        Text,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("role", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("tool_calls", _json()),
    # Connector passthrough (spec 08, D-08-3, migration 002). Nullable: the web
    # UI sends no channel. The API stores it opaquely and never branches on
    # `platform` — all connector logic is the future spec 12's.
    Column("channel", _json()),
    # Spec 13 D-13-X-now option (c) / migration 004: per-message image refs as
    # JSONB. Each entry is ``{"workspace_path": str, "media_type": str}``. The
    # row holds REFERENCES only — image bytes live exactly once under the Spec
    # 03 workspace (D-13-4). Nullable: text-only messages and every assistant
    # message persist with images = NULL (byte-for-byte unchanged for the
    # text-only path).
    Column("images", _json()),
    # Spec 35 D-35-2 / migration 010: the routing tier (small/mid/frontier) the
    # router chose for this assistant turn, persisted so the per-message tier
    # chip survives a page reload (the live `done` event only covers the
    # just-streamed turn). Nullable: user/system/tool rows and every message
    # written before this migration carry NULL → the chip simply does not render
    # (clean degrade, D-35-2), never a wrong tier.
    Column("tier_used", Text),
    # Spec C0 D-C0-X-discriminator (DB half) / migration 013: an originated
    # (persona-initiated) message — one the persona produced with no preceding
    # user turn. role stays 'assistant' (orthogonal axis — the role CHECK is
    # untouched); this boolean is the persisted who-initiated discriminator and
    # the queryable source of truth. The persona-api boundary maps it to/from the
    # in-core ``metadata["originated"]`` marker. NOT NULL DEFAULT false: every
    # historical / solicited row reads false (correct — they were all solicited).
    Column("originated", Boolean, nullable=False, server_default=text("false")),
    # Spec P1 D-P1-checkpoint / migration `018_add_message_streaming_state`: the
    # detached-turn streaming lifecycle for THIS assistant row. A chat turn now
    # runs in a background task and is checkpointed AS it streams; this column
    # is the persisted lifecycle of the in-progress assistant message:
    # ``running`` while the turn streams, then a terminal value. **NULL = a
    # legacy / non-streamed row** (every historical message + every message
    # written by a non-P1 path) — it renders as a plain final message (clean
    # degrade, the ``tier_used``/``originated`` nullable-additive precedent).
    # **DB-persistence state ONLY — never a ``ConversationMessage`` model field**
    # (the C0 lesson: a top-level model field would break the Spec-13
    # byte-for-byte dump corpus).
    Column("streaming_status", Text),
    # Spec P1 D-P1-checkpoint-scope: the partial event-log (text deltas + tool
    # events) accumulated as the turn streams — same shape as ``runs.steps`` —
    # so a reattach-after-gap reconstructs the tool/text interleave, not just the
    # final text. NULL for legacy / text-only / non-streamed rows. DB-only.
    Column("stream_events", _json()),
    # R9-025 leg C / migration 047: the regenerate + edit-and-rerun supersede
    # marker. NULL (the default — every historical row) means "in force"; a
    # non-NULL timestamp means this row has been REPLACED by a later one (a
    # regenerated assistant reply, or an edited user message) and must be
    # excluded from (a) every future model prompt
    # (``chat_service._load_conversation``) and (b) the web message listing
    # (``chat_service.get_conversation``). It is set by ``MessagesTurnSink.
    # open_turn``. The row itself is NEVER deleted or content-mutated
    # (the additive invariant): a future tree/branch-history feature can still
    # read it. V1 scope is conversation-TAIL-only (see ``chat_service``'s
    # ``regenerate_turn`` / ``edit_and_rerun_turn`` module-level notes) — no
    # older-history branching yet.
    Column("superseded_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("role IN ('system', 'user', 'assistant', 'tool')", name="messages_role_check"),
    # Spec P1 D-P1-checkpoint: the allowed streaming lifecycle values (NULL =
    # legacy/non-streamed). ``running`` is the in-flight state; the rest are
    # terminal (``interrupted`` = reconciled by the restart sweep, D-P1-restart-sweep).
    CheckConstraint(
        "streaming_status IS NULL OR streaming_status IN "
        "('running', 'complete', 'cancelled', 'interrupted', 'error')",
        name="messages_streaming_status_check",
    ),
    Index("idx_messages_conversation", "conversation_id"),
    Index("idx_messages_created", "conversation_id", "created_at"),
    # Spec P1 D-P1-one-active-turn: the DB-level guarantee of EXACTLY ONE active
    # (streaming) turn per conversation — a partial unique index over the
    # in-flight rows. Backstops the in-process ``ChatTurnRegistry`` check against
    # a race. Declared for both dialects (Postgres cloud + SQLite community).
    Index(
        "uq_messages_one_streaming_per_conversation",
        "conversation_id",
        unique=True,
        postgresql_where=text("streaming_status = 'running'"),
        sqlite_where=text("streaming_status = 'running'"),
    ),
)

runs = Table(
    "runs",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, nullable=False),
    # The human label the run viewer shows (free text). NOT the association: that is
    # ``task_id`` below (Spec W1, D-W1-1). Kept as-is so legacy rows read unchanged.
    Column("task", Text, nullable=False),
    # Spec W1 (D-W1-1): a run is an execution of a task. The FK closes the R9-100
    # asymmetry (a task could enumerate its runs via ``tasks.run_ids``; a run could not
    # name its task). Nullable: legacy runs keep NULL and are archive (D-W1-15, no
    # backfill); ``SET NULL`` on task delete keeps the run row viewable.
    Column("task_id", Text),
    Column("status", Text, nullable=False, server_default=text("'running'")),
    Column("steps", _json(), nullable=False, server_default=text("'[]'")),
    Column("output", Text),
    Column("error", Text),
    # R9-158: why a run was stopped early (a box bound, the deploy drain, a user control,
    # or the approval gate), so the run list can say why instead of a bare "cancelled".
    # NULL on runs that ended on their own and on rows written before migration 057.
    # The vocabulary is ``persona_api.services.run_record.RunStopReason``; a unit test
    # holds the CHECK below equal to it.
    Column("stop_reason", Text),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint(
        "status IN ('running', 'awaiting_user', 'completed', 'cancelled', "
        "'max_steps_reached', 'error')",
        name="runs_status_check",
    ),
    CheckConstraint(
        "stop_reason IS NULL OR stop_reason IN ('paused', 'cancelled', 'budget', "
        "'wall_clock', 'steps', 'drain', 'approval')",
        name="runs_stop_reason_check",
    ),
    # Composite FK: a run's persona must belong to the same owner (finding 1).
    ForeignKeyConstraint(
        ["persona_id", "owner_id"],
        ["personas.id", "personas.owner_id"],
        ondelete="CASCADE",
        name="fk_runs_persona_owner",
    ),
    ForeignKeyConstraint(
        ["task_id"],
        ["tasks.id"],
        ondelete="SET NULL",
        name="fk_runs_task",
    ),
    Index("idx_runs_owner", "owner_id"),
    # The task → run history read (task detail, D-W1-3) is ``WHERE task_id = ?``.
    Index("idx_runs_task", "task_id"),
)

# Spec A0 (durable execution) — the Postgres-backed job queue.
#
# ``jobs`` is the hot queue table: a worker claims with ``SELECT … FOR UPDATE
# SKIP LOCKED`` (the partial ``idx_jobs_claim`` index serves the claim predicate),
# writes a lease, and heartbeats while running; an expired lease returns the job
# to claimable (crash-resume by construction). Hygiene against the known
# Postgres-as-queue slow-death (D-A0-4): ``fillfactor=80`` so status updates stay
# HOT (no index churn), aggressive per-table autovacuum, and a small partial-index
# set tuned to the only two hot predicates (claim + lease-reclaim). ``state``
# mirrors the persona-core ``JobState`` machine; ``idempotency_key`` is UNIQUE so a
# duplicate enqueue is a no-op (``ON CONFLICT (idempotency_key) DO NOTHING``).
# Owner-scoped + RLS like every tenant table — the worker runs as the
# ``persona_app`` non-superuser role (RLS policy created in migration 011).
jobs = Table(
    "jobs",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("type", Text, nullable=False),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("payload", _json(), nullable=False, server_default=text("'{}'")),
    Column("idempotency_key", Text, nullable=False),
    Column("state", Text, nullable=False, server_default=text("'queued'")),
    Column("priority", Integer, nullable=False, server_default=text("0")),
    Column("attempt", Integer, nullable=False, server_default=text("0")),
    Column("max_attempts", Integer, nullable=False, server_default=text("5")),
    Column("scheduled_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("lease_expires_at", DateTime(timezone=True)),
    Column("locked_by", Text),
    Column("last_error", Text),
    CheckConstraint(
        "state IN ('queued', 'claimed', 'running', 'succeeded', 'failed', 'dead')",
        name="jobs_state_check",
    ),
    # Duplicate enqueues dedup on this key (operation+intent scoped — D-A0-X-...).
    # Scoped per OWNER, not globally: a global key namespace would let one tenant
    # pre-register another tenant's key and silently suppress their enqueue
    # (cross-tenant DoS — security review T4). Owner-scoping also matches the RLS
    # WITH CHECK semantics: a key means "this operation for this owner".
    UniqueConstraint("owner_id", "idempotency_key", name="uq_jobs_owner_idempotency_key"),
    # The claim query: WHERE state='queued' AND scheduled_at<=now()
    #                  ORDER BY priority DESC, scheduled_at  (FOR UPDATE SKIP LOCKED).
    Index(
        "idx_jobs_claim",
        text("priority DESC"),
        text("scheduled_at"),
        postgresql_where=text("state = 'queued'"),
    ),
    # The rescuer sweep: reclaim leases that lapsed under a dead/draining worker.
    Index(
        "idx_jobs_lease_expiry",
        "lease_expires_at",
        postgresql_where=text("state IN ('claimed', 'running')"),
    ),
    # RLS predicate filters on owner_id.
    Index("idx_jobs_owner", "owner_id"),
    # Claim-time fairness (T7): the per-user + global in-flight counts scan only
    # claimed/running rows; this partial index serves both (by owner, and total).
    Index(
        "idx_jobs_inflight_by_owner",
        "owner_id",
        postgresql_where=text("state IN ('claimed', 'running')"),
    ),
    # D-FV0-31: the serial-type claim asks "is a job of this type in flight?" on every claim
    # (one document-index slice at a time). Partial: only in-flight jobs. Migration 074.
    Index(
        "idx_jobs_inflight_by_type",
        "type",
        postgresql_where=text("state IN ('claimed', 'running')"),
    ),
    # R9-158: "does this task have a leg still to run?" The task detail reports it (a
    # Resume shows "Starting" until the worker claims the leg) and the revival sweep's
    # stranded check asks the same thing. Both filter a task's live legs by the task id in
    # the payload; without this the route polled every few seconds would scan the owner's
    # jobs row by row. Partial: only live task legs, so the index stays small. Migration 058.
    # Postgres only: SQLite before 3.38 has no ``->>``, and a community database built by
    # ``create_all`` on such a host would fail to boot for want of a speed-up it never needs.
    Index(
        "idx_jobs_live_task_leg",
        text("(payload ->> 'task_id')"),
        postgresql_where=text("type = 'task_leg' AND state IN ('queued', 'claimed', 'running')"),
    ).ddl_if(dialect="postgresql"),
)
# D-A0-4 hygiene (HOT updates via fillfactor + aggressive per-table autovacuum)
# is applied as storage reloptions in migration 011 — ``ALTER TABLE jobs SET
# (...)`` — not here, since SQLAlchemy's ``Table`` has no portable reloptions
# kwarg. Tunable via ALTER once the soak test (A0-R-3) measures the real churn.

# ``jobs_archive`` is the cold table terminal jobs age out into (the cleaner sweep,
# D-A0-4): keeps the hot table's working set tiny while A3/A6 still read job
# history. Same shape as ``jobs`` plus ``archived_at``; no claim/lease indexes
# (never claimed) and no idempotency UNIQUE (the same key may recur across time —
# the live dedup lives on the hot table). Terminal-only by CHECK. Owner-scoped +
# RLS (it holds tenant data; migration 011 creates the policy).
jobs_archive = Table(
    "jobs_archive",
    metadata,
    Column("id", Text, primary_key=True),
    Column("type", Text, nullable=False),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("payload", _json(), nullable=False, server_default=text("'{}'")),
    Column("idempotency_key", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("priority", Integer, nullable=False, server_default=text("0")),
    Column("attempt", Integer, nullable=False, server_default=text("0")),
    Column("max_attempts", Integer, nullable=False, server_default=text("5")),
    Column("scheduled_at", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("lease_expires_at", DateTime(timezone=True)),
    Column("locked_by", Text),
    Column("last_error", Text),
    Column("archived_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "state IN ('succeeded', 'failed', 'dead')",
        name="jobs_archive_state_check",
    ),
    Index("idx_jobs_archive_owner", "owner_id"),
    # Retention sweeps delete by age.
    Index("idx_jobs_archive_archived_at", "archived_at"),
)

# ``schedules`` is A1's durable clock: a recurring RRULE-class rule OR a one-time
# future instant, with the user's captured IANA timezone on the row. The
# single-leader tick (in the worker) claims due rows and materialises each fire
# into an A0 ``jobs`` row keyed by ``sched:{id}:{fire_time}`` (riding A0's
# effectively-once). Unlike ``jobs`` this is a LOW-VOLUME entity table (one row
# per schedule, updated once per fire) — no queue-hygiene reloptions; default
# autovacuum is right. Owner-scoped + RLS like every tenant table (the worker's
# dispatch engine reads/updates it cross-tenant; the RLS engine owner-scopes
# creation). The recurrence/one-time XOR is enforced at the DB, mirroring the
# ``persona.schedules.Schedule`` validator. RLS policy created in migration
# ``014_schedules``.
schedules = Table(
    "schedules",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("timezone", Text, nullable=False),
    # The RFC-5545 RRULE string (NULL for a one-time schedule).
    Column("recurrence", Text),
    # The one-time future instant (NULL for a recurring schedule).
    Column("one_time_at", DateTime(timezone=True)),
    Column("target_job_type", Text, nullable=False),
    Column("payload_template", _json(), nullable=False, server_default=text("'{}'")),
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    Column("paused", Boolean, nullable=False, server_default=text("false")),
    # Opt-in coalesced P6 bell notification on each fire. DEFAULT false — background/
    # programmatic (A4-authored) schedules stay quiet; the user reminder create door sets
    # it true. The fire path snapshots this flag into the fire-job payload
    # (TaskScheduledFirePayload) so the handler stays read-free; this column is the
    # authoritative store value + DEFAULT source.
    Column("notify_on_fire", Boolean, nullable=False, server_default=text("false")),
    Column(
        "missed_fire_policy",
        Text,
        nullable=False,
        server_default=text("'fire-late-once'"),
    ),
    Column("grace_seconds", Integer),
    Column("last_fire_at", DateTime(timezone=True)),
    Column("next_fire_at", DateTime(timezone=True)),
    Column("fire_count", Integer, nullable=False, server_default=text("0")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # The optimistic-concurrency counter (Spec A8, A8-D-7). Every store mutation bumps
    # it via a compare-and-swap (``WHERE revision = :expected``) so an edit landing
    # between a scheduler fire and its re-arm is detected, not silently lost. Split-home
    # with the Schedule entity's ``revision`` field.
    Column("revision", Integer, nullable=False, server_default=text("0")),
    # The recurrence/one-time XOR — exactly one of the two is set. Mirrors the
    # Schedule entity's model validator so the invariant holds even for a direct
    # SQL write (defence in depth).
    CheckConstraint(
        "(recurrence IS NOT NULL) <> (one_time_at IS NOT NULL)",
        name="schedules_recurrence_xor_one_time",
    ),
    CheckConstraint(
        "missed_fire_policy IN ('fire-late-once', 'skip-and-note')",
        name="schedules_missed_fire_policy_check",
    ),
    CheckConstraint(
        "grace_seconds IS NULL OR grace_seconds >= 0",
        name="schedules_grace_seconds_check",
    ),
    CheckConstraint("fire_count >= 0", name="schedules_fire_count_check"),
    # The tick's due-claim: WHERE enabled AND NOT paused AND next_fire_at IS NOT NULL
    #                       AND next_fire_at <= now()  ORDER BY next_fire_at.
    Index(
        "idx_schedules_due",
        "next_fire_at",
        postgresql_where=text("enabled AND NOT paused AND next_fire_at IS NOT NULL"),
    ),
    # The RLS predicate filters on owner_id.
    Index("idx_schedules_owner", "owner_id"),
)

# D-07-4: memory_chunks promotes provenance/versioning to indexed columns.
memory_chunks = Table(
    "memory_chunks",
    metadata,
    Column("id", Text, primary_key=True),
    # persona_id has discriminated semantics gated by ``kind`` (v0.1.1, migration 007):
    # rows with kind in {identity,self_facts,worldview,episodic} carry a personas.id;
    # rows with kind='document' carry a conversations.id (per migration 005's RLS aux
    # policy). PostgreSQL cannot express conditional FKs natively; the integrity
    # guarantee splits across the kind CHECK + RLS policy. Migration 007 drops the
    # FK to personas.id; here we omit the ForeignKey so create_all() matches the
    # post-migration shape.
    Column("persona_id", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("text", Text, nullable=False),
    Column("embedding", Vector(EMBEDDING_DIM), nullable=False),
    Column(
        "embedding_model",
        Text,
        nullable=False,
        server_default=text("'bge-small-en-v1.5'"),
    ),
    # The second vector, for a search in many languages, and what it was made from (R9-504,
    # migration 083). Empty until PERSONA_MEMORY_MANY_LANGUAGES says otherwise. No vector
    # index, unlike ``embedding`` below: a search reads one persona's rows, which the plain
    # indexes find, and HNSW filters by persona only after it stopped looking, so it can
    # return too few of them.
    Column("embedding_wide", Vector(WIDE_DIM)),
    Column("embedding_wide_of", Text),
    Column("content_hash", Text, nullable=False),
    # User-supplied PersonaChunk.metadata (string-valued) — NOT provenance.
    Column("metadata", _json(), nullable=False, server_default=text("'{}'")),
    # Promoted ChunkProvenance (NULL for identity chunks, which never version).
    Column("logical_id", Text),
    Column("version", Integer),
    Column("superseded_by", Text),
    Column("prov_source", Text),
    Column("written_at", DateTime(timezone=True)),
    Column("written_by", Text),
    Column("reason", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # --- Spec K8 lifecycle columns (K8-D-2/3, migration 0NN_episodic_pyramid
    # for existing DBs; canonical here for fresh create_all — the 033 split-home
    # discipline). Hash-excluded model fields on PersonaChunk: mutating them
    # never changes chunk identity. NOT NULL DEFAULTs are metadata-only on
    # PG11+ (no table rewrite at any N).
    Column("strength", Integer, nullable=False, server_default=text("1")),
    Column("last_recalled_at", DateTime(timezone=True)),
    Column("fidelity_band", SmallInteger, nullable=False, server_default=text("0")),
    Column("pinned", Boolean, nullable=False, server_default=text("false")),
    # Ordered raw-member pointers on gist rows (kind='episodic_gist'); NULL on
    # raw chunks. postgresql.ARRAY never reaches SQLite: community DROPS
    # memory_chunks from its metadata (vectors live in Chroma) — proven by
    # test_community_sqlite_compat_k8.py, not assumed.
    Column("member_ids", ARRAY(Text)),
    # Spec 19 D-19-X-memory-chunks-kind-check-migration (chain entry 23):
    # ``'document'`` is the fifth accepted kind so the DocumentStore path
    # (migration 005 RLS aux policy) survives the CHECK. Migration 006 is the
    # migration of record for existing deployments; this canonical declaration
    # is the source of truth for fresh DBs via ``001_initial`` create_all.
    # Spec K8: ``'episodic_gist'`` is the sixth (gists-as-chunks, K8-D-2);
    # its migration of record is 0NN_episodic_pyramid. Spec K9: ``'core_memory'``
    # is the seventh (the always-in-context block, K9-D-10; migration
    # 0NN_core_memory_kind) — excluded from recall by construction.
    CheckConstraint(
        "kind IN ('identity', 'self_facts', 'worldview', 'episodic', 'document', "
        "'episodic_gist', 'core_memory')",
        name="memory_chunks_kind_check",
    ),
    CheckConstraint(
        "prov_source IS NULL OR prov_source IN ('system', 'user', 'persona_self')",
        name="memory_chunks_prov_source_check",
    ),
    Index("idx_memory_persona_kind", "persona_id", "kind"),
    Index("idx_memory_persona_kind_logical", "persona_id", "kind", "logical_id"),
    # Partial index: the hot current-heads view (query/get_all default).
    Index(
        "idx_memory_current_heads",
        "persona_id",
        "kind",
        postgresql_where=text("superseded_by IS NULL"),
    ),
    # One current version per chain (R9-205, migration 059). Named again in
    # persona.stores.postgres.CHAIN_HEAD_INDEX, which recognises its violation.
    Index(
        "uq_memory_chain_head",
        "persona_id",
        "kind",
        "logical_id",
        unique=True,
        postgresql_where=text("superseded_by IS NULL AND logical_id IS NOT NULL"),
    ),
    # Spec K8: the recent() pushdown index — ORDER BY (created_at, id) DESC
    # LIMIT is index-served (K8-D-6: created_at is the insertion-order key;
    # ids mix count-era and uuidv7-era formats and must never be sorted bare).
    Index(
        "idx_memory_persona_kind_created",
        "persona_id",
        "kind",
        text("created_at DESC"),
    ),
    # HNSW approximate-NN over cosine distance (S07-3).
    Index(
        "idx_memory_embedding",
        "embedding",
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    ),
)

turn_logs = Table(
    "turn_logs",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column(
        "conversation_id",
        Text,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("turn_index", Integer, nullable=False),
    Column("tier_used", Text, nullable=False),
    Column("model_name", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column("prompt_tokens", Integer, nullable=False),
    Column("completion_tokens", Integer, nullable=False),
    Column("latency_ms", Float, nullable=False),
    Column("cost_cents", Float, nullable=False, server_default=text("0")),
    # Spec M2 (D-M2-4, migration 046): how ``cost_cents`` was derived —
    # "actual_openrouter" | "estimate_static" | "estimate_catalog" |
    # "unpriced". NULL = legacy pre-M2 row (rendered as an estimate).
    Column("cost_basis", Text),
    Column("tool_calls", Integer, nullable=False, server_default=text("0")),
    Column("skill_used", Text),
    Column(
        "history_compacted",
        Boolean,
        nullable=False,
        server_default=text("FALSE"),
    ),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("idx_turn_logs_conversation", "conversation_id"),
    # Spec R7 (R7-D-1 discharge): supports the per-day soft-ramp aggregate — sum
    # ``cost_cents`` for a conversation over the current UTC day (sargable range on
    # ``created_at``). turn_logs is conversation-keyed (persona is reached via the
    # ``conversations`` join, itself owner-indexed), so this composite is the
    # load-bearing index for the day-window scan.
    Index("idx_turn_logs_conversation_created", "conversation_id", "created_at"),
)

rate_limit_buckets = Table(
    "rate_limit_buckets",
    metadata,
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("endpoint", Text, nullable=False),
    Column("window_start", DateTime(timezone=True), nullable=False),
    Column("request_count", Integer, nullable=False, server_default=text("0")),
    PrimaryKeyConstraint("user_id", "endpoint", "window_start"),
)

# D-FV0-31 (fourth security review finding 1): each owner's retrieval documents waiting
# for the background index. The index runs one ``document_ingest`` job per OWNER, which
# walks this list; a document is a row here, never a job of its own, so one owner's many
# documents cannot fill the serial index lane. RLS-scoped by ``owner_id`` (migration 079).
document_index_backlog = Table(
    "document_index_backlog",
    metadata,
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, nullable=False),
    Column("conversation_id", Text, nullable=False),
    Column("doc_ref", Text, nullable=False),
    Column("added_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("owner_id", "conversation_id", "doc_ref"),
)

# Spec FV0 (D-FV0-30, the re-plan's section 3; migration 080): a persona's files and every
# version of each. ``files`` is one row per file, its head version moved only by a
# compare-and-set on ``head_version`` (D-FV0-19); ``file_versions`` is append-only, one row
# per version, keyed (file_id, version) so a double head is impossible. A version's bytes
# live in the workspace under ``workspace_path`` (``files/<hash>/<name>``). Both tables are
# owner-scoped under RLS created entirely in 076; the composite foreign keys keep the
# direct ``owner_id`` honest: a file cannot name another owner's persona, and a version
# cannot claim another owner's file. An uploaded T0 document links to its file by
# ``document_ref`` (its doc ref), one file per (conversation, document); so does a
# document made for a conversation (Turn-into-file, ruling U3 of 2026-10-22).
files = Table(
    "files",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, nullable=False),
    # The file's home conversation, if any.
    Column(
        "conversation_id",
        Text,
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
    ),
    Column("origin", Text, nullable=False),  # 'produced' | 'uploaded'
    Column("kind", Text, nullable=False),
    Column("display_name", Text, nullable=False),
    Column("media_type", Text, nullable=False),
    Column("head_version", Integer, nullable=False, server_default=text("1")),
    Column("legacy_ref", Text, nullable=True),  # set only by lazy registration (D-FV0-02)
    Column("document_ref", Text, nullable=True),  # a conversation document's doc ref
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(
        ["persona_id", "owner_id"],
        ["personas.id", "personas.owner_id"],
        ondelete="CASCADE",
        name="fk_files_persona_owner",
    ),
    UniqueConstraint("id", "owner_id", name="uq_files_id_owner"),
    UniqueConstraint("persona_id", "legacy_ref", name="uq_files_persona_legacy_ref"),
    UniqueConstraint("conversation_id", "document_ref", name="uq_files_conversation_document"),
    CheckConstraint("origin IN ('produced', 'uploaded')", name="files_origin_check"),
    CheckConstraint(
        "kind IN ('txt','md','csv','json','xlsx','docx','pptx','pdf','other')",
        name="files_kind_check",
    ),
    CheckConstraint("head_version >= 1", name="files_head_version_check"),
    # A document's file has a conversation when it is recorded (the store's rule). There is
    # no constraint for it: a conversation deleted by the version before files, as after a
    # rollback, clears ``conversation_id``, and a constraint would refuse that delete.
    Index("idx_files_owner", "owner_id"),
    Index("idx_files_persona_created", "persona_id", "created_at"),
)

file_versions = Table(
    "file_versions",
    metadata,
    Column("file_id", Text, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("owner_id", Text, nullable=False),
    Column("workspace_path", Text, nullable=False),
    Column("content_hash", Text, nullable=False),  # blake2b-16 hex of the bytes
    Column("size_bytes", BigInteger, nullable=False),
    Column("source", Text, nullable=False),  # 'persona_self' | 'user' | 'system'
    Column("actor", Text, nullable=False),
    # Where the edit happened; no foreign key, so history survives a deleted conversation.
    Column("conversation_id", Text, nullable=True),
    Column("operations", _json(), nullable=False, server_default=text("'[]'")),
    Column("restored_from", Integer, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(
        ["file_id", "owner_id"],
        ["files.id", "files.owner_id"],
        ondelete="CASCADE",
        name="fk_file_versions_file_owner",
    ),
    CheckConstraint("version >= 1", name="file_versions_version_check"),
    CheckConstraint(
        "source IN ('persona_self', 'user', 'system')", name="file_versions_source_check"
    ),
    Index("idx_file_versions_owner_path", "owner_id", "workspace_path"),
)

credits = Table(  # noqa: A001 — schema table name (spec §5), not the stdlib `credits`
    "credits",
    metadata,
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    # Spec M4 T1a — THE ALLOWANCE BUCKET (monthly-reset, no rollover). NOT the total
    # spendable: total = this + Σ(unexpired payg_grants.credits_remaining). ALWAYS read
    # the total via ``persona.credits.service.get_balance()``; NEVER read this column
    # directly as "the balance". The physical name stays ``balance`` (conceptually
    # ``allowance_balance``) purely to keep the M3 adversarial credits parity tests
    # pristine — they encode this column name (D-M4-rename → Option A). The bucket-aware
    # deduct draws THIS bucket first, then FIFO oldest-expiring PAYG lots.
    Column("balance", Integer, nullable=False, server_default=text("100000")),
    # Spec M4 T1a (D-M4-R3) — the lazy monthly-reset marker: 'YYYY-MM' (UTC) of the
    # allowance's last reset. NULL = never reset by the monthly cycle (T6 stamps it on
    # first lazy reset; the guarded conditional UPDATE resets only when this differs from
    # the current UTC month, so a month rolls over exactly once — the R7 day_spend
    # idempotent-per-period pattern). Inert until T6 wires the reset.
    Column("allowance_period", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Spec R2 R2-D-3 (F-04): the durable DB-level floor for the money path. The
    # conditional decrement in ``persona.credits.service.deduct`` makes a negative
    # balance unreachable from the app; this CHECK enforces it regardless of any
    # future write path. Added on a deployed DB by migration 024 (after a one-shot
    # repair of any pre-fix negative rows); declared here so a fresh-DB
    # ``metadata.create_all`` builds it too (split-home discipline, cf. messages).
    CheckConstraint("balance >= 0", name="credits_balance_nonneg_check"),
)

# Spec M4 T1a — the PAYG "lots" bucket (D-M4-R6, owner Decision 1). One row per
# purchased dollar-pack grant; per-lot 12-month expiry is exact (a single counter
# could not track partial consumption of a specific grant). PAYG spendable =
# Σ(credits_remaining) over rows WHERE expires_at > now(); the bucket-aware deduct
# draws these AFTER the allowance bucket, oldest-expiring first (FIFO — retires
# soonest-expiring credit first, best for the user). RLS-scoped by ``user_id``
# (ENABLE/FORCE + policy in migration 051; the 048 split-home template).
payg_grants = Table(
    "payg_grants",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # ``credits_total`` = the lot's original size (¢); ``credits_remaining`` = current
    # spendable remainder (drawn down by the FIFO deduct, never below 0).
    Column("credits_total", Integer, nullable=False),
    Column("credits_remaining", Integer, nullable=False),
    Column("granted_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # granted_at + 12 months (computed by the granting task, T4a — stored, not derived).
    Column("expires_at", DateTime(timezone=True), nullable=False),
    # The Stripe payment_intent / event id — one lot per grant. The SECONDARY
    # idempotency guard (the primary anchor is ``credit_transactions.billing_key``,
    # T1b's grant path): a re-delivered ``payment_intent.succeeded`` cannot mint a
    # second lot (UNIQUE below).
    Column("source_billing_key", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("credits_remaining >= 0", name="payg_grants_remaining_nonneg_check"),
    CheckConstraint(
        "credits_remaining <= credits_total", name="payg_grants_remaining_le_total_check"
    ),
    # Idempotent grant: one lot per Stripe event.
    Index("uq_payg_grants_source_key", "source_billing_key", unique=True),
    # The FIFO-draw + spendable-sum index: only non-empty lots, ordered by expiry.
    Index(
        "idx_payg_grants_spendable",
        "user_id",
        "expires_at",
        postgresql_where=text("credits_remaining > 0"),
    ),
)

# Spec M4 T1a — the per-user subscription record (D-M4-5). One row per user (teams
# / seats = M5, D-M4-10). ``plan_code`` defaults 'free' → a user with no paid sub is
# permanently Free (D-M4-9). Stripe ids + period bounds are bound by the webhook
# lifecycle (T3); NULL until a paid checkout completes. RLS-scoped by ``user_id``.
subscription = Table(
    "subscription",
    metadata,
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("plan_code", Text, nullable=False, server_default=text("'free'")),  # free|plus|pro
    Column("status", Text, nullable=False, server_default=text("'active'")),  # active|past_due|...
    Column("stripe_customer_id", Text),
    Column("stripe_subscription_id", Text),
    Column("current_period_start", DateTime(timezone=True)),
    Column("current_period_end", DateTime(timezone=True)),
    Column("cancel_at_period_end", Boolean, nullable=False, server_default=text("false")),
    # Spec M4 T7b — the per-user Pro auto-top-up opt-in (migration 052). OFF by default;
    # only a Pro user may enable it (``plan.auto_topup_eligible`` gate at the toggle +
    # the trigger). When ON and the balance CROSSES below $2, a background off-session $10
    # charge tops up via the ``payment_intent.succeeded`` webhook (idempotent on the PI id).
    Column("auto_topup_enabled", Boolean, nullable=False, server_default=text("false")),
    # D-OWNER-12-10-b ruling 7 (migration 071): when the user asked for auto top-up to start
    # at once, and the id of the wording they saw. Written with the flag when it is armed;
    # each top-up invoice carries both, and the engine refuses an armed row without them.
    Column("auto_topup_consent_at", DateTime(timezone=True)),
    Column("auto_topup_consent_version", Text),
    # R9-094 (migration 076), the limit for background work: when the person switched it off
    # (NULL: it is on), and the start of the month they let the work go on in. The next month
    # has another start, so that answer ends by itself.
    Column("background_limit_off_at", DateTime(timezone=True)),
    Column("background_continue_month", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # One Stripe subscription id maps to one user (partial-unique — NULL for Free users).
    Index(
        "uq_subscription_stripe_sub",
        "stripe_subscription_id",
        unique=True,
        postgresql_where=text("stripe_subscription_id IS NOT NULL"),
    ),
    Index("idx_subscription_customer", "stripe_customer_id"),
)

credit_transactions = Table(
    "credit_transactions",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("delta", Integer, nullable=False),
    Column("reason", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Spec M3 (migration 050): universal real-cost billing provenance + idempotency.
    # ``cost_cents`` = the true provider cost pre-markup (DOUBLE PRECISION — sub-cent
    # surfaces like chat/embeds/tool-calls must not round to 0); ``cost_basis`` = the
    # provenance vocabulary (actual_openrouter|estimate_*|provider_meter|infra_flat|
    # unpriced, D-M3-12); ``billing_key`` = the at-least-once idempotency anchor
    # (partial-unique so background/task deducts don't double-charge on re-delivery,
    # D-M3-R5). All nullable/additive — NULL = a legacy pre-M3 or flat-floor row.
    Column("cost_cents", Float),
    Column("cost_basis", Text),
    Column("billing_key", Text),
    # R9-487 (migration 081), on the row of a hold: which part came from the monthly amount,
    # which from which pack and the day it was counted (``persona.credits.source.HoldSource``;
    # NULL on every other row), and how many of its credits were given back.
    Column("taken_from", _json()),
    Column("given_back", Integer, nullable=False, server_default=text("0")),
    Index("idx_credit_tx_user", "user_id"),
    # One person's month (R9-094, migration 076), added up before background work starts.
    Index("idx_credit_tx_user_created", "user_id", "created_at"),
    Index(
        "uq_credit_tx_billing_key",
        "billing_key",
        unique=True,
        postgresql_where=text("billing_key IS NOT NULL"),
    ),
)

# R9-456 (migration 082): a person withdrew from a purchase. One row for one purchase, written
# once: what was bought, what was not used at that moment and what is refunded for it. The app
# role can read and add its own rows and change none (the policies in 082). The refund is made
# by hand at Stripe, and the operator then sets ``refunded_at`` (deploy/server/RUNBOOK.md).
purchase_withdrawals = Table(
    "purchase_withdrawals",
    metadata,
    # The id of what was bought: the ``payg_grants`` row of a pack, or the
    # ``credit_transactions`` row that a plan's payment wrote. As the key it keeps a second
    # request for the same purchase from ever being stored.
    Column("purchase_id", Text, primary_key=True),
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("kind", Text, nullable=False),  # pack|plan
    Column("product", Text, nullable=False),  # the pack's or the plan's code in the catalog
    # The Stripe payment or invoice to refund.
    Column("billing_key", Text, nullable=False),
    Column("purchased_at", DateTime(timezone=True), nullable=False),
    Column("requested_at", DateTime(timezone=True), nullable=False),
    Column("price_credits", Integer, nullable=False),
    Column("unused_credits", Integer, nullable=False),
    # US cents, as every price here (1 credit is 1 cent).
    Column("refund_cents", Integer, nullable=False),
    Column("refunded_at", DateTime(timezone=True)),
    CheckConstraint("kind IN ('pack', 'plan')", name="purchase_withdrawals_kind_check"),
    CheckConstraint(
        "refund_cents >= 0 AND refund_cents <= price_credits",
        name="purchase_withdrawals_refund_check",
    ),
    Index("idx_purchase_withdrawals_user", "user_id"),
)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("user_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("target", Text, nullable=False),
    Column("metadata", _json(), nullable=False, server_default=text("'{}'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("idx_audit_user", "user_id"),
    Index("idx_audit_created", "created_at"),
    # (target, action) — the A3 budget effective-cap read sums budget.extended rows per task
    # on the leg-boundary budget check; this keeps that lookup off a full audit_log scan (T10).
    Index("idx_audit_target_action", "target", "action"),
)

# Spec R7 (R7-D-1/2/3) — the per-user per-UTC-day spend counter, the primary
# denial-of-wallet guard. One integer row per (user_id, utc_day); the atomic
# conditional write in ``persona.credits.service.book_day_spend`` books spend
# only ``WHERE spent + :cost <= :cap`` (the R2 TOCTOU-safe family), so two
# concurrent near-cap requests can't both pass. RLS-scoped by ``user_id`` (its
# ENABLE/FORCE/policy live entirely in migration 026 — the 009/011/021 split-home
# template; deliberately NOT in ``db/rls._POLICIES`` since the table post-dates
# 001_initial). ``utc_day`` is a DATE keyed on the UTC calendar day (fixed-window
# reset — R7-D-2). The core-owned ``persona.credits`` mirror-view (T2) writes it
# on the caller's RLS engine; the api-side integration tests guard view↔DDL drift.
day_spend = Table(
    "day_spend",
    metadata,
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("utc_day", Date, nullable=False),
    Column("spent", Integer, nullable=False, server_default=text("0")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("user_id", "utc_day"),
    # A booked counter is never negative. A hold that is given back takes what it booked off
    # again (R9-487, the owner's decision; R7-D-3 kept it counted), never below zero. The
    # DB-level floor is belt-and-braces against any future write path.
    CheckConstraint("spent >= 0", name="day_spend_nonneg_check"),
)

# Spec R7 (R7-D-4) — the durable in-flight registry for LONG-running ops
# (chat SSE, agentic jobs) whose work spans no single short transaction, so the
# ``pg_try_advisory_xact_lock`` bounded-op primitive cannot hold across them. One
# row per admitted op; admission is count-filtered under a per-(user,op_class)
# advisory lock so exactly N are admitted (R7-D-4 HARD cap). The row is DELETEd on
# completion; a TTL-based stale-reclaim in ``persona.concurrency.admit_long_op``
# frees a slot a crashed op would otherwise leak. RLS-scoped by ``user_id`` (RLS
# lifecycle in migration 026, split-home template; not in ``db/rls._POLICIES``).
inflight_ops = Table(
    "inflight_ops",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("user_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("op_class", Text, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # R9-318 (migration 070): the api instance and the process boot that took the slot, so
    # the next boot frees the slots a dead process left (``release_previous_boot_long_ops``)
    # instead of leaving them for the TTL. NULL on a slot written before 070.
    Column("instance_id", Text),
    Column("boot_id", Text),
    # The count-filter admission (``WHERE count(inflight) < :max``) reads this index.
    Index("idx_inflight_by_owner", "user_id", "op_class"),
)

# Spec R5 (R5-D-1) — multi-worker-safe store-mutation audit. The JSONL
# ``persona.audit.JSONLAuditLogger`` assumes ONE writer (process-local
# ``threading.Lock``) and breaks the moment the API runs on N workers / N Fly
# machines (S08-4). ``PostgresAuditLogger`` writes here instead: PostgreSQL
# MVCC + WAL make concurrent INSERTs from N processes non-blocking, per-statement
# atomic, and durable — no lost / duplicated / interleaved-corrupted rows, no
# explicit locking for an append-only pattern. Columns mirror the frozen
# ``persona.audit.AuditEvent`` verbatim; ``list``/``dict`` fields → JSON(B).
# NON-RLS platform table (like ``audit_log`` / ``rate_limit_buckets``): written
# via a plain ``engine.begin()``, no owner GUC. This is FORENSIC store-mutation
# audit — distinct from ``audit_log`` (API-action forensics) and from
# ``tool_audit_events`` (below); do NOT conflate.
store_audit_events = Table(
    "store_audit_events",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("timestamp", DateTime(timezone=True), nullable=False),
    Column("persona_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("store", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("written_by", Text),
    Column("reason", Text),
    Column("chunk_ids", _json(), nullable=False, server_default=text("'[]'")),
    Column("logical_ids", _json(), nullable=False, server_default=text("'[]'")),
    Column("metadata", _json(), nullable=False, server_default=text("'{}'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # BRIN on the append-only, timestamp-ascending ``created_at``: hundreds of ×
    # smaller than BTREE with faster range scans for the ``since=`` read path
    # (R5-D-1). SQLite (community) ignores ``postgresql_using`` → plain index.
    Index("idx_store_audit_created", "created_at", postgresql_using="brin"),
    # BTREE on ``persona_id`` for the ``.read(persona_id, …)`` equality path.
    Index("idx_store_audit_persona", "persona_id"),
)

# Spec R5 (R5-D-1) — multi-worker-safe TOOL audit. Mirrors
# ``persona.tools.audit.ToolAuditEvent`` (file_write / MCP connect-disconnect /
# code-exec ``execute``). Same single-writer JSONL flaw, same Postgres fix.
# ``persona_id`` is nullable (CLI dev sessions carry no persona). NON-RLS
# platform table, plain engine. Distinct from ``store_audit_events`` (store
# mutations) and ``audit_log`` (API actions).
tool_audit_events = Table(
    "tool_audit_events",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("timestamp", DateTime(timezone=True), nullable=False),
    Column("persona_id", Text),
    Column("tool_name", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("resource", Text, nullable=False),
    Column("is_error", Boolean, nullable=False, server_default=text("FALSE")),
    Column("metadata", _json(), nullable=False, server_default=text("'{}'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("idx_tool_audit_created", "created_at", postgresql_using="brin"),
    Index("idx_tool_audit_persona", "persona_id"),
)

# Spec R5 (R5-D-3) — per-request telemetry for the §6.3 "system health" dashboard
# (the D-11-5 gap: ``turn_logs`` has no per-endpoint / HTTP-status / error
# dimension, and ``latency_ms`` is per-TURN model latency, not per-ENDPOINT p99).
# One row per HTTP request, written by ``RequestTelemetryMiddleware`` via a
# BUFFERED background flush — never synchronously on the request path (R5-D-3).
# NON-RLS platform table (operator forensics; read by the ``grafana_ro BYPASSRLS``
# role), plain engine, like ``turn_logs`` / ``audit_log``. ``timestamp`` is the
# request-completion moment captured in-band (NOT the flush time — the buffer
# flushes seconds later); ``route_template`` is the matched route pattern
# (e.g. ``/v1/personas/{persona_id}``) NOT the raw path, to bound cardinality.
request_telemetry = Table(
    "request_telemetry",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("timestamp", DateTime(timezone=True), nullable=False),
    Column("method", Text, nullable=False),
    Column("route_template", Text, nullable=False),
    Column("status_code", Integer, nullable=False),
    Column("duration_ms", Float, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # BRIN on the append-only, time-ascending ``timestamp`` for the windowed
    # percentile_cont / group-by scans the §6.3 panels run (R5-D-3). SQLite
    # ignores ``postgresql_using`` → plain index.
    Index("idx_request_telemetry_ts", "timestamp", postgresql_using="brin"),
    # BTREE on ``route_template`` for the per-endpoint GROUP BY.
    Index("idx_request_telemetry_route", "route_template"),
)

# Spec 30 (D-30-3) — bring-your-own MCP servers. User-scoped (reusable across the
# user's personas), RLS-keyed to owner_id. The user supplies an outbound URL the
# runtime connects to → SSRF-sensitive (validated at the route + at connect, T08).
# Credentials are encrypted at rest (Fernet, T07) in ``credentials_encrypted`` —
# NEVER stored or logged in plaintext; ``auth_method`` ∈ {none, bearer, header}.
# ``discovered_tools`` caches the eager-on-add discovery (D-30-5) for the UI.
user_mcp_servers = Table(
    "user_mcp_servers",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("name", Text, nullable=False),
    Column("url", Text, nullable=False),
    Column("auth_method", Text, nullable=False, server_default=text("'none'")),
    # Fernet token (T07). NULL when auth_method = 'none'. Never plaintext, never logged.
    Column("credentials_encrypted", Text),
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    # Cached tool list from eager discovery on add/test (D-30-5); refreshed lazily.
    Column("discovered_tools", _json()),
    # Provenance (Spec N4, N4-D-9): the catalog entry name a self-extension adoption
    # came from (e.g. ``notion-remote``); NULL = a manually-added BYO server. Additive,
    # nullable — the pre-N4 BYO path is byte-identical with this NULL. Used for the
    # vetted-set check (N4-D-6) + an honest "self-extended" UI marker; carries no secret.
    Column("catalog_source", Text),
    # Spec R8 (R8-D-4) — per-user OAuth 2.1 token lifecycle. ALL additive + nullable, so a
    # BYO/PAT row (auth_method ∈ none/bearer/header) is byte-identical with these NULL.
    # ``auth_method = 'oauth'`` selects this path. The access token reuses the existing
    # ``credentials_encrypted`` blob (same Fernet cipher, MCP_CREDENTIAL_KEY — one
    # credential channel, no second key). NEVER plaintext, NEVER logged, NEVER over the API.
    #   oauth_provider          — the provider-registry key (e.g. ``github``); the
    #                             ``mcp-native`` sentinel is reserved for the T7 seam.
    #   refresh_token_encrypted — Fernet token; the rotating refresh token (R8-D-5).
    #   access_token_expires_at — when the access token lapses; drives refresh-before-inject
    #                             (R8-D-5) + reconnect-on-401 (T8).
    #   oauth_scopes            — the granted scopes (display + re-auth), space-delimited.
    Column("oauth_provider", Text),
    Column("refresh_token_encrypted", Text),
    Column("access_token_expires_at", DateTime(timezone=True)),
    Column("oauth_scopes", Text),
    # Spec R8 (T7 generic seam): the RFC 7591 DCR-issued client_id for an
    # ``mcp-native`` discovered server. It CANNOT be re-derived (re-registering yields a
    # new one), so it is persisted; the authorize/token endpoints ARE re-discovered from
    # ``url`` each time. NULL for pre-registered providers (GitHub's client_id is env,
    # not per-row) and non-oauth rows. Additive-nullable (folded into 026 per R8-D-4).
    Column("oauth_client_id", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # No duplicate server names per user (the name keys the mcp:<name>: prefix).
    UniqueConstraint("owner_id", "name", name="uq_user_mcp_servers_owner_name"),
    Index("idx_user_mcp_servers_owner", "owner_id"),
)

# Spec R8 (R8-D-6) — in-flight OAuth authorization state (the CSRF/PKCE binding).
# One short-lived row per started flow, minted at /authorize and consumed once at
# /callback. RLS-keyed to owner_id (its RLS lives ENTIRELY in migration
# ``027_mcp_oauth`` — the 009/011 pattern — so ``001``'s downgrade never ALTERs a
# later table; deliberately NOT in ``db.rls._POLICIES``). The opaque ``state`` is the
# callback lookup key; the PKCE ``code_verifier`` is Fernet-encrypted at rest (same
# key as the token blobs — a leaked in-flight verifier + code = a token). The redirect
# target is stored server-side here, NEVER encoded in ``state`` (R8-D-6). ``expires_at``
# gives the short TTL; the row is deleted on consume (one-time use) → fail-closed.
mcp_oauth_states = Table(
    "mcp_oauth_states",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column(
        "server_id",
        Text,
        ForeignKey("user_mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
    ),
    # Opaque high-entropy CSRF token (secrets.token_urlsafe). The callback lookup key.
    Column("state", Text, nullable=False),
    # PKCE code_verifier, Fernet-encrypted at rest (never plaintext). Sent on the
    # back-channel token exchange only; the AS recomputes SHA256 and rejects a mismatch.
    Column("code_verifier_encrypted", Text, nullable=False),
    # The provider-registry key (or ``mcp-native`` sentinel, T7) this flow targets.
    Column("provider", Text, nullable=False),
    # Where to send the user's browser after a successful callback — mapped SERVER-SIDE
    # (never encoded in ``state``). NULL → the default post-connect landing.
    Column("redirect_after", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Short TTL — a callback past this is rejected + the row swept (fail-closed).
    Column("expires_at", DateTime(timezone=True), nullable=False),
    # ``state`` is the global callback key → must be unique.
    UniqueConstraint("state", name="uq_mcp_oauth_states_state"),
    Index("idx_mcp_oauth_states_owner", "owner_id"),
)

# Spec 30 (D-30-6) — persona ↔ BYO-server assignment. Many-personas-to-one-server
# so the YAML stays credential-free (no raw URLs in the versioned persona). The
# toolbox resolves a persona's assignments to ``mcp:<server>:<tool>`` at load (T10).
persona_mcp_assignments = Table(
    "persona_mcp_assignments",
    metadata,
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    Column(
        "server_id",
        Text,
        ForeignKey("user_mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("persona_id", "server_id", name="pk_persona_mcp_assignments"),
    Index("idx_persona_mcp_assignments_server", "server_id"),
)

# Spec N6 (N6-D-7) — per-tenant MCP runtime instances. One row per (owner, server)
# image-runtime instance the per-tenant Fly runtime spawns (N6-D-1). Durable so the
# runtime's ``ensure``/reap is idempotent across API restarts and the not-connected
# signal (N6-D-6) can read state. **Never holds a secret** — the injected credential
# lives only in the Machine's env (N6-D-2); this row records where it runs + its state.
#
# Its RLS lives ENTIRELY in migration ``NNN_mcp_runtime_instances`` (mirroring 009/011/027
# — so ``001``'s downgrade never ALTERs a later table) and is therefore NOT in
# ``db.rls._POLICIES``. The Fly Machine NAME is DERIVED from (owner_id, server_id) at
# runtime — a pure function, so it is NOT stored (N6-D-7a ruling); reconciliation
# recomputes it and queries Fly. Only ``fly_machine_id`` (the Fly-assigned, non-derivable
# id) is persisted, for start/stop/destroy without a name→id lookup.
mcp_runtime_instances = Table(
    "mcp_runtime_instances",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column(
        "server_id",
        Text,
        ForeignKey("user_mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
    ),
    # The Fly-assigned Machine id (non-derivable) once created; NULL while a row is
    # reserved (pending) but the Machine is not yet created (the crash-window, N6-D-7a).
    Column("fly_machine_id", Text),
    # The Fly app the Machine lives in (operator config); recorded for reap targeting.
    Column("fly_app", Text),
    # The per-tenant streamable-HTTP /mcp URL the N4 client connects to (acceptance #4);
    # NULL until running.
    Column("endpoint_url", Text),
    # Lifecycle (drives the N6-D-6 signal). CHECK-guarded fail-fast enum.
    Column("state", Text, nullable=False, server_default=text("'pending'")),
    # The not_connected(reason) detail when state is not running (N6-D-6). NULL when running.
    Column("state_reason", Text),
    # The vetted image ref actually run (N6-D-4 audit + reap).
    Column("image", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Touched on each tool-resolve; the idle-reaper TTL reads this (N6-D-3).
    Column("last_used_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # THE idempotency key (N6-D-7a condition 1): one instance row per (tenant, server) so
    # a concurrent double-resolve / post-restart re-ensure can never make a second row.
    UniqueConstraint("owner_id", "server_id", name="uq_mcp_runtime_instances_owner_server"),
    CheckConstraint(
        "state IN ('pending', 'starting', 'running', 'stopped', 'failed')",
        name="mcp_runtime_instances_state_check",
    ),
    # RLS predicate + the per-tenant cap count (N6-D-3 assign-time guard).
    Index("idx_mcp_runtime_instances_owner", "owner_id"),
    # The reaper's hot query: WHERE state='running' AND last_used_at < deadline.
    Index("idx_mcp_runtime_instances_reap", "state", "last_used_at"),
)

# ---------------------------------------------------------------------------
# Spec S3 — per-persona speciality (skill) consent (S1-D-6 / S3-D-1).
#
# Append-only consent EVENTS: one row per grant/revoke, NEVER updated — the
# consent history survives (granted at hash H, revoked, re-granted at H' after the
# skill changed). Current consent = the latest row for
# (persona_id, skill_name, content_hash) with ``granted = true``; **absence →
# denied** (default-deny, S1-D-4). Consent binds to ``content_hash`` (S1-D-5),
# which covers the SKILL.md body and every section, so a synced change to either
# → new hash → no matching row → the runtime re-gates. Owner-scoped via the
# persona FK-chain.
#
# Its RLS lives ENTIRELY in migration ``026_skill_consents`` (mirroring 009/011 —
# so ``001``'s downgrade never ALTERs a later table) and is therefore NOT in
# ``db.rls._POLICIES``. It is a plain relational table (no vectors/FTS), so it is
# available in BOTH editions — consent gating matters single-user too (community
# simply runs it without RLS, like every other table there).
# ---------------------------------------------------------------------------
skill_consents = Table(
    "skill_consents",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    Column("skill_name", Text, nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("granted", Boolean, nullable=False),
    Column("granted_by", Text, nullable=False, server_default=text("'user'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # The hot query: the latest event for (persona, skill, current hash).
    Index("idx_skill_consents_lookup", "persona_id", "skill_name", "content_hash", "created_at"),
)

# ---------------------------------------------------------------------------
# Spec K0 — the user-scoped knowledge graph (direction 3).
#
# Three Postgres-only tables (pgvector ``Vector`` + ``tsvector``); user-scoped via
# direct ``owner_id`` (NOT the persona FK-chain — the graph is per *user*). Their
# RLS lives ENTIRELY in migration ``011_knowledge_graph`` (mirroring migration
# 009 — so ``001``'s downgrade never ALTERs a later table) and is therefore NOT
# in ``db.rls._POLICIES``. They are excluded from the community SQLite build
# (``db.community._CLOUD_ONLY_TABLES``) — vectors/FTS are cloud-only, like
# ``memory_chunks``. The persona-core transport (``persona.graph._schema``)
# defines its own view of these; a contract test asserts the two agree (D-K0-3).
# ---------------------------------------------------------------------------

graph_nodes = Table(
    "graph_nodes",
    metadata,
    Column("id", Text, primary_key=True),
    # The turbovec uint64 index key (D-K0-3): collision-free + monotonic.
    Column("surrogate", BigInteger, Identity(always=True), nullable=False, unique=True),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("node_kind", Text, nullable=False),
    Column("concept_name", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("metadata", JSONB, nullable=False),
    Column("wellbeing_category", Text),
    Column("embedding", Vector(EMBEDDING_DIM), nullable=False),
    Column("embedding_model", Text, nullable=False),
    Column("content_hash", Text, nullable=False),
    # The accumulation trail (D-K0-4): a JSONB array of NodeProvenance dumps.
    Column("provenance", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    # --- Spec K7 lifecycle columns (K7-D-6/-4/-X-migration) ----------------
    Column("salience", REAL, nullable=False, server_default=text("1.0")),
    Column("last_evidence_epoch", BigInteger, nullable=False, server_default=text("0")),
    # Soft merge reference (K7-D-4) — deliberately NO FK (K5's delete-a-canonical
    # must not cascade the cluster; integrity is code-validated).
    Column("merged_into", Text, nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column(
        "fts",
        TSVECTOR,
        Computed("to_tsvector('english', concept_name || ' ' || content)", persisted=True),
    ),
    # Lets graph_edges reference (id, owner_id) so an edge can never cross tenants.
    UniqueConstraint("id", "owner_id", name="uq_graph_nodes_id_owner"),
    Index("ix_graph_nodes_owner", "owner_id"),
    Index("ix_graph_nodes_updated_at", "owner_id", "updated_at"),
    Index(
        "ix_graph_nodes_embedding_hnsw",
        "embedding",
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
        postgresql_with={"m": 16, "ef_construction": 200},
    ),
    Index("ix_graph_nodes_fts", "fts", postgresql_using="gin"),
)

# Valid-time-windowed edges (Spec K7, K7-D-1). PK moved off ``id`` to a BIGINT
# ``edge_key`` surrogate so a closed fact and its re-asserted open successor coexist;
# partial UNIQUE (id) WHERE invalid_at IS NULL keeps one open edge per fact (the
# idempotent-upsert conflict target). Closed edges are never deleted (§0).
graph_edges = Table(
    "graph_edges",
    metadata,
    Column("edge_key", BigInteger, Identity(always=True), primary_key=True),
    Column("id", Text, nullable=False),
    Column("owner_id", Text, nullable=False),
    Column("src_node_id", Text, nullable=False),
    Column("dst_node_id", Text, nullable=False),
    Column("link_type", Text, nullable=False),
    Column("weight", REAL),
    Column("provenance", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("valid_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("invalid_at", DateTime(timezone=True), nullable=True),
    Column("invalidated_by", Text, nullable=True),
    Column("invalidated_at", DateTime(timezone=True), nullable=True),
    CheckConstraint(
        "link_type IN ('semantic', 'entity', 'temporal', 'causal')",
        name="graph_edges_link_type_check",
    ),
    CheckConstraint(
        "invalid_at IS NULL OR invalid_at > valid_at",
        name="graph_edges_window_check",
    ),
    # Composite FKs: both endpoints belong to the SAME owner (finding-1
    # defense-in-depth); ON DELETE CASCADE removes a node's edges with it.
    ForeignKeyConstraint(
        ["src_node_id", "owner_id"],
        ["graph_nodes.id", "graph_nodes.owner_id"],
        ondelete="CASCADE",
        name="fk_graph_edges_src_owner",
    ),
    ForeignKeyConstraint(
        ["dst_node_id", "owner_id"],
        ["graph_nodes.id", "graph_nodes.owner_id"],
        ondelete="CASCADE",
        name="fk_graph_edges_dst_owner",
    ),
    Index(
        "uq_graph_edges_open_id",
        "id",
        unique=True,
        postgresql_where=text("invalid_at IS NULL"),
    ),
    Index(
        "ix_graph_edges_src",
        "owner_id",
        "src_node_id",
        "link_type",
        postgresql_where=text("invalid_at IS NULL"),
    ),
    Index(
        "ix_graph_edges_dst",
        "owner_id",
        "dst_node_id",
        "link_type",
        postgresql_where=text("invalid_at IS NULL"),
    ),
)

graph_entities = Table(
    "graph_entities",
    metadata,
    Column("id", Text, primary_key=True),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("canonical_name", Text, nullable=False),
    Column("aliases", JSONB, nullable=False),
    Column("name_embedding", Vector(EMBEDDING_DIM), nullable=False),
    Column("provenance", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("id", "owner_id", name="uq_graph_entities_id_owner"),
    Index("ix_graph_entities_owner", "owner_id"),
    Index(
        "ix_graph_entities_name_hnsw",
        "name_embedding",
        postgresql_using="hnsw",
        postgresql_ops={"name_embedding": "vector_cosine_ops"},
        postgresql_with={"m": 16, "ef_construction": 200},
    ),
)

# node ↔ canonical-entity associations (Spec K0, T6b). Substrate for entity links
# (criterion 2); ENTITY traversal resolves through this table on-the-fly (no
# materialized node↔node entity edges). RLS via direct owner_id (migration 011).
graph_node_entities = Table(
    "graph_node_entities",
    metadata,
    Column("owner_id", Text, nullable=False),
    Column("node_id", Text, nullable=False),
    Column("entity_id", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    PrimaryKeyConstraint("node_id", "entity_id", name="pk_graph_node_entities"),
    ForeignKeyConstraint(
        ["node_id", "owner_id"],
        ["graph_nodes.id", "graph_nodes.owner_id"],
        ondelete="CASCADE",
        name="fk_gne_node_owner",
    ),
    ForeignKeyConstraint(
        ["entity_id", "owner_id"],
        ["graph_entities.id", "graph_entities.owner_id"],
        ondelete="CASCADE",
        name="fk_gne_entity_owner",
    ),
    Index("ix_gne_entity", "owner_id", "entity_id"),
    Index("ix_gne_node", "owner_id", "node_id"),
)

# Node-version history (Spec K7, K7-D-1). On a superseding evolve the node's PRIOR
# mutable state is preserved here, window-closed — the §0-honest fix for _evolve's
# in-place overwrite. Composite FK to (id, owner_id) ON DELETE CASCADE (a deleted
# node takes its history). RLS via direct owner_id (the K7 migration).
graph_node_versions = Table(
    "graph_node_versions",
    metadata,
    Column("version_key", BigInteger, Identity(always=True), primary_key=True),
    Column("owner_id", Text, nullable=False),
    Column("node_id", Text, nullable=False),
    Column("node_kind", Text, nullable=False),
    Column("concept_name", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("metadata", JSONB, nullable=False),
    Column("wellbeing_category", Text),
    Column("embedding", Vector(EMBEDDING_DIM), nullable=False),
    Column("embedding_model", Text, nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("provenance", JSONB, nullable=False),
    Column("valid_at", DateTime(timezone=True), nullable=False),
    Column("invalid_at", DateTime(timezone=True), nullable=False),
    Column("invalidated_by", Text, nullable=True),
    Column("invalidated_at", DateTime(timezone=True), nullable=True),
    ForeignKeyConstraint(
        ["node_id", "owner_id"],
        ["graph_nodes.id", "graph_nodes.owner_id"],
        ondelete="CASCADE",
        name="fk_gnv_node_owner",
    ),
    Index("ix_gnv_node", "owner_id", "node_id", "invalid_at"),
)

# Per-owner consolidation bookkeeping (Spec K7, K7-D-4/-6). current_epoch is the
# ORDINAL evidence clock (incremented once per run — never wall time). RLS via direct
# owner_id (the K7 migration). owner_id FK to users so a deleted user's marker goes.
graph_consolidation_markers = Table(
    "graph_consolidation_markers",
    metadata,
    Column(
        "owner_id",
        Text,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("current_epoch", BigInteger, nullable=False, server_default=text("0")),
    Column("watermark", DateTime(timezone=True), nullable=True),
    Column("last_run_at", DateTime(timezone=True), nullable=True),
)

# --- Connector framework (Spec C1, the connector_identity_linking migration) ---
# The identity-mapping security spine: a one-time link token binds a platform
# identity to a Persona user; thereafter every inbound resolves through a live
# active binding (D-C1-5). Both tables are owner-scoped + RLS like every tenant
# table (the connector process connects as the persona_app non-superuser role, so
# a missed scope fails CLOSED). Declared here (split-home) so a fresh-install 001
# create_all makes them; the migration adds them to a deployed DB. RLS-policy
# lifecycle is owned by the migration, NOT persona_api.db.rls._POLICIES (the
# 009/011/012 self-contained discipline).

# The one-time link handshake token. The PLAINTEXT token is the bearer capability
# handed to the user (and presented on the platform); only its sha256 hex is
# stored (``token_hash``) — a DB leak must not yield usable tokens (the BYO-Fernet
# at-rest posture). Redemption hashes the presented token and looks up by hash.
# Issued by the authenticated owner (RLS-scoped write); redeemed by an
# unauthenticated platform event (cross-tenant read by the unguessable hash via
# the dispatch engine, then owner-scoped — the A0-worker pre-auth pattern).
connector_link_tokens = Table(
    "connector_link_tokens",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("token_hash", Text, nullable=False),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # Opaque platform key (D-08-3) — never branched on.
    Column("platform", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("consumed_at", DateTime(timezone=True)),
    CheckConstraint(
        "status IN ('pending', 'consumed', 'expired')",
        name="connector_link_tokens_status_check",
    ),
    # The capability lookup key — the unguessable hash is unique (single-use is
    # enforced by the status transition pending→consumed, not by the constraint).
    UniqueConstraint("token_hash", name="uq_connector_link_tokens_token_hash"),
    Index("idx_connector_link_tokens_owner", "owner_id"),
)

# The platform-identity ↔ Persona-user binding (the security spine). Resolution
# reads this cross-tenant by (platform, platform_identity) via the dispatch engine
# (pre-auth — the inbound sender is not yet an authenticated owner), then scopes
# everything downstream to the resolved owner. The partial-active unique index
# enforces "one ACTIVE owner per platform identity" while keeping revoked rows for
# audit and allowing re-link after unlink (D-C1-5).
connector_identities = Table(
    "connector_identities",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("platform", Text, nullable=False),
    # Opaque string — allows a composite identity (e.g. Slack's (team_id, user_id)).
    Column("platform_identity", Text, nullable=False),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("linked_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("revoked_at", DateTime(timezone=True)),
    CheckConstraint(
        "status IN ('active', 'revoked')",
        name="connector_identities_status_check",
    ),
    # PARTIAL unique: one ACTIVE binding per platform identity. A full unique would
    # block re-link-after-unlink forever; this allows revoked rows to remain (audit)
    # while guaranteeing at most one active owner — the cross-user-breach guard.
    Index(
        "uq_connector_identities_active",
        "platform",
        "platform_identity",
        unique=True,
        postgresql_where=text("status = 'active'"),
        sqlite_where=text("status = 'active'"),
    ),
    Index("idx_connector_identities_owner", "owner_id"),
)

# --- Connector conversation state (Spec C1, the connector_conversation_state migration) ---
# The per-persona parallel-conversation model (§3, the agentic-future linchpin):
# each persona has at most one active conversation per user per channel; naming a
# persona foregrounds it and SUSPENDS (never ends) the previously-active one. Two
# additive owner-scoped tables; both under RLS. The state-machine LOGIC
# (foreground/suspend/resume/never-reset) is a later task — these are the records.

# The active-persona pointer: which persona is foregrounded for this (owner,
# platform, channel). One row per channel — the row a switch locks with
# ``SELECT … FOR UPDATE`` to serialise the flip (D-C1-2; the advisory lock is
# txn-scoped and cannot hold state, so the pointer is a durable row).
connector_channels = Table(
    "connector_channels",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # Opaque platform key (D-08-3) + the platform conversation key.
    Column("platform", Text, nullable=False),
    Column("channel_key", Text, nullable=False),
    # The foregrounded persona; NULL before any persona is named on this channel.
    Column("active_persona_id", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Tenant-consistent persona reference (matches the conversations table pattern).
    # NULL active_persona_id ⇒ MATCH SIMPLE skips the check (no active persona yet).
    # A plain SET NULL on this composite key would null owner_id too (NOT NULL), so on
    # Postgres 15+ migration 060 narrows it to SET NULL (active_persona_id); SQLite (legacy
    # community) has no column list, which is why the plain form stays declared here and
    # persona_service.delete_persona clears the pointer itself before the row goes.
    ForeignKeyConstraint(
        ["active_persona_id", "owner_id"],
        ["personas.id", "personas.owner_id"],
        ondelete="SET NULL",
        name="fk_connector_channels_active_persona",
    ),
    # One pointer row per (owner, platform, channel) — the FOR UPDATE flip target.
    UniqueConstraint(
        "owner_id", "platform", "channel_key", name="uq_connector_channels_owner_platform_channel"
    ),
    Index("idx_connector_channels_owner", "owner_id"),
)

# Per-persona parallel conversations: one row per (owner, platform, channel,
# persona), each pointing at a real ``conversations`` row. Multiple rows per
# channel = the parallel model (Astrid's conversation and Kai's both persist).
# ``status`` carries suspend/resume/ended; ``last_activity_at`` is the idle timer.
connector_conversations = Table(
    "connector_conversations",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("platform", Text, nullable=False),
    Column("channel_key", Text, nullable=False),
    Column("persona_id", Text, nullable=False),
    # Additive FK to the real conversation — NO column added to ``conversations``
    # (K2 reads that table; keep it untouched). Single-column FK (conversations has
    # no (id, owner_id) composite unique); owner scoping is via this table's RLS.
    Column(
        "conversation_id",
        Text,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("last_activity_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "status IN ('active', 'suspended', 'ended')",
        name="connector_conversations_status_check",
    ),
    ForeignKeyConstraint(
        ["persona_id", "owner_id"],
        ["personas.id", "personas.owner_id"],
        ondelete="CASCADE",
        name="fk_connector_conversations_persona",
    ),
    # The per-persona-parallel invariant: at most one conversation row per persona
    # per (owner, platform, channel).
    UniqueConstraint(
        "owner_id",
        "platform",
        "channel_key",
        "persona_id",
        name="uq_connector_conversations_owner_platform_channel_persona",
    ),
    # 1:1 routing-slot guard: a link row is the current slot for exactly one
    # conversation (resume reuses the same row; /new reassigns conversation_id on
    # the one slot — history stays in conversations/messages). UNIQUE so a T6
    # state-machine bug can never double-link two slots to one conversation.
    UniqueConstraint("conversation_id", name="uq_connector_conversations_conversation"),
    Index("idx_connector_conversations_owner", "owner_id"),
    # The idle-timeout sweep (Spec C1 T8): end live slots idle past the cutoff —
    # ``WHERE status IN ('active','suspended') AND last_activity_at < cutoff``.
    Index("idx_connector_conversations_idle", "status", "last_activity_at"),
)

# One row per email that was taken for an answer (R9-415), written before Postmark is told that
# it arrived. A second copy of a mail finds its row. ``message_key`` is the sha256 hex of the
# mail's Message-ID (a sender writes that line, so its length has no limit). While there is no
# answer the row holds where to write back; both columns are NULL once the mail is finished, so
# a row that is still open after a restart names a mail that was not answered. No server-side
# default: the connectors set every value.
connector_received_emails = Table(
    "connector_received_emails",
    metadata,
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("message_key", Text, primary_key=True),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("reply_to", Text),
    Column("subject", Text),
    Index("idx_connector_received_emails_received_at", "received_at"),
)


# Spec K2 (T8) — the per-interaction synthesis idempotency marker (D-K2-X-migration-
# placeholder). Channel-agnostic (web chat / agentic run / voice) so all three
# synthesis feeders share one high-water-mark surface. ``synthesised_up_to`` mirrors
# ``conversations.compacted_up_to``: synthesis processes only content past it, then
# advances it in the same owner-scoped txn — the second idempotency line behind A0's
# idempotency key (criterion 8). Created with its RLS ENTIRELY in its own migration
# (the 009/011/012 template); deliberately NOT in ``db/rls._POLICIES``.
synthesis_markers = Table(
    "synthesis_markers",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # 'conversation' | 'agentic_run' | 'voice' — the channel-agnostic discriminator.
    Column("interaction_kind", Text, nullable=False),
    # conversation_id | run_id | voice-session-id — the source interaction's id.
    Column("interaction_id", Text, nullable=False),
    # High-water-mark of synthesised progress (mirrors conversations.compacted_up_to).
    Column("synthesised_up_to", Integer, nullable=False, server_default=text("0")),
    Column("synthesised_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "interaction_kind IN ('conversation', 'agentic_run', 'voice')",
        name="synthesis_markers_kind_check",
    ),
    # One marker per (owner, kind, interaction) — the compare-and-set anchor.
    UniqueConstraint(
        "owner_id",
        "interaction_kind",
        "interaction_id",
        name="uq_synthesis_markers_owner_kind_interaction",
    ),
    Index("idx_synthesis_markers_owner", "owner_id"),
)


# R9-253: the durable per-interaction disclosure fact the initiative wellbeing gate reads. The
# gate once derived "this interaction carried a disclosure" from the tagged nodes that exist
# now, so forgetting the tagged node un-gated the untagged nodes learned beside it. A row is
# written whenever synthesis or a direct write sees a wellbeing disclosure, and it is never
# cleared by a node or conversation deletion (the nodes learned from a conversation outlive
# it). It holds ids and a time only, never the text or the category (D-ORCH-11-18-m). It goes
# with its persona (the persona erasure's row step cascades) or its account. Created with its
# RLS ENTIRELY in its own migration (065, the 015 template); deliberately NOT in
# ``db/rls._POLICIES``. Cloud and managed community only, like ``synthesis_markers``.
wellbeing_disclosures = Table(
    "wellbeing_disclosures",
    metadata,
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    # A conversation, run or task id: the gate is kind-agnostic, so the kind is not kept.
    Column("interaction_id", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # D-ORCH-11-18-u (migration 066): the user's "fine to bring this up" release. Every
    # recorded disclosure bumps ``disclosure_seq``; a release covers the disclosures recorded
    # so far (``released_seq``), so a later one holds the conversation back again. A counter,
    # not a clock, decides "later": the record and the release lock this same row.
    Column("disclosure_seq", BigInteger, nullable=False, server_default=text("1")),
    Column("released_seq", BigInteger, nullable=True),
    Column("released_at", DateTime(timezone=True), nullable=True),
    PrimaryKeyConstraint("owner_id", "interaction_id", name="pk_wellbeing_disclosures"),
    Index("idx_wellbeing_disclosures_persona", "persona_id"),
    CheckConstraint(
        "released_seq IS NULL OR released_seq <= disclosure_seq",
        name="ck_wellbeing_disclosures_release_seq",
    ),
    CheckConstraint(
        "(released_seq IS NULL) = (released_at IS NULL)",
        name="ck_wellbeing_disclosures_release_pair",
    ),
)


# D-OWNER-12-10-b ruling 8 (migration 072): every answer to the sensitive-data question, in
# order, never updated or deleted by the app (its RLS grants the owner SELECT and INSERT
# only). The ``users`` columns hold the latest answer; this shows what the user had agreed to
# at any time between two answers (GDPR Article 7(1): the controller can show the consent).
# Created with its RLS ENTIRELY in migration 072 (the 015 template), not in
# ``db/rls._POLICIES``. It goes with the account: ``owner_id`` cascades from ``users``.
sensitive_data_consent_history = Table(
    "sensitive_data_consent_history",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("choice", Text, nullable=False),
    Column("wording_version", Text, nullable=False),
    Column("answered_at", DateTime(timezone=True), nullable=False),
    Index("idx_sensitive_data_consent_history_owner", "owner_id", "answered_at"),
    CheckConstraint(
        "choice IN ('agreed', 'declined')",
        name="ck_sensitive_data_consent_history_choice",
    ),
)


# R9-311 (migration 068): a conversation whose memory was forgotten. Written in the
# transaction that deletes the conversation's row with ``forget_memory``; read by the memory
# owner guard, which refuses a memory row stamped with a forgotten conversation, so a write that
# was still in flight cannot bring the memory back after the forget. Ids and a time only. It
# goes with its persona (FK cascade at the persona erasure's row step) or its account.
forgotten_conversations = Table(
    "forgotten_conversations",
    metadata,
    Column("conversation_id", Text, primary_key=True),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    Column("forgotten_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("idx_forgotten_conversations_owner", "owner_id"),
    Index("idx_forgotten_conversations_persona", "persona_id"),
)


# Shared personas (migration 075). The owner of a persona lets named people use it through the
# Claude connector. Each member gets a copy, a ``personas`` row they own, so everything a person
# says stays under their own ``owner_id`` and every existing policy holds unchanged. The three
# tables say only who may use what: no memory, no count and no last use is kept, because the
# owner may see who joined and when, and nothing else. The app role can read its own rows and
# write none (the policies in 075); the platform role writes, after the checks in
# ``services.shared_persona_service``. Hosted only.
persona_shares = Table(
    "persona_shares",
    metadata,
    # The share id a page sees: the same for the owner and every member.
    Column("id", Text, primary_key=True),
    Column("persona_id", Text, nullable=False),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # How the people they invite see the owner.
    Column("owner_name", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("persona_id", name="uq_persona_shares_persona"),
    # No cascade on purpose: a shared persona cannot go before its copies are closed.
    ForeignKeyConstraint(
        ["persona_id", "owner_id"],
        ["personas.id", "personas.owner_id"],
        name="fk_persona_shares_persona_owner",
    ),
    Index("idx_persona_shares_owner", "owner_id"),
)

persona_share_members = Table(
    "persona_share_members",
    metadata,
    # What the owner names a member by; never the member's user id or copy id.
    Column("id", Text, primary_key=True),
    # No cascade here either: a share cannot go while a member still holds the definition.
    Column("share_id", Text, ForeignKey("persona_shares.id"), nullable=False),
    Column("member_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("copy_id", Text, nullable=False),
    # The name the member chose to show the owner when they joined.
    Column("member_name", Text, nullable=False),
    Column("joined_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # The invite they used, so accepting it again after a lost answer is not refused.
    Column("invite_hash", Text, nullable=False),
    ForeignKeyConstraint(
        ["copy_id", "member_id"],
        ["personas.id", "personas.owner_id"],
        name="fk_persona_share_members_copy_owner",
        ondelete="CASCADE",
    ),
    UniqueConstraint("share_id", "member_id", name="uq_persona_share_members_member"),
    UniqueConstraint("copy_id", name="uq_persona_share_members_copy"),
    Index("idx_persona_share_members_member", "member_id"),
    Index("idx_persona_share_members_invite", "invite_hash"),
)

persona_share_invites = Table(
    "persona_share_invites",
    metadata,
    Column("id", Text, primary_key=True),
    Column("share_id", Text, ForeignKey("persona_shares.id", ondelete="CASCADE"), nullable=False),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # SHA-256 of the token. The token itself is shown once and never stored.
    Column("token_hash", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("token_hash", name="uq_persona_share_invites_token"),
    Index("idx_persona_share_invites_share", "share_id"),
    Index("idx_persona_share_invites_owner", "owner_id"),
)


# Spec V9 (V9-D-5) — the durable call-record envelope (migration 021). A voice
# call's lifecycle metadata — persisted NOWHERE server-side before V9 (it lived
# only in the in-memory ``SessionStateMachine`` + client storage). The voice
# runtime is API-free, so it WRITES this via a core-owned ``_calls`` Table view
# (``persona.calls``) on its session RLS engine (the ``memory_chunks`` P2
# precedent); a contract test guards the view↔DDL drift. The Calls surface READS
# it (the call-record is the Calls-membership key — V9-D-3 — NOT ``origin``).
# RLS lives ENTIRELY in this table's own migration (the 009/011/012/015
# template); deliberately NOT in ``db/rls._POLICIES``.
calls = Table(
    "calls",
    metadata,
    Column("call_id", Text, primary_key=True),
    Column(
        "conversation_id",
        Text,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("persona_id", Text, nullable=False),
    # RLS anchor: every policy below scopes on owner_id (mirrors conversations).
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    # NULL while the call is live / on a crash with no clean end.
    Column("ended_at", DateTime(timezone=True)),
    # STORED, not derived (V9-D-5): a live/crashed call stays queryable and the
    # Calls list avoids a per-row ``ended_at - started_at`` compute. Set at close.
    # It measures the CONVERSATION, not the session object's lifetime (R9-202):
    # a room can outlive the call by hours, and ``ended_at - started_at`` is where
    # that lifetime stays readable.
    Column("duration_s", Integer),
    # NULL while live; set at close. Every value has a real producer in the voice
    # runner except 'switched', which stays reserved for a web-side persona switch
    # that does not exist yet: 'user_hangup' (the caller left the room),
    # 'exhausted' (the credit cutoff ended the call), 'shutdown' (the worker was
    # drained or redeployed), 'error' (a crash) and 'disconnect' (the room ended
    # with no departure seen). R9-203 added the middle three, after every call
    # that did not crash had been stored as a clean 'disconnect'.
    Column("end_reason", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "end_reason IS NULL OR end_reason IN "
        "('user_hangup', 'switched', 'exhausted', 'shutdown', 'error', 'disconnect')",
        name="calls_end_reason_check",
    ),
    Index("idx_calls_owner", "owner_id"),
    Index("idx_calls_conversation", "conversation_id"),
)


# The autonomous task model (Spec A2). A ``task`` is the durable entity above runs;
# it spans days through many bounded agentic legs, each executed as an A0 job. Both
# tables are owner-scoped + RLS like every tenant table (the leg handler sets the
# owner GUC at job-execution top — D-A0-X-rls-chokepoint — and operates RLS-as-owner;
# no ``job_dispatcher`` grant, matching synthesis_markers). Low-volume entity tables
# (one row per task; one append per leg) → default autovacuum, no queue reloptions.
tasks = Table(
    "tasks",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    # The frozen, A4-authored Contract (goal/scope/criteria/bounds). Written once at
    # create, never updated by any leg path — immutability is app-enforced (only A4's
    # amendment flow writes it; out of scope here). Stored whole as JSONB.
    Column("contract_json", _json(), nullable=False),
    # Spec W1 (D-W1-2): ``standing`` (confirmed, usually scheduled) or ``ad_hoc`` (a
    # one-off dispatch). Fixed at create; the default keeps every pre-W1 row standing.
    Column("kind", Text, nullable=False, server_default=text("'standing'")),
    Column("state", Text, nullable=False, server_default=text("'defined'")),
    Column("paused", Boolean, nullable=False, server_default=text("false")),
    # Set iff state='waiting' (the wait kind); enforced by tasks_wait_kind_iff_waiting.
    Column("wait_kind", Text),
    # The cost ledger (A2 accounts what A0 meters; A3 enforces against the SUM, A6 shows
    # per-kind). BigInteger: a multi-day task can accumulate past Integer's ceiling.
    Column("ledger_model_micros", BigInteger, nullable=False, server_default=text("0")),
    Column("ledger_sandbox_micros", BigInteger, nullable=False, server_default=text("0")),
    Column("ledger_external_micros", BigInteger, nullable=False, server_default=text("0")),
    # The latest committed checkpoint sequence — the CAS target (NULL before leg one).
    Column("head_checkpoint_seq", Integer),
    # Linkage points A4/A6 consume.
    Column("conversation_id", Text, ForeignKey("conversations.id", ondelete="SET NULL")),
    Column("run_ids", _json(), nullable=False, server_default=text("'[]'")),
    Column("workspace_id", Text),
    Column("schedule_id", Text, ForeignKey("schedules.id", ondelete="SET NULL")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("schema_version", Text, nullable=False, server_default=text("'1.0'")),
    CheckConstraint(
        "state IN ('defined','active','waiting','completed','failed','cancelled')",
        name="tasks_state_check",
    ),
    CheckConstraint("kind IN ('standing','ad_hoc')", name="tasks_kind_check"),
    CheckConstraint(
        "wait_kind IS NULL OR wait_kind IN ('until_time','on_user','on_event')",
        name="tasks_wait_kind_check",
    ),
    # Defence-in-depth: the T2 model_validator invariant (wait_kind set iff WAITING)
    # holds even for a direct SQL write (mirrors schedules' XOR check).
    CheckConstraint(
        "(wait_kind IS NOT NULL) = (state = 'waiting')",
        name="tasks_wait_kind_iff_waiting",
    ),
    CheckConstraint(
        "ledger_model_micros >= 0 AND ledger_sandbox_micros >= 0 AND ledger_external_micros >= 0",
        name="tasks_ledger_nonneg",
    ),
    CheckConstraint(
        "head_checkpoint_seq IS NULL OR head_checkpoint_seq >= 0",
        name="tasks_head_seq_nonneg",
    ),
    Index("idx_tasks_owner", "owner_id"),
    Index("idx_tasks_persona", "persona_id"),
    # Find runnable/resumable tasks (the worker + A6).
    Index("idx_tasks_active", "state", postgresql_where=text("state IN ('active','waiting')")),
    # Resolve a schedule fire → its task.
    Index("idx_tasks_schedule", "schedule_id", postgresql_where=text("schedule_id IS NOT NULL")),
)

# Append-only checkpoint sequence per task — the durable half of A2-R-4. The
# UNIQUE(task_id, checkpoint_seq) is the compare-and-set anchor: a re-delivered leg's
# duplicate (task_id, seq) INSERT no-ops via ON CONFLICT, while the tasks.head CAS
# (UPDATE ... WHERE head_checkpoint_seq IS NOT DISTINCT FROM :predecessor) advances
# exactly once. The composite UNIQUE (task_id leading) also serves the latest-checkpoint
# read (WHERE task_id=? ORDER BY checkpoint_seq DESC LIMIT 1) — no extra index.
task_checkpoints = Table(
    "task_checkpoints",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("task_id", Text, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("checkpoint_seq", Integer, nullable=False),
    # The frozen TaskCheckpoint (conclusions/decisions/lessons/plan/next_step/open
    # questions/pointers/cursor), read whole at reconstruction. The one sub-field query
    # is ``leg_id``, counted by ``CheckpointStore.count_legs`` for the leg cap (R9-220).
    Column("checkpoint_json", _json(), nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("schema_version", Text, nullable=False, server_default=text("'1.0'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("checkpoint_seq >= 0", name="task_checkpoints_seq_nonneg"),
    UniqueConstraint("task_id", "checkpoint_seq", name="uq_task_checkpoints_task_seq"),
    Index("idx_task_checkpoints_owner", "owner_id"),
)

# Spec A3 — the durable approval artifacts (T5). Owner-scoped + RLS like every tenant table:
# the gated leg records an exact proposal, the task parks waiting(on_user), the user's reply
# becomes a decision, and an approved proposal is replayed verbatim. Budget lifecycle is NOT a
# table here — it rides audit_log rows (action='budget.*'), and the cap lives on the contract
# (ContractBounds.total_budget_micros) + SUM of budget.extended rows (A3-D-X-migration).
approval_proposals = Table(
    "approval_proposals",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("task_id", Text, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    Column("tool_name", Text, nullable=False),
    # The EXACT recorded payload — replayed verbatim on approval, never re-derived by the model
    # (A3-D-X-approved-execution). The human-readable rendering is `description`.
    Column("arguments_json", _json(), nullable=False, server_default=text("'{}'")),
    # The tool's resolved ActionCategory set that triggered the gate (a JSON array of strings).
    Column("categories_json", _json(), nullable=False, server_default=text("'[]'")),
    Column("description", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    # created_at drives the expiry sweep (A3-D-2); updated_at is the status-change time.
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # The remind-once marker (A3-D-2, T9): the sweep CASes it NULL→now so a 24h reminder fires
    # exactly once; status stays 'pending' (the one-pending index is undisturbed).
    Column("reminded_at", DateTime(timezone=True), nullable=True),
    # Where the question was last asked (R9-406). A task without a conversation has its question
    # in a new one, and the answer is given there. NULL: not asked yet, or that chat is deleted.
    Column(
        "asked_in_conversation_id",
        Text,
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
    ),
    # The message that asked it last. A yes counts for the question it stands under, and two
    # questions can read the same, so that is told by this id and never by the text. No foreign
    # key: the id of a deleted message is nobody's newest message.
    Column("asked_in_message_id", Text, nullable=True),
    # When a chat app had taken that message, by our clock. NULL: not sent there, or not known.
    Column("asked_in_delivered_at", DateTime(timezone=True), nullable=True),
    # Counts the edits of the payload. A yes to one version never runs another.
    Column("payload_version", Integer, nullable=False, server_default=text("1")),
    CheckConstraint(
        "status IN ('pending','approved','denied','modified','expired','consumed')",
        name="approval_proposals_status_valid",
    ),
    # The STRUCTURAL one-pending-per-task guarantee (criterion 4): the DB makes "two open
    # proposals on one task" impossible. 'pending' is the sole open state — a material
    # re-confirm updates the row in place rather than opening a second proposal.
    Index(
        "uq_one_pending_proposal_per_task",
        "task_id",
        unique=True,
        postgresql_where=text("status = 'pending'"),
    ),
    Index("idx_approval_proposals_owner", "owner_id"),
    Index("idx_approval_proposals_created", "created_at"),
    # The composite-FK target for approval_decisions — pins a decision's denormalized owner_id
    # to its proposal's owner (a decision can never reference a proposal owned by someone else).
    UniqueConstraint("owner_id", "id", name="uq_approval_proposals_owner_id"),
)

# Append-only: a clarify-then-approve sequence keeps BOTH rows (the full audit trail,
# criterion 9). owner_id is denormalized from the proposal for the RLS predicate (it must
# always equal the proposal's owner — the WITH CHECK + the proposal's own scope keep them
# aligned). edited_arguments_json is set iff type='modify' (the T3 pydantic model is the gate;
# the column stays nullable, no DB CHECK).
approval_decisions = Table(
    "approval_decisions",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, nullable=False),
    Column("proposal_id", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column("verbatim_reply", Text, nullable=False),
    Column("channel", Text, nullable=False),
    Column("edited_arguments_json", _json(), nullable=True),
    Column("decided_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "type IN ('approve','deny','modify','clarify')", name="approval_decisions_type_valid"
    ),
    # The composite FK structurally pins owner_id to the proposal's owner (a cross-owner
    # decision is impossible, not merely RLS-checked) and CASCADE-deletes with the proposal.
    # owner_id's referential integrity to users is transitive via the proposal's own FK.
    ForeignKeyConstraint(
        ["owner_id", "proposal_id"],
        ["approval_proposals.owner_id", "approval_proposals.id"],
        ondelete="CASCADE",
        name="fk_approval_decisions_proposal_owner",
    ),
    Index("idx_approval_decisions_owner", "owner_id"),
    Index("idx_approval_decisions_proposal", "proposal_id"),
)

# Spec A3 — the kill switches (T11). Two independent pause sources at their natural levels, so
# clearing one (budget's task `paused` overlay, T10) can never resume a task another source
# holds (the reason-scoped runnable invariant): persona-suspend is owner-scoped + RLS;
# global-pause is a single operational (ownerless) flag the worker consults before claiming.
suspended_personas = Table(
    "suspended_personas",
    metadata,
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    Column("suspended_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Presence = suspended; the row is deleted on resume.
    PrimaryKeyConstraint("owner_id", "persona_id", name="pk_suspended_personas"),
)

# Spec A3 — the cadence cap counter (T12). Per-persona/per-day count of *chatter* C0 messages;
# the atomic conditional upsert never exceeds the cap. approval/failure/safety messages bypass
# the cap entirely (never counted here). Owner-scoped + RLS.
cadence_counters = Table(
    "cadence_counters",
    metadata,
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    Column("day", Date, nullable=False),
    Column("count", Integer, nullable=False, server_default=text("0")),
    PrimaryKeyConstraint("owner_id", "persona_id", "day", name="pk_cadence_counters"),
)

# Spec R9-179 item 3, the free-model daily request meter. OpenRouter caps free-model
# calls per UTC DAY ACCOUNT-WIDE (1,000 since credits were bought; 50 before), and that
# one ceiling is shared by every free-plan user's turn AND every background job that runs
# on a free chain. Nothing measured it, so exhaustion would first show up as free users'
# turns failing in the afternoon.
#
# One row per UTC day, incremented at the api's existing served-model attribution points.
# Deliberately OWNERLESS and NOT RLS-scoped: the cap is a property of OUR OpenRouter
# account, not of any tenant, and a per-tenant view of it would be meaningless (also in
# ``db.rls.RLS_EXEMPT_TABLES`` with that reason). Persisted rather than in-process so a
# restart mid-day continues the day's count instead of silently resetting the alarm.
free_model_daily_usage = Table(
    "free_model_daily_usage",
    metadata,
    Column("day", Date, primary_key=True),
    Column("request_count", Integer, nullable=False, server_default=text("0")),
)

# The platform-wide autonomy controls — operational, ownerless (the global "big red button":
# stop claiming autonomy jobs platform-wide). NOT RLS-scoped (it is an operator control, not
# tenant data); a single row keyed ``global_autonomy_paused`` the worker reads before claiming.
platform_controls = Table(
    "platform_controls",
    metadata,
    Column("key", Text, primary_key=True),
    Column("enabled", Boolean, nullable=False, server_default=text("false")),
    Column("actor", Text, nullable=True),  # who last toggled it (audit-on-the-row + the audit_log)
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# R9-347 (migration 073): which job types a live worker can run. The worker upserts one row
# per job type its registry carries at startup and refreshes ``last_seen_at`` from its poll
# loop (``persona.jobs.worker_presence``, in core so voice shares the statements). Voice asks
# whether ``delegated_turn`` was seen recently before it enqueues one, so a call with no worker
# behind it hears at once that the task could not be set up. Ownerless platform state with no
# user data (job type names and a time), so NOT RLS-scoped, nothing to erase, and cloud-only
# (``db.community._CLOUD_ONLY_TABLES``). ``last_seen_at`` is the database's ``now()``, never a
# host clock. ``persona_app`` (and ``persona_voice``, its member) reads it through the blanket
# grant ``release.py`` re-applies; the worker writes it on its dispatch engine.
worker_job_types = Table(
    "worker_job_types",
    metadata,
    Column("job_type", Text, primary_key=True),
    Column("last_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Spec A6 (A6-D-8, Ruling 1) — the per-owner autonomy pause. Presence-based, like
# ``suspended_personas``: a row means this owner's autonomy is paused; resume DELETEs it
# (the who/when history lives in ``audit_log`` via ``autonomy.owner_pause``/``owner_resume``).
# Owner-LEVEL (one PK row per owner) so it covers personas created WHILE paused — the
# completeness the fan-out alternative would leak. Owner-scoped + RLS. The
# ``is_owner_autonomy_paused`` predicate SELF-SCOPES its read (sets the owner GUC) so a
# background origination gate outside the owner's RLS context can never false-negative into
# leaking origination — the pause contract's teeth (A6-D-8).
owner_autonomy_pause = Table(
    "owner_autonomy_pause",
    metadata,
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    # Who paused (e.g. 'user_via_ui'); audit-on-the-row + the audit_log event.
    Column("actor", Text, nullable=False),
    Column("paused_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Spec A6 (A6-D-10) — the deferred-digest sink. Captures the over-cap PROGRESS chatter that
# ``CadenceGate`` routes to ``DIGEST`` (which, pre-A6, DROPPED silently — nothing implemented
# the ``DigestSink`` seam). A SECONDARY input to the morning-review builder (the main sections
# compose from approvals/stuck/completions/held-initiatives/upcoming regardless). The build
# marks-delivered ATOMICALLY (``UPDATE ... SET delivered_at=now() WHERE delivered_at IS NULL
# RETURNING``) — no read-then-mark window, no double-deliver, no silent drop. Owner-scoped + RLS.
deferred_digest = Table(
    "deferred_digest",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    Column("content", Text, nullable=False),
    # The cadence/``MessagePriority`` class that deferred it (e.g. 'progress'); app-gated TEXT.
    Column("deferred_reason", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # NULL = undelivered (the hot read); set atomically when the morning build consumes it.
    Column("delivered_at", DateTime(timezone=True)),
    # The only hot query: undelivered rows for an owner (the morning build). Partial index.
    Index(
        "ix_deferred_digest_owner_undelivered",
        "owner_id",
        postgresql_where=text("delivered_at IS NULL"),
        sqlite_where=text("delivered_at IS NULL"),
    ),
)

# Spec P6 (P6-D-11) — the durable, cross-device notification feed.
#
# Backs the bell's server-authored entries (run-terminal, persona-ready) so a
# notification survives reload + syncs across devices — the promotion of Spec
# 35's ``localStorage``-capped-30 client feed. Owner-scoped + RLS like every
# tenant table (the ``persona_app`` non-superuser role is subject to it).
#
# Copy is stored locale-neutral (P6-D-5): ``message_key`` + ``params`` JSONB, the
# web localises at render via next-intl — no server-side i18n. ``kind`` + ``ref_id``
# drive the deep-link (``run_terminal`` → ``/runs/{ref_id}``; ``persona_ready`` →
# ``/personas/{ref_id}``) and, with ``owner_id``, form the idempotency key that
# makes a server-authored write once-only across the run's persist-final /
# persist-error / restart-sweep paths (P6-D-11/D-P6-12).
notifications = Table(
    "notifications",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("kind", Text, nullable=False),
    # The deep-link target's id (a run_id or persona_id). Also the idempotency
    # discriminator with (owner_id, kind); nullable for future ref-less kinds.
    Column("ref_id", Text, nullable=True),
    Column("level", Text, nullable=False),
    Column("message_key", Text, nullable=False),
    Column("params", _json(), nullable=False, server_default=text("'{}'")),
    Column("read", Boolean, nullable=False, server_default=text("false")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        # 'schedule_executor_missing' = the A10-D-7 deleted-executor bell (migration 037).
        # 'schedule_fired' = the opt-in coalesced fire bell (migration 039).
        # 'event_trigger_dropped' = the A7-D-8 storm-drop bell (A7's migration, merged 042).
        # 'schedule_deleted_task_paused' = the R9-037 task-bridge bell (migration 049) —
        # a schedule-backed task's schedule was user-deleted; the task was paused.
        # 'auto_topup' = the Spec M5 B2 bell (migration 053): an auto-top-up that needs
        # the cardholder (3DS, or no saved card) and cannot complete without them. Also
        # "reminders and tasks are paused, you are out of credits" (R9-420): both are about
        # credits and open the billing page; ``message_key`` says which one it is.
        # 'background_limit' = the month's limit for background work (migration 076, R9-094):
        # the warning before it and the note when the work pauses.
        "kind IN ('run_terminal', 'persona_ready', 'schedule_executor_missing', "
        "'schedule_fired', 'event_trigger_dropped', 'schedule_deleted_task_paused', "
        "'auto_topup', 'background_limit')",
        name="notifications_kind_check",
    ),
    CheckConstraint(
        "level IN ('success', 'error', 'info', 'warning')",
        name="notifications_level_check",
    ),
    # Idempotency (P6-D-11): one row per (owner, kind, ref) — a retry / restart-
    # sweep re-run of a server-authored write is a no-op via ON CONFLICT.
    UniqueConstraint("owner_id", "kind", "ref_id", name="uq_notifications_owner_kind_ref"),
    # The feed query: newest-first for the current owner (RLS scopes the owner).
    Index("idx_notifications_owner_created", "owner_id", text("created_at DESC")),
)


# Spec A5 (A5-D-X-migration) — the initiative restraint stores. Two RLS-owner-scoped
# tables: ``initiative_declines`` (dismissal is durable user communication — a live
# decline suppresses its opportunity for ALL personas until an EXPLICIT user revival,
# never a timer) and ``initiative_notices`` (the user-level opportunity ledger: the
# duplicate-suppression arbiter, the cadence-cap counting substrate, the batch-hold
# buffer, and the disposition audit A6 later renders). Dispositions/dial values are
# app-gated TEXT (the avatar_source lesson — no SQL ENUM; community SQLite stays
# byte-identical). Both uniques are PARTIAL (live-rows-only): an absolute unique
# would make a legitimately revived topic permanently un-noticeable — the partial
# form keeps one-LIVE-per-opportunity while revival re-opens the slot with history
# intact (T3 gate ruling 1). RLS policies live entirely in the ``0NN_initiative``
# migration (post-001 split-home template, like day_spend/inflight_ops).
initiative_declines = Table(
    "initiative_declines",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # The persona the decline was said TO (audit/A6 context only). Nullable — the
    # SUPPRESSION is user-level regardless (A5-D-4: one decline binds all personas).
    Column("persona_id", Text),
    # ``{trigger}:{kind}/{ref}`` — the user-level opportunity identity (A5-D-4).
    Column("opportunity_key", Text, nullable=False),
    Column("trigger", Text, nullable=False),
    # 'declined_reply' | 'stop_verb' | 'ignored_expiry' (app-gated TEXT).
    Column("source", Text, nullable=False),
    Column("declined_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # Explicit-revival-only (never a timer): NULL = suppression LIVE; set = revived.
    # Revival is an UPDATE, never a DELETE — the audit-honest un-suppression.
    Column("revived_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("idx_initiative_declines_owner", "owner_id"),
    # ONE LIVE decline per (owner, opportunity) — partial unique (see block comment).
    Index(
        "uq_initiative_declines_live",
        "owner_id",
        "opportunity_key",
        unique=True,
        postgresql_where=text("revived_at IS NULL"),
        sqlite_where=text("revived_at IS NULL"),
    ),
)

initiative_notices = Table(
    "initiative_notices",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # The ARBITRATED voicing persona (A5-D-6) — may differ from the scanning persona.
    Column("persona_id", Text, nullable=False),
    Column("opportunity_key", Text, nullable=False),
    Column("trigger", Text, nullable=False),
    # 'scan' | 'event' — the A7 seam rides through to the ledger.
    Column("source", Text, nullable=False),
    # 'held' | 'delivered' | 'suppressed_stale' (app-gated TEXT). Duplicates never
    # insert (the partial unique arbitrates); decline-suppressed candidates never
    # insert (the decline check precedes the claim) — both leave audit_log rows.
    Column("disposition", Text, nullable=False),
    # The envelope route at delivery: 'act' | 'propose'; NULL while held.
    Column("envelope_action", Text),
    # The frozen InitiativeCandidate snapshot — the audit record and the
    # re-grounding source when a held notice flushes (T7 re-resolves citations).
    Column("candidate", _json(), nullable=False),
    # Hold bookkeeping: when the hold releases (quiet-edge instant / next flush).
    Column("held_until", DateTime(timezone=True)),
    Column("delivered_at", DateTime(timezone=True)),
    # NULL = this row OWNS its opportunity slot; set = superseded (user revival
    # re-opened the topic, so a future notice may claim the slot; history stays). An
    # expired row keeps NULL until a later claim takes the slot over (R9-267).
    Column("superseded_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("idx_initiative_notices_owner", "owner_id"),
    # The cadence-caps windows (A5-D-3, counted at delivery): owner + delivered_at
    # range scan; persona filtering rides it (row counts are ≤2/user/day by design).
    Index("idx_initiative_notices_delivered", "owner_id", "delivered_at"),
    # THE race-arbitration invariant (A5-D-6): one LIVE notice per (owner,
    # opportunity); the arbitration loser's insert conflicts and no-ops.
    Index(
        "uq_initiative_notices_live",
        "owner_id",
        "opportunity_key",
        unique=True,
        postgresql_where=text("superseded_at IS NULL"),
        sqlite_where=text("superseded_at IS NULL"),
    ),
)

# The A7 event-trigger registry (Spec A7, A7-D-5): the per-owner RLS-scoped rules the dispatcher
# matches at each event birth point (owner+kind+enabled indexed lookup, no model call). RLS
# ENABLE + FORCE + user_isolation are created ENTIRELY in migration 039 (the 038 split-home
# template). One trigger = {owner, persona, optional task (door a), kind, filter, action, enabled}
# plus the cooldown state the storm claim advances atomically (A7-D-4). ``platform`` is
# denormalised from ``filter`` (the single source of truth) purely so unlink hygiene (criterion 7)
# is an indexed scoped UPDATE, not a JSON dig — the store's ONE write path keeps them in sync.
event_triggers = Table(
    "event_triggers",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # The voicing persona. CASCADE: deleting a persona removes its triggers (no orphan reaction).
    Column("persona_id", Text, ForeignKey("personas.id", ondelete="CASCADE"), nullable=False),
    # Door-a only (FireTaskLeg): the confirmed contract task whose leg fires. NULL for door-b
    # (EnqueueInitiativeCandidate). CASCADE: deleting the task removes its fire-trigger.
    Column("task_id", Text, ForeignKey("tasks.id", ondelete="CASCADE")),
    # The EventKind value (app-gated TEXT, the enum-as-text house style).
    Column("event_kind", Text, nullable=False),
    # Denormalised from ``filter`` for message/link kinds (NULL for lifecycle) — the unlink-hygiene
    # scope column (criterion 7). Source of truth is ``filter``; the store sets both together.
    Column("platform", Text),
    Column("filter", _json(), nullable=False),
    Column("action", _json(), nullable=False),
    # Lifecycle: pause/resume/disable. FALSE ⇒ never matches (the match lookup filters on it).
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    # 'user_paused' | 'unlinked' | NULL while enabled (audit + the no-silent-re-enable guarantee).
    Column("disabled_reason", Text),
    # Cooldown/coalescing state (A7-D-4): the last fire instant + the burst count coalesced since.
    Column("last_fired_at", DateTime(timezone=True)),
    Column("pending_coalesced_count", Integer, nullable=False, server_default=text("0")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # THE match lookup (dispatcher hot path, A7-D-5): owner + kind + enabled, indexed.
    Index("idx_event_triggers_owner_kind_enabled", "owner_id", "event_kind", "enabled"),
    # The unlink-hygiene scan (criterion 7): disable an owner's triggers on a platform.
    Index("idx_event_triggers_owner_platform", "owner_id", "platform"),
)

# R9-037: the durable user-intent record. A user DELETE or EDIT of a schedule writes one
# row here; every autonomous schedule-ORIGINATION seam (today: the A5 per-persona scan-
# schedule ensure, called by both the ``InitiativeProvisioner`` sweep and the initiative
# dial chat-verb) must consult it before creating — a recent match refuses the silent
# re-creation. Mirrors ``initiative_declines`` (migration 038): RLS ENABLE + FORCE +
# user_isolation created ENTIRELY in migration 048 (the split-home template).
#
# Two independent match legs (Matching v1 — exact-ish, cheap, deterministic; semantic
# similarity is explicitly OUT of v1):
#   * ``schedule_id`` — exact identity, for seams with a deterministic id (e.g.
#     ``initsched:{persona_id}`` — the SAME id is re-derived every ensure attempt);
#   * ``target_job_type`` + ``title_key`` — normalized-content identity, for seams whose
#     ids are freshly minted per attempt (an idempotency key alone would dodge an
#     id-only check — the design's explicit "idempotency keys alone are insufficient").
# ``persona_id``/``reason`` are additive context for audit display and future seams; they
# are never part of the match predicate.
schedule_tombstones = Table(
    "schedule_tombstones",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("owner_id", Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("schedule_id", Text, nullable=False),
    Column("persona_id", Text),
    Column("target_job_type", Text, nullable=False),
    # A normalized (lowercased, whitespace-collapsed) content identity, derived from the
    # schedule's user-facing subject when one exists (NULL for subject-less system
    # schedules, e.g. the initiative scan — those match by ``schedule_id`` alone).
    Column("title_key", Text),
    Column("action", Text, nullable=False),
    Column("reason", _json(), nullable=False, server_default=text("'{}'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("action IN ('deleted', 'edited')", name="schedule_tombstones_action_check"),
    # The exact-id match leg (the ``ensure_initiative_schedule`` gate's hot path).
    Index("idx_schedule_tombstones_owner_schedule", "owner_id", "schedule_id", "created_at"),
    # The normalized-content match leg (seams with freshly-derived ids).
    Index(
        "idx_schedule_tombstones_owner_title",
        "owner_id",
        "target_job_type",
        "title_key",
        "created_at",
    ),
)

# R9-284: the erasure ledger. One row per subject (a persona or an account) being erased,
# written before anything is removed: the ids a later step will need once their rows are gone,
# each step's counts, and how it ended. Deliberately NO foreign key to users or personas, because
# the row has to outlive the deletion it records. ``persona_app`` holds blanket DML on every
# table, so RLS is what limits it: a SELECT-only policy on its own rows, so a request can read
# an erasure and cannot rewrite the record of one (ENABLE + FORCE + the policy live entirely in
# migration 061, the 048 split-home template). The erase job writes on the BYPASSRLS platform
# engine. Ids, step names and counts only, never content: the door that
# writes it refuses anything else (persona_api.services.erasure_ledger).
erasures = Table(
    "erasures",
    metadata,
    Column("id", Text, primary_key=True),
    Column("owner_id", Text, nullable=False),
    Column("subject_kind", Text, nullable=False),
    Column("subject_id", Text, nullable=False),
    Column("state", Text, nullable=False, server_default=text("'pending'")),
    # {name: [ids]}: read while the rows exist, for the steps that run after they are gone.
    Column("captured", _json(), nullable=False, server_default=text("'{}'")),
    # {step: {name: count}}: rows really removed, added across runs of a step, so a resumed
    # erasure that finds them already gone adds 0 instead of erasing the first run's count.
    Column("counts", _json(), nullable=False, server_default=text("'{}'")),
    # A short code when the erasure failed, never an exception message (those carry paths).
    Column("error_code", Text),
    Column("requested_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("completed_at", DateTime(timezone=True)),
    CheckConstraint("subject_kind IN ('persona', 'account')", name="erasures_subject_kind_check"),
    CheckConstraint(
        "state IN ('pending', 'running', 'failed', 'complete')", name="erasures_state_check"
    ),
    # One OPEN erasure per subject: a repeated request is the same erasure, and that row holds
    # what was captured first. Partial, because a finished erasure must not stop a second one:
    # the community owner is always ``local-owner``, and a hosted identity can be provisioned
    # again, so the same subject can have more to erase later.
    Index(
        "uq_erasures_open_subject",
        "subject_kind",
        "subject_id",
        unique=True,
        postgresql_where=text("state <> 'complete'"),
        sqlite_where=text("state <> 'complete'"),
    ),
    Index("idx_erasures_owner", "owner_id"),
    # Every erasure of a subject, finished or not: the per-request account fence (R9-284 T9)
    # asks whether an id was ever erased, so it must find complete rows too.
    Index("idx_erasures_subject", "subject_kind", "subject_id"),
    # The sweep's read: what never finished. Partial, so finished history costs it nothing.
    Index(
        "idx_erasures_unfinished",
        "state",
        postgresql_where=text("state <> 'complete'"),
        sqlite_where=text("state <> 'complete'"),
    ),
)


# Paid billing records of an erased account, kept for the legal retention period
# (D-R9-284-account-erase). The user's own rows go with the account; this copy carries the
# erasure id instead of the user id, and no foreign key, so it outlives the ``users`` row.
# Platform only: RLS is forced with no policy, so ``persona_app`` reads and writes nothing.
retained_billing_records = Table(
    "retained_billing_records",
    metadata,
    Column("id", Text, primary_key=True, default=_new_id, server_default=_uuid_pk),
    Column("erasure_id", Text, nullable=False),
    # Which live table the row was copied from, and its id there (a resumed copy adds nothing).
    Column("source_table", Text, nullable=False),
    Column("source_id", Text, nullable=False),
    Column("reason", Text),
    Column("credits", Integer),
    Column("billing_key", Text),
    Column("cost_cents", Float),
    Column("stripe_customer_id", Text),
    Column("stripe_subscription_id", Text),
    Column("occurred_at", DateTime(timezone=True)),
    Column("retained_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("retain_until", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "source_table IN ('credit_transactions', 'payg_grants', 'purchase_withdrawals', "
        "'subscription')",
        name="retained_billing_records_source_check",
    ),
    Index(
        "uq_retained_billing_source",
        "erasure_id",
        "source_table",
        "source_id",
        unique=True,
    ),
    Index("idx_retained_billing_until", "retain_until"),
)
