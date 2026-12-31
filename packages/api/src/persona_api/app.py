"""FastAPI application factory (spec 08, T01).

``create_app()`` is the composition root's entry point. It assembles the app,
registers exception handlers (T02), routers (T07+), middleware, and a lifespan
context that owns the long-lived collaborators — the database engine(s), the
``TierRegistry``, and the toolbox/MCP clients (T10 fills the body; on shutdown it
calls ``await tier_registry.aclose()`` + ``await client.disconnect()`` per the
spec-05/06 lifecycle handoff).

The app is stateless (twelve-factor): all persistent state lives in Postgres.
Single uvicorn worker for v0.1 (S08-4 / D-08-5) — the in-memory run event bus
requires it.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from persona.billing import BillingConfig
from persona.errors import PersonaError
from persona.imagegen import (
    ImageBackend,
    load_image_backend_from_env,
)
from persona.logging import get_logger
from persona.stores.chroma import ChromaBackend
from persona.stores.document_store import DocumentStore
from persona.stores.memory_vectors import WideVectors
from persona.stores.postgres import PostgresBackend
from persona_runtime.chain_report import log_model_chains_at_boot
from persona_runtime.errors import TierNotConfiguredError
from persona_runtime.openrouter_subscription import resolve_openrouter_subscription_mode
from persona_runtime.tier import tier_registry_from_env

from persona_api.background import shutdown as _shutdown
from persona_api.background.delegation_readiness import alert_if_delegated_turns_cannot_run
from persona_api.background.restart_sweep import reconcile_in_flight_on_startup
from persona_api.background.run_worker import RunRegistry
from persona_api.background.shutdown import ShutdownDeadline
from persona_api.billing import build_event_dispatcher
from persona_api.config import APIConfig, Edition
from persona_api.db.audit_factory import build_audit_logger, build_tool_audit_logger
from persona_api.db.community import (
    create_community_schema,
    ensure_owner,
    make_community_engine,
)
from persona_api.db.community_import import maybe_run_community_import
from persona_api.db.community_managed import (
    CommunityDbManager,
    CommunityDbMode,
    resolve_managed_external_url,
    run_migrations,
)
from persona_api.db.engine import create_db_engine
from persona_api.document_worker.admission import DocumentAdmission
from persona_api.document_worker.pool import ProcessDocumentParser
from persona_api.editions import (
    build_credits_policy,
    build_owner_resolver,
    build_stripe_gateway,
    check_cloud_config_guard,
    check_gateway_edition_posture,
    check_per_tenant_mcp_posture,
    check_public_noauth_guard,
)
from persona_api.errors import register_exception_handlers
from persona_api.jobs import JobQueue
from persona_api.jobs.queue import upkeep_queue, worker_can_take_jobs
from persona_api.mcp.fly import HttpxFlyMachinesClient
from persona_api.mcp.fly_runtime import FlyPerTenantMCPRuntime
from persona_api.mcp.runtime_config import FlyRuntimeConfig
from persona_api.mcp.server import SAVE_RATE_LIMIT_KEY, mount_mcp_server, serve_mcp
from persona_api.middleware.rate_limit import RateLimiter, build_rate_limiter
from persona_api.middleware.request_telemetry import RequestTelemetryMiddleware, TelemetryBuffer
from persona_api.middleware.rls_context import make_rls_engine
from persona_api.process_hardening import make_non_dumpable
from persona_api.realtime.channel import UserEventChannel
from persona_api.realtime.live_sessions import ChannelLiveSessions
from persona_api.routes import (
    account_erase,
    approvals,
    artifacts,
    autonomy,
    billing,
    calls,
    clerk_webhook,
    connectors,
    conversations,
    documents,
    files,
    health,
    imagegen,
    initiative_hold,
    mcp_servers,
    me,
    memory,
    models,
    personas,
    runs,
    shared_personas,
    tasks,
    tools,
    uploads,
    voice,
)
from persona_api.sandbox import (
    HostedSandbox,
    SandboxPool,
    SandboxPoolConfig,
    SandboxTemplateConfig,
)
from persona_api.services import erasure_start, persona_service
from persona_api.services.chat_turn_composition import build_chat_turn_registry
from persona_api.services.chat_turn_sink import MessagesTurnSink
from persona_api.services.crisis_help import CrisisHelp
from persona_api.services.document_index import DocumentIndexer
from persona_api.services.erasure_ledger import ErasureLedger
from persona_api.services.flag_report import log_effective_flags
from persona_api.services.free_model_usage import FreeModelDailyCounter
from persona_api.services.hologram_design_service import InlineDesigns
from persona_api.services.model_tiers import build_free_tier_registry
from persona_api.services.notifications_service import file_version_publisher
from persona_api.services.origination_delivery import ChannelDeliverers
from persona_api.services.persona_file_gateway import (
    PersonaFileGateway,
    build_persona_file_gateway,
)
from persona_api.services.runtime_factory import RuntimeFactory
from persona_api.services.turn_log_writer import PostgresTurnLogWriter
from persona_api.services.verb_service_composition import build_conversational_verb_services
from persona_api.services.worker_gate import TASK_LEG_WORK, worker_gate
from persona_api.storage import build_file_storage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable

    from persona.backends.openrouter_catalog import OpenRouterSubscriptionMode
    from persona.stores.backend import Backend
    from persona_runtime.crisis_encoder import CrisisEncoder
    from sqlalchemy import Engine

    from persona_api.services.document_index import (
        LocalDocumentIndexQueue as _LocalDocumentIndexQueue,
    )

__all__ = ["create_app"]


_LOG = get_logger("api.app")


def _compose_image_backend(
    openrouter_subscription_mode: OpenRouterSubscriptionMode | None = None,
) -> ImageBackend | None:
    """Build the image-generation backend at startup (spec 15 T16; spec 25 §2.7).

    Spec 25 T17 fix: delegate to
    :func:`persona.imagegen.load_image_backend_from_env`, which applies the
    D-20-17 four-case precedence — ``PERSONA_IMAGEGEN_MODELS`` (cross-provider
    list, wrapped in a ``MultiModelImageBackend`` for N≥2) wins over the legacy
    ``PERSONA_IMAGEGEN_PROVIDER/MODEL/API_KEY`` triplet, with an INFO log when
    both are set. The pre-fix code read ONLY the triplet, so a MODELS-list
    Setup C config silently fell back to the hard-coded ``openai/gpt-image-1``
    default and 503'd (§2.7).

    When NEITHER form is configured we return ``None`` with a clear
    "not configured" warning (no silent hard-coded default); the route then
    raises :class:`persona.imagegen.ImageGenUnavailableError` → 503 on a
    request that needs the backend (same fail-loud pattern as the Spec 12
    sandbox-pool absence, D-12-5). Any construction-time
    :class:`persona.errors.PersonaError` (missing key, all-slots-unresolved,
    malformed MODELS, unknown provider) is caught so the deployment still
    boots cleanly and chat / runs / authoring routes stay available.
    """
    import os

    models_set = bool(os.environ.get("PERSONA_IMAGEGEN_MODELS", "").strip())
    triplet_key_set = bool(os.environ.get("PERSONA_IMAGEGEN_API_KEY", "").strip())
    if not models_set and not triplet_key_set:
        _LOG.warning(
            "image generation not configured — set PERSONA_IMAGEGEN_MODELS "
            "(cross-provider list) OR the PERSONA_IMAGEGEN_PROVIDER/MODEL/API_KEY "
            "triplet; image generation will return 503 until then"
        )
        return None
    try:
        return load_image_backend_from_env(
            openrouter_subscription_mode=openrouter_subscription_mode
        )
    except PersonaError as exc:
        _LOG.warning(
            "image backend construction failed; image generation will return 503 (reason={reason})",
            reason=str(exc),
        )
        return None


def _file_gateway_for(
    state: object, owner_id: str, persona_id: str, conversation_id: str | None
) -> PersonaFileGateway | None:
    """The persona's file gateway over this app's state (Spec FV0 T15)."""
    return build_persona_file_gateway(
        state, owner_id=owner_id, persona_id=persona_id, conversation_id=conversation_id
    )


def _e2b_api_key_present() -> bool:
    """Whether ``E2B_API_KEY`` is set in the environment.

    The pool is wired only when E2B is reachable (D-12-12 substrate). Dev
    environments without an E2B account boot cleanly without a hosted pool;
    the ``code_execution`` tool surfaces ``SandboxUnavailableError`` to the
    model (D-12-5 no degraded fallback).
    """
    import os

    return bool(os.environ.get("E2B_API_KEY", "").strip())


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup/shutdown for the long-lived collaborators.

    T05 builds the **RLS engine** here — the per-request engine whose pool
    listener structurally scopes every connection (D-08-1); it is the spine the
    auth/route DB access composes through. T10 extends this with the embedder,
    typed stores, and the ``TierRegistry`` (and tears them down — calling
    ``await tier_registry.aclose()`` + ``await client.disconnect()`` per MCP
    client, D-05-4 / spec-06 handoff).
    """
    config: APIConfig = app.state.config
    # R9-170 / sweep part2 N: say what is switched on, once, before anything else starts.
    # Until 2026-09-18 nothing in the process could answer "what is on"; the register that
    # did was built by hand from Fly secrets and code defaults, and local and production
    # had diverged silently for months. One greppable line, no secrets, every flag.
    log_effective_flags(config)
    # R9-213: and which model chains this process was handed. Voice reads its own copy of
    # every list (D-V5-6) and logs the same line, so a partial update shows in two reads.
    log_model_chains_at_boot()
    # The embedder for persona memory population (D-08-8). Lazy: weights load on
    # first encode, not at startup. Shared (thread-safe read path). Built early so
    # the community Chroma memory backend can compose it.
    app.state.embedder = persona_service.default_embedder(config.embedder_model)

    # Spec 33 (Cluster B) + Spec K10 (T2): the persistence backends are
    # edition-selected; within community, ``PERSONA_COMMUNITY_DB_MODE`` selects the
    # legacy SQLite path or the K10 managed-Postgres substrate.
    rls_engine: Engine | None = None
    admin_engine: Engine | None = None
    memory_backend: Backend | None = None
    community_db_manager: CommunityDbManager | None = None
    # R9-143: the managed embedded Postgres URL, kept so the in-process worker can be
    # pointed at the SAME database the api migrated and serves. In this mode
    # ``config.database_url`` is empty by design (D-K10-1: external URL wins, else
    # embedded), and the worker composition fails fast without a DSN.
    community_managed_url: str | None = None
    if config.edition is Edition.community:
        db_mode = CommunityDbMode(config.community_db_mode)
        if db_mode is CommunityDbMode.legacy_sqlite:
            # Zero-infra legacy path (Spec 33): a single SQLite file (no RLS —
            # single owner) + Chroma for typed-memory vectors. No superuser/admin
            # engine; the fixed owner is seeded so the app-table FKs hold (D-33-7 /
            # D-33-8 / D-33-X-owner-seed). DEPRECATED (Spec K10 D-K10-5): retained
            # one release as the auto-import source + rollback target — warn on use.
            _LOG.warning(
                "PERSONA_COMMUNITY_DB_MODE=legacy-sqlite is DEPRECATED (Spec K10 D-K10-5): "
                "the community edition now runs an invisible managed Postgres. This path is "
                "retained one release as the migration source; set PERSONA_COMMUNITY_DB_MODE="
                "auto to move onto managed Postgres."
            )
            rls_engine = make_community_engine(config.community_db_path)
            create_community_schema(rls_engine)
            ensure_owner(
                rls_engine, owner_id=config.community_owner_id, email=config.community_owner_email
            )
            community_memory_dir = Path(config.community_memory_path)
            community_memory_dir.mkdir(parents=True, exist_ok=True)
            memory_backend = ChromaBackend(
                persist_path=community_memory_dir, embedder=app.state.embedder
            )
        else:
            # Spec K10 (D-K10-1/-2/-3/-6/-8): the invisible product-managed Postgres.
            # Resolution order external DATABASE_URL → embedded (D-K10-1); connect as
            # the instance superuser (D-K10-2 — RLS inert, single-owner correctness by
            # the owner predicate); reuse ``make_rls_engine`` (D-K10-6 — the GUC
            # listener is harmless under superuser); run the SAME Alembic chain every
            # boot (D-K10-8); typed memory on Postgres/``memory_chunks`` (D-K10-3).
            external_url = resolve_managed_external_url(db_mode, config.database_url)
            community_db_manager = CommunityDbManager(
                external_url=external_url, base_dir=config.community_managed_db_dir
            )
            managed_url = community_db_manager.start()
            run_migrations(managed_url)
            community_managed_url = managed_url
            rls_engine = make_rls_engine(
                managed_url, pool_size=config.db_pool_size, bounds=config.db_connection_bounds
            )
            # Spec K10 (T8, D-K10-4): auto-import a legacy SQLite + Chroma install on
            # the first managed boot — the legacy-data branching (data present →
            # import-first, then boot managed; absent → fresh embedded). A no-op when
            # no legacy store is found; crash-safe + resumable (D-K10-11). Runs AFTER
            # the schema is migrated (targets exist) and BEFORE ensure_owner (which is
            # idempotent, so an imported owner row is fine).
            maybe_run_community_import(
                sqlite_path=config.community_db_path,
                chroma_path=config.community_memory_path,
                target_engine=rls_engine,
                embedder=app.state.embedder,
            )
            ensure_owner(
                rls_engine, owner_id=config.community_owner_id, email=config.community_owner_email
            )
            memory_backend = PostgresBackend(engine=rls_engine, embedder=app.state.embedder)
    else:
        # Cloud: Postgres + RLS (today's behavior, unchanged).
        if config.effective_app_database_url:
            rls_engine = make_rls_engine(
                config.effective_app_database_url,
                pool_size=config.db_pool_size,
                bounds=config.db_connection_bounds,
            )
            # Spec R2 R2-D-1 (defense-in-depth): now that the rls_engine exists, probe
            # its role — refuse to serve if it is a PostgreSQL superuser (RLS-bypassing),
            # even if the DSN strings differ from ``database_url`` (F-06). Runs before the
            # app accepts a request; the cheap config asserts already ran at ``create_app``.
            check_cloud_config_guard(config, probe_engine=rls_engine)
        # Superuser engine for JIT user provisioning (spec-09 integration): a
        # freshly authenticated Clerk user has no `users` row (webhook mirroring
        # deferred, spec 08), yet everything FKs users.id. The auth dep upserts it
        # via this RLS-bypassing engine. None when no superuser DSN is set.
        admin_engine = (
            create_db_engine(config.database_url, bounds=config.db_connection_bounds)
            if config.database_url
            else None
        )
        if rls_engine is not None:
            memory_backend = PostgresBackend(engine=rls_engine, embedder=app.state.embedder)
    app.state.rls_engine = rls_engine
    # R9-363: the task page's own actions (new task, pickup, reply, resume, retry) ask this
    # right before they queue a leg, and refuse plainly when no live worker would run it.
    app.state.task_leg_gate = (
        worker_gate(rls_engine, TASK_LEG_WORK) if rls_engine is not None else None
    )
    app.state.admin_engine = admin_engine
    # R9-284: the engine an erasure works on. It must see every row the persona left behind,
    # which persona_app cannot once the persona row is gone: the persona_platform engine on
    # hosted, the community engine (no row level security, or a superuser) otherwise.
    app.state.platform_engine = admin_engine if admin_engine is not None else rls_engine
    # Review L7: an engine that cannot write the ledger would accept every persona delete and
    # fail every erasure. Probed once here; /healthz fails readiness on hosted when it cannot.
    app.state.erasure_ledger_writable = (
        ErasureLedger(app.state.platform_engine).can_write()
        if app.state.platform_engine is not None
        else None
    )
    app.state.erasure_ledger_probed_at = time.monotonic()
    if app.state.erasure_ledger_writable is False:
        _LOG.error(
            "OPERATOR ALERT: the platform engine cannot write the erasure ledger; persona and "
            "account deletes will fail until DATABASE_URL is persona_platform with its grants"
        )
    # Spec K10 (D-K10-9): the managed-Postgres lifecycle owner (None unless the
    # community managed path is active). The finally block stops an embedded
    # postmaster on shutdown; external mode makes it a no-op.
    app.state.community_db_manager = community_db_manager
    # Spec 33 (D-33-X-memory-chroma-community): expose the edition's typed-memory
    # backend so the persona-create/update service composes its four typed stores
    # over the edition-appropriate transport (Chroma for community, Postgres for
    # cloud) — never a hardcoded PostgresBackend, which has no ``memory_chunks``
    # table on the community SQLite path.
    app.state.memory_backend = memory_backend
    # A0 (T9): the durable enqueue surface. A JobQueue on the cross-tenant dispatch
    # engine (admin/superuser for v0.1; a job_dispatcher role to harden). Present
    # only when a dispatch engine exists; the persona create/regenerate routes use
    # it iff the in-process worker started below carries the avatar handler
    # (``avatar_queue_available``), in-request BackgroundTasks otherwise.
    _dispatch_engine = admin_engine if admin_engine is not None else rls_engine
    app.state.job_queue = JobQueue(_dispatch_engine) if _dispatch_engine is not None else None
    # R9-469: on SQLite no worker ever runs a task's next step, so resume, pickup, reply and
    # retry on a task an older version accepted answer with the sentence and queue nothing.
    if rls_engine is not None and not worker_can_take_jobs(rls_engine):
        app.state.task_leg_gate = worker_gate(rls_engine, TASK_LEG_WORK)
    app.state.audit_root = Path(config.audit_root)
    # Audit loggers (R5-D-2). Postgres-backed (multi-worker-safe
    # store_audit_events / tool_audit_events) when PERSONA_API_AUDIT_BACKEND=postgres
    # + an engine exists; the JSONL default otherwise (community / single-node
    # byte-unchanged). Built ONCE here and threaded through app.state to every
    # store-mutation / tool-audit site so N workers don't each open the
    # single-writer JSONL hole (S08-4). The background worker selects the SAME
    # backend independently in worker_root (R5-D-2). Mirrors _build_rate_limiter:
    # the tables are non-RLS, so the plain rls_engine (no GUC dependence) is fine.
    app.state.audit_logger = build_audit_logger(config, rls_engine)
    app.state.tool_audit_logger = build_tool_audit_logger(config, rls_engine)
    # Spec 13 D-13-4: workspace root for image uploads + (later) per-persona
    # tool artefacts. Resolved up front so routes/services can rely on it.
    app.state.workspace_root = Path(config.workspace_root)
    app.state.workspace_root.mkdir(parents=True, exist_ok=True)
    # External file storage (R5-D-4). Local (byte-unchanged) by default; S3-generic
    # (Tigris / R2 / MinIO / AWS) when PERSONA_API_STORAGE_BACKEND=s3, lifting the
    # Fly-volume single-Machine pin so artifacts/uploads/images aren't host-pinned.
    # Keyed by the workspace-relative logical key ({owner}/{persona}/{relative}).
    app.state.file_storage = build_file_storage(config, app.state.workspace_root)
    # Spec 29 D-29-3: the wall-clock bound the create hook applies to
    # build-time avatar generation (env: PERSONA_API_AVATAR_GEN_TIMEOUT_S).
    app.state.avatar_gen_timeout_s = config.avatar_gen_timeout_s
    # The hologram designs and the pictures being made in this process's request path (one
    # of each per persona).
    app.state.inline_holograms = InlineDesigns()
    app.state.inline_avatars = InlineDesigns()
    # Rate limiter (§6, D-08-5). Postgres-backed when a non-RLS engine is
    # available; in-memory otherwise. The buckets table is NOT under RLS, so the
    # Postgres store uses a plain (non-listener) engine.
    app.state.rate_limiter = _build_rate_limiter(config, rls_engine)

    # Request telemetry (R5-D-3, §6.3). The buffer + its background flush are built
    # here (the middleware, added in create_app, records into it). NON-RLS table
    # written by a plain platform engine (admin_engine when present, else the
    # rls_engine — the GUC is irrelevant for a non-RLS table), mirroring the sweep
    # / dispatch engine choice. None ⇒ the middleware no-ops (no-DB / disabled).
    app.state.telemetry_buffer = None
    if config.telemetry_enabled:
        _telemetry_engine = admin_engine if admin_engine is not None else rls_engine
        if _telemetry_engine is not None:
            telemetry_buffer = TelemetryBuffer(_telemetry_engine)
            telemetry_buffer.start()
            app.state.telemetry_buffer = telemetry_buffer

    # F3 — DocumentStore builder (Spec 14 T17/T18). Per-request callable so
    # routes/uploads.py + routes/documents.py + routes/conversations.py
    # (cascade-delete) can construct a DocumentStore bound to the RLS-scoped
    # engine. Cross-tenant access is structurally blocked by D-08-1's pool
    # listener; the builder is just the composition wiring. None when no DB
    # engine is configured (test paths override `app.state.build_document_store`
    # with an in-memory fake; see routes/documents.py).
    if memory_backend is not None:
        _document_backend = memory_backend
        app.state.build_document_store = lambda: DocumentStore(backend=_document_backend)
    # Sibling alias for routes/documents.py which reads `sandbox_root` (legacy
    # name from the spec-03 sandbox-path resolver). Same value as
    # `workspace_root`; keeping the alias avoids a route rename ripple.
    app.state.sandbox_root = app.state.workspace_root
    # The agentic-run registry (T11, D-08-5): in-process event bus + task tracker.
    # Single worker (S08-4). Cancelled on shutdown.
    #
    # Within-runtime origination (Spec C0, T7): when enabled, a completed run
    # originates its conclusion as a delivered message (criterion 7). Default OFF
    # (config.within_runtime_origination) → byte-unchanged run behaviour
    # (criterion 10); injected only when explicitly enabled and an RLS engine is
    # present (cloud). The gateway reuses the app's engine + embedder + edition.
    within_runtime_originator = None
    if rls_engine is not None and memory_backend is not None and config.within_runtime_origination:
        from persona_api.services.within_runtime_origination import (
            WithinRuntimeOriginator,
        )

        within_runtime_originator = WithinRuntimeOriginator(
            rls_engine=rls_engine,
            memory_backend=memory_backend,
            edition=config.edition,
            audit_root=app.state.audit_root,
            # R5-D-2: the app-selected audit backend (Postgres when multi-worker).
            audit_logger=app.state.audit_logger,
        )
    # Spec A11 (A11-D-1) — the persistent user-level SSE channel's in-process bus.
    # One per process; its fresh ``epoch`` makes a stale cross-restart Last-Event-ID
    # detectable (A11-D-3). Both editions run in-process today (community SQLite;
    # cloud single Fly Machine), so this bus is the whole fan-out mechanism; a future
    # api/worker split adds a cross-process transport behind the same publish seam.
    # Built HERE (before the run/A4/worker composition) so a background delivery fans out
    # through the channel-backed ``LiveSessionRegistry`` (message.delivered) and a
    # committed notification pings the bell (notification.created) — both live.
    event_channel = UserEventChannel()
    app.state.event_channel = event_channel
    # Spec FV0 T14 (D-FV0-21): every committed file version becomes one ``file.version``
    # event on this channel, through the edit service's ``on_version`` hook.
    app.state.on_file_version = file_version_publisher(event_channel)
    live_sessions = ChannelLiveSessions(event_channel)

    # Spec K2 (T8d): thread the durable ``job_queue`` so a completed agentic run
    # enqueues synthesis (the producer was inert — ``job_queue=None`` — until now).
    # ``None`` keeps the producer a no-op: no dispatch engine, or SQLite, where no worker could
    # ever take the job (R9-469).
    run_registry = (
        RunRegistry(
            rls_engine,
            job_queue=upkeep_queue(app.state.job_queue),
            origination=within_runtime_originator,
            # Spec A11: a completed run's run_terminal notification pings the bell live.
            event_channel=event_channel,
            # Spec M3 (T4a): incremental caller-paid billing + exhaustion cutoff.
            # ``credits_policy`` is set at factory time (create_app), available here;
            # ``cost_source`` uses the static default (the shared resolver is wired
            # later in the lifespan) — OpenRouter actuals still price exactly.
            credits_policy=app.state.credits_policy,
            # Spec M4 T7b: Pro auto-top-up on a per-step capture crossing below $2 (off-loop).
            gateway=app.state.stripe_gateway,
            billing_config=BillingConfig(),
            agentic_floor=config.agentic_credit_floor,
            # R9-313: shutdown gives up on a run that will not end.
            shutdown_timeout_s=config.run_shutdown_timeout_seconds,
        )
        if rls_engine is not None
        else None
    )
    app.state.run_registry = run_registry

    # Detached chat-turn registry (Spec P1 — D-P1-detached-execution): a chat turn
    # now runs in a background task (survives navigation/reload) and is billed on
    # clean completion regardless of client presence (the D-08-6 revision,
    # D-P1-billing-contract). The ``MessagesTurnSink`` persists at-start +
    # checkpoint + finalize; the registry owns the credits deduct. ``None`` when
    # there is no DB engine (the chat path needs one anyway). Cancelled on
    # shutdown (S08-4 single worker; the startup sweep reconciles orphaned
    # ``running`` rows on next boot — T3, D-P1-restart-sweep).
    chat_turn_sink = MessagesTurnSink(rls_engine) if rls_engine is not None else None
    # Spec A4 (composition-root activation): the WORKER side of the contract flow. Built together
    # with the loop-side interpreters (runtime_factory) so a confirmed contract that emits
    # ``task_originated`` is actually created (idempotent + failure-visible) and steering actually
    # steers (cancel-failure surfaces an un-suppressible account). Gated on a real engine +
    # memory backend (the C0 originator needs both); ``None`` in unit/community-keyless paths →
    # the loop's A4 gates run but the worker no-ops, exactly the pre-activation posture.
    #
    # R9-081 / R9-120: the channels a persona can SPEAK FIRST on. One registry per
    # process, created here because everything that originates has to read the same one,
    # and bound further down once the boot knows whether this process hosts connectors.
    # It is late-bound rather than ordered: the connector composition needs the chat turn
    # registry, which needs the origination service, whose notifier needs the channels.
    # ``ensure_bound`` below closes that on the one path every boot takes.
    channel_deliverers = ChannelDeliverers()
    app.state.channel_deliverers = channel_deliverers
    origination_service = None
    task_steering_service = None
    a4_services = None
    if rls_engine is not None and memory_backend is not None:
        from persona_api.services.task_origination_composition import (
            compose_task_origination_services,
        )

        a4_services = compose_task_origination_services(
            rls_engine=rls_engine,
            memory_backend=memory_backend,
            edition=config.edition,
            audit_root=app.state.audit_root,
            live_sessions=live_sessions,
            channels=channel_deliverers,
        )
        origination_service = a4_services.origination
        task_steering_service = a4_services.steering
    # Spec A8 (T6) + Spec A5 (T10): the worker sides of the reschedule and initiative
    # verbs. R9-081: built through the SHARED builder the connector root also calls, so
    # the two processes cannot drift — the connector had these at ``None`` while its
    # runtime happily emitted the verbs, and a user's confirmation did nothing.
    _verb_services = build_conversational_verb_services(rls_engine=rls_engine, config=config)
    task_reschedule_service = _verb_services.reschedule
    initiative_verb_service = _verb_services.initiative
    # R9-079: composed through the SHARED builder the connector service also uses,
    # so the billing set (policy / gateway / floor / proportional / ceiling /
    # markup / queue) is derived from the same APIConfig by the same code on both
    # surfaces — a connector turn is billed exactly like a web-chat turn.
    chat_turn_registry = (
        build_chat_turn_registry(
            sink=chat_turn_sink,
            rls_engine=rls_engine,
            config=config,
            credits_policy=app.state.credits_policy,
            gateway=app.state.stripe_gateway,
            job_queue=app.state.job_queue,
            origination_service=origination_service,
            task_steering_service=task_steering_service,
            task_reschedule_service=task_reschedule_service,
            initiative_verb_service=initiative_verb_service,
            # R9-316: the web chat keeps the streamed text on screen when a turn ends on
            # an error, so an answer that streamed before its write-back was refused was
            # delivered, and is charged once.
            delivers_streamed_text_on_error=True,
        )
        if chat_turn_sink is not None and rls_engine is not None
        else None
    )
    app.state.chat_turn_sink = chat_turn_sink
    app.state.chat_turn_registry = chat_turn_registry

    # Hosted sandbox + pool (spec 12 T08/T09; D-12-12/D-12-17). Built BEFORE
    # the runtime factory so the factory can compose the ``code_execution``
    # tool when the pool is present. Gated on E2B_API_KEY — dev environments
    # without an E2B account boot cleanly; the tool is absent in that case
    # and the model would surface ``SandboxUnavailableError`` if it tried
    # (D-12-5 no degraded fallback).
    # Spec P5: the hosted sandbox template selection (P5-D-3). ``template`` names the
    # owner's custom doc-gen template alias (reportlab + python-pptx baked in, egress
    # still off); ``None`` ⇒ the SDK default ``code-interpreter-v1`` (community/OSS).
    # ``docgen_full_fidelity`` (P5-D-4) is derived from the SAME value and threaded to
    # the runtime factory below — persona-core never reads ``PERSONA_SANDBOX_*``.
    sandbox_template_cfg = SandboxTemplateConfig()
    sandbox_pool: SandboxPool | None = None
    if _e2b_api_key_present():
        pool_cfg = SandboxPoolConfig()
        sandbox_pool = SandboxPool(
            # SDK reads E2B_API_KEY from env (D-12-12); ``template`` selects the
            # custom image (P5) — None keeps the SDK default. Egress stays off
            # regardless (D-12-4; ``allow_internet_access=False`` in _create_sandbox).
            sandbox=HostedSandbox(template=sandbox_template_cfg.template),
            max_per_user=pool_cfg.max_per_user,
            idle_timeout_s=pool_cfg.idle_timeout_s,
            reap_interval_s=pool_cfg.reap_interval_s,
        )
        await sandbox_pool.start()  # spawns the pool-owned background reaper
    app.state.sandbox_pool = sandbox_pool

    # Spec N6 (N6-D-1/3/5): the per-tenant image-MCP runtime (a Fly Machine per
    # (tenant, server)). Built ONLY in cloud, with a Fly app+token configured, AND the
    # operator ack — the startup guard (N6-D-5) refuses cloud+configured without the ack.
    # Community / CLI / unconfigured ⇒ ``None`` (image-runtime servers report not-connected,
    # T6). The reaper sweeps CROSS-TENANT under the admin (RLS-bypassing) engine (N6-D-7a).
    fly_runtime_cfg = FlyRuntimeConfig()
    check_per_tenant_mcp_posture(config, runtime_configured=fly_runtime_cfg.configured)
    app.state.mcp_runtime_max_per_tenant = fly_runtime_cfg.max_per_tenant
    mcp_runtime: FlyPerTenantMCPRuntime | None = None
    if (
        fly_runtime_cfg.configured
        and config.edition is Edition.cloud
        and config.allow_per_tenant_mcp
        and rls_engine is not None
    ):
        import httpx
        from persona.tools.mcp.catalog import MCPCatalog

        from persona_api.mcp import run_policy
        from persona_api.services import catalog_service

        def _is_runnable_image(image: str) -> bool:
            catalog = MCPCatalog(servers={e.name: e for e in catalog_service.merged_mcp_catalog()})
            return image in run_policy.runnable_images(
                edition=config.edition, vetted=config.mcp_run_vetted_list, catalog=catalog
            )

        fly_client = HttpxFlyMachinesClient(
            app=fly_runtime_cfg.fly_app,
            token=fly_runtime_cfg.fly_token.get_secret_value(),
            client=httpx.AsyncClient(),
        )
        mcp_runtime = FlyPerTenantMCPRuntime(
            rls_engine=rls_engine,
            # CROSS-TENANT reaper needs the RLS-bypassing engine (admin), never persona_app.
            bypass_engine=admin_engine if admin_engine is not None else rls_engine,
            fly=fly_client,
            app=fly_runtime_cfg.fly_app,
            port=fly_runtime_cfg.port,
            is_runnable_image=_is_runnable_image,
            idle_timeout_s=fly_runtime_cfg.idle_timeout_s,
            reap_interval_s=fly_runtime_cfg.reap_interval_s,
        )
        await mcp_runtime.start()  # spawns the cross-tenant idle-reaper
    app.state.mcp_runtime = mcp_runtime

    # Spec N7 (D-N7-5): ONE structured startup summary of which MCP mechanisms
    # THIS DEPLOYMENT can actually exercise — an honest, operator-visible
    # complement to the per-request `/v1/mcp-catalog` capabilities block (T2),
    # readable at boot without querying an endpoint. Structured fields only,
    # no secrets: the gateway URL and mirror path are operator deployment
    # config (same trust tier as DATABASE_URL) and fine to log; a gateway
    # bearer token never rides this line.
    from persona.config import PersonaCoreConfig

    from persona_api.mcp.oauth.providers import provider_registry

    _core_config = PersonaCoreConfig()
    if mcp_runtime is not None:
        _runtime_summary = "on"
    elif not fly_runtime_cfg.configured:
        _runtime_summary = "off (reason: unconfigured)"
    elif config.edition is not Edition.cloud:
        _runtime_summary = "off (reason: edition)"
    elif not config.allow_per_tenant_mcp:
        _runtime_summary = "off (reason: ack)"
    else:
        # Configured + cloud + acked but still off (e.g. no RLS engine) — no
        # single-word reason in the D-N7-5 vocabulary (edition|ack|unconfigured)
        # fits; fold into "unconfigured" rather than invent a fourth reason.
        _runtime_summary = "off (reason: unconfigured)"
    _oauth_provider_names = sorted(provider_registry(config))
    _LOG.info(
        "MCP mechanisms: builtin-launcher={builtin}, gateway={gateway}, "
        "per-tenant-runtime={runtime}, byo=on, oauth-providers={oauth}, "
        "mirror={mirror}",
        builtin=",".join(_core_config.mcp_builtin_enabled_parsed) or "none",
        gateway="on" if _core_config.docker_mcp_gateway_url else "off",
        runtime=_runtime_summary,
        oauth=",".join(_oauth_provider_names) or "none",
        mirror=(
            "bundled"
            if _core_config.mcp_mirror_path is None
            else f"volume:{_core_config.mcp_mirror_path}"
        ),
    )

    # Image-generation backend (spec 15 T16). Composed at startup so the
    # route layer can dispatch through ``app.state.image_backend`` without
    # re-reading env vars per request. ``None`` when no provider is
    # configured — the route raises ``ImageGenUnavailableError`` → 503
    # in that case (same dev-friendly graceful-absence shape as the
    # E2B-less sandbox pool).
    # Spec 22 T13/T15: resolve OpenRouter free/paid mode once (probe or env
    # override), then thread it into both the image backend (D-22-20 drop) and
    # the chat TierRegistry (D-22-2 filter). ``None`` when OpenRouter is unused.
    openrouter_mode = resolve_openrouter_subscription_mode()
    app.state.image_backend = _compose_image_backend(openrouter_mode)
    if config.avatar_inline_only:
        # Once-per-boot honesty: the operator opted out of the durable avatar
        # path, so even with a worker carrying the handler, persona avatars run
        # inside the request process and a restart mid-generation loses them.
        _LOG.warning(
            "PERSONA_API_AVATAR_INLINE_ONLY is on; persona avatars run in the request "
            "process and skip the durable queue even when a worker could run them"
        )

    # Runtime composition root (T10): the TierRegistry (app-scoped) + the
    # per-request loop builders. Built only when a model backend is configured
    # AND a DB engine exists; tests override app.state.build_conversation_loop
    # with a scripted loop, so a missing registry doesn't block them.
    runtime_factory: RuntimeFactory | None = None
    crisis_encoder: CrisisEncoder | None = None
    if rls_engine is not None:
        try:
            tier_registry = tier_registry_from_env(openrouter_subscription_mode=openrouter_mode)
        except TierNotConfiguredError:
            tier_registry = None
        # Spec M4 (T5a): the FREE plan's dedicated free-only tier registry — built ONLY in the
        # cloud edition (community is unmetered, no plans → no gating; ``None`` makes
        # ``RuntimeFactory._plan_tier_selection`` short-circuit to the paid tiers, byte-identical).
        # Fail-closed: unconfigured ``PERSONA_FREE_*_MODELS`` ⇒ an EMPTY registry (a free user's
        # turn raises → the graceful T5b response), never a paid fallback. R9-074: the edition
        # condition + the empty warning live in the shared builder the connector service also
        # calls, so no surface can silently ship with plan gating off.
        free_tier_registry = build_free_tier_registry(
            config, openrouter_subscription_mode=openrouter_mode
        )
        if tier_registry is not None:
            from persona_runtime.crisis_encoder import (
                build_crisis_encoder,
                start_crisis_encoder_warmup,
            )
            from persona_runtime.safety_intercept import SafetyInterceptSettings

            # R6 (T8): ONE app-scoped crisis encoder, injected into every chat + agentic
            # loop the factory builds — so all request paths share the SAME composed
            # ``classify_user_message`` (lexical ∪ encoder). Built (lazy) only when the
            # encoder is enabled (an edition may disable it → V11 lexical-only); the model
            # loads at the off-loop warm-up below, never on a user's first turn.
            crisis_encoder = (
                build_crisis_encoder() if SafetyInterceptSettings().encoder_enabled else None
            )
            runtime_factory = RuntimeFactory(
                rls_engine=rls_engine,
                embedder=app.state.embedder,
                crisis_encoder=crisis_encoder,
                tier_registry=tier_registry,
                # Spec M4 (T5a): the free-only registry (cloud) or None (community → no gating).
                free_tier_registry=free_tier_registry,
                # Postgres turn_logs (D-08-7); RLS-scoped via conversations. The
                # served pair on that row also feeds the free-model daily meter
                # (R9-179 item 3), one attribution point, two readers.
                turn_log_writer=PostgresTurnLogWriter(
                    rls_engine,
                    free_model_counter=FreeModelDailyCounter(
                        rls_engine, daily_cap=config.openrouter_free_daily_cap
                    ),
                ),
                audit_root=Path(config.audit_root),
                # R5-D-2: the app-selected audit backend (Postgres when
                # multi-worker). audit_root stays the JSONL fallback.
                audit_logger=app.state.audit_logger,
                tool_audit_logger=app.state.tool_audit_logger,
                # R5-D-4: the storage backend the chat-path workspace persister
                # writes produced artifacts through (local/S3).
                file_storage=app.state.file_storage,
                # Spec 12 T10: pass the hosted sandbox pool (may be None when
                # E2B_API_KEY is unset; factory absents code_execution in that case).
                sandbox_pool=sandbox_pool,
                # Spec 17 D-17-X-bytes-persistence: thread the workspace root
                # so the code_execution tool persists produced files into the
                # served persona workspace + stages intermediate/* cross-turn.
                workspace_root=app.state.workspace_root,
                # Spec 15 T16 + Spec 25 §2.9: thread the image backend so the
                # factory composes ``generate_image`` into the persona's
                # toolbox (the wiring gap diagnosed in Spec 25 §2.9 — the
                # factory + HTTP endpoint had the backend; the per-request
                # toolbox never did). ``None`` ⇒ tool absent (same graceful
                # shape as sandbox_pool).
                image_backend=app.state.image_backend,
                # Spec 30 (D-30-4/6): the credential cipher key for bring-your-own
                # MCP — the factory resolves a persona's assigned BYO servers and
                # connects them SSRF-pinned with the decrypted auth header.
                api_config=config,
                # Spec 33 (D-33-X-creditspolicy-di): the edition's credits policy
                # (metered for cloud, unlimited no-op for community) drives the
                # code_execution deduction.
                credits_policy=app.state.credits_policy,
                # Spec 33 (D-33-X-memory-chroma-community): the edition's typed-
                # memory backend (Chroma for community, Postgres for cloud).
                memory_backend=memory_backend,
                # Spec P5 (P5-D-4): whether the hosted sandbox runs the custom
                # doc-gen template (reportlab + python-pptx present). Computed here
                # from PERSONA_SANDBOX_TEMPLATE; the factory hands it to the
                # document_generation skill assembly so it teaches full pdf/pptx
                # fidelity vs the offline-degrade fallback. Core never reads the env.
                docgen_full_fidelity=sandbox_template_cfg.docgen_full_fidelity,
                # Spec N6 (N6-D-1): the per-tenant image-MCP runtime (None unless cloud +
                # Fly configured + ack). The factory resolves a persona's assigned
                # image-runtime servers through it to per-tenant /mcp URLs (acceptance #4).
                mcp_runtime=mcp_runtime,
                # Spec FV0 T15 (D-FV0-26): the persona's file tools, over this app's file edit
                # service (its ``file.version`` publisher included) and worker pool, read from
                # ``app.state`` at dispatch so the pool composed later in the lifespan is the
                # one used.
                file_gateway_builder=partial(_file_gateway_for, app.state),
                # R9-353: a chat door that hands work to the worker first asks whether a live
                # worker runs it (a failed check lets it queue; on SQLite none ever runs).
                check_worker_presence=True,
            )
            app.state.tier_registry = tier_registry
            # R9-096: the free-plan registry travels WITH the paid one everywhere the paid
            # one goes. Surfaces that resolve a model outside the RuntimeFactory (the voice
            # auto-pick) need both halves to plan-gate; publishing only the paid half is how
            # they ended up ungated.
            app.state.free_tier_registry = free_tier_registry
            app.state.authoring_tier = config.authoring_tier
            app.state.build_conversation_loop = runtime_factory.build_conversation_loop
            app.state.build_agentic_loop = runtime_factory.build_agentic_loop
            # Spec K2 (T8d): expose the graph store on the factory so the
            # ``record_user_fact`` direct-write tool can merge into the user's
            # graph per request (the request-path graph wiring). Built once on the
            # RLS engine; owner-scoped per request via the checkout listener.
            # ``enable_graph_writes`` self-guards on the ENGINE dialect (K5 +
            # R4-C1-7): on a non-Postgres engine (community-on-SQLite) it leaves the
            # store None instead of composing a Postgres-typed store that 500s on
            # first use — so this call is unconditional and the factory decides.
            # A self-hosted community-on-Postgres deploy still gets the full graph.
            runtime_factory.enable_graph_writes(audit_root=app.state.audit_root)
            # Spec K5: expose that same owner-scoped store to the Memory read/edit
            # routes (one instance, one RLS scope per request). ``None`` when the
            # graph isn't composed (no-Postgres engine) ⇒ the Memory area reads as
            # empty + the nav row gates (the routes fall back gracefully).
            app.state.graph_store = runtime_factory.graph_store
            # Spec M3 (T3a): the shared cost-pricing chain (static + OpenRouter
            # catalog) — the image-gen path reads it as its ``cost_source`` to price
            # the token-metered OpenRouter image model (estimate_catalog fallback
            # when the response carries no usage.cost). Absent on an unwired runtime
            # (community) → the image path uses compute_turn_cost's static default.
            app.state.metadata_resolver = runtime_factory.metadata_resolver
            # Spec A6 (T-seam): the shared approval-resolution service — the ONE live path that
            # completes A3's loop (a parked proposal → floor → verbatim replay → resume). Both the
            # approvals inbox and the chat reply path consume it (one floor, one CAS, one durable
            # record → dual-resolution has exactly one winner). It needs the C0 episodic recorder,
            # so it rides ``memory_backend`` (absent on a keyless boot ⇒ the loop stays inert, like
            # within_runtime_origination). Built once + app-scoped; RLS is per-request via the
            # engine's checkout listener, so the closure matches the build_*_loop idiom.
            if memory_backend is not None:
                from persona_api.services.approval_resolution_service import (
                    ApprovalResolutionService,
                )
                from persona_api.services.origination_adapters import approvals_page_url

                _approval_resolution_service = ApprovalResolutionService(
                    engine=rls_engine,
                    factory=runtime_factory,
                    edition=config.edition,
                    memory_backend=memory_backend,
                    audit_root=app.state.audit_root,
                    audit_logger=app.state.audit_logger,
                    # Finding K (completion sweep, part 2): an APPROVE resumes a leg and
                    # writes its checkpoint, so it honours the same configured core budget
                    # the worker's leg path does. One knob, both writers.
                    checkpoint_token_budget=config.task_checkpoint_token_budget,
                    # R9-081: an approval ask belongs in the conversation that raised it,
                    # which may be a Telegram chat.
                    channels=channel_deliverers,
                    approvals_url=approvals_page_url(config),
                    # R9-358: an approval carried out while no worker runs legs says the
                    # task carries on once background work is running again (fails open).
                    check_worker_presence=True,
                )

                def _build_approval_resolver(
                    _svc: ApprovalResolutionService = _approval_resolution_service,
                ) -> ApprovalResolutionService:
                    return _svc

                app.state.build_approval_resolver = _build_approval_resolver
            # R6 (T8): pay the crisis-encoder cold load (~40 s) OFF the event loop at
            # boot, so the first user never pays it (the built-but-inert failure class).
            # Non-blocking: the warm window is fail-soft (encoder score times out → the
            # turn runs lexical-only). The task is held on app.state so it is not GC'd.
            # R9-027 posture: the load rides a dedicated DAEMON thread under a hard
            # deadline (PERSONA_CRISIS_WARMUP_DEADLINE_S, default 120 s) — on deadline
            # the boot serves lexical-only and the load keeps going in the background.
            # /livez and /healthz never consult this task (readiness/liveness never
            # block on warm-up), and the task is cancelled in the finally below so
            # shutdown neither waits for nor joins a stuck load.
            if crisis_encoder is not None:
                app.state.crisis_encoder_warmup = start_crisis_encoder_warmup(crisis_encoder)
        # R9-403: the same crisis check in front of the chat routes, before anything can refuse
        # a message. It shares the loop's encoder; a boot without a model has the word list.
        app.state.crisis_help = CrisisHelp(
            rls_engine, limiter=app.state.rate_limiter, encoder=crisis_encoder
        )

    # Spec K2 (T8d): the CONSUMER. Single-process deploy (D-08-5) ⇒ the durable A0
    # worker + A1 scheduler tick run as an in-process background task. Composes the
    # synthesis handler on the wired ``synthesis_tier`` (the eval-re-run gate's
    # tier, NOT frontier) + A1's leader-gated tick, then runs the claim→execute
    # loop alongside the API. Spec K10 (D-K10-7): the switch is now edition-derived —
    # ON by default for community-on-managed-Postgres (so K2 synthesis / K7
    # consolidation / K8 gist actually RUN — real parity), an explicit env flag still
    # wins. The keyless fail-safe is UNTOUCHED: this also requires an RLS engine +
    # tier registry, so a keyless boot has no worker. Neither has legacy-sqlite, ever:
    # ``start_in_process_worker`` REFUSES a non-Postgres engine (the worker's graph/jobs
    # substrate is Postgres-only). There the app refuses background work with a sentence and
    # queues no upkeep (R9-469).
    in_process_worker = None
    _worker_tier_registry = getattr(app.state, "tier_registry", None)
    _worker_enabled = config.effective_in_process_worker(
        community_managed=community_db_manager is not None
    )
    if (
        _worker_enabled
        and rls_engine is not None
        and runtime_factory is not None
        and _worker_tier_registry is not None
    ):
        from persona.backends.errors import AuthenticationError

        from persona_api.background.worker_root import start_in_process_worker

        try:
            # R9-143: community-on-managed-Postgres has no DATABASE_URL to give the
            # worker; hand it the managed URL for both roles (single owner, instance
            # superuser by design, D-K10-2). Scoped to the worker's copy of the config
            # so nothing else reads a database_url the operator never set.
            worker_config = (
                config.model_copy(
                    update={
                        "database_url": community_managed_url,
                        "app_database_url": community_managed_url,
                    }
                )
                if community_managed_url
                else config
            )
            in_process_worker = start_in_process_worker(
                config=worker_config,
                rls_engine=rls_engine,
                embedder=app.state.embedder,
                tier_registry=_worker_tier_registry,
                # R9-096: the worker's background LLM (episodic summarize, initiative scan,
                # title, synthesis, file-extract) resolves the JOB OWNER's plan, not this
                # process's paid registry. Bound in the same ``rls_engine is not None`` branch
                # this block is guarded by; ``None`` in community = gating off, stated.
                free_tier_registry=free_tier_registry,
                # Spec A4 (composition-root activation): the task-leg tenant + digest hook. The leg
                # runner is the SAME AgenticLoop the chat path uses (the no-bypass guarantee); the
                # digest publisher rides the real C0 sender. ``memory_backend`` present → digest is
                # live; absent → the leg still runs, updates are simply not delivered.
                # (R5: audit_root param removed — the worker selects its audit backend from config.)
                runtime_factory=runtime_factory,
                memory_backend=memory_backend,
                # Spec A11: the in-process worker's background deliveries fan out through the
                # SAME channel the SSE endpoint serves (shared process) → an open tab gets
                # message.delivered live; the raw channel also pings the bell live on a
                # committed executor-missing notification (notification.created). A future
                # api/worker split swaps these for the cross-process transport behind the
                # unchanged seams.
                live_sessions=live_sessions,
                # R9-081: a task digest, an approval ask and a dead-leg account all
                # originate from this worker, so they route through the SAME registry the
                # chat path does. Without it a persona would hand work over on Telegram
                # and report on it only in a web conversation nobody opened.
                channels=channel_deliverers,
                event_channel=event_channel,
                # R9-013: the avatar_generation tenant's substrate. Threading the
                # app's composed image backend + file storage lets the worker
                # register the avatar handler under the SAME avatar_queue_ready
                # gate the create route's producer consults — enqueue iff handler.
                image_backend=app.state.image_backend,
                file_storage=app.state.file_storage,
                # R9-025b: the file_extract tenant's substrate — the SAME hosted
                # sandbox pool the live chat path's code_execution tool acquires
                # from (None when no E2B key is configured; the tenant is then
                # simply not registered, paired with the route's own
                # file_extract_queue_ready gate). workspace_root is always set.
                sandbox_pool=sandbox_pool,
                workspace_root=app.state.workspace_root,
                # D-FV0-31: the background document index, on the app's one indexer
                # thread; the parse port re-reads an older generated file's text.
                document_indexer=app.state.document_indexer,
                document_parser=app.state.document_parser,
                # R9-284: the persona_erase tenant's engine (see app.state.platform_engine).
                platform_engine=app.state.platform_engine,
            )
        except AuthenticationError:
            # Keyless boot (D-K10-7 auto-off): a default tier registry is ALWAYS built,
            # so the presence guard above can't distinguish "has a usable key" — the
            # synthesis/consolidation backends only fail to authenticate here. Boot
            # worker-less rather than crash; producers' enqueues are no-op-consumed
            # until a model key is configured (a wrong/expired key degrades the same
            # honest way, surfaced by this warning).
            _LOG.warning(
                "in-process worker disabled: no usable model API key (keyless boot); "
                "background synthesis/consolidation/gist will not run until a key is set"
            )
            in_process_worker = None
    app.state.in_process_worker = in_process_worker
    # D-FV0-31: who indexes retrieval documents. The jobs system when this process's
    # worker carries ``document_ingest`` (enqueue implies handler), else an in-process
    # queue on the same indexer thread (a community boot without the worker). None when
    # no document store exists at all: nothing could hold the chunks.
    document_index_queue = _build_document_index_scheduler(app, in_process_worker)
    # R9-344: voice enqueues delegated_turn jobs from its own process and cannot see this
    # worker. When a voice service is configured explicitly and no worker here carries the
    # handler (worker off, keyless boot, no tier registry, non-Postgres engine), those jobs
    # would stay queued and never run, so the operator is told now rather than never.
    alert_if_delegated_turns_cannot_run(
        voice_service_url=config.voice_service_url, in_process_worker=in_process_worker
    )
    # R9-284: an erasure whose job died, or whose process stopped mid-way, carries on; a
    # worker-less process keeps sweeping for them (review M2).
    app.state.erasure_resume_task = erasure_start.resume_persona_erasures_on_startup(app.state)
    # R9-284 T9: account erasures run on their own thread (not a job: a job owned by the account
    # would cascade away with it), and every api process sweeps the unfinished ones.
    from persona_api.services.account_erasure_runner import start_account_erasures

    app.state.account_erasure_task = start_account_erasures(app.state)

    # Spec I1 (T2, D-I1-17): host the connector transports IN THIS PROCESS behind
    # PERSONA_API_EMBED_CONNECTORS (default OFF). The standalone connector service runs a
    # second machine whose memory is almost entirely a DUPLICATE model stack; folded, it
    # reuses the engines and RuntimeFactory built above, so one process holds one stack.
    # Import is LAZY and inside this branch (D-I1-1): persona-api declares no dependency on
    # persona-connectors, because connectors depends on api and the reverse edge would be a
    # cycle. Flag OFF ⇒ persona_connectors is never imported at all.
    #
    # RLS posture (R9-123, D-I1-18): ``rls_engine`` is the OWNER-SCOPED engine and must be a
    # role RLS binds (the api's persona_app, already proven non-superuser by the R2-D-1
    # probe above); ``admin_engine`` is the cross-tenant dispatch engine. Swapping them
    # would silently serve one tenant another tenant's data.
    embedded_connectors = None
    # The cross-tenant engine for the pre-auth resolve/redeem reads. Community shares one
    # engine for both roles (single owner, RLS inert), exactly as ConnectorComposition and
    # the JobQueue above do. Cloud must NOT share: falling back to the persona_app engine
    # would make those pre-auth reads RLS-scoped with no owner set, so every inbound would
    # resolve to nothing and the connectors would sit there silently doing nothing. That is
    # fail-closed rather than leaky, but silent either way, so it is refused loudly below.
    _connector_dispatch_engine = admin_engine if admin_engine is not None else rls_engine
    _connector_dispatch_ok = admin_engine is not None or config.edition is not Edition.cloud
    if (
        config.effective_embed_connectors()
        and rls_engine is not None
        and runtime_factory is not None
        and app.state.job_queue is not None
        and _connector_dispatch_ok
        and _connector_dispatch_engine is not None
    ):
        from persona_api.background.connectors_host import (
            mount_connector_routes,
            start_embedded_connectors,
        )

        try:
            embedded_connectors = await start_embedded_connectors(
                config=config,
                rls_engine=rls_engine,
                dispatch_engine=_connector_dispatch_engine,
                runtime_factory=runtime_factory,
                credits_policy=app.state.credits_policy,
                job_queue=app.state.job_queue,
                stripe_gateway=app.state.stripe_gateway,
                # R9-081 / R9-120: ONE registry and ONE origination service in this
                # process. The connector composition binds its deliverers into the
                # registry the api's own notifiers already hold, and reuses the api's A4
                # services rather than building a second set, which is what the ruling's
                # condition rules out. ``a4_services`` is None only on a keyless boot
                # that has no origination at all; then the connectors compose their own.
                channels=channel_deliverers,
                task_origination_services=a4_services,
            )
        except Exception as exc:  # noqa: BLE001 — a connector fault must not down the api
            # D-I1-6, and the same posture as the keyless in-process-worker branch above: a
            # revoked platform token or a platform outage during composition degrades this
            # ONE subsystem, loudly, rather than crash-looping the process that also serves
            # the web app.
            _LOG.error(
                "embedded connectors failed to start ({error}); the api keeps serving without them",
                error=str(exc),
            )
            embedded_connectors = None
        else:
            if embedded_connectors is None:
                _LOG.warning(
                    "PERSONA_API_EMBED_CONNECTORS is on but NO connector platform is "
                    "configured; set a bot token (PERSONA_CONNECTORS_{TELEGRAM,DISCORD,"
                    "SLACK}_BOT_TOKEN), a Twilio channel, or Postmark email. The api "
                    "keeps serving; no connector transport is running."
                )
            elif embedded_connectors.http_app is not None:
                # Spec I1 (T3, D-I1-11 / D-I1-15): serve the connectors' webhook + OAuth +
                # link routes from THIS app on THIS port. The provider registrations pin
                # the paths, so they are mounted verbatim and the cutover stays one DNS
                # record. No second uvicorn: that would be Option B, which was not chosen.
                _mounted = mount_connector_routes(app, embedded_connectors.http_app)
                _LOG.info(
                    "mounted {count} connector routes for: {platforms}",
                    count=_mounted,
                    platforms=", ".join(embedded_connectors.platforms),
                )
    elif config.effective_embed_connectors():
        _LOG.warning(
            "PERSONA_API_EMBED_CONNECTORS is on but the prerequisites are missing "
            "(rls_engine={engine}, runtime_factory={factory}, job_queue={queue}, "
            "cross_tenant_dispatch_engine={dispatch}); connectors are NOT hosted in this "
            "process",
            engine=rls_engine is not None,
            factory=runtime_factory is not None,
            queue=app.state.job_queue is not None,
            dispatch=_connector_dispatch_ok,
        )
    app.state.embedded_connectors = embedded_connectors
    # R9-081 / R9-120, the ONE place this process declares what it can speak on. Every
    # branch above reaches this line: connectors hosted (the composition already bound
    # them), flag off, no platform configured, or a connector that failed to start. The
    # last three bind nothing and SAY so, because "no channels" has to be a statement
    # rather than a missing one.
    channel_deliverers.ensure_bound()
    _LOG.info(
        "origination can reach: {channels}",
        channels=", ".join(sorted(channel_deliverers.snapshot())) or "the web app only",
    )

    # Spec M2 (D-M2-6 + the F5 closure): warm the OpenRouter catalog + the
    # metadata index OFF the event loop at boot, then keep them TTL-fresh.
    # The turn path NEVER fetches (compute_turn_cost resolves with
    # allow_fetch=False) — this task is what makes the catalog arm of the
    # cost estimator actually serve. No key → no client → no task
    # (static-only chain, nothing to warm). Held on app.state so it is not
    # GC'd (the crisis-warmup precedent); cancelled at shutdown below.
    catalog_refresh_task: asyncio.Task[None] | None = None
    if runtime_factory is not None and runtime_factory.catalog_client is not None:
        from persona_api.services.catalog_freshness import run_catalog_refresh_loop

        catalog_refresh_task = asyncio.create_task(
            run_catalog_refresh_loop(
                runtime_factory.catalog_client,
                runtime_factory.openrouter_resolver,
            ),
            name="m2-catalog-freshness",
        )
        app.state.catalog_refresh_task = catalog_refresh_task

    # Restart sweep (Spec P1, D-P1-restart-sweep): BEFORE serving, reconcile any
    # chat turn / run left non-terminal by a previous process's death (their
    # in-process tasks didn't survive — D-08-5 single worker). Runs on the
    # RLS-bypassing engine (admin on cloud / the community engine on sqlite) so it
    # sees every tenant's rows; idempotent. Makes "viewable, not resumable" honest
    # and stops a reattach from spinning on a dead turn/run. R9-022: this is the
    # between-PROCESS half of orphaned-turn recovery (once, at boot); the
    # between-restarts half is the lazy self-heal in chat_service.start_chat_turn.
    _sweep_engine = admin_engine if admin_engine is not None else rls_engine
    if _sweep_engine is not None:
        # R9-318: it also frees the long-op slots this instance's previous process held.
        reconcile_in_flight_on_startup(engine=_sweep_engine, long_op_instance=config.instance_id)

    # Spec V14 (D-V14-13 trigger, T5a): the AUTO-REMAP reconciliation the T4b/T4c
    # batch report flagged as unwired — an API-startup pass that re-picks (or,
    # since T5b, RESTORES from per-provider memory) every persona whose stored
    # voice no longer matches the active TTS provider, in EITHER direction
    # (Cartesia → ElevenLabs or the flip back). GUARDED like the
    # crisis-encoder/catalog-freshness warm tasks above: a plain
    # ``asyncio.create_task`` (NEVER awaited here) so it can never delay
    # serving OR shutdown (the R9-027 lesson — no readiness/request path
    # consults it), held on ``app.state`` so it is not GC'd, and cancelled at
    # shutdown below. ``reconcile_voice_assignments`` does one cheap local
    # persona listing every boot (no network) and pays the catalogue-fetch +
    # (memory-restore or model-pick) cost ONLY for a persona actually stale
    # against the active provider — a boot where every persona already
    # matches does zero catalogue fetches, in either direction (see its
    # docstring; the T5a-era provider-name-based skip was removed in T5b
    # because it made rollback lossy — review finding I1).
    voice_remap_task: asyncio.Task[None] | None = None
    if _sweep_engine is not None and rls_engine is not None:
        from persona_api.services.voice_assignment_service import reconcile_voice_assignments

        async def _run_voice_remap_reconciliation() -> None:
            try:
                await reconcile_voice_assignments(
                    config=config,
                    registry=getattr(app.state, "tier_registry", None),
                    # R9-096: the sweep binds each persona's owner before it picks, so the
                    # plan gate resolves per owner here too.
                    free_tier_registry=getattr(app.state, "free_tier_registry", None),
                    sweep_engine=_sweep_engine,
                    rls_engine=rls_engine,
                )
            except Exception:  # noqa: BLE001 — a boot task must never surface/crash
                _LOG.warning("voice remap reconciliation task failed unexpectedly")

        voice_remap_task = asyncio.create_task(
            _run_voice_remap_reconciliation(), name="v14-voice-remap-reconcile"
        )
        app.state.voice_remap_task = voice_remap_task

    # R9-165: summarise every over-budget skill ONCE at boot (built-ins + the synced
    # mirror), cached by the body's content hash, so a turn that activates a long skill
    # gets the summary the architecture promises instead of a character cut, with no
    # model call on the turn path. Same guard shape as the warm tasks above: a plain
    # ``asyncio.create_task`` never awaited here (a slow small tier cannot delay serving;
    # the first turns simply truncate until it lands), held on ``app.state`` so it is not
    # GC'd, cancelled at shutdown below. A warm cache makes this a no-op per boot.
    skill_summary_task: asyncio.Task[None] | None = None
    if runtime_factory is not None:
        _summary_factory = runtime_factory

        async def _run_skill_summary_warm() -> None:
            try:
                await _summary_factory.warm_skill_summaries()
            except Exception:  # noqa: BLE001 — a boot task must never surface/crash
                _LOG.warning("skill summary warm-up failed unexpectedly")

        skill_summary_task = asyncio.create_task(
            _run_skill_summary_warm(), name="skill-summary-warm"
        )
        app.state.skill_summary_task = skill_summary_task

    try:
        async with serve_mcp(app, runtime_factory):
            yield
    finally:
        # R9-313: the whole teardown spends ONE budget (PERSONA_API_SHUTDOWN_BUDGET_SECONDS, 20 s),
        # so it fits inside the container's 30 s stop grace after uvicorn's own 5 s. Every wait
        # below gives up at the deadline and logs what it left; nothing given up on is lost
        # (a job's lease lapses and it is requeued, a turn or run is reconciled at next boot).
        # persona_api.background.shutdown has the reasoning, and the one thing it cannot bound.
        deadline = ShutdownDeadline(config.shutdown_budget_seconds)
        # Phase 1 (R9-313 round 3): the small steps, together capped so a hung one (a
        # telemetry flush on a dead pool) cannot spend the budget the closers need.
        before = deadline.capped(_shutdown.PRE_CLOSE_CAP_S)
        # R9-027: stop AWAITING the crisis-encoder warm-up first. Cancelling the
        # task ends the awaiting side promptly; the load itself (if still running)
        # continues on its daemon thread and is deliberately NEVER joined (neither
        # here nor by the loop's executor teardown), so a stuck HF download can no
        # longer hang TestClient.__exit__ or a real SIGTERM (the 2026-07-11 CI hang).
        # Spec M2 (D-M2-6): the catalog-freshness poller, before the engines/factory close.
        # Spec V14 (T5a): the one-shot voice remap pass, before the engines it uses close.
        # R9-165: the skill summary warm-up, before the registry it may still call closes.
        await before.cancel(
            {
                "crisis encoder warm-up": getattr(app.state, "crisis_encoder_warmup", None),
                "catalog refresh": catalog_refresh_task,
                "voice remap": voice_remap_task,
                "skill summary warm-up": skill_summary_task,
            }
        )
        # Flush + stop telemetry FIRST so a final drain lands before engines close
        # (R5-D-3; best-effort: it never blocks shutdown on a telemetry write).
        if app.state.telemetry_buffer is not None:
            await before.run({"telemetry flush": app.state.telemetry_buffer.aclose()})
        # R9-284: the periodic erasure sweep of a worker-less process (a finished task where a
        # worker sweeps instead), and the account erasures.
        await before.cancel(
            {
                "erasure resume": getattr(app.state, "erasure_resume_task", None),
                "account erasure": getattr(app.state, "account_erasure_task", None),
            }
        )
        account_erase_runner = getattr(app.state, "account_erase_runner", None)
        if account_erase_runner is not None:
            account_erase_runner.close()  # an erasure cut short resumes at the next start
        # Phase 2 (R9-313): the four slow closers run together, so the worker's drain (12 s
        # on the server) no longer delays the cancel of the runs and chat turns behind it.
        # They get what is left less the final reserve.
        # Spec I1 (D-I1-8): the connector runners still drain HERE, before the runtime
        # factory closes and before either engine is disposed. A transport cancelled
        # after disposal could still be mid-turn against a dead pool; this ordering is
        # load-bearing, and the T2 lifecycle test proves it by exiting a real
        # TestClient context rather than asserting it in a comment.
        closers: dict[str, Awaitable[object]] = {}
        if in_process_worker is not None:
            closers["in-process worker drain"] = in_process_worker.aclose()  # K2 T8d
        if embedded_connectors is not None:
            closers["connector runners"] = embedded_connectors.stop_runners()
        if run_registry is not None:
            closers["agentic runs"] = run_registry.aclose()  # S08-2
        if chat_turn_registry is not None:
            closers["chat turns"] = chat_turn_registry.aclose()  # D-P1-restart-sweep
        # D-FV0-31: the in-process index queue (its documents resume on the next turn that
        # sees them).
        if document_index_queue is not None:
            closers["document index queue"] = document_index_queue.aclose()
        await deadline.run(closers, reserve_s=_shutdown.FINAL_RESERVE_S)
        # R9-313 round 3 (N1): the connectors' HTTP client backs the channel deliverers the
        # worker's jobs send through, so it closes only once the drain above has returned.
        if embedded_connectors is not None:
            await deadline.run(
                {"connector http client": embedded_connectors.close_http()},
                reserve_s=_shutdown.FINAL_RESERVE_S,
            )
        # D-FV0-31: after the drain above, whose jobs and turns use both: the indexer thread
        # is told to stop, and the document parse workers are killed (none run until the
        # first upload).
        app.state.document_indexer.close()
        document_parser = getattr(app.state, "document_parser", None)
        if isinstance(document_parser, ProcessDocumentParser):
            await deadline.run(
                {"document parse workers": document_parser.aclose()},
                reserve_s=_shutdown.FINAL_RESERVE_S,
            )
        # Phase 3: the reserve. The sandbox pool first: an E2B sandbox not destroyed keeps
        # billing until E2B's own timeout.
        if sandbox_pool is not None:
            # Cancels the reaper, drains sessions, closes substrate
            # (D-12-12 Gate 4 mid-exec-kill cleanliness inherits).
            await deadline.run({"sandbox pool": sandbox_pool.aclose()})
        if mcp_runtime is not None:
            # Spec N6: cancel the cross-tenant idle-reaper
            await deadline.run({"mcp runtime": mcp_runtime.aclose()})
        if runtime_factory is not None:
            # tier_registry.aclose() + MCP disconnect (D-05-4)
            await deadline.run({"runtime factory": runtime_factory.aclose()})
        if admin_engine is not None:
            admin_engine.dispose()
        if rls_engine is not None:
            rls_engine.dispose()
        # Spec K10 (D-K10-9): stop an embedded managed Postgres AFTER the engine
        # pools are disposed (connections closed first). Best-effort + a no-op in
        # external mode; a teardown failure never crashes shutdown.
        if community_db_manager is not None:
            community_db_manager.stop()


def create_app(config: APIConfig | None = None) -> FastAPI:
    """Build and return the FastAPI application.

    Args:
        config: An :class:`APIConfig`. Defaults to one loaded from the
            environment. Injected in tests to override DSNs/auth knobs.
    """
    # R9-258 (D-ORCH-11-18-g): first, before anything is built. This process holds
    # every api secret in its env and shares its uid and PID namespace with the
    # built-in MCP children and the document parse workers (F5, second document review);
    # non-dumpable, its memory and /proc/<pid>/environ are closed to them.
    make_non_dumpable()
    config = config or APIConfig()

    # Spec 33 D-33-4: refuse to start a community/no-auth process on a public
    # bind unless explicitly opted in — fail-safe before any collaborator wiring.
    check_public_noauth_guard(config)
    # Spec R2 R2-D-1: refuse to start a misconfigured cloud deploy (authless / superuser
    # request path / no JWT audience). The pure-config asserts run here, before any engine
    # exists; the is_superuser probe leg runs in ``_lifespan`` once the rls_engine is built.
    check_cloud_config_guard(config)
    # Spec N1 D-N1-7: refuse to start cloud with a Docker MCP Gateway URL unless the
    # operator acknowledges the vetted-shared-across-tenants posture (community: no gate).
    check_gateway_edition_posture(config)

    app = FastAPI(
        title="Persona API",
        version="0.8.0",
        summary="Hosted service for building and running typed-memory AI personas.",
        lifespan=_lifespan,
    )
    app.state.config = config

    # Spec 33 (D-33-1): the edition seams, selected once here. Stateless, so set
    # at factory time (available even when the lifespan hasn't run, e.g. unit
    # tests that hit the app without TestClient's lifespan).
    app.state.owner_resolver = build_owner_resolver(config)
    app.state.credits_policy = build_credits_policy(config)
    # Spec M4 (T2a): the Stripe gateway, set at factory time (like the edition seams).
    # ``None`` on a community / flag-off boot — every billing route 404s then, and the
    # ``stripe`` SDK is never imported (M4 ships dark until live keys).
    app.state.stripe_gateway = build_stripe_gateway(config)
    # R9-284 T9: built by the lifespan on cloud (start_account_erasures); ``None`` until then.
    app.state.account_erase_runner = None
    # Spec M4 (T3a): the webhook event router (T3b's lifecycle handlers). Cheap + SDK-free.
    app.state.webhook_dispatcher = build_event_dispatcher()
    # Spec M4 (T3b): the webhook's cross-tenant READ-ONLY resolution engine — a factory-time
    # default (the lifespan overrides it with the real admin engine at startup). Declared here
    # so the attribute always exists (a no-lifespan unit test never touches it).
    app.state.admin_engine = None
    # R5-D-4: the file-storage backend, set at factory time (stateless, like the
    # edition seams) so routes that read ``app.state.file_storage`` work even when
    # the lifespan hasn't run (tests hitting the app without TestClient's lifespan).
    # The lifespan re-affirms it from ``app.state.workspace_root`` (same value).
    app.state.file_storage = build_file_storage(config, Path(config.workspace_root))
    # D-FV0-31: the one port every untrusted document parse goes through (upload and the
    # whole-inject re-parse alike): a pool of limited, killable worker processes. Workers
    # start on first use, so building the app starts no process.
    # F2 (second review): per-owner admission (upload leases, the worker-time budget,
    # the cooldown) is one injected service, shared by the pool and the upload route.
    app.state.document_admission = DocumentAdmission()
    app.state.document_parser = ProcessDocumentParser(admission=app.state.document_admission)
    # D-FV0-31: the one thread every document-index slice runs on (niced, one core), and the
    # scheduler the lifespan picks. Until the lifespan runs there is no scheduler, and an
    # upload stays ``pending`` until a turn picks it up.
    app.state.document_indexer = DocumentIndexer()
    # Fourth review finding 5: the embedder's first encode happens on a normal-priority
    # thread, so its helper threads are not created at the indexer's niceness.
    app.state.document_indexer.warm_up_with(lambda: _warm_embedder(app))
    app.state.document_index_scheduler = None

    # Spec R7 (R7-D-4/6): the per-user concurrency caps ride the same edition seam —
    # ``cloud`` enforces the configured caps, ``community`` no-ops (0 = unlimited; the
    # helper takes no lock / writes no row, so the single-owner SQLite self-host path
    # is untouched). Effective values are read from ``app.state`` by the entry points
    # (chat/agentic long-op admission; imagegen/voice bounded slots).
    _cloud = config.edition is Edition.cloud
    app.state.max_concurrent_long_ops = config.max_concurrent_long_ops_per_user if _cloud else 0
    # R9-318: the instance every long-op slot is stamped with, for the next boot's sweep.
    app.state.long_op_instance = config.instance_id
    app.state.max_concurrent_bounded_ops = (
        config.max_concurrent_bounded_ops_per_user if _cloud else 0
    )

    register_exception_handlers(app)

    # CORS for the spec-09 web app (browser → API is cross-origin). Bearer auth
    # (no cookies) → allow_credentials=False; expose the rate-limit headers so the
    # browser client can read them. Origins from PERSONA_API_CORS_ORIGINS.
    if config.cors_origins_list:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.cors_origins_list,
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=[
                "X-RateLimit-Limit",
                "X-RateLimit-Remaining",
                "X-RateLimit-Reset",
                "Retry-After",
                conversations.TURN_MESSAGE_ID_HEADER,
            ],
        )

    # Request telemetry (R5-D-3, §6.3). Records one buffered, fail-soft row per
    # request into request_telemetry — off the hot path. Added here; the buffer it
    # writes to is built in the lifespan (present only when a platform engine
    # exists), so the middleware no-ops until then + when telemetry is disabled.
    if config.telemetry_enabled:
        app.add_middleware(RequestTelemetryMiddleware)

    # Routers are registered as they land (T07 personas, T08 conversations,
    # T11 runs, T12 me/health, T13 tools). Kept as an explicit include list so
    # the surface is visible in one place.
    _register_routers(app)
    app.state.shared_personas = shared_personas.check_shared_personas_config(config)
    mount_mcp_server(app, config)

    return app


def _warm_embedder(app: FastAPI) -> None:
    """Load the app's search models, if it has them (the indexer's warm-up)."""
    embedder = getattr(app.state, "embedder", None)
    if embedder is not None:
        embedder.encode(["warm up"])
    WideVectors().warm()


def _build_document_index_scheduler(
    app: FastAPI, in_process_worker: object | None
) -> _LocalDocumentIndexQueue | None:
    """Pick the document index's scheduler (D-FV0-31); return the local queue to close.

    The jobs system when the in-process worker carries ``document_ingest``; else, when a
    document store exists, an in-process queue on the same indexer thread, started here.
    """
    from persona.stores.document_store import DocumentStore  # noqa: PLC0415

    from persona_api.services.document_index import (  # noqa: PLC0415
        DOCUMENT_INDEX_JOB_TYPE,
        DocumentIndexDeps,
        InMemoryIndexQuota,
        JobDocumentIndexScheduler,
        install_statement_bound,
    )
    from persona_api.services.document_index import (  # noqa: PLC0415
        LocalDocumentIndexQueue as _LocalQueue,
    )

    job_types: frozenset[str] = getattr(in_process_worker, "job_types", frozenset())
    if DOCUMENT_INDEX_JOB_TYPE in job_types and app.state.job_queue is not None:
        app.state.document_index_scheduler = JobDocumentIndexScheduler(
            app.state.job_queue, app.state.file_storage
        )
        return None
    memory_backend = getattr(app.state, "memory_backend", None)
    if memory_backend is None:
        app.state.document_index_scheduler = None
        return None
    from persona_api.services.notifications_service import (  # noqa: PLC0415
        publish_sidebar_changed,
    )

    event_channel = getattr(app.state, "event_channel", None)
    install_statement_bound(getattr(memory_backend, "_engine", None))

    def _indexed(owner_id: str) -> None:
        publish_sidebar_changed(event_channel, owner_id=owner_id, reason="document.indexed")

    queue = _LocalQueue(
        DocumentIndexDeps(
            file_storage=app.state.file_storage,
            document_store=lambda: DocumentStore(backend=memory_backend),
            indexer=app.state.document_indexer,
            quota=InMemoryIndexQuota(),
            parser=app.state.document_parser,
            on_finished=_indexed,
        )
    )
    queue.start()
    app.state.document_index_scheduler = queue
    _LOG.info("document index runs from the in-process queue (no jobs worker carries it)")
    return queue


def _build_rate_limiter(config: APIConfig, rls_engine: Engine | None) -> RateLimiter:
    """The §6 limiter, with the limits that only this app needs."""
    return build_rate_limiter(
        config,
        rls_engine,
        per_endpoint={
            SAVE_RATE_LIMIT_KEY: config.rate_limit_messages,
            shared_personas.INVITE_RATE_LIMIT_KEY: shared_personas.INVITE_RATE_LIMIT,
        },
    )


def _register_routers(app: FastAPI) -> None:
    """Include all route modules. Extended task-by-task in Phase 5."""
    app.include_router(personas.router)
    app.include_router(conversations.router)
    app.include_router(initiative_hold.router)  # D-ORCH-11-18-u: "fine to bring this up"
    app.include_router(calls.router)  # spec V9: voice-call history
    app.include_router(runs.router)
    app.include_router(me.router)
    app.include_router(account_erase.router)  # R9-284 T9: POST /v1/me/erase (cloud only)
    app.include_router(clerk_webhook.router)  # R9-284 T9: Clerk user.deleted (cloud only)
    app.include_router(health.router)
    app.include_router(tools.router)
    app.include_router(documents.router)
    app.include_router(uploads.router)
    app.include_router(imagegen.router)
    app.include_router(artifacts.router)
    app.include_router(files.router)  # Spec FV0 T13: files, versions, edits, rollback
    app.include_router(mcp_servers.router)  # spec 30: bring-your-own MCP
    app.include_router(memory.router)  # spec K5: the knowledge-graph UI ("Memory")
    app.include_router(connectors.router)  # spec C6: connector management front-door
    app.include_router(approvals.router)  # spec A6: the approvals inbox (dual-resolution twin)
    app.include_router(autonomy.router)  # spec A6: the morning review (the shared digest)
    app.include_router(tasks.router)  # spec A6: the tasks read surface (list / detail / audit)
    app.include_router(models.router)  # spec M1: model catalog — curated shortlist + browse-all
    app.include_router(voice.router)  # R9-025a: tts/stt proxy — read-aloud + mic dictation
    app.include_router(shared_personas.router)  # shared personas (no way in when off)
    app.include_router(billing.router)  # spec M4: Stripe billing (gated dark; 404 when off)
