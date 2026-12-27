"""Configuration for persona-api, loaded from environment variables (spec 08, T01).

Twelve-Factor (ENGINEERING_STANDARDS.md §4): every runtime knob is an env var; no
YAML config files, no Hydra. Values are read once at process start via Pydantic
Settings and injected downstream — code accepts an :class:`APIConfig` instance
rather than reading ``os.environ`` directly.

The ``PERSONA_API_`` prefix keeps the API's own knobs distinct from
``persona-core``'s ``PERSONA_`` config (the API constructs a ``PersonaCoreConfig``
separately for the toolbox). ``DATABASE_URL`` / ``APP_DATABASE_URL`` are read
without the prefix to match the spec-07 conventions the migration + Docker harness
already use.
"""

from __future__ import annotations

import sys
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from persona.tasks import (
    DEFAULT_CHECKPOINT_TOKEN_BUDGET,
    DEFAULT_LEG_MAX_STEPS,
    DEFAULT_LEG_WALL_CLOCK_SECONDS,
)
from persona_runtime.legs.acceptance import DEFAULT_ASSESS_TIMEOUT_S
from persona_runtime.legs.semantic_distiller import DEFAULT_DISTILL_TIMEOUT_S
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from persona_api.db.connection_bounds import (
    DEFAULT_CONNECT_TIMEOUT_S,
    DEFAULT_KEEPALIVES_COUNT,
    DEFAULT_KEEPALIVES_IDLE_S,
    DEFAULT_KEEPALIVES_INTERVAL_S,
    DEFAULT_POOL_TIMEOUT_S,
    DEFAULT_STATEMENT_TIMEOUT_MS,
    DbConnectionBounds,
)

if TYPE_CHECKING:
    from persona.skills.sources.github import GithubRepoSpec

__all__ = [
    "DEFAULT_CHAT_TURN_SHUTDOWN_TIMEOUT_S",
    "DEFAULT_RUN_SHUTDOWN_TIMEOUT_S",
    "DEFAULT_SHUTDOWN_BUDGET_S",
    "DEFAULT_WORKER_DRAIN_SECONDS",
    "APIConfig",
    "Edition",
]

# R9-313: shutdown fits inside the api container's 30 s stop grace (the server kit's
# docker-compose.yml; Fly's kill_timeout was 30 s too). Uvicorn takes up to 5 s
# (--timeout-graceful-shutdown), then the whole lifespan teardown gets one 20 s budget, which
# leaves 5 s for the process to exit. persona_api.background.shutdown has the reasoning.
#: The lifespan teardown's one budget.
DEFAULT_SHUTDOWN_BUDGET_S = 20.0
#: How long the worker lets in-flight jobs finish before cancelling them (lease reclaim).
DEFAULT_WORKER_DRAIN_SECONDS = 12.0
#: How long shutdown waits for cancelled chat turns before giving up on them.
DEFAULT_CHAT_TURN_SHUTDOWN_TIMEOUT_S = 10.0
#: How long shutdown waits for cancelled agentic runs before giving up on them.
DEFAULT_RUN_SHUTDOWN_TIMEOUT_S = 10.0


class Edition(StrEnum):
    """The open-core edition this process runs as (Spec 33, D-33-1).

    A single ``PERSONA_EDITION`` switch drives every commercial seam
    (``OwnerResolver``, ``CreditsPolicy``, the persistence backend). ``community``
    (the default) is the zero-infra, single-local-owner, no-auth/no-credits
    self-host; ``cloud`` is the owner's commercial hosting — Clerk auth,
    multi-tenant RLS over Postgres, metered credits — reproducing today's
    behavior exactly.
    """

    community = "community"
    cloud = "cloud"


class APIConfig(BaseSettings):
    """Environment-driven configuration for the hosted API.

    Attributes:
        database_url: The superuser/owner DSN used to run migrations and
            (in dev/tests) the store engine. Sync psycopg3 dialect. Read from
            ``DATABASE_URL`` (no prefix — matches spec 07).
        app_database_url: The non-superuser ``persona_app`` DSN the request path
            connects with so RLS is enforced (superusers bypass it). Falls back
            to ``database_url`` when unset (single-role dev). Read from
            ``APP_DATABASE_URL``.
        jwt_secret: Symmetric signing key for HS256 token verification (the
            v0.1/test path; D-08-4). Never logged. Empty disables HS256 verify.
        jwt_public_key: PEM public key for RS256 verification (the real
            Clerk/Supabase JWKS path; D-08-4). Never logged.
        jwt_algorithms: Allowed JWT algorithms (comma-separated).
        jwt_audience: Expected ``aud`` claim; empty skips the audience check.
        embedder_model: Sentence-transformers model for persona memory
            embedding (architecture §9.6; D-08-8). bge-small-en-v1.5 → 384-dim.
        db_pool_size: Connection-pool size for the request engine. >1 so a slow
            sync store call doesn't serialise concurrent CRUD (research §5).
        rate_limit_default: Default per-user-per-endpoint-per-minute limit (§6).
        rate_limit_messages / rate_limit_runs / rate_limit_author: Per-endpoint
            overrides (§6 table).
        authoring_credit_floor: Minimum credit charge for an authoring call — the
            FLOOR of the M3 real-cost charge ``max(floor, ceil(MARKUP × real_cost))``
            (D-M3-9; replaces the pre-M3 flat 1000). Infra rides this floor
            (D-M3-4 amendment).
    """

    model_config = SettingsConfigDict(
        env_prefix="PERSONA_API_", extra="ignore", populate_by_name=True
    )

    # Open-core edition (Spec 33, D-33-1). Default `community` — the safe,
    # zero-infra self-host. Read from ``PERSONA_EDITION`` (no prefix, so web/api/
    # voice all read the SAME var). `cloud` is the explicit commercial opt-in.
    edition: Edition = Field(default=Edition.community, validation_alias="PERSONA_EDITION")

    # Within-runtime origination (Spec C0, T7, criterion 7). When enabled, a
    # completed agentic run originates its conclusion as a first-class, delivered
    # message (persisted to the conversation + episodic, pushed inline on the run's
    # open stream). Default OFF: the capability is built + proven, but auto-firing
    # on every run is opt-in (it starts a conversation per run — D-C0-3 — a product
    # choice). Read from ``PERSONA_API_WITHIN_RUNTIME_ORIGINATION``.
    within_runtime_origination: bool = Field(default=False)

    # Safety guard (Spec 33, D-33-4 / D-33-X-public-bind-detection): community is
    # no-auth single-user-local by intent. When auth is disabled (community) the
    # API refuses to start on a non-loopback bind unless this is set — a
    # fail-safe against an accidentally-exposed open, unauthenticated instance.
    allow_public_noauth: bool = Field(default=False, validation_alias="PERSONA_ALLOW_PUBLIC_NOAUTH")

    # Spec N1 (D-N1-7): a cloud (multi-tenant) Docker MCP Gateway is connect-only to an
    # operator-run gateway SHARED across tenants, so it must be operator-vetted. Like the
    # public-noauth guard, cloud refuses to start with a gateway URL set unless the
    # operator explicitly acknowledges the vetted-shared posture here. Ignored in
    # community (the user runs their own gateway — the local "setup once" win).
    allow_cloud_gateway: bool = Field(default=False, validation_alias="PERSONA_ALLOW_CLOUD_GATEWAY")

    # Spec N6 (N6-D-5): the per-tenant MCP runtime runs a user's chosen image-MCP server
    # per tenant (a Fly Machine) with their secret injected — third-party code executed
    # per-tenant. Cloud must NOT do that silently: like the cloud-gateway guard, cloud
    # refuses to start with the per-tenant runtime configured (a Fly app set) unless the
    # operator explicitly acknowledges the vetted, per-active-tenant-cost posture here.
    # Ignored in community (which keeps N1's local gateway — no per-tenant Fly runtime).
    allow_per_tenant_mcp: bool = Field(
        default=False, validation_alias="PERSONA_ALLOW_PER_TENANT_MCP"
    )

    # Spec C6 (C6-D-0): the base URL of the separate connector service (C1-D-1) that the
    # web front-door proxies link-initiation to (``POST /v1/me/connectors/{platform}/link``
    # → ``{url}/v1/connectors/{platform}/link``, forwarding the caller's bearer). Empty ⇒
    # the front-door fails soft with a 503 "connector_unavailable" (never a dead spinner),
    # so a deploy without connectors configured degrades honestly. No trailing slash.
    connector_service_url: str = Field(default="", validation_alias="PERSONA_CONNECTOR_SERVICE_URL")

    # The bind host the server listens on. Read by the safety guard (D-33-4) to
    # detect a non-loopback (public) bind under community/no-auth. Loopback by
    # default; a community deploy that sets a public host must also set
    # ``PERSONA_ALLOW_PUBLIC_NOAUTH=1`` or the API refuses to start.
    host: str = "127.0.0.1"

    # The community single-owner identity (D-33-3). All app-table rows belong to
    # this constant owner; seeded as a `users` row at startup (D-33-X-owner-seed).
    community_owner_id: str = "local-owner"
    community_owner_email: str = "local@localhost"

    # Community relational store path (D-33-7): a single SQLite file, zero-setup.
    # Read from ``PERSONA_API_COMMUNITY_DB_PATH``; defaults under the cwd.
    community_db_path: Path = Field(default_factory=lambda: Path.cwd() / ".persona_community.db")

    # Community typed-memory store dir (D-33-X-memory-chroma-community): the
    # file-based Chroma persist path. Read from ``PERSONA_API_COMMUNITY_MEMORY_PATH``.
    community_memory_path: Path = Field(default_factory=lambda: Path.cwd() / ".persona_chroma")

    # Spec K10 (D-K10-1/-5): how the community edition sources its store.
    #   ``legacy-sqlite`` — today's zero-infra SQLite + Chroma (DEPRECATED, D-K10-5;
    #     retained one release as the auto-import source + rollback target).
    #   ``external``      — use ``DATABASE_URL`` (a self-host power-user's Postgres).
    #   ``embedded``      — the bundled invisible Postgres 16 + pgvector.
    #   ``auto``          — detect a legacy SQLite store → auto-import it first
    #                       (T6/D-K10-4), then boot managed; absent → fresh embedded
    #                       (external ``DATABASE_URL`` when set, else the bundled PG).
    # The managed path (auto-import + full worker parity) is complete and validated
    # (T1–T8). The final one-line flip of this default from ``legacy-sqlite`` to
    # ``auto`` is GUARDED (D-K10-4/-5): it must NOT reach the owner's deployment until
    # the two real-data operator passes — a fresh managed install AND an
    # existing-install upgrade-with-import — are verified. Until then the default
    # stays ``legacy-sqlite`` so existing installs are byte-unchanged and no unit/CI
    # boot silently provisions Postgres; ``auto``/``embedded``/``external`` are opt-in.
    # Read from ``PERSONA_COMMUNITY_DB_MODE`` (no prefix — mirrors ``PERSONA_EDITION``).
    community_db_mode: str = Field(
        default="legacy-sqlite", validation_alias="PERSONA_COMMUNITY_DB_MODE"
    )

    # Spec K10 (D-K10-10): the base dir for the embedded managed-Postgres datadir.
    # The versioned datadir is ``<dir>/pg16`` — short so the unix-socket path stays
    # under the AF_UNIX cap. Read from ``PERSONA_API_COMMUNITY_MANAGED_DB_DIR``.
    community_managed_db_dir: Path = Field(default_factory=lambda: Path.home() / ".persona")

    # DB DSNs — read WITHOUT the prefix (spec-07 convention: DATABASE_URL /
    # APP_DATABASE_URL). validation_alias overrides the env_prefix per field.
    database_url: str = Field(default="", validation_alias="DATABASE_URL", repr=False)
    app_database_url: str = Field(default="", validation_alias="APP_DATABASE_URL", repr=False)
    # Spec A0 (D-A0-X-rls-chokepoint hardening): the worker's CROSS-TENANT
    # dispatch engine DSN — claim/heartbeat/complete on the jobs tables only.
    # Empty → falls back to ``database_url`` (the superuser engine) for v0.1.
    # Point this at a least-privilege ``job_dispatcher`` role (BYPASSRLS, granted
    # on jobs/jobs_archive ONLY, no tenant-table grants) to harden — a pure-config
    # swap, no code change. The role is provisioned out-of-band (D-07-5); migration
    # 011 conditionally grants to it if present.
    worker_dispatch_database_url: str = Field(
        default="", validation_alias="WORKER_DISPATCH_DATABASE_URL", repr=False
    )
    # Spec A0 worker runtime knobs (all config-driven — D-A0-3 concurrency, D-A0-5
    # drain). Poll uses a jittered interval so N workers don't thunder the claim
    # query in lockstep. ``worker_drain_seconds`` must fit inside the shutdown budget
    # (R9-313: 12 s, inside the closers' share of the 20 s budget, itself inside the
    # container's 30 s stop grace). It was 270, sized for a 300 s Fly kill_timeout that no
    # deploy has had since, so SIGKILL always cut it short. A job the drain cancels is
    # requeued when its lease lapses. The claim lease is a bootstrap; per-job-type heartbeat
    # (D-A0-1) extends it during execution.
    worker_concurrency: int = Field(default=4, ge=1, validation_alias="WORKER_CONCURRENCY")
    worker_poll_interval_seconds: float = Field(
        default=1.0, gt=0, validation_alias="WORKER_POLL_INTERVAL_SECONDS"
    )
    worker_poll_jitter_seconds: float = Field(
        default=0.5, ge=0, validation_alias="WORKER_POLL_JITTER_SECONDS"
    )
    worker_claim_lease_seconds: int = Field(
        default=90, gt=0, validation_alias="WORKER_CLAIM_LEASE_SECONDS"
    )
    worker_drain_seconds: float = Field(
        default=DEFAULT_WORKER_DRAIN_SECONDS, gt=0, validation_alias="WORKER_DRAIN_SECONDS"
    )
    # Claim-time fairness caps (D-A0-6). ``per_user`` (default 3) stops one user's
    # flood from starving others — a user already at the cap has their queued jobs
    # skipped so other users' jobs are claimed. ``global`` (0 = unlimited) caps
    # total in-flight across all users. Anti-starvation gate, not a hard cap.
    worker_max_jobs_per_user: int = Field(
        default=3, ge=1, validation_alias="WORKER_MAX_JOBS_PER_USER"
    )
    worker_max_jobs_global: int = Field(default=0, ge=0, validation_alias="WORKER_MAX_JOBS_GLOBAL")
    # Spec R7 (R7-D-1/4/6) — denial-of-wallet caps. All three ride the edition seam:
    # ``cloud`` enforces, ``community`` no-ops (self-host is single-owner, no DoW
    # surface — the factory maps them to 0/unlimited). ``0`` = unlimited everywhere,
    # so an unset knob never regresses behaviour.
    #  * ``credits_max_per_day`` — per-user credits/UTC-day HARD spend cap (the primary
    #    DoW guard). Default 10,000 ≈ 10% of the 100,000 starter balance/day → a ~10-day
    #    floor for a normal user, a hard ceiling for an abuser.
    #  * ``max_concurrent_bounded_ops_per_user`` — N advisory slots for whole-op-in-one-txn
    #    ops (imagegen, voice). Default 1 preserves today's per-class cap exactly.
    #  * ``max_concurrent_long_ops_per_user`` — durable-count cap for long streams/jobs
    #    (chat SSE, agentic runs). Default 3 (the parallel-spend race the day-counter alone
    #    can't close — N long ops estimate up-front but book late).
    credits_max_per_day: int = Field(default=10_000, ge=0, validation_alias="CREDITS_MAX_PER_DAY")
    max_concurrent_bounded_ops_per_user: int = Field(
        default=1, ge=0, validation_alias="MAX_CONCURRENT_BOUNDED_OPS_PER_USER"
    )
    max_concurrent_long_ops_per_user: int = Field(
        default=3, ge=0, validation_alias="MAX_CONCURRENT_LONG_OPS_PER_USER"
    )
    # R9-318: this api process's name. Every long-op slot records it, and the boot sweep
    # frees only this name's slots from earlier boots, so the invariant is one name per api
    # PROCESS: ``uvicorn --workers N`` would run N processes under one name, and each one's
    # boot would free the others' live slots. The api Dockerfile pins ``--workers 1``. One
    # process (production today) keeps this default, the only one: every layer below takes
    # the name as a required argument.
    instance_id: str = Field(
        default="api", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$"
    )
    # Spec M4 (T2a) — Stripe payments. M4 ships DARK: the billing surface is
    # constructed ONLY when the edition is ``cloud`` AND this flag is on AND a secret
    # key is present (see :meth:`stripe_billing_active`). Community / flag-off construct
    # ZERO Stripe — the SDK is never even imported (billing/gateway.py lazy-imports it).
    # Keys are owner-supplied (test then live); never echo real values.
    billing_stripe_enabled: bool = Field(
        default=False, validation_alias="PERSONA_BILLING_STRIPE_ENABLED"
    )
    # R9-094: background work (routines, memory, event watches, a persona that speaks first)
    # may use half of a month's credits, then it pauses until the next month. Off by default
    # until it is tested, and only in the cloud edition: self-hosted has no credits to limit.
    background_limit_enabled: bool = Field(
        default=False, validation_alias="PERSONA_BACKGROUND_LIMIT_ENABLED"
    )
    # R9-456: the Billing page lets a person withdraw from a purchase of the last 14 days. It
    # records the request; the refund is made by hand at Stripe. Off by default, and only where
    # billing itself is on.
    withdrawals_enabled: bool = Field(default=False, validation_alias="PERSONA_WITHDRAWALS_ENABLED")
    stripe_secret_key: str = Field(default="", validation_alias="PERSONA_STRIPE_SECRET_KEY")
    stripe_webhook_secret: str = Field(default="", validation_alias="PERSONA_STRIPE_WEBHOOK_SECRET")
    # R9-284 T9 (D-R9-284-account-erase): how long an erased account's paid billing rows are
    # kept in ``retained_billing_records``. Five years until the owner confirms the period with
    # an accountant; one value, so the change is one setting.
    billing_retention_years: int = Field(
        default=5, ge=1, le=20, validation_alias="PERSONA_BILLING_RETENTION_YEARS"
    )
    # R9-284 T9: Clerk's Backend API secret key, for deleting the Clerk user of an account
    # erased through our route. Owner-supplied; never logged.
    clerk_secret_key: SecretStr | None = Field(
        default=None, repr=False, validation_alias="PERSONA_CLERK_SECRET_KEY"
    )
    # R9-284 T9: the Svix signing secret (``whsec_...``) of the Clerk webhook endpoint that
    # receives ``user.deleted``. Owner-supplied from the Clerk dashboard; never logged.
    clerk_webhook_secret: SecretStr | None = Field(
        default=None, repr=False, validation_alias="PERSONA_CLERK_WEBHOOK_SECRET"
    )
    stripe_publishable_key: str = Field(
        default="", validation_alias="PERSONA_STRIPE_PUBLISHABLE_KEY"
    )
    # Spec M4 (T2b) — the plan → Stripe Price id mapping (owner creates the real
    # Products/Prices at go-live; these stay CONFIG, never hardcoded). Free has no Price
    # (it is not a Stripe subscription). Checkout/portal redirect URLs are the web's
    # return targets.
    stripe_price_plus: str = Field(default="", validation_alias="PERSONA_STRIPE_PRICE_PLUS")
    stripe_price_pro: str = Field(default="", validation_alias="PERSONA_STRIPE_PRICE_PRO")
    # Spec M4 (T4a) — the one-time PAYG dollar-pack Price ids ($5/$10/$25/$50), config.
    stripe_price_pack_5: str = Field(default="", validation_alias="PERSONA_STRIPE_PRICE_PACK_5")
    stripe_price_pack_10: str = Field(default="", validation_alias="PERSONA_STRIPE_PRICE_PACK_10")
    stripe_price_pack_25: str = Field(default="", validation_alias="PERSONA_STRIPE_PRICE_PACK_25")
    stripe_price_pack_50: str = Field(default="", validation_alias="PERSONA_STRIPE_PRICE_PACK_50")
    stripe_checkout_success_url: str = Field(
        default="", validation_alias="PERSONA_STRIPE_CHECKOUT_SUCCESS_URL"
    )
    stripe_checkout_cancel_url: str = Field(
        default="", validation_alias="PERSONA_STRIPE_CHECKOUT_CANCEL_URL"
    )
    stripe_portal_return_url: str = Field(
        default="", validation_alias="PERSONA_STRIPE_PORTAL_RETURN_URL"
    )
    # Maintenance sweep cadence (D-A0-4): each worker periodically rescues expired
    # leases (the rescuer), ages terminal jobs older than ``archive_after`` into the
    # cold ``jobs_archive`` (the cleaner — keeps the hot table small), and purges
    # archive rows past ``retention``. All config-driven; defaults: sweep every 30s,
    # archive after 1 day, retain the archive 30 days.
    worker_maintenance_interval_seconds: float = Field(
        default=30.0, gt=0, validation_alias="WORKER_MAINTENANCE_INTERVAL_SECONDS"
    )
    worker_archive_after_seconds: float = Field(
        default=86_400.0, gt=0, validation_alias="WORKER_ARCHIVE_AFTER_SECONDS"
    )
    worker_archive_retention_seconds: float = Field(
        default=2_592_000.0, gt=0, validation_alias="WORKER_ARCHIVE_RETENTION_SECONDS"
    )
    # Spec A1 — the scheduler tick (hosted in the worker; leader-gated). All
    # config-driven (D-A1-2/D-A1-3). The tick runs every ``tick_interval`` (jittered
    # by the worker loop), claims up to ``batch_size`` due schedules, and applies the
    # missed-fire policy: ``on_time_tolerance`` = how late still counts as "caught
    # promptly" (fire regardless of policy); ``default_grace`` / ``one_time_grace`` =
    # the fire-late-once catch-up window (kind-relative — daily ≈ 3h, one-time ≈ 1h),
    # overridable per schedule. Beyond grace (or skip-and-note) → skip + durable note.
    scheduler_tick_interval_seconds: float = Field(
        default=30.0, gt=0, validation_alias="PERSONA_SCHEDULER_TICK_INTERVAL_SECONDS"
    )
    scheduler_batch_size: int = Field(
        default=100, ge=1, validation_alias="PERSONA_SCHEDULER_BATCH_SIZE"
    )
    scheduler_default_grace_seconds: float = Field(
        default=10_800.0, ge=0, validation_alias="PERSONA_SCHEDULER_DEFAULT_GRACE_SECONDS"
    )
    scheduler_one_time_grace_seconds: float = Field(
        default=3_600.0, ge=0, validation_alias="PERSONA_SCHEDULER_ONE_TIME_GRACE_SECONDS"
    )
    scheduler_on_time_tolerance_seconds: float = Field(
        default=120.0, ge=0, validation_alias="PERSONA_SCHEDULER_ON_TIME_TOLERANCE_SECONDS"
    )
    # Spec A8 (A8-D-11) — the occurrences read API's server caps: a wide ?from&to can never
    # become unbounded engine iteration. Whichever binds first clamps the window/count and the
    # response carries an honest ``truncated`` marker (no silent cap).
    schedule_occurrences_max_horizon_days: int = Field(
        default=90, ge=1, validation_alias="PERSONA_SCHEDULE_OCCURRENCES_MAX_HORIZON_DAYS"
    )
    schedule_occurrences_max_count: int = Field(
        default=500, ge=1, validation_alias="PERSONA_SCHEDULE_OCCURRENCES_MAX_COUNT"
    )
    # R9-037 — the schedule-tombstone gate's lookback window: how long a user's
    # delete/edit of a schedule keeps refusing an autonomous seam's re-creation attempt
    # (e.g. the A5 initiative-scan-schedule ensure). A cool-down, not a permanent block —
    # the persona-level ``initiative_dial`` stays the authoritative permanent off-switch;
    # this only buys the user's just-expressed intent a month before the population-level
    # self-heal resumes. ``0`` disables gating entirely (an explicit escape hatch).
    schedule_tombstone_window_days: int = Field(
        default=30, ge=0, validation_alias="PERSONA_SCHEDULE_TOMBSTONE_WINDOW_DAYS"
    )
    # Spec A3 (T9/T13) — the two lifecycle sweeps hosted in the worker loop, each leader-gated
    # on its own advisory key. The approval sweep reminds a pending proposal at ~24h and
    # auto-expires (+ auto-pauses the task) at ~72h; the dead-leg sweep parks a retry-exhausted
    # task waiting(on_user) + voices an honest failure account. Both cadences are the outer poll
    # of a coarse, at-most-once operation, so a few minutes is ample (the CAS/idempotency is the
    # correctness spine, not the cadence). The remind/expire THRESHOLDS are the platform defaults
    # (24h/72h) overridable here.
    approval_sweep_interval_seconds: float = Field(
        default=300.0, gt=0, validation_alias="PERSONA_APPROVAL_SWEEP_INTERVAL_SECONDS"
    )
    approval_remind_after_hours: float = Field(
        default=24.0, gt=0, validation_alias="PERSONA_APPROVAL_REMIND_AFTER_HOURS"
    )
    approval_expire_after_hours: float = Field(
        default=72.0, gt=0, validation_alias="PERSONA_APPROVAL_EXPIRE_AFTER_HOURS"
    )
    dead_leg_sweep_interval_seconds: float = Field(
        default=120.0, gt=0, validation_alias="PERSONA_DEAD_LEG_SWEEP_INTERVAL_SECONDS"
    )
    # Spec W1 (T8): how often the revival sweep looks for work that stopped for a reason that
    # has passed — a task whose leg was consumed without running (R9-148) and a task parked on
    # a transient failure (D-W1-8). Nothing it finds is urgent by definition (both have already
    # waited out a grace window), so this is deliberately slower than the dead-leg sweep.
    revival_sweep_interval_seconds: float = Field(
        default=300.0, gt=0, validation_alias="PERSONA_REVIVAL_SWEEP_INTERVAL_SECONDS"
    )
    # Issue #8: how often the worker looks for conversations that are still unnamed and
    # have content to name, and enqueues the ordinary title_refresh job for them. New
    # conversations are titled at their first completed exchange by the write-time trigger,
    # so this only ever catches a backlog or a write path that never reached a trigger,
    # and a drained backlog costs one indexed query per pass.
    title_backfill_interval_seconds: float = Field(
        default=900.0, gt=0, validation_alias="PERSONA_TITLE_BACKFILL_INTERVAL_SECONDS"
    )
    # Spec N2 — the MCP catalog auto-sync (hosted in the worker loop, leader-gated;
    # N2-D-1/2/3). A daily-ish periodic task re-pulls Docker's catalog and reconciles
    # the writable mirror (PERSONA_MCP_MIRROR_PATH). ``enabled`` is the opt-out for
    # local/community deployments that don't want a periodic outbound git clone — OFF →
    # availability stays at the bundled snapshot (fail-soft). The interval defaults to a
    # day (the catalog changes slowly; one shallow clone/day from one process is plenty).
    mcp_catalog_sync_enabled: bool = Field(
        default=True, validation_alias="PERSONA_MCP_SYNC_ENABLED"
    )
    mcp_catalog_sync_interval_seconds: float = Field(
        default=86_400.0, gt=0, validation_alias="PERSONA_MCP_SYNC_INTERVAL_SECONDS"
    )
    # Spec S2 — the external skill-catalog auto-sync (a second mirror on N2's substrate).
    # Disabled by default: availability stays at the last-synced snapshot (fail-soft); enable
    # to keep the external skill mirror fresh. The Anthropic source is the pinned code constant
    # (no config); OpenClaw is opt-in via its curated repo URL (empty ⇒ OpenClaw not synced).
    skill_catalog_sync_enabled: bool = Field(
        default=False, validation_alias="PERSONA_SKILL_SYNC_ENABLED"
    )
    skill_catalog_sync_interval_seconds: float = Field(
        default=86_400.0, gt=0, validation_alias="PERSONA_SKILL_SYNC_INTERVAL_SECONDS"
    )
    skill_openclaw_repo_url: str = Field(
        default="", validation_alias="PERSONA_SKILL_OPENCLAW_REPO_URL"
    )
    skill_openclaw_ref: str = Field(default="", validation_alias="PERSONA_SKILL_OPENCLAW_REF")
    # R9-040 — the arbitrary-GitHub bring-your-own-repo skill source (S2 promised it; it had
    # zero production callers until this wiring). A comma list of `owner/repo[@ref]` entries
    # the sync clones + ingests via the EXISTING hardened D1 adapter
    # (persona.skills.sources.github) — each lands in the mirror at `third_party` (S2-D-3),
    # consent-gated downstream by S3 automatically, same as any other external skill. Stored
    # raw; parsed defensively (malformed entries WARN + skip, never fail config load — see
    # `skill_github_repos_parsed` / persona.skills.sources.github.parse_github_repo_specs).
    # Empty (default) -> no GitHub repos synced.
    skill_github_repos: str = Field(default="", validation_alias="PERSONA_SKILL_GITHUB_REPOS")
    # Avatar generation path. The durable queue is the DEFAULT wherever this process's
    # worker carries the ``avatar_generation`` handler (an api restart mid-generation no
    # longer loses the avatar); the in-request BackgroundTasks path remains the automatic
    # fallback when no worker consumes (community without one, keyless boots). This is
    # the explicit opt-OUT for an operator who needs the request path even with a worker
    # running (a worker being drained, a queue incident). It replaced the never-flipped
    # PERSONA_API_AVATAR_VIA_QUEUE cutover flag: the code is complete, so the path follows
    # the code rather than a flag someone has to remember.
    avatar_inline_only: bool = Field(
        default=False, validation_alias="PERSONA_API_AVATAR_INLINE_ONLY"
    )
    # Whether the app draws persona portraits at all. Off: a new persona keeps its default
    # mark, regenerate answers 503, and nobody is charged for a portrait. Uploaded avatars
    # and the ``generate_image`` tool are separate and keep working; the tool follows the
    # PERSONA_IMAGEGEN_* settings alone.
    avatar_generation_enabled: bool = Field(
        default=True, validation_alias="PERSONA_API_AVATAR_GENERATION_ENABLED"
    )
    # Whether a language model makes 3D holograms from personas' identities. Off: a new
    # persona gets none, asking for one answers 503, a queued job ends without a model call,
    # and stored ones keep showing. The user is never charged for a hologram, on or off.
    # Code from before ``figure: made`` cannot load a persona that has one, so a deployment
    # turns this on only when voice and its rollback image know it (deploy/server/RUNBOOK.md).
    hologram_generation_enabled: bool = Field(
        default=True, validation_alias="PERSONA_API_HOLOGRAM_GENERATION_ENABLED"
    )
    # The tier a hologram is designed on, resolved against the owner's plan like the voice
    # pick: a free plan uses the free models.
    hologram_tier: str = Field(default="mid", validation_alias="PERSONA_API_HOLOGRAM_TIER")
    # One ``provider/model`` for every hologram on every plan, instead of the tier. We pay for
    # it, free users included, and still charge nobody. Unset: the tier above. A value that
    # cannot be used is logged and the tier is used.
    hologram_model: str | None = Field(default=None, validation_alias="PERSONA_HOLOGRAM_MODEL")
    # Designs started per user and UTC day, after a create and on request together. We pay for
    # them, so this is what stops a loop of creates. 0 means no limit.
    hologram_daily_limit: int = Field(
        default=20, ge=0, validation_alias="PERSONA_API_HOLOGRAM_DAILY_LIMIT"
    )

    # Spec K2 (T8d) — the synthesis-pipeline activation flags. The deploy is a
    # single uvicorn process (D-08-5), so the durable A0 worker + A1 scheduler tick
    # run as an IN-PROCESS background task started in the lifespan worker root
    # (``background.worker_root``), not a separate machine. When unset the effective
    # value is edition-derived (Spec K10 D-K10-7): ON for community-on-managed-Postgres
    # (the worker is what makes K2 synthesis / K7 consolidation / K8 gist REAL parity),
    # OFF otherwise (cloud/legacy keep the pre-activation posture — the orchestrator
    # flips it via env on the wired tier). An explicit ``PERSONA_API_IN_PROCESS_WORKER``
    # (``true``/``false``) always wins; ``None`` (unset) means "auto per edition". The
    # keyless fail-safe is preserved downstream: the worker still self-gates on a
    # ``tier_registry``, so a keyless boot never starts it (:func:`effective_in_process_worker`).
    in_process_worker: bool | None = Field(
        default=None, validation_alias="PERSONA_API_IN_PROCESS_WORKER"
    )
    # Spec I1 (D-I1-17) — host the connector transports IN THIS PROCESS rather than on a
    # separate machine, so one process holds one model stack instead of two. Mirrors the
    # ``in_process_worker`` shape above, with one deliberate difference: there is NO
    # edition-derived auto-on. Community has no connector tokens, and cloud must not flip
    # until the operator's cutover has scaled the standalone connectors app to zero (two
    # consumers on one Slack socket / Telegram poller / Discord token double-deliver), so
    # the effective value is the explicit flag or ``False``. Setting this env var is the
    # ENTIRE activation surface, which is what makes the cutover and its rollback one
    # secret change. Downstream self-gates still apply: the lifespan also requires an RLS
    # engine and a runtime factory, so a keyless boot never starts the runners.
    embed_connectors: bool | None = Field(
        default=None, validation_alias="PERSONA_API_EMBED_CONNECTORS"
    )
    # The Claude connector: serve MCP at /mcp, so a page on claude.ai can talk as a persona.
    # Cloud only. On, the three addresses are needed and the api refuses to start without
    # them (persona_api.mcp.server). The server URL is the public address and ends in /mcp.
    mcp_server_enabled: bool = False
    mcp_server_url: str = ""
    mcp_server_issuer: str = ""
    mcp_server_jwks_url: str = ""
    # Shared personas: an owner lets named people use a persona through the Claude connector,
    # each with a copy and memories of their own. Hosted only. Off, there is no way in: the ways
    # out stay for whoever shared or joined before (persona_api.routes.shared_personas).
    shared_personas_enabled: bool = False
    # R9-081 / R9-120: may a persona SPEAK FIRST on a connector, or only reply there?
    # ON by default, because the capability is the point and a flag that ships off is how
    # sixteen capabilities once ran dark here. It exists because the only other off switch
    # is far too coarse: turning ``embed_connectors`` off kills replies too, so an operator
    # whose persona originates too eagerly on someone's Telegram would have to take a
    # working feature down to stop a new one. Off, every connector still receives and
    # answers messages exactly as before; originated messages (a task's progress, an
    # approval ask, a failure account) route to the web app only, which is the behaviour
    # that shipped before this flag existed. Blast radius is why it is here at all: an
    # unwanted reply lands in our own UI, an unwanted origination lands on a stranger's
    # phone.
    connector_origination_enabled: bool = Field(
        default=True, validation_alias="PERSONA_API_CONNECTOR_ORIGINATION_ENABLED"
    )
    # The tier the synthesis extractor + entity judge run on (D-K2-3). The hard
    # pre-live gate #2 re-runs the extraction corpus eval on THIS tier (NOT the
    # frontier/sonnet tier). ``small`` by default (cheap reflection pass).
    synthesis_tier: str = Field(default="small", validation_alias="PERSONA_API_SYNTHESIS_TIER")
    # Spec P9 (P9-D-2): the tier the A4/A8 intent interpreters (standing-intent /
    # amendment / steering / reschedule) run on. ``mid`` minimum — small was the R4
    # confabulation root (the recognizer never fired) and is measurably slower than
    # mid (P9-R-2). Override to ``frontier`` for reliability-critical deploys.
    recognition_tier: str = Field(default="mid", validation_alias="PERSONA_API_RECOGNITION_TIER")
    # R9-020: the tier conversation titles are generated on — the first-turn
    # auto-title AND the ``title_refresh`` background job. ``mid`` by default
    # (the "title" surface row): titles are user-read chrome, and small was the
    # measured echo→first-words-fallback root (the R4 sanitizer's fallback fired
    # on ~every turn). Override to ``frontier`` for maximum title quality.
    title_tier: str = Field(default="mid", validation_alias="PERSONA_API_TITLE_TIER")
    # R9-025b: the tier the "Turn into file" extraction pass runs on (mid — a
    # substance-extraction + format-decision call is worth the same quality bar
    # as titles, not the cheap background-summary tier). Mirrors title_tier's
    # own per-job-type tier-knob precedent (a dedicated field per background
    # job type: synthesis_tier / episodic_summary_tier / recognition_tier /
    # title_tier / this one — never a shared/reused knob across unrelated jobs).
    file_extract_tier: str = Field(default="mid", validation_alias="PERSONA_API_FILE_EXTRACT_TIER")
    # Spec P9 (P9-D-4/D-7): the GLOBAL gate for the Spec-23 intelligent
    # (model-within-tier) routing machinery. Default OFF — the deliberate
    # surface→tier policy is the path; the scorer is a dormant, reversible
    # lever. When off, the per-persona ``routing.intelligent.enabled`` flag is
    # never consulted (it is a web-form artifact, not a deliberate opt-in).
    # ⚠ Before enabling: repopulate the model-metadata tables for the deployed
    # models, or every pick silently degrades to rule-based slot-0.
    routing_intelligent_enabled: bool = Field(
        default=False, validation_alias="PERSONA_ROUTING_INTELLIGENT_ENABLED"
    )
    # Spec K8 (K8-D-10): the gist summarizer's OWN tier knob — independent of
    # synthesis so summarization cadence/cost is tunable on its own. The tier's
    # provider chain must be production-viable (the NIM-free primaries are
    # dev/test-ToS-bound — an env concern, flagged in the K8 research).
    episodic_summary_tier: str = Field(
        default="small", validation_alias="PERSONA_API_EPISODIC_SUMMARY_TIER"
    )
    # On-by-default ``record_user_fact`` direct-write tool (D-K2-1). The persona's
    # per-persona ``tools`` allow-list is still the final gate inside
    # ``build_default_toolbox``; this flag only governs whether the tool is COMPOSED
    # into the toolbox at all. ON by default — the means-redaction backstop is
    # structural (direct_write.py + synthesizer.py both run ``contains_self_harm_means``).
    record_user_fact_enabled: bool = Field(
        default=True, validation_alias="PERSONA_API_RECORD_USER_FACT_ENABLED"
    )

    # Auth (D-08-4). Secrets never logged.
    jwt_secret: SecretStr | None = Field(default=None, repr=False)
    jwt_public_key: SecretStr | None = Field(default=None, repr=False)
    jwt_algorithms: str = "HS256"
    jwt_audience: str = ""

    # Spec 30 T07 (D-30-4) — bring-your-own MCP credential encryption-at-rest.
    # One or more comma-separated url-safe-base64 Fernet keys; the FIRST encrypts,
    # all decrypt (MultiFernet → zero-downtime rotation, documented in
    # MAINTENANCE.md). Unset → BYO-MCP credential storage fails fast at the route
    # (a server with auth cannot be saved without a key). Never logged.
    mcp_credential_key: SecretStr | None = Field(
        default=None, validation_alias="MCP_CREDENTIAL_KEY", repr=False
    )

    # Spec N4 (N4-D-6) — the cloud operator-vetted set a persona may self-adopt from the
    # mirrored catalog. Comma-separated catalog entry names. Community ignores this (any
    # ``type: remote`` entry is adoptable — the user owns the trust choice). Cloud honors
    # it as an allowlist; the **empty default is deny-all (fail-closed)** — nothing is
    # catalog-adoptable in cloud until the operator vets it. Scopes ONLY catalog-discovered
    # adoption (mcp_search → adopt); never the existing built-in/Spec-27/N3 grant path.
    mcp_adopt_vetted: str = Field(default="", validation_alias="PERSONA_MCP_ADOPT_VETTED")

    # Spec N6 (N6-D-4): the operator allow-list of catalog images permitted to RUN
    # per-tenant (distinct from ``mcp_adopt_vetted``, which governs *remote* adoption).
    # Comma-list of catalog entry names. Cloud honors it as an allowlist on top of the
    # Docker-official ``mcp/`` namespace + provenance basis; the **empty default is
    # deny-all (fail-closed)** — nothing runs per-tenant until the operator vets it.
    # NOT signature-based (the mirror carries no image signatures, N6-R-1).
    mcp_run_vetted: str = Field(default="", validation_alias="PERSONA_MCP_RUN_VETTED")

    # Spec R8 — per-user MCP OAuth 2.1 (R8-D-1/6/7). Open Persona is the OAuth *client*.
    #
    # The fixed, pre-registered HTTPS callback base — the OAuth redirect_uri is
    # ``{base}/v1/mcp/oauth/callback`` and is validated EXACTLY (never taken from the
    # form/user). MUST be the https origin registered at each provider (R8-D-6). Empty
    # → OAuth initiate fails closed (no redirect can be built). It is the web app's address,
    # so the link to the Approvals page in a mail starts with it too.
    mcp_oauth_redirect_base_url: str = Field(
        default="", validation_alias="PERSONA_MCP_OAUTH_REDIRECT_BASE_URL"
    )
    # GitHub pre-registered client (R8-D-7 / T9.5 operator runbook): the operator
    # one-time registers the Open Persona OAuth app at GitHub (no RFC 7591 DCR there)
    # and sets these. ``client_id`` is public; ``client_secret`` is a secret (repr=False,
    # never logged). Unset ``client_id`` → GitHub is simply not an offered provider.
    mcp_oauth_github_client_id: str = Field(
        default="", validation_alias="PERSONA_MCP_OAUTH_GITHUB_CLIENT_ID"
    )
    mcp_oauth_github_client_secret: SecretStr | None = Field(
        default=None, validation_alias="PERSONA_MCP_OAUTH_GITHUB_CLIENT_SECRET", repr=False
    )
    # Space-delimited OAuth scopes requested for GitHub (least-privilege default: repo).
    mcp_oauth_github_scopes: str = Field(
        default="repo", validation_alias="PERSONA_MCP_OAUTH_GITHUB_SCOPES"
    )
    # State TTL (seconds) — an in-flight OAuth flow must complete the browser
    # round-trip within this window; a callback past it is rejected + swept.
    mcp_oauth_state_ttl_seconds: int = Field(
        default=600, validation_alias="PERSONA_MCP_OAUTH_STATE_TTL_SECONDS"
    )
    # Refresh the access token when it is within this many seconds of expiry at
    # persona-load (refresh-before-inject, R8-D-5) — a safety margin below expiry.
    mcp_oauth_refresh_leeway_seconds: int = Field(
        default=120, validation_alias="PERSONA_MCP_OAUTH_REFRESH_LEEWAY_SECONDS"
    )

    # Memory embedding (D-08-8).
    embedder_model: str = "BAAI/bge-small-en-v1.5"

    # Audit-log root for the store-mutation JSONL audit (spec 01 AuditLogger).
    # Distinct from the api `audit_log` TABLE (T12) — see spec-07 handoff.
    audit_root: str = "./.persona_audit"

    # Audit backend (R5-D-2). "jsonl" (default → the per-persona JSONL files;
    # community / single-node stays byte-unchanged) or "postgres" (the
    # multi-worker-safe store_audit_events / tool_audit_events tables). Selected
    # by _build_audit_logger / _build_tool_audit_logger (mirrors
    # rate_limit_backend). The JSONL logger's process-local threading.Lock is
    # NOT multi-worker-safe (S08-4) — set this to "postgres" before scaling the
    # API past one worker / one Machine.
    audit_backend: str = "jsonl"

    # Connection pool (research §5 — roomy pool removes store/CRUD contention).
    db_pool_size: int = 5

    # R9-313: bounds on every api Postgres connection (persona_api.db.connection_bounds has
    # the reasoning and the sizing). Zero switches the statement, connect and keepalive bounds
    # off. The statement timeout sits well above the longest lock wait any statement takes
    # (the erasure backstop's 60 s); a value set in the DSN itself wins over these.
    db_statement_timeout_ms: int = Field(default=DEFAULT_STATEMENT_TIMEOUT_MS, ge=0)
    db_pool_timeout_seconds: float = Field(default=DEFAULT_POOL_TIMEOUT_S, gt=0)
    db_connect_timeout_seconds: int = Field(default=DEFAULT_CONNECT_TIMEOUT_S, ge=0)
    db_keepalives_idle_seconds: int = Field(default=DEFAULT_KEEPALIVES_IDLE_S, ge=0)
    db_keepalives_interval_seconds: int = Field(default=DEFAULT_KEEPALIVES_INTERVAL_S, ge=0)
    db_keepalives_count: int = Field(default=DEFAULT_KEEPALIVES_COUNT, ge=0)
    # R9-313: the lifespan teardown's one budget (see the constants at the top), and inside
    # it how long the cancelled chat turns and agentic runs are waited for before each one
    # still running is given up on and logged. The restart sweep reconciles them next boot.
    # All three must be positive: 0 would mean "give up at once", not "off".
    shutdown_budget_seconds: float = Field(default=DEFAULT_SHUTDOWN_BUDGET_S, gt=0)
    chat_turn_shutdown_timeout_seconds: float = Field(
        default=DEFAULT_CHAT_TURN_SHUTDOWN_TIMEOUT_S, gt=0
    )
    run_shutdown_timeout_seconds: float = Field(default=DEFAULT_RUN_SHUTDOWN_TIMEOUT_S, gt=0)

    # External file storage (R5-D-4). "local" (default → the workspace volume,
    # byte-unchanged) or "s3" (generic S3 — Tigris / R2 / MinIO / AWS via boto3).
    # S3 lifts the Fly-volume single-Machine pin so artifacts/uploads/images are
    # not host-pinned. boto3 is an OPTIONAL dep; only the s3 backend needs it.
    # Credentials come from the standard AWS_* env; bucket + endpoint + region are
    # here. Falls back to local when s3 is set but no bucket is configured.
    storage_backend: str = "local"
    storage_s3_bucket: str = ""
    # Tigris: "https://t3.storage.dev"; region "auto". Empty ⇒ boto3 default (AWS).
    storage_s3_endpoint_url: str = ""
    storage_s3_region: str = ""

    # Request telemetry (R5-D-3, §6.3 system-health). When true AND a platform
    # engine exists, RequestTelemetryMiddleware records one buffered, fail-soft
    # row per request into request_telemetry (off the request path). Default on;
    # a no-DB / no-engine process is a silent no-op.
    telemetry_enabled: bool = True

    # Rate limiting (§6). backend: "memory" (dev/tests) or "postgres".
    rate_limit_backend: str = "memory"
    rate_limit_default: int = 60
    rate_limit_messages: int = 20
    rate_limit_runs: int = 5
    rate_limit_author: int = 3

    # LLM-assisted authoring (§6.3): the model tier the authoring endpoint uses.
    authoring_tier: str = "frontier"
    # Spec M3 (D-M3-9, T2c): pin the persona-AUTHORING model specifically (e.g.
    # ``anthropic/claude-sonnet-5`` or an OpenRouter slug) WITHOUT repointing the
    # whole frontier tier (which would hijack chat routing). ``provider/model``
    # string; unset (``None``) = today's frontier-tier behaviour, unchanged. An
    # unresolvable/misconfigured value fail-softs back to the tier (never 500s
    # authoring). Billing is unaffected — it prices the actual served model, so
    # Sonnet 5's real cost is recovered automatically.
    authoring_model: str | None = Field(default=None, validation_alias="PERSONA_AUTHORING_MODEL")
    # Spec M3 (D-M3-10, T3a): image generation bills its REAL provider cost
    # (GPT Image 2 via OpenRouter) through the credit formula. ``image_credit_floor``
    # is the minimum charge (infra via the floor per the D-M3-4 amendment);
    # ``image_ceiling_credits`` is the per-image CEILING pre-deducted BEFORE the
    # provider call (the denial-of-wallet guard, D-15-X-pre-deduct-credits) — the
    # charge is then trued-up to the real cost (deduct the delta / refund the
    # overage). The ceiling must exceed any real per-image cost (a few ¢); 50
    # credits is generous headroom while bounding a parallel-fire attacker.
    image_credit_floor: int = 1
    image_ceiling_credits: int = 50
    # Spec M3 (T4a): agentic runs bill their REAL per-step model cost incrementally
    # (caller-paid), cut off at a step boundary on exhaustion. Each step is one
    # floored LLM call — this is the per-step minimum charge (infra via the floor,
    # D-M3-4 amendment), mirroring the chat per-turn floor.
    agentic_credit_floor: int = 1
    # Spec W1 (D-W1-13): the per-step context cost above which an agentic run trims old
    # tool results to a bounded head. Unset (the default since R9-335) the ceiling follows
    # the compaction budget below, step by step, so pruning never trims before compaction
    # would fire: it is a backstop for steps where compaction is skipped or its summary
    # fails (then it trims at the compaction trigger), and the per-step cost bound is the
    # compaction budget itself. A number is a fixed ceiling whatever the budget (an env
    # file that still says 12000 keeps a fixed 12,000). 0 disables pruning entirely,
    # which is the whole rollback.
    #   PERSONA_API_AGENTIC_CONTEXT_COST_CEILING_TOKENS
    agentic_context_cost_ceiling_tokens: int | None = None
    # R9-314, R9-335: the token budget the agentic step-history compactor fires at 80% of.
    # Unset (the default since R9-335) the loop uses half the smallest known context
    # window of the models that may read the context, so compaction starts at 40% of the
    # window (the conservative 4,096 when any window is unknown). A number is an absolute
    # override, capped at that usable window: an env file that still says 4096 keeps
    # 4,096. A larger budget keeps more of the run verbatim (task success) but every
    # frontier step then carries the larger context, so agentic runs cost more. Must be
    # positive when set.
    #   PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS
    agentic_compaction_budget_tokens: int | None = Field(default=None, gt=0)
    # Spec W1 (T12): how many earlier legs a task leg's reconstruction carries as its
    # continuity window. Documented in .env.example since A2 under its own name (no
    # PERSONA_API_ prefix) and never read by anything until now, so the alias keeps the
    # documented spelling rather than renaming a variable people may already have set.
    # 0 disables the window; the handler caps it at the documented maximum of 5.
    task_recent_leg_summaries: int = Field(
        default=3, validation_alias="PERSONA_TASK_RECENT_LEG_SUMMARIES"
    )
    # Spec W1 (D-W1-18): the model-backed checkpoint distiller. Shipped OFF and FLIPPED ON
    # inside T13 once the gate the decision names was met and recorded: the continuation eval
    # with the distiller in the loop, judged by a different model family, came back 3/3
    # coherent with zero amnesia and zero ossification on the small tier production actually
    # runs (evidence/t13_t14_*.md names the distiller, the judge and the prompt version).
    # Set it to false and the deterministic writer runs, which is what production had before.
    task_semantic_distiller_enabled: bool = Field(
        default=True, validation_alias="PERSONA_TASK_SEMANTIC_DISTILLER_ENABLED"
    )
    # The tier the distillation runs on (D-W1-17): small first, because distillation is
    # boilerplate and runs once per leg inside the drain margin. The eval decides whether it
    # stays there; moving it to mid is this one value.
    task_semantic_distiller_tier: str = Field(
        default="small", validation_alias="PERSONA_TASK_SEMANTIC_DISTILLER_TIER"
    )
    # How long a distillation may take before the leg falls back to the deterministic writer.
    # Raised from 20 to 45 by the W1 operator pass, which watched a real scheduled leg time
    # out and lose its plan while the floor wrote the checkpoint. Configurable because the
    # right number depends on the tier: a fast hosted model needs far less than a reasoning
    # model that thinks before answering.
    task_semantic_distiller_timeout_seconds: float = Field(
        default=DEFAULT_DISTILL_TIMEOUT_S,
        gt=0,
        validation_alias="PERSONA_TASK_SEMANTIC_DISTILLER_TIMEOUT_SECONDS",
    )
    # Finding E (completion sweep, part 2): the furthest ahead a leg may defer itself. The
    # distiller can say there is nothing to do before a known time and the next leg is then
    # scheduled for it instead of at once; past this many days the instant is dropped and
    # the leg continues immediately, because a longer wait belongs on the schedule where
    # the user can see and change it. Declared with the other leg bounds.
    task_leg_max_idle_days: int = Field(
        default=7, ge=1, validation_alias="PERSONA_TASK_LEG_MAX_IDLE_DAYS"
    )
    # Finding F (completion sweep, part 2): the three per-leg bounds. .env.example has
    # documented them since Spec A2 and said the worker composition injected them; nothing
    # read any of the three, so both ``LegBox`` construction sites took the in-code defaults
    # and an operator who needed a tighter leg had no way to ask for one.
    #
    # The defaults are the CORE constants, imported rather than retyped, because the pair
    # has already drifted once: the documentation still claimed a step bound of 10 long
    # after R9-102 raised the enforced default to 20.
    task_leg_max_steps: int = Field(
        default=DEFAULT_LEG_MAX_STEPS, gt=0, validation_alias="PERSONA_TASK_LEG_MAX_STEPS"
    )
    # The drain-critical bound: it must stay inside the worker's drain window with room for
    # the checkpoint commit (D-A2-2 / D-A0-5), so a deployment with a different drain is
    # exactly the case that needs to set it.
    task_leg_wallclock_seconds: float = Field(
        default=DEFAULT_LEG_WALL_CLOCK_SECONDS,
        gt=0,
        validation_alias="PERSONA_TASK_LEG_WALLCLOCK_SECONDS",
    )
    # The optional per-leg spend ceiling. Unset (the shipped posture) means no configured
    # cap and the box bounds on steps and wall clock alone. Set, it is a CEILING and never a
    # grant: the effective per-leg cap is the SMALLER of this and what the task's own budget
    # has left (``TaskLegHandler._leg_box``), so raising it can never let a leg outspend the
    # promise the per-task cap made to the user.
    task_leg_budget_micros: int | None = Field(
        default=None, ge=0, validation_alias="PERSONA_TASK_LEG_BUDGET_MICROS"
    )
    # Finding K (completion sweep, part 2): the cap on a checkpoint's accumulating core, in
    # tokens. Overflow makes the leg reflect-and-compact before persisting; a write that is
    # still over after compaction fails fast rather than persisting an ossifying checkpoint.
    # Documented since A2 with the same "the composition injects it" claim, and likewise
    # read by nothing: ``CheckpointStore`` took the core default at every call site.
    task_checkpoint_token_budget: int = Field(
        default=DEFAULT_CHECKPOINT_TOKEN_BUDGET,
        gt=0,
        validation_alias="PERSONA_TASK_CHECKPOINT_TOKEN_BUDGET",
    )

    @field_validator("task_leg_budget_micros", mode="before")
    @classmethod
    def _blank_budget_means_no_cap(cls, value: object) -> object:
        """Read a set-but-empty per-leg spend cap as "no cap" rather than refusing to boot.

        ``.env.example`` documents the knob with an empty value, so an operator who copies
        the file and uncomments the line hands the process an empty string. That spelling
        means "no cap" to every person who writes it, and a worker that would not start on
        it would be punishing someone for reading the documentation.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # R9-164: the acceptance assessor, which lets a leg's work move a contract's acceptance
    # criteria off ``pending``. On, because a checklist that can never be ticked is worse than
    # no checklist; the safety is not this flag but the core gate the claims pass through
    # (persona.tasks.acceptance), which refuses anything it cannot check. Set it to false and
    # every criterion stays pending, which is what the system did before this existed. It
    # costs one small-tier call per leg, and only for a task that HAS criteria.
    task_acceptance_assessor_enabled: bool = Field(
        default=True, validation_alias="PERSONA_TASK_ACCEPTANCE_ASSESSOR_ENABLED"
    )
    # The tier the assessment runs on. Small for the same reason the distillation is: it is a
    # short, bounded judgement made once per leg, and it must not delay the next one.
    task_acceptance_assessor_tier: str = Field(
        default="small", validation_alias="PERSONA_TASK_ACCEPTANCE_ASSESSOR_TIER"
    )
    # How long the assessment may take before the leg moves on without it. Shorter than the
    # distiller's: a missed criterion simply stays pending and a later leg can claim it, while
    # a lost distillation costs the next leg its plan.
    task_acceptance_assessor_timeout_seconds: float = Field(
        default=DEFAULT_ASSESS_TIMEOUT_S,
        gt=0,
        validation_alias="PERSONA_TASK_ACCEPTANCE_ASSESSOR_TIMEOUT_SECONDS",
    )

    # Authoring sampling knobs (drafter creativity). The FIRST draft / refinement
    # generation samples at these values so persona NAMES + personality come out
    # distinctive and varied instead of bland-greedy. The validation-repair RETRY
    # stays deterministic (temperature 0.0) regardless of these — high temp to
    # invent, low temp to reliably fix schema errors (D-10-3 contract preserved).
    # Tunable without a redeploy via the env vars below.
    #   PERSONA_API_AUTHORING_TEMPERATURE — default 0.9 (creative but coherent).
    #   PERSONA_API_AUTHORING_TOP_P / _TOP_K — None ⇒ leave the provider default
    #   untouched. top_p is honoured by OpenAI + Anthropic; top_k only by
    #   providers that support it (Anthropic, hf_local, ollama) — it is a no-op on
    #   the OpenAI path. The production authoring tier is Anthropic, so top_k DOES
    #   reach the model.
    authoring_temperature: float = Field(default=0.9, ge=0.0, le=2.0)
    authoring_top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    authoring_top_k: int | None = Field(default=None, ge=1)

    # Issue 1 — build-time voice auto-assignment. The persona-voice service base
    # URL the create flow calls (``GET /v1/voices``, forwarding the caller's
    # bearer token) to pick a fitting voice from the language-filtered catalogue,
    # so a persona ships with a gender-appropriate voice instead of the global
    # English-male default. Empty disables the feature (personas keep the global
    # default). Read from ``PERSONA_VOICE_SERVICE_URL``.
    voice_service_url: str = Field(default="", validation_alias="PERSONA_VOICE_SERVICE_URL")
    # Model tier for the voice-pick reasoning (gender + character match). Small
    # is ample — it reads the persona identity + the compact catalogue.
    voice_pick_tier: str = "small"
    # Spec V14 (D-V14-9/D-V14-13): a plain, read-only MIRROR of the persona-voice
    # service's own ``PERSONA_TTS_PROVIDER`` selector (not imported — same
    # mirror-not-import posture as the api proxy's ``_LANGUAGE_HINT_PATTERN``,
    # Spec V14 R9-025 integration matrix). Lets the boot-time voice-remap
    # reconciliation (T5a, ``reconcile_voice_assignments``) cheap-skip with ZERO
    # network calls when the deployment is still on the default ``cartesia``
    # (the common case) — only ``elevenlabs`` can ever mismatch a stored
    # Cartesia-addressed voice. Both processes read the SAME env var so the
    # mirror never drifts from the voice service's actual active provider.
    voice_tts_provider: str = Field(default="cartesia", validation_alias="PERSONA_TTS_PROVIDER")

    # Credits (D-08-6): per successful chat turn + per authoring call.
    # Spec M2 (D-M2-5): ``credits_per_turn`` is now the FLOOR of the
    # proportional chat-turn charge (max(floor, ceil(cost_cents)) at
    # 1 credit = 1¢), not the whole price.
    # Rollback fidelity (M2 re-verify, rider H2): kill-switch OFF
    # (PERSONA_API_PROPORTIONAL_CREDITS=false) + credits_per_turn > 1 restores
    # the full pre-M2 classic-reject semantics INCLUDING the balance < amount
    # NO-CHARGE arm (all-or-nothing reject — partial capture engages only on
    # basis-qualified proportional charges, never on the flat arm). Intended.
    credits_per_turn: int = 1
    # Spec M2 (D-M2-5, owner-approved rollback hatch): False reverts the chat
    # turn charge to the pre-M2 flat ``credits_per_turn`` (telemetry layers
    # unaffected). Read from PERSONA_API_PROPORTIONAL_CREDITS. R9-315: False also
    # makes delegated voice turns FREE: they have no per-turn floor
    # (D-ORCH-12-08-a), and the floor is all the flat charge is.
    proportional_credits: bool = True
    # Spec M3 (D-M3-9): authoring bills its REAL Sonnet-class token cost through
    # the credit formula, floored here (replaces the pre-M3 flat-1000 per-call fee,
    # which is retired). Infra rides this floor (D-M3-4 amendment), so no separate
    # per-call infra add.
    authoring_credit_floor: int = 1

    # Spec M2 review (reviewer defense-in-depth, adjudicated TAKE): a hard
    # ceiling on the per-turn PROPORTIONAL charge computed in
    # ``TurnCharger.price`` (services/turn_charge.py). A pricing/unit-scale bug (e.g. a
    # resolver returning $/Mtok where cents/1k-tokens was expected — a 10_000x
    # blowup) must never bill a single turn thousands of credits; the clamp
    # applies ONLY to the charged amount — the persisted TurnLog/UsageEntry
    # keeps the verbatim true cost (basis honesty is untouchable, M2 §2), and
    # a WARNING logs both numbers + the basis whenever it actually clamps.
    # ``<= 0`` disables the ceiling (unclamped — the pre-review shape). Read
    # from ``PERSONA_API_MAX_TURN_CREDITS``.
    max_turn_credits: int = 500

    # R9-179 item 3: OpenRouter's free-model request ceiling, per UTC day and
    # ACCOUNT-WIDE, shared by every free-plan user's turn and every background job
    # that runs on a free chain. 1,000 since credits were bought on the account; it
    # was 50 before that, and OpenRouter can change it, so it is a knob rather than a
    # constant. Read by ``FreeModelDailyCounter``, which counts free-model requests
    # per UTC day and logs at 25/50/75 percent (INFO) and 90 percent (WARNING).
    # ``<= 0`` disables the meter entirely (a deployment not on a capped free plan).
    # Read from ``PERSONA_OPENROUTER_FREE_DAILY_CAP``.
    openrouter_free_daily_cap: int = Field(
        default=1000, ge=0, validation_alias="PERSONA_OPENROUTER_FREE_DAILY_CAP"
    )

    # CORS origins allowed to call the API from a browser (spec-09 web app).
    # Comma-separated; the web dev server is http://localhost:3000 by default.
    # Empty disables CORS (server-to-server only). Read from PERSONA_API_CORS_ORIGINS.
    cors_origins: str = "http://localhost:3000"

    # Spec 13 D-13-4: per-deployment workspace root for uploaded images (and
    # later per-persona tool artefacts). Each upload lands at
    # ``<workspace_root>/<owner_id>/<persona_id>/uploads/<digest><ext>`` and is
    # resolved via ``persona.tools._sandbox.resolve_sandbox_path``. Read from
    # ``PERSONA_API_WORKSPACE_ROOT``; defaults to a ``.persona_work`` dir under
    # the process cwd so a clean checkout runs without env setup.
    workspace_root: Path = Field(default_factory=lambda: Path.cwd() / ".persona_work")

    # Spec 29 D-29-3: wall-clock bound on build-time avatar auto-generation.
    # The hook in ``POST /v1/personas`` wraps ``imagegen.generate_avatar`` in
    # ``asyncio.wait_for(..., timeout=avatar_gen_timeout_s)`` so persona-create
    # latency stays bounded (NOT the imagegen provider's 120s ``request_timeout_s``
    # ceiling). On timeout the build fail-softs to ``avatar_url=null`` (D-29-X-
    # fail-soft). Read from ``PERSONA_API_AVATAR_GEN_TIMEOUT_S``.
    avatar_gen_timeout_s: float = Field(default=25.0, gt=0.0)

    def effective_voice_service_url(self) -> str:
        """The voice service base URL the api should call, or ``""`` for none (R9-035).

        An explicit ``PERSONA_VOICE_SERVICE_URL`` always wins. Unset, the COMMUNITY
        edition defaults to the local persona-voice uvicorn on :8001, which is where the
        web client already looks (``packages/web/src/lib/voice/config.ts``) and where the
        community recipe runs it. Cloud keeps ``""`` when unset, so nothing there changes.

        Why: seeded and community personas came up VOICELESS because every voice path
        (create-time auto-pick, the lazy remap, the boot sweep) returns early on an empty
        URL, and nothing in the community setup ever set it. The web talked to :8001 for
        calls while the api believed there was no voice service at all.

        On Windows the community default is ``""`` too: the voice service does not run
        there (Spec WIN T5, D-VOICE-vendor-only), so the voice paths answer at once that
        voice is unavailable instead of dialling a local service that cannot exist. An
        explicit URL to a voice service on another machine still wins.
        """
        if self.voice_service_url:
            return self.voice_service_url
        if self.edition is Edition.community and sys.platform != "win32":
            return "http://localhost:8001"
        return ""

    def effective_in_process_worker(self, *, community_managed: bool) -> bool:
        """The effective in-process-worker switch (Spec K10 D-K10-7).

        An explicit ``PERSONA_API_IN_PROCESS_WORKER`` (``true``/``false``) always
        wins. When unset, default ON for community-on-managed-Postgres (the worker
        is what makes K2 synthesis / K7 consolidation / K8 gist actually run — real
        parity), OFF otherwise (cloud/legacy keep the pre-activation posture).

        This encodes ONLY the default-on policy; the keyless fail-safe is a separate
        downstream gate (the lifespan still requires a ``tier_registry``), so a
        keyless community boot never starts the worker even when this returns True.
        """
        if self.in_process_worker is not None:
            return self.in_process_worker
        return self.edition is Edition.community and community_managed

    def effective_embed_connectors(self) -> bool:
        """Whether to host the connector transports in this process (Spec I1, D-I1-17).

        The explicit ``PERSONA_API_EMBED_CONNECTORS`` or ``False``. Unlike
        :meth:`effective_in_process_worker` there is no edition-derived default: no edition
        is safe to flip automatically, because a cloud flip before the standalone connectors
        app is scaled to zero would put two consumers on one Slack socket / Telegram poller /
        Discord token and double-deliver every message.

        This encodes ONLY the switch. The keyless / engineless fail-safes are separate
        downstream gates in the lifespan (an RLS engine and a runtime factory must exist),
        and a flag-ON boot with no platform configured logs and continues rather than
        failing startup (D-I1-6).
        """
        return bool(self.embed_connectors)

    def stripe_billing_active(self) -> bool:
        """Whether the Stripe billing surface should be constructed (Spec M4, T2a).

        The single dark-flag + edition gate (mirrors ``build_credits_policy``'s edition
        seam): billing is live ONLY in the ``cloud`` edition, with
        ``PERSONA_BILLING_STRIPE_ENABLED`` on, and a secret key present. Community and
        flag-off both construct ZERO Stripe (M4 ships dark until live keys) — the SDK is
        never imported on those paths.
        """
        return (
            self.edition is Edition.cloud
            and self.billing_stripe_enabled
            and bool(self.stripe_secret_key)
        )

    def stripe_price_id(self, plan_code: str) -> str:
        """The configured Stripe Price id for a purchasable plan (Spec M4, T2b).

        Returns the ``PERSONA_STRIPE_PRICE_<PLAN>`` value for ``plus`` / ``pro``, or an
        empty string for a plan that is not a Stripe subscription (``free``) or one
        whose Price id the owner has not configured. The route treats an empty result
        as "not purchasable" (400) — the Price ids stay config, never hardcoded.
        """
        return {"plus": self.stripe_price_plus, "pro": self.stripe_price_pro}.get(plan_code, "")

    def plan_code_for_price(self, price_id: str) -> str | None:
        """The plan a configured Stripe Price id belongs to (Spec M4, T3b — reverse map).

        The webhook resolves the plan from the Price id on the invoice's line or on the
        subscription's item (robust vs event ordering). Returns ``'plus'`` / ``'pro'`` for a
        configured Price, else ``None`` (an empty ``price_id``, or a Price we do not
        recognise → the handler grants nothing, with a WARNING when a customer of ours paid
        for it). Empty config never matches a real (non-empty) Price id.
        """
        if not price_id:
            return None
        if self.stripe_price_plus and price_id == self.stripe_price_plus:
            return "plus"
        if self.stripe_price_pro and price_id == self.stripe_price_pro:
            return "pro"
        return None

    def stripe_price_for_pack(self, pack: str) -> str:
        """The configured Stripe Price id for a PAYG dollar-pack key (Spec M4, T4a).

        ``pack`` is the dollar amount as a string (``'5'`` / ``'10'`` / ``'25'`` / ``'50'``);
        returns the ``PERSONA_STRIPE_PRICE_PACK_<N>`` value, or ``''`` for an unknown /
        unconfigured pack (the route treats it as "not purchasable" → 400).
        """
        return {
            "5": self.stripe_price_pack_5,
            "10": self.stripe_price_pack_10,
            "25": self.stripe_price_pack_25,
            "50": self.stripe_price_pack_50,
        }.get(pack, "")

    @property
    def effective_app_database_url(self) -> str:
        """The DSN the request path connects with (RLS-enforced).

        Prefers ``app_database_url`` (the non-superuser ``persona_app`` role);
        falls back to ``database_url`` for single-role dev. Coerces a stray
        async DSN to the sync psycopg3 dialect (D-07-1).
        """
        url = self.app_database_url or self.database_url
        return url.replace("+asyncpg", "+psycopg")

    @property
    def db_connection_bounds(self) -> DbConnectionBounds:
        """The statement, pool, connect and keepalive bounds every api engine applies (R9-313)."""
        return DbConnectionBounds(
            statement_timeout_ms=self.db_statement_timeout_ms,
            pool_timeout_s=self.db_pool_timeout_seconds,
            connect_timeout_s=self.db_connect_timeout_seconds,
            keepalives_idle_s=self.db_keepalives_idle_seconds,
            keepalives_interval_s=self.db_keepalives_interval_seconds,
            keepalives_count=self.db_keepalives_count,
        )

    @property
    def jwt_algorithms_list(self) -> list[str]:
        """The allowed JWT algorithms as a list."""
        return [a.strip() for a in self.jwt_algorithms.split(",") if a.strip()]

    @property
    def cors_origins_list(self) -> list[str]:
        """The CORS-allowed origins as a list (empty disables CORS)."""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def mcp_adopt_vetted_list(self) -> list[str]:
        """The cloud operator-vetted catalog names a persona may self-adopt (N4-D-6)."""
        return [n.strip() for n in self.mcp_adopt_vetted.split(",") if n.strip()]

    @property
    def mcp_run_vetted_list(self) -> list[str]:
        """The cloud operator-vetted catalog names permitted to RUN per-tenant (N6-D-4)."""
        return [n.strip() for n in self.mcp_run_vetted.split(",") if n.strip()]

    @property
    def skill_github_repos_parsed(self) -> list[GithubRepoSpec]:
        """The configured arbitrary-GitHub BYO skill repos, parsed defensively (R9-040).

        Malformed entries are warned-and-skipped by the parser itself
        (:func:`~persona.skills.sources.github.parse_github_repo_specs`) — this property
        never raises on a bad entry (config load must not fail on an operator typo).
        """
        from persona.skills.sources.github import parse_github_repo_specs

        return parse_github_repo_specs(self.skill_github_repos)
