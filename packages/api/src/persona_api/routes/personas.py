"""Persona CRUD + LLM-assisted authoring routes (spec 08, T07, §5.1).

Every route depends on ``get_current_user`` (which sets the RLS contextvar, so
the service's engine transactions are tenant-scoped — D-08-1) and reads the
RLS engine + embedder from ``app.state`` (attached by the lifespan). The
business logic lives in the services; the routes are thin.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from persona.billing import BillingConfig, credits_charged
from persona.errors import PersonaError
from persona.imagegen import (
    ContentRejectedError,
    ImageGenError,
    ImageGenUnavailableError,
    SyntheticPersonaHasNoPortraitError,
    craft_avatar_prompt,
    wants_generated_portrait,
)
from persona.logging import get_logger
from persona.schema.persona import PersonaHologram, PersonaPresentation
from persona.tools.audit import JSONLToolAuditLogger, ToolAuditEvent
from persona_runtime.routing import tier_for
from pydantic import ValidationError

from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.config import Edition
from persona_api.db.engine import rls_connection
from persona_api.errors import (
    CreditsExhaustedError,
    DailySpendCapExceededError,
    ModelBackendUnavailableError,
    RateLimitExceededError,
    RefinementLimitError,
)
from persona_api.imagegen import service as imagegen_service
from persona_api.jobs.handlers.avatar import (
    avatar_billing_key,
    avatar_queue_available,
    avatar_status_from_job,
    enqueue_avatar_generation,
    latest_avatar_job,
)
from persona_api.jobs.handlers.hologram import (
    enqueue_hologram_create,
    enqueue_hologram_remake,
    hologram_queue_available,
    hologram_status,
)
from persona_api.middleware.rate_limit import rate_limit
from persona_api.middleware.rls_context import current_user_id
from persona_api.routes._params import PersonaIdPath
from persona_api.routes._runtime_guard import require_model_backend, require_plan_model_backend
from persona_api.schemas import (
    AuthoringDraft,
    AuthorPersonaRequest,
    AvatarRegenerateResult,
    CreatePersonaRequest,
    GrantToolRequest,
    HologramDesignAccepted,
    PersonaCapabilities,
    PersonaDetail,
    PersonaErasureAccepted,
    PersonaMemoriesResponse,
    PersonaSpecialitySummary,
    PersonaSummary,
    RefinePersonaRequest,
    SetConsentRequest,
    SetSkillConsentRequest,
    ToolRecommendationResponse,
    UpdatePersonaRequest,
)
from persona_api.services import (
    audit_service,
    authoring_service,
    avatar_billing,
    catalog_service,
    consent_service,
    erasure_start,
    hologram_design_service,
    memory_service,
    notifications_service,
    persona_service,
    skill_consent_service,
    tool_consent_service,
    voice_assignment_service,
)
from persona_api.services.llm_usage_collector import UsageCollectingBackend, collect_llm_usage
from persona_api.services.model_override import build_override_backend
from persona_api.services.provenance import avatar_ai_generated_from_source
from persona_api.services.recommender_billing import recommender_cost
from persona_api.yaml_reader import read_yaml

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from persona.backends import ChatBackend
    from persona.schema.skills import SkillSpec
    from persona_runtime.tier import TierRegistry

    from persona_api.jobs.handlers.avatar import AvatarStatus
    from persona_api.jobs.handlers.hologram import HologramStatus
    from persona_api.schemas.responses import ToolRecommendation

# The 3-round refinement cap (D-10-5): the UI owns the counter, the server is
# the backstop. `round` is the count of refinements already applied.
_MAX_REFINE_ROUNDS = 3


def _authoring_sampling(request: Request) -> authoring_service.AuthoringSampling:
    """Build the creative-draft sampling from env-configured API settings.

    Temperature is the primary creativity lever; ``top_p`` / ``top_k`` are
    optional (``None`` ⇒ provider default). The repair retry stays deterministic
    inside the service regardless (D-10-3).
    """
    config = request.app.state.config
    return authoring_service.AuthoringSampling(
        temperature=config.authoring_temperature,
        top_p=config.authoring_top_p,
        top_k=config.authoring_top_k,
    )


#: Fallback avatar-gen wall-clock bound if app.state didn't thread the config
#: value (e.g. a test that builds the app without the Spec-29 lifespan line).
#: The authoritative value is ``APIConfig.avatar_gen_timeout_s`` (D-29-3).
_DEFAULT_AVATAR_GEN_TIMEOUT_S = 25.0

_LOG = get_logger("routes.personas")

router = APIRouter(prefix="/v1/personas", tags=["personas"])


def _tier_registry(request: Request) -> TierRegistry | None:
    """Return the app-scoped :class:`TierRegistry` if the runtime is wired.

    The composition root (``app.py`` lifespan) mounts ``app.state.tier_registry``
    when a runtime backend is configured. Tests that don't wire the runtime
    leave the attribute unset; the persona-detail surface stays usable and
    just omits :attr:`PersonaDetail.capabilities`.
    """
    return getattr(request.app.state, "tier_registry", None)


def _capabilities_from_registry(
    tier_registry: TierRegistry | None,
) -> PersonaCapabilities | None:
    """Hydrate :class:`PersonaCapabilities` from the runtime registry.

    Returns ``None`` if the registry was not wired (test paths / composition
    roots without a runtime). At v0.1 capability is deployment-derived per
    D-F3-X-deployment-vs-persona-capability-framing — the same answer applies
    to every persona under a given deployment because the registry is
    app-scoped. Reads through the public
    :meth:`TierRegistry.supports_vision_for` contract
    (D-F3-X-tier-registry-public-contract) so capability-matrix migrations
    don't ripple here.
    """
    if tier_registry is None:
        return None
    tier_names = tier_registry.configured_tier_names
    vision = any(tier_registry.supports_vision_for(name) for name in tier_names)
    return PersonaCapabilities(vision=vision, configured_tiers=tier_names)


def _tools_from_yaml(yaml_str: str) -> list[str]:
    """Best-effort extraction of the ``tools`` allow-list from a persona YAML string.

    A lightweight ``safe_load`` (not a full schema parse) just to read the allow-list for the
    N2 unavailable-server flag; any malformed/odd shape yields ``[]`` (the flag degrades to
    "nothing to report", never raising on a persona-detail read).
    """
    import yaml

    try:
        data = read_yaml(yaml_str)
    except yaml.YAMLError:
        return []
    if not isinstance(data, dict):
        return []
    tools = data.get("tools")
    return [str(t) for t in tools] if isinstance(tools, list) else []


def _wants_portrait(yaml_str: str, *, persona_id: str, owner_id: str) -> bool:
    """Does this persona get a drawn portrait at all? (R9-155)

    The route-side reader for the two gates that hold a YAML string rather than
    a loaded persona (create, regenerate). It loads through the SAME loader and
    asks the SAME predicate the generator's backstop uses, deliberately: a
    lightweight second parse here, reading ``form`` out of the raw mapping,
    would be a second implementation of the rule, which is the defect R9-155 is
    about, one layer down.

    Degrades to ``True`` on a YAML that will not load, which is exactly what
    every persona did before this field existed. An unloadable persona has
    bigger problems than its avatar, and the generator declines anyway if it
    turns out to be synthetic.
    """
    try:
        persona = persona_service.load_persona_from_yaml(
            yaml_str, persona_id=persona_id, owner_id=owner_id
        )
    except (PersonaError, ValidationError):
        return True
    return wants_generated_portrait(persona.identity)


def _presentation_from_yaml(yaml_str: str) -> PersonaPresentation | None:
    """The persona's authored presentation, for the detail surface (R9-155).

    Read through the real model so the API cannot report a shape the schema
    would reject, and ``None`` on anything that will not parse: a persona
    detail must still render for a document that is having a bad day, and the
    editor shows the raw YAML alongside this anyway.
    """
    import yaml

    try:
        identity = read_yaml(yaml_str).get("identity")
    except (AttributeError, yaml.YAMLError):
        return None
    if not isinstance(identity, dict) or not isinstance(identity.get("presentation"), dict):
        return None
    try:
        return PersonaPresentation.model_validate(identity["presentation"])
    except ValidationError:
        return None


def _persona_detail(
    row: dict[str, object],
    *,
    tier_registry: TierRegistry | None,
    conversation_count: int = 0,
    tasks_run_count: int = 0,
    memory_count: int = 0,
    avatar_status: AvatarStatus | None = None,
    hologram_status: HologramStatus | None = None,
) -> PersonaDetail:
    avatar = row.get("avatar_url")
    consent = row.get("consent_to_auto_dispatch")
    yaml_str = str(row["yaml"])
    # Spec R3 (R3-D-4 / Art. 50): derive the recipient-facing disclosure from the
    # stored provenance signal — never guessed. 'generated' → AI-generated (True),
    # 'uploaded' → not (False), NULL/unknown → None (legacy rows; no claim).
    avatar_source = row.get("avatar_source")
    avatar_src = str(avatar_source) if avatar_source is not None else None
    avatar_ai_generated = avatar_ai_generated_from_source(avatar_src)
    return PersonaDetail(
        id=str(row["id"]),
        yaml=yaml_str,
        schema_version=str(row["schema_version"]),
        avatar_url=str(avatar) if avatar is not None else None,
        avatar_source=avatar_src,
        avatar_ai_generated=avatar_ai_generated,
        avatar_status=avatar_status,
        presentation=_presentation_from_yaml(yaml_str),
        hologram=persona_service.hologram_from_yaml(yaml_str),
        hologram_status=hologram_status,
        capabilities=_capabilities_from_registry(tier_registry),
        consent_to_auto_dispatch=bool(consent) if consent is not None else None,
        consent_updated_at=row.get("consent_updated_at"),  # type: ignore[arg-type]
        created_at=row["created_at"],  # type: ignore[arg-type]
        updated_at=row["updated_at"],  # type: ignore[arg-type]
        conversation_count=conversation_count,
        tasks_run_count=tasks_run_count,
        memory_count=memory_count,
        # N2-D-4 surface c: flag enabled MCP servers no longer in the available catalog.
        unavailable_mcp_servers=catalog_service.unavailable_enabled_mcp_servers(
            _tools_from_yaml(yaml_str)
        ),
    )


def _emit_avatar_build_audit(
    audit: JSONLToolAuditLogger,
    persona_id: str,
    *,
    reason: str,
    detail: str | None = None,
) -> None:
    """Emit the build-hook's own fail-soft audit (backend-absent / timeout / unexpected).

    Covers the two outcomes ``generate_avatar`` cannot reach (no backend
    configured, and the wall-clock timeout that cancels it mid-flight) plus a
    defensive catch-all. The generation-specific outcomes (hard-line / provider
    rejection / provider error) are audited inside ``generate_avatar`` itself.
    Tagged zero-cost system event (D-29-2), JSONL, no migration.

    ``reason="synthetic_persona"`` (R9-155) is recorded as an error on purpose
    even though declining is the right outcome for that persona: the callers
    gate before they get here, so reaching this line means a gate was missed,
    and an operator counting errors should see that.

    A write that fails is logged, because the hook must never raise.
    """
    metadata: dict[str, str] = {
        "outcome": "error",
        "reason": reason,
        "system_initiated": "true",
        "credits_charged": "0",
    }
    if detail is not None:
        metadata["detail"] = detail
    try:
        audit.emit(
            ToolAuditEvent(
                timestamp=datetime.now(UTC),
                persona_id=persona_id,
                tool_name="generate_avatar",
                action="execute",
                resource="build_hook",
                is_error=True,
                metadata=metadata,
            )
        )
    except Exception as exc:  # noqa: BLE001 - see the docstring
        _LOG.warning("avatar audit write failed", persona_id=persona_id, error=type(exc).__name__)


async def _maybe_generate_avatar(
    request: Request,
    *,
    owner_id: str,
    persona_id: str,
    yaml_str: str,
    billing_key: str | None = None,
) -> None:
    """Build-time avatar auto-generation hook (Spec 29 D-29-3, fail-soft).

    The in-request path, taken when no worker in this process carries the
    durable avatar handler (``avatar_queue_available``). Runs after the persona
    row is committed, only when the builder supplied no avatar (the caller
    guards on ``body.avatar_url is None``). Crafts a demographic-safe prompt
    (D-29-1), generates through the build-time entry bounded by
    ``avatar_gen_timeout_s`` (D-29-3) and paid by the owner under ``billing_key``
    (the create-time key when ``None``; a regeneration passes its own), and on
    success points ``avatar_url`` at the served uploads path. **Every
    failure mode fail-softs to ``avatar_url=null`` and audits — this coroutine
    never raises into the create path** (D-29-X-fail-soft): a persona must never
    fail to exist because its avatar could not be drawn. F1's default renders
    until one is set.
    """
    state = request.app.state
    # R5-D-2: the app-selected tool-audit backend (Postgres when multi-worker),
    # falling back to the JSONL default for test overrides that set no logger.
    audit = getattr(state, "tool_audit_logger", None) or JSONLToolAuditLogger(state.audit_root)

    # Backend absent (no PERSONA_IMAGEGEN_API_KEY) → fail-soft + audit.
    backend = getattr(state, "image_backend", None)
    if backend is None:
        _emit_avatar_build_audit(audit, persona_id, reason="backend_not_configured")
        return

    timeout_s = getattr(state, "avatar_gen_timeout_s", _DEFAULT_AVATAR_GEN_TIMEOUT_S)
    # The owner pays (Spec M3, D-M3-11), through the same seam the queue's generator uses.
    payment = avatar_billing.AvatarPayment(
        credits_policy=getattr(state, "credits_policy", None),
        rls_engine=state.rls_engine,
        cost_source=getattr(state, "metadata_resolver", None),
        image_credit_floor=getattr(getattr(state, "config", None), "image_credit_floor", 1),
        owner_id=owner_id,
        billing_key=billing_key or avatar_billing_key(persona_id),
    )

    shown = False
    try:
        # Re-parse the just-validated YAML to reach identity.
        persona = persona_service.load_persona_from_yaml(
            yaml_str, persona_id=persona_id, owner_id=owner_id
        )
        result = await asyncio.wait_for(
            imagegen_service.generate_avatar(
                file_storage=state.file_storage,
                backend=backend,
                user_id=owner_id,
                persona_id=persona_id,
                prompt=craft_avatar_prompt(persona.identity),
                audit_logger=audit,
                payment=payment,
            ),
            timeout=timeout_s,
        )
        workspace_path = result.images[0].workspace_path if result.images else None
        # Store the bare workspace ref (``uploads/<blake2b>.<ext>``), NOT the full
        # route path. The uploads GET route requires Bearer auth + RLS, so the web
        # renders it through the authed-image hook (useAuthedImageBlobUrl), which
        # builds ``{API}/v1/personas/{id}/uploads/{workspace_path}`` itself. Storing
        # the full ``/v1/...`` path made the browser <img> hit the web origin
        # (relative) and get a 404, and it would 401 even at the API origin (no Bearer).
        if workspace_path:
            shown = persona_service.set_avatar_url(
                rls_engine=state.rls_engine, persona_id=persona_id, avatar_url=workspace_path
            )
            # Paid for only now: not when the write failed, and not when the persona was
            # deleted meanwhile, because then nobody ever sees the picture.
            if shown:
                payment.settle(result)
    except SyntheticPersonaHasNoPortraitError:
        # R9-155 backstop. The callers gate on _wants_portrait, so reaching
        # here means a gate was missed: decline and leave a countable audit
        # trail rather than drawing this persona a face it should not have.
        _emit_avatar_build_audit(audit, persona_id, reason="synthetic_persona")
    except (
        ContentRejectedError,
        ImageGenError,
        CreditsExhaustedError,
        DailySpendCapExceededError,
    ):
        # generate_avatar already audited the specific outcome (hard-line /
        # provider rejection / provider error / not paid). Fail-soft to null.
        pass
    except TimeoutError:
        _emit_avatar_build_audit(audit, persona_id, reason="timeout")
    except Exception as exc:  # noqa: BLE001 - avatar-gen must NEVER break create
        _emit_avatar_build_audit(audit, persona_id, reason="unexpected", detail=str(exc)[:200])
        _LOG.warning("avatar build hook unexpected error", persona_id=persona_id, error=str(exc))
    if not shown:
        payment.release()  # moves nothing where generate_avatar gave the credits back already


async def _enrich_persona_after_create(
    request: Request,
    *,
    owner_id: str,
    persona_id: str,
    yaml_str: str,
    generate_avatar: bool,
) -> None:
    """Background side-effects of create: voice auto-pick THEN avatar gen (fail-soft).

    Runs as a FastAPI ``BackgroundTasks`` job — **after** the create response is
    sent — so the request no longer blocks on the small-model voice pick and the
    up-to-``avatar_gen_timeout_s`` (25s) avatar generation. The create handler
    returns immediately with ``avatar_url=null`` (F1's default renders) and the
    voice unset (the global default voices it); this task fills both in, and the
    web detail surface bounded-polls ``GET /v1/personas/{id}`` until they appear.

    Order is voice-THEN-avatar, preserved from the synchronous path: the avatar
    hook can block for the full wall-clock budget, and the voice pick forwards
    the caller's short-lived bearer token to the voice service, so it must fire
    first while that token is still fresh. ``generate_avatar`` mirrors the old
    ``if body.avatar_url is None`` guard — a user-supplied avatar skips the
    avatar hook entirely (criterion 6) but the voice pick still runs.

    **RLS re-establishment (load-bearing).** A background task runs OUTSIDE the
    request's RLS scope: the auth dependency's ``current_user_id`` contextvar is
    reset at request teardown, and the pool checkout listener (which sets
    ``app.current_user_id`` from that contextvar — middleware/rls_context.py)
    would otherwise see an empty value → fail-closed → the avatar/voice writes
    would silently touch zero rows. So we re-bind the contextvar to the
    request-time ``owner_id`` here, around the writes, exactly as the request
    path does. **Gated to the CLOUD edition** (Spec 33's edition seam): community
    runs a listener-less single-owner SQLite engine with no RLS, so it needs no
    GUC — the same writes simply run unscoped there. Both editions work; only
    cloud sets the scope.

    Every existing fail-soft contract is preserved verbatim: both hooks swallow
    their own errors (avatar → ``avatar_url=null`` + audit; voice → keep the
    default) and never raise, so a background-task failure can never surface to
    the (already-sent) create response.
    """
    # Before the voice pick: a picture asked for meanwhile would be a second one.
    draws = generate_avatar and _inline_avatars(request).claim(persona_id)
    edition = getattr(getattr(request.app.state, "config", None), "edition", None)
    reset_token = None
    if edition is Edition.cloud:
        # Re-bind the RLS scope so the pool checkout listener runs
        # set_config('app.current_user_id', owner_id) on every connection these
        # writes touch (set_voice / set_avatar_url open their own engine.begin()).
        reset_token = current_user_id.set(owner_id)
    try:
        await voice_assignment_service.maybe_assign_voice(
            request, owner_id=owner_id, persona_id=persona_id, yaml_str=yaml_str
        )
        if draws:
            await _maybe_generate_avatar(
                request, owner_id=owner_id, persona_id=persona_id, yaml_str=yaml_str
            )
    finally:
        if draws:
            _inline_avatars(request).release(persona_id)
        if reset_token is not None:
            current_user_id.reset(reset_token)


@router.post("", status_code=status.HTTP_201_CREATED, response_model=PersonaDetail)
async def create_persona(
    body: CreatePersonaRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaDetail:
    """Create a persona from YAML; populate memory stores; return immediately.

    The row + memory chunks are written synchronously (so the persona exists the
    moment this returns), then the response is sent with ``avatar_url=null`` (F1's
    default renders) and any auto-voice unset (the global default voices it). The
    voice auto-pick and the avatar auto-generation — which together added ~30s to
    the critical path — run in a ``BackgroundTasks`` job AFTER the response
    (:func:`_enrich_persona_after_create`), which re-establishes the owner's RLS
    scope before its writes (cloud) and fills in voice + avatar. The web detail
    surface bounded-polls ``GET /v1/personas/{id}`` until they appear.

    Auto-generation only runs when the builder supplied no avatar (D-29-3); a
    user-supplied ``avatar_url`` always wins (criterion 6) and short-circuits the
    background avatar hook. Everything stays fail-soft (D-29-X-fail-soft).
    """
    # R9-293 review HIGH-1: in a thread, never on the event loop. The create embeds the
    # identity synchronously, and a failed create's undo deletes the row (R9-320: the rest of
    # its erasure is handed off, so the undo never waits on the graph lock here).
    persona_id = await asyncio.to_thread(
        persona_service.create_persona,
        rls_engine=request.app.state.rls_engine,
        embedder=request.app.state.embedder,
        audit_root=request.app.state.audit_root,
        owner_id=user.id,
        yaml_str=body.yaml,
        avatar_url=body.avatar_url,
        # The edition's typed-memory backend (Chroma for community, Postgres for
        # cloud); a hardcoded PostgresBackend has no memory_chunks table on the
        # community SQLite path (Spec 33 D-33-X-memory-chroma-community).
        memory_backend=getattr(request.app.state, "memory_backend", None),
        # R5-D-2: the app-selected store-mutation audit backend (Postgres when
        # multi-worker). None (test overrides) ⇒ the JSONL default.
        audit_logger=getattr(request.app.state, "audit_logger", None),
        # R9-293: a create that fails after its row committed has its row deleted before the
        # request answers 500, so no half-made persona stays; the rest of its erasure runs in
        # the background, as a DELETE's does (R9-320).
        compensate=lambda persona_id: erasure_start.undo_failed_create(
            request.app.state,
            rls_engine=request.app.state.rls_engine,
            owner_id=user.id,
            persona_id=persona_id,
        ),
    )
    # The persona.create audit row was written with the create's completion, in its thread
    # (R9-293 round 3): a cancel that lands on the await above cannot skip it.
    # R9-012: post-commit sidebar liveness ping — the owner's OTHER tabs/devices
    # soft-refresh their sidebar (data-only; best-effort, never fails the create).
    notifications_service.publish_sidebar_changed(
        getattr(request.app.state, "event_channel", None),
        owner_id=user.id,
        reason="persona.created",
    )
    # Defer voice auto-pick + avatar generation OFF the create critical path.
    # Voice always runs in-process (BackgroundTasks). Avatar generation follows
    # what can consume it, not a flag: the DURABLE queue when this process's
    # worker carries the avatar handler (``avatar_queue_available`` reads the
    # started worker's registered types, so a job is never enqueued into a
    # process that cannot run it, the R9-013 poison loop), the in-request path
    # otherwise (community without a worker, keyless boots) or when the operator
    # opted out (PERSONA_API_AVATAR_INLINE_ONLY). owner_id is the authenticated
    # user (server-side, never the request body). Either way the response carries
    # ``avatar_url=null``; the avatar appears on a later GET, and ``avatar_status``
    # tells the web whether anything is on its way. Both paths stay fail-soft.
    state = request.app.state
    job_queue = getattr(state, "job_queue", None)
    # R9-155: a synthetic persona is drawn as its own mark, so nothing draws a
    # portrait for it down EITHER door, and nothing tells the web to wait for
    # one. ONE predicate feeds all three decisions below: three independently
    # derived answers is how the avatar and the voice came to disagree in the
    # first place.
    wants_portrait = (
        body.avatar_url is None
        and _avatar_generation_enabled(request)
        and _wants_portrait(body.yaml, persona_id=persona_id, owner_id=user.id)
        and _can_pay_for_avatar(request, owner_id=user.id)
    )
    queue_avatar = wants_portrait and _avatar_queue_available(request)
    background_tasks.add_task(
        _enrich_persona_after_create,
        request,
        owner_id=user.id,
        persona_id=persona_id,
        yaml_str=body.yaml,
        generate_avatar=wants_portrait and not queue_avatar,
    )
    queued = False
    if queue_avatar and job_queue is not None:
        # Best-effort (R9-293 review LOW-6): the persona is complete by now, so a queue
        # that fails costs it its portrait, never the create (a 500 for a persona that exists).
        try:
            enqueue_avatar_generation(job_queue, persona_id=persona_id, owner_id=user.id)
            queued = True
        except Exception as exc:  # noqa: BLE001 - logged; the persona stands without a portrait
            _LOG.warning(
                "avatar job not queued after create persona={pid} error={err}",
                pid=persona_id,
                err=type(exc).__name__,
            )
    # After the portrait: background tasks run in order, and a design can take minutes.
    hologram_pending = _start_hologram_after_create(
        request, background_tasks, owner_id=user.id, persona_id=persona_id, yaml_str=body.yaml
    )
    row = persona_service.get_persona(rls_engine=state.rls_engine, persona_id=persona_id)
    # "pending" only when something will actually draw: the queue, or the inline
    # hook with an image backend to call. Without either, saying pending would
    # keep the web polling for an avatar that can never arrive.
    avatar_pending = queued or (
        wants_portrait and not queue_avatar and getattr(state, "image_backend", None) is not None
    )
    return _persona_detail(
        row,
        tier_registry=_tier_registry(request),
        avatar_status="pending" if avatar_pending else None,
        hologram_status="pending" if hologram_pending else None,
    )


def _avatar_generation_enabled(request: Request) -> bool:
    """Whether this deployment draws persona portraits (``avatar_generation_enabled``)."""
    config = getattr(request.app.state, "config", None)
    return getattr(config, "avatar_generation_enabled", True)


def _avatar_queue_available(request: Request) -> bool:
    """Whether this process may enqueue an avatar job right now (see ``avatar_queue_available``)."""
    state = request.app.state
    return avatar_queue_available(
        job_queue=getattr(state, "job_queue", None),
        in_process_worker=getattr(state, "in_process_worker", None),
        inline_only=getattr(getattr(state, "config", None), "avatar_inline_only", False),
    )


def _inline_avatars(request: Request) -> hologram_design_service.InlineDesigns:
    """The pictures this process is making in the request path."""
    made: hologram_design_service.InlineDesigns = request.app.state.inline_avatars
    return made


def _avatar_status(request: Request, *, owner_id: str, persona_id: str) -> AvatarStatus | None:
    """The persona's ``avatar_status``: from the latest durable job, or from this process.

    Without a consuming worker nothing was enqueued from here, so there is no durable record
    to read, and a picture that failed in the request path is not remembered.
    """
    if not _avatar_queue_available(request):
        return "pending" if _inline_avatars(request).active(persona_id) else None
    return avatar_status_from_job(
        latest_avatar_job(request.app.state.job_queue, owner_id=owner_id, persona_id=persona_id)
    )


def _require_avatar_credits(request: Request, *, owner_id: str) -> None:
    """Raise the 402 unless the owner can pay for a picture. Without a model none is made."""
    state = request.app.state
    backend = getattr(state, "image_backend", None)
    if backend is None:
        return
    avatar_billing.require_avatar_credits(
        credits_policy=getattr(state, "credits_policy", None),
        rls_engine=state.rls_engine,
        backend=backend,
        image_credit_floor=getattr(getattr(state, "config", None), "image_credit_floor", 1),
        owner_id=owner_id,
    )


def _can_pay_for_avatar(request: Request, *, owner_id: str) -> bool:
    """Whether a new persona may get a picture. Never raises: the persona exists by now."""
    try:
        _require_avatar_credits(request, owner_id=owner_id)
    except CreditsExhaustedError:
        return False
    except Exception as exc:  # noqa: BLE001 - logged; the persona stands without a portrait
        _LOG.warning(
            "no portrait for a new persona: credits could not be checked error={err}",
            err=type(exc).__name__,
        )
        return False
    return True


def _hologram_generation_enabled(request: Request) -> bool:
    """Whether this deployment makes holograms (``hologram_generation_enabled``)."""
    config = getattr(request.app.state, "config", None)
    return getattr(config, "hologram_generation_enabled", True)


def _hologram_queue_available(request: Request) -> bool:
    """Whether this process may enqueue a hologram design right now."""
    state = request.app.state
    return hologram_queue_available(
        job_queue=getattr(state, "job_queue", None),
        in_process_worker=getattr(state, "in_process_worker", None),
    )


def _require_hologram_model(request: Request) -> None:
    """Raise the 503 unless a design for this caller has a model to run on."""
    config = getattr(request.app.state, "config", None)
    if hologram_design_service.hologram_override(config) is None:
        require_plan_model_backend(request, getattr(config, "hologram_tier", "mid"))


def _hologram_status(
    request: Request, *, owner_id: str, persona_id: str, yaml_str: str
) -> HologramStatus | None:
    """The persona's ``hologram_status``: from the latest durable job, or from this process.

    ``failed`` is told only while the persona still has the hologram that was to be replaced.
    An inline failure is remembered in this process only, so a restart forgets it.
    """
    state = request.app.state
    stored = persona_service.hologram_fingerprint(yaml_str)
    if _hologram_queue_available(request):
        return hologram_status(
            state.job_queue,
            owner_id=owner_id,
            persona_id=persona_id,
            stored=stored,
        )
    inline = getattr(state, "inline_holograms", None)
    if inline is None:
        return None
    if inline.active(persona_id):
        return "pending"
    return "failed" if inline.failed(persona_id, stored=stored) else None


def _count_hologram(request: Request, *, owner_id: str) -> None:
    """Count one design toward the user's day; raise the 429 when the day is used up."""
    state = request.app.state
    per_day = getattr(getattr(state, "config", None), "hologram_daily_limit", 20)
    hologram_design_service.HologramDailyCap(state.rls_engine, per_day=per_day).take(owner_id)


def _start_hologram_after_create(
    request: Request,
    background_tasks: BackgroundTasks,
    *,
    owner_id: str,
    persona_id: str,
    yaml_str: str,
) -> bool:
    """Give a new persona that names no hologram one; say whether one is being made.

    A persona recorded as human and feminine gets the library's person at once, with no model
    call. Any other gets a design, made in the background. Never raises: the persona exists by
    now, and without a hologram it shows the web's default figure.
    """
    if not _hologram_generation_enabled(request):
        return False
    state = request.app.state
    try:
        identity = persona_service.load_persona_from_yaml(
            yaml_str, persona_id=persona_id, owner_id=owner_id
        ).identity
        if identity.hologram is not None:
            return False
        if hologram_design_service.wants_person_figure(identity):
            with state.rls_engine.begin() as conn:
                persona_service.set_hologram(
                    conn,
                    persona_id=persona_id,
                    hologram=PersonaHologram(figure="person"),
                    replaces=persona_service.NO_HOLOGRAM,
                )
            return False
        _require_hologram_model(request)
        _count_hologram(request, owner_id=owner_id)
        if _hologram_queue_available(request):
            enqueue_hologram_create(state.job_queue, owner_id=owner_id, persona_id=persona_id)
            return True
        return _start_hologram_inline(
            request,
            background_tasks,
            owner_id=owner_id,
            persona_id=persona_id,
            replaces=persona_service.NO_HOLOGRAM,
        )
    except (ModelBackendUnavailableError, RateLimitExceededError):
        return False  # no model here, or the user's day is used up: nothing went wrong
    except Exception as exc:  # noqa: BLE001 - logged; the persona stands without a hologram
        _LOG.warning(
            "hologram not started after create persona={pid} error={err}",
            pid=persona_id,
            err=type(exc).__name__,
        )
        return False


def _start_hologram_inline(
    request: Request,
    background_tasks: BackgroundTasks,
    *,
    owner_id: str,
    persona_id: str,
    replaces: str,
) -> bool:
    """Make a design in this process after the response; ``False`` when one is being made."""
    if not request.app.state.inline_holograms.claim(persona_id):
        return False
    background_tasks.add_task(
        _make_hologram_inline,
        request,
        owner_id=owner_id,
        persona_id=persona_id,
        replaces=replaces,
    )
    return True


async def _make_hologram_inline(
    request: Request, *, owner_id: str, persona_id: str, replaces: str
) -> None:
    """The in-request design, under the owner's RLS scope (see ``_regenerate_avatar_inline``)."""
    state = request.app.state
    if not _hologram_generation_enabled(request):
        state.inline_holograms.release(persona_id)
        return
    config = getattr(state, "config", None)
    cloud = getattr(config, "edition", None) is Edition.cloud
    reset_token = current_user_id.set(owner_id) if cloud else None
    try:
        await hologram_design_service.make_hologram(
            connect=state.rls_engine.begin,
            backend=hologram_design_service.hologram_backend(
                config=config,
                rls_engine=state.rls_engine,
                paid_tier_registry=state.tier_registry,
                free_tier_registry=getattr(state, "free_tier_registry", None),
            ),
            owner_id=owner_id,
            persona_id=persona_id,
            replaces=replaces,
        )
    except Exception as exc:  # noqa: BLE001 - logged; the persona keeps what it had
        state.inline_holograms.fail(persona_id, replaces=replaces)
        _LOG.warning(
            "hologram design failed persona={pid} error={err}",
            pid=persona_id,
            err=type(exc).__name__,
        )
    finally:
        state.inline_holograms.release(persona_id)
        if reset_token is not None:
            current_user_id.reset(reset_token)


def _sse(event: str, data: dict[str, object]) -> bytes:
    """Frame one SSE event (mirrors the chat/runs streaming framing; D-P0-sse-reuse)."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def _rate_limit_headers(request: Request) -> dict[str, str]:
    """Copy the rate-limit dependency's headers onto a route-built StreamingResponse.

    FastAPI does not auto-merge a dependency's response headers into a
    route-constructed ``StreamingResponse`` — the chat path does the same copy
    (conversations.py) so ``X-RateLimit-*`` appears on the SSE response too.
    """
    decision = getattr(request.state, "rate_limit_decision", None)
    return decision.headers() if decision is not None else {}


def _build_authoring_override_backend(model_str: str) -> ChatBackend | None:
    """The backend ``PERSONA_AUTHORING_MODEL`` names, or ``None`` to use the authoring tier."""
    return build_override_backend(model_str, setting="PERSONA_AUTHORING_MODEL")


def _authoring_backend(request: Request) -> ChatBackend:
    """The backend the authoring (draft) endpoints use (Spec M3, T2c).

    When ``PERSONA_AUTHORING_MODEL`` is set AND resolvable, authoring runs on that
    specific model (D-M3-9 — Sonnet 5, without repointing the frontier tier that
    chat routing shares). Otherwise — unset, malformed, or keyless — it falls back
    to today's frontier-tier behaviour (``require_model_backend``), unchanged.
    """
    override = request.app.state.config.authoring_model
    if override:
        backend = _build_authoring_override_backend(override)
        if backend is not None:
            return backend
    return require_model_backend(
        request, getattr(request.app.state, "authoring_tier", None) or tier_for("authoring")
    )


def _authoring_stream_response(
    request: Request,
    user: AuthenticatedUser,
    events: AsyncIterator[authoring_service.AuthoringStreamEvent],
    *,
    action: str,
    reason: str,
) -> StreamingResponse:
    """Frame the service's semantic events as SSE; deduct AFTER the terminal draft.

    ``chunk`` → a forming-text frame; ``retry`` → a visible regenerating frame;
    ``cost`` → the metered real cost of the authoring turn (Spec M3, T2a) —
    captured here, NOT framed to the client (a billing internal); the terminal
    ``draft`` triggers the post-success credit deduct (D-P0-deduct-after-validate
    / D-08-6) of that REAL cost — deliberately NOT in a ``finally``, so an aborted
    (generator cancelled mid-stream) or failed (provider error, propagates before
    the draft) stream yields no terminal draft and deducts nothing — then emits
    the validated-or-errored ``AuthoringDraft`` payload and the ``done`` sentinel
    (mirrors chat). A validation-exhausted draft is a delivered draft and DOES
    charge (D-10-8), unchanged from the blocking path.
    """

    async def _frames() -> AsyncIterator[bytes]:
        cost: authoring_service.AuthoringCost | None = None
        async for kind, payload in events:
            if kind == "chunk":
                yield _sse("chunk", {"delta": payload, "is_final": False})
            elif kind == "retry":
                yield _sse("retry", {"reason": payload})
            elif kind == "cost":
                # Spec M3 (T2a): the turn's summed real cost — captured for the
                # deduct on the terminal draft; not surfaced to the client.
                cost = cast("authoring_service.AuthoringCost", payload)
            else:  # "draft" — the single terminal event
                draft = cast("AuthoringDraft", payload)
                _deduct_authoring(
                    request, user, action, draft.prompt_version, reason=reason, cost=cost
                )
                yield _sse("draft", draft.model_dump())
                yield _sse("done", {})

    return StreamingResponse(
        _frames(), media_type="text/event-stream", headers=_rate_limit_headers(request)
    )


@router.post(
    "/author",
    responses={200: {"model": AuthoringDraft, "content": {"text/event-stream": {}}}},
    dependencies=[Depends(rate_limit("author"))],
)
async def author_persona(
    body: AuthorPersonaRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    """SSE-stream a DRAFT persona from a description for review (D-10-2, spec P0).

    Streams the model output as it generates (``chunk`` events), then emits the
    validated ``AuthoringDraft`` as the terminal ``draft`` event followed by
    ``done``. Creates NO persona row — the user reviews/refines, then saves via
    ``POST /v1/personas``. The flat authoring credit is deducted ONLY after a
    successful terminal draft (D-P0-deduct-after-validate / D-08-6); the
    pre-flight 402 (D-11-12) + rate-limit run BEFORE streaming begins.
    """
    # Pre-flight credit guard BEFORE streaming (D-11-12 / D-P0-preflight-preserved).
    request.app.state.credits_policy.require_credits(
        rls_engine=request.app.state.rls_engine, user_id=user.id
    )
    # Spec M3 (T2c): PERSONA_AUTHORING_MODEL pins the authoring (draft) model
    # (Sonnet 5) when set + resolvable; else today's frontier-tier backend. Spec P9:
    # authoring is a frontier surface — a keyless/unwired fallback still 503s, never
    # a silent mid downgrade.
    backend = _authoring_backend(request)
    events = authoring_service.stream_authoring_draft(
        backend,
        body.description,
        [name for name, _ in catalog_service.list_tools()],
        [name for name, _ in catalog_service.list_skills()],
        sampling=_authoring_sampling(request),
    )
    return _authoring_stream_response(
        request, user, events, action="persona.author", reason="persona_authoring"
    )


@router.post(
    "/author/refine",
    responses={200: {"model": AuthoringDraft, "content": {"text/event-stream": {}}}},
    dependencies=[Depends(rate_limit("author"))],
)
async def refine_persona(
    body: RefinePersonaRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    """SSE-stream a refined draft by answering a clarifying question (§4, D-10-2, spec P0).

    Stateless: the request carries ``round`` (refinements already applied); the
    server rejects ``round >= 3`` as the backstop on the 3-round cap (D-10-5)
    BEFORE streaming begins. Streams the same way as ``/author``; deducts the
    flat authoring credit only after the terminal draft.
    """
    # Round backstop + pre-flight 402 BEFORE streaming (D-P0-preflight-preserved).
    if body.round >= _MAX_REFINE_ROUNDS:
        raise RefinementLimitError(
            "refinement limit reached",
            context={"round": str(body.round), "max_rounds": str(_MAX_REFINE_ROUNDS)},
        )
    request.app.state.credits_policy.require_credits(
        rls_engine=request.app.state.rls_engine, user_id=user.id
    )
    # Spec M3 (T2c): PERSONA_AUTHORING_MODEL pins the authoring (draft) model
    # (Sonnet 5) when set + resolvable; else today's frontier-tier backend. Spec P9:
    # authoring is a frontier surface — a keyless/unwired fallback still 503s, never
    # a silent mid downgrade.
    backend = _authoring_backend(request)
    events = authoring_service.stream_refine_authoring_draft(
        backend,
        body.current_yaml,
        body.question,
        body.answer,
        [name for name, _ in catalog_service.list_tools()],
        [name for name, _ in catalog_service.list_skills()],
        sampling=_authoring_sampling(request),
    )
    return _authoring_stream_response(
        request, user, events, action="persona.author_refine", reason="persona_authoring_refine"
    )


async def _run_recommender(
    request: Request,
    run: Callable[[ChatBackend], Awaitable[list[ToolRecommendation]]],
) -> tuple[list[ToolRecommendation], authoring_service.AuthoringCost | None]:
    """Run a recommender on the caller's plan; return its result and what to charge (R9-339).

    The model list comes from the caller's plan like every other call (Spec M4): a free
    plan reaches only the free models. The authoring tier is kept (Spec P9: the
    recommenders are an authoring surface, frontier by default). A paid plan pays the
    call's real cost from its collected usage, retry included, through the authoring
    deduct's floor rule; a free plan keeps paying the bare floor (``None``), as before.
    """
    tier = getattr(request.app.state, "authoring_tier", None) or tier_for("authoring")
    backend, free_plan = require_plan_model_backend(request, tier)
    with collect_llm_usage() as usage:
        recommendations = await run(UsageCollectingBackend(backend))
    if free_plan:
        return recommendations, None
    cost = recommender_cost(
        usage.totals(), cost_source=getattr(request.app.state, "metadata_resolver", None)
    )
    return recommendations, cost


@router.post(
    "/recommend-tools",
    response_model=ToolRecommendationResponse,
    dependencies=[Depends(rate_limit("author"))],
)
async def recommend_tools(
    body: AuthorPersonaRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ToolRecommendationResponse:
    """Recommend a ranked tool subset for a persona description (spec 26 T09).

    Authoring-time assist: given the natural-language description, a single
    authoring-tier call returns up to 10 catalog-valid tool recommendations,
    highest-confidence first. Reuses the description-only ``AuthorPersonaRequest``
    body. Runs on the caller's plan and charges as :func:`_run_recommender` says
    (R9-339).
    """
    request.app.state.credits_policy.require_credits(
        rls_engine=request.app.state.rls_engine, user_id=user.id
    )
    recommendations, cost = await _run_recommender(
        request,
        lambda backend: authoring_service.recommend_tools_for_persona(backend, body.description),
    )
    _deduct_authoring(
        request,
        user,
        "persona.recommend_tools",
        authoring_service.RECOMMENDER_PROMPT_VERSION,
        reason="persona_tool_recommend",
        cost=cost,
    )
    return ToolRecommendationResponse(
        recommendations=recommendations,
        prompt_version=authoring_service.RECOMMENDER_PROMPT_VERSION,
    )


@router.post(
    "/recommend-capabilities",
    response_model=ToolRecommendationResponse,
    dependencies=[Depends(rate_limit("author"))],
)
async def recommend_capabilities(
    body: AuthorPersonaRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ToolRecommendationResponse:
    """Recommend a unified, provider-tagged capability set (spec 27 T10).

    The D-26-10 generalisation of ``/recommend-tools``: one authoring-tier call
    ranks built-in tools, skills, and MCP servers together (each tagged with its
    provider), capped at the combined maximum (D-27-13). Plan and charge exactly as
    ``/recommend-tools`` (R9-339).
    """
    from persona.skills.catalog import BUILTIN_CATALOG

    request.app.state.credits_policy.require_credits(
        rls_engine=request.app.state.rls_engine, user_id=user.id
    )
    recommendations, cost = await _run_recommender(
        request,
        lambda backend: authoring_service.recommend_capabilities_for_persona(
            backend,
            body.description,
            available_skills=tuple(BUILTIN_CATALOG.skills),
        ),
    )
    _deduct_authoring(
        request,
        user,
        "persona.recommend_capabilities",
        authoring_service.RECOMMENDER_PROMPT_VERSION,
        reason="persona_capability_recommend",
        cost=cost,
    )
    return ToolRecommendationResponse(
        recommendations=recommendations,
        prompt_version=authoring_service.RECOMMENDER_PROMPT_VERSION,
    )


@router.post(
    "/{persona_id}/tools",
    response_model=PersonaDetail,
    dependencies=[Depends(rate_limit("default"))],
)
async def grant_tool(
    persona_id: PersonaIdPath,
    body: GrantToolRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaDetail:
    """Enable a tool on the persona's allow-list via runtime consent (spec 26 T11).

    Called when the user accepts a runtime tool-gap offer (T10). Adds the tool to
    the persona's ``tools`` list (persisted in the YAML column — no migration)
    and records the grant as a versioned ``persona_self`` self-fact (force +
    confidence ≥ 0.8 + reason, D-26-X-self-facts-consent-write-contract). Returns
    the updated persona detail. Idempotent: re-granting an already-enabled tool
    is a no-op that still returns 200.
    """
    from datetime import UTC, datetime

    tool_consent_service.grant_tool_consent(
        rls_engine=request.app.state.rls_engine,
        embedder=request.app.state.embedder,
        audit_root=request.app.state.audit_root,
        persona_id=persona_id,
        owner_id=user.id,
        tool_name=body.tool_name,
        written_by=user.id,
        now=datetime.now(UTC),
        turn_index=body.turn_index,
        # Edition's typed-memory backend (Chroma community / Postgres cloud) — the
        # self_facts consent audit must not hardcode PostgresBackend on SQLite.
        memory_backend=getattr(request.app.state, "memory_backend", None),
        # R5-D-2: app-selected store-mutation audit backend (JSONL default).
        audit_logger=getattr(request.app.state, "audit_logger", None),
    )
    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="persona.tool_grant",
        target=persona_id,
    )
    row = persona_service.get_persona(
        rls_engine=request.app.state.rls_engine, persona_id=persona_id
    )
    return _persona_detail(row, tier_registry=_tier_registry(request))


def _deduct_authoring(
    request: Request,
    user: AuthenticatedUser,
    action: str,
    prompt_version: str,
    *,
    reason: str,
    cost: authoring_service.AuthoringCost | None,
) -> None:
    """Deduct the authoring turn's REAL cost + record a targetless audit event (M3 T2b / D-10-8).

    Replaces the pre-M3 flat 1000-credit deduct (D-M3-9): the charge is the ONE
    credit formula ``max(floor, ceil(MARKUP × real_cost))`` over the metered
    authoring cost (``cost``, summed across attempts by the service), floored at
    ``authoring_credit_floor`` — infra rides the floor (D-M3-4 amendment), no
    separate ``infra_flat``. The true provider ``cost_cents`` + ``cost_basis``
    land on the ledger row; the reason carries the basis (``<reason>:<basis>``)
    like chat. A ``None`` / ``unpriced`` cost (a backend that reported no usage)
    charges the bare floor with the bare reason — a priceless turn is never
    guessed at (mirrors chat's flat-floor arm).

    Author/refine create no persona row, so the audit ``target`` is empty; the
    eventual ``POST /v1/personas`` audits ``persona.create`` against the real id.
    """
    config = request.app.state.config
    floor = config.authoring_credit_floor
    if cost is None or cost.cost_basis == "unpriced":
        amount = floor
        reason_final = reason
        cost_cents: float | None = cost.cost_cents if cost is not None else None
        cost_basis: str | None = cost.cost_basis if cost is not None else None
    else:
        amount = credits_charged(
            provider_cents=cost.cost_cents,
            infra_flat_cents=0.0,  # infra via the credit floor (D-M3-4 amendment)
            markup=BillingConfig().credit_markup,
            floor=floor,
        )
        reason_final = f"{reason}:{cost.cost_basis}"
        cost_cents = cost.cost_cents
        cost_basis = cost.cost_basis
    request.app.state.credits_policy.deduct(
        rls_engine=request.app.state.rls_engine,
        user_id=user.id,
        amount=amount,
        reason=reason_final,
        cost_cents=cost_cents,
        cost_basis=cost_basis,
    )
    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action=action,
        target="",
        metadata={"prompt_version": prompt_version},
    )


@router.get("", response_model=list[PersonaSummary])
async def list_personas(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),  # noqa: ARG001 — RLS via contextvar
    limit: int = 50,
    offset: int = 0,
) -> list[PersonaSummary]:
    """List the caller's personas (paginated; RLS-scoped)."""
    rls_engine = request.app.state.rls_engine
    rows = persona_service.list_personas(
        rls_engine=rls_engine, limit=min(limit, 200), offset=offset
    )
    # Spec 35: one GROUP-BY for the whole page feeds every card's chat count.
    counts = persona_service.conversation_counts(rls_engine=rls_engine)
    return [
        persona_service.summary_of(r, conversation_count=counts.get(str(r["id"]), 0)) for r in rows
    ]


def _tasks_run_count(rls_engine: object, owner_id: str, persona_id: str) -> int:
    """Tasks ever created for this persona — one RLS-scoped COUNT (R11-B6 glance)."""
    from sqlalchemy import text as _text

    with rls_connection(rls_engine, owner_id) as conn:  # type: ignore[arg-type]
        row = conn.execute(
            _text("SELECT count(*) AS n FROM tasks WHERE persona_id = :pid"),
            {"pid": persona_id},
        ).first()
    return int(row.n) if row is not None else 0


#: Provenance is an ARRAY of contribution records; jsonb containment matches any
#: element carrying this persona's attribution (R11-B6 glance + memories modal).
_MEMORY_MATCH_SQL = (
    "FROM graph_nodes WHERE merged_into IS NULL AND provenance @> CAST(:prov AS jsonb)"
)


def _memory_count(request: Request, owner_id: str, persona_id: str) -> int:
    """Graph memories attributed to this persona; 0 when no graph store is wired."""
    from sqlalchemy import text as _text

    if getattr(request.app.state, "graph_store", None) is None:
        return 0
    with rls_connection(request.app.state.rls_engine, owner_id) as conn:
        row = conn.execute(
            _text(f"SELECT count(*) AS n {_MEMORY_MATCH_SQL}"),
            {"prov": json.dumps([{"persona_id": persona_id}])},
        ).first()
    return int(row.n) if row is not None else 0


async def _remap_voice_after_response(
    request: Request, *, owner_id: str, persona_id: str, yaml_str: str
) -> None:
    """Re-pick a stale-provider voice after the read response is already sent (R9-113).

    Mirrors the create-time background hook exactly, including the cloud RLS re-bind:
    ``BackgroundTasks`` runs after request teardown has reset ``current_user_id``, and
    the pool checkout listener reads that contextvar to set ``app.current_user_id``, so
    without re-binding it the write would fail closed and silently touch zero rows.

    Fail-soft end to end: ``maybe_remap_voice`` never raises, and this swallows anything
    that escapes anyway, because a read must never be harmed by an optional repair.
    """
    reset_token = None
    edition = getattr(getattr(request.app.state, "config", None), "edition", None)
    if edition is Edition.cloud:
        reset_token = current_user_id.set(owner_id)
    try:
        await voice_assignment_service.maybe_remap_voice(
            request, owner_id=owner_id, persona_id=persona_id, yaml_str=yaml_str
        )
    except Exception:  # noqa: BLE001 - an optional repair must never surface
        _LOG.warning("lazy voice remap failed persona_id={pid}", pid=persona_id)
    finally:
        if reset_token is not None:
            current_user_id.reset(reset_token)


@router.get("/{persona_id}", response_model=PersonaDetail)
async def get_persona(
    persona_id: PersonaIdPath,
    request: Request,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaDetail:
    """Get a persona's YAML + metadata (404 if not the caller's)."""
    rls_engine = request.app.state.rls_engine
    row = persona_service.get_persona(rls_engine=rls_engine, persona_id=persona_id)
    # R9-113: the LAZY auto-remap trigger. V14 built the remap and left "who calls
    # this, and when" to the caller, and no caller was ever added, so a persona whose
    # voice belongs to a since-replaced TTS provider fell to the shared default
    # FOREVER -- ``voice_resolution`` calls that fall-soft a backstop "until the
    # auto-remap re-picks it", and nothing ever did. The boot sweep cannot help in
    # cloud (it has no caller token, R9-111), but a request does, so the honest
    # trigger is the moment an owner opens the persona: it carries the bearer the
    # catalogue needs, and it precedes the persona being used.
    #
    # Deferred to BackgroundTasks like the create-time assign, so a read never waits
    # on a catalogue fetch or a model pick, and a failure can never surface to an
    # already-sent response. ``maybe_remap_voice`` pre-checks the active provider with
    # a plain string compare before any network call, so an already-correct persona --
    # every persona, in steady state -- costs nothing at all here.
    background_tasks.add_task(
        _remap_voice_after_response,
        request,
        owner_id=user.id,
        persona_id=persona_id,
        yaml_str=str(row["yaml"]),
    )
    count = persona_service.conversation_count_for(rls_engine=rls_engine, persona_id=persona_id)
    return _persona_detail(
        row,
        tier_registry=_tier_registry(request),
        conversation_count=count,
        tasks_run_count=_tasks_run_count(rls_engine, user.id, persona_id),
        memory_count=_memory_count(request, user.id, persona_id),
        # The durable record: a failed avatar job is visible on a reopened page.
        avatar_status=_avatar_status(request, owner_id=user.id, persona_id=persona_id),
        hologram_status=_hologram_status(
            request, owner_id=user.id, persona_id=persona_id, yaml_str=str(row["yaml"])
        ),
    )


@router.get("/{persona_id}/memories", response_model=PersonaMemoriesResponse)
async def list_persona_memories(
    persona_id: PersonaIdPath,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaMemoriesResponse:
    """R11-B6 — the persona page's memories modal: this persona's graph memories,
    newest first (capped at 100; ``total`` stays honest). ``available=False``
    mirrors the memory area's no-graph gate (never "no memories yet" when the
    store simply isn't wired)."""
    from sqlalchemy import text as _text

    # 404 for a missing/foreign persona (same oracle as the detail read).
    persona_service.get_persona(rls_engine=request.app.state.rls_engine, persona_id=persona_id)
    if getattr(request.app.state, "graph_store", None) is None:
        return PersonaMemoriesResponse(available=False, total=0, items=[])
    prov = json.dumps([{"persona_id": persona_id}])
    with rls_connection(request.app.state.rls_engine, user.id) as conn:
        total_row = conn.execute(
            _text(f"SELECT count(*) AS n {_MEMORY_MATCH_SQL}"), {"prov": prov}
        ).first()
        rows = (
            conn.execute(
                _text(
                    "SELECT id, concept_name, content, created_at, provenance "
                    f"{_MEMORY_MATCH_SQL} ORDER BY created_at DESC LIMIT 100"
                ),
                {"prov": prov},
            )
            .mappings()
            .all()
        )
    # Each origin is read as the Memory panel reads it (R9-331): the kind decides whether
    # it is a conversation, a run or a task leg, never the spelling of its id. The source
    # shown is this persona's own where it has one.
    items = [memory_service.persona_memory_item(r, persona_id=persona_id) for r in rows]
    return PersonaMemoriesResponse(
        available=True,
        total=int(total_row.n) if total_row is not None else len(items),
        items=items,
    )


@router.post(
    "/{persona_id}/avatar/regenerate",
    response_model=AvatarRegenerateResult,
    status_code=status.HTTP_202_ACCEPTED,
)
async def regenerate_avatar(
    persona_id: PersonaIdPath,
    request: Request,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AvatarRegenerateResult:
    """R11-B6: user-requested avatar regeneration through the SAME two doors the
    create path uses (the queue when the worker carries the handler, else the
    inline fail-soft generator). Always async: the client polls the persona
    for the new ``avatar_url``. 404 for a missing/foreign persona, 402 when the
    owner's credits do not cover a picture. While one is being made, another
    request gets the same answer and starts nothing."""
    row = persona_service.get_persona(
        rls_engine=request.app.state.rls_engine, persona_id=persona_id
    )
    yaml_str = str(row["yaml"])
    # R9-155: this persona is drawn as its own mark, so there is no portrait to
    # regenerate. Say so (422) rather than accepting the request and quietly
    # doing nothing: the owner pressed a button, and a 202 they can poll
    # forever is the silent failure, not the polite answer.
    if not _wants_portrait(yaml_str, persona_id=persona_id, owner_id=user.id):
        raise SyntheticPersonaHasNoPortraitError(
            "This persona is drawn as its own mark, not a portrait. "
            "Change its presentation to a person if you want a drawn avatar.",
            context={"persona_id": persona_id},
        )
    # Portraits switched off: answer 503 before anything is queued or charged, for the same
    # reason as above. A 202 here would leave the owner polling for a picture nobody draws.
    if not _avatar_generation_enabled(request):
        raise ImageGenUnavailableError(
            "Portrait drawing is switched off on this deployment. Upload an image instead.",
            context={"persona_id": persona_id},
        )
    queue = _avatar_queue_available(request)
    # Before the credit check: a second press costs nothing, so it needs no credits.
    if _avatar_status(request, owner_id=user.id, persona_id=persona_id) == "pending":
        return AvatarRegenerateResult(queued=queue)
    _require_avatar_credits(request, owner_id=user.id)
    # A regeneration is its own generation: a per-request token keys the owner
    # charge (a new portrait costs real money).
    regen_token = secrets.token_hex(8)
    if queue:
        enqueue_avatar_generation(
            request.app.state.job_queue,
            persona_id=persona_id,
            owner_id=user.id,
            regen_token=regen_token,
        )
        return AvatarRegenerateResult(queued=True)
    # Taken here and not in the task, which starts only after the response is sent.
    _inline_avatars(request).claim(persona_id)
    background_tasks.add_task(
        _regenerate_avatar_inline,
        request,
        owner_id=user.id,
        persona_id=persona_id,
        yaml_str=yaml_str,
        billing_key=avatar_billing_key(persona_id, regen_token=regen_token),
    )
    return AvatarRegenerateResult(queued=False)


async def _regenerate_avatar_inline(
    request: Request, *, owner_id: str, persona_id: str, yaml_str: str, billing_key: str
) -> None:
    """The in-request regeneration, under the owner's RLS scope.

    A ``BackgroundTasks`` job runs after the request's contextvar is reset, so
    without re-binding it the cloud pool listener fails closed and the avatar
    write touches zero rows (the same trap ``_enrich_persona_after_create``
    documents). Community has no RLS and runs the same write unscoped.
    """
    edition = getattr(getattr(request.app.state, "config", None), "edition", None)
    reset_token = current_user_id.set(owner_id) if edition is Edition.cloud else None
    try:
        await _maybe_generate_avatar(
            request,
            owner_id=owner_id,
            persona_id=persona_id,
            yaml_str=yaml_str,
            billing_key=billing_key,
        )
    finally:
        _inline_avatars(request).release(persona_id)
        if reset_token is not None:
            current_user_id.reset(reset_token)


@router.post(
    "/{persona_id}/hologram",
    response_model=HologramDesignAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(rate_limit("author"))],
)
async def make_persona_hologram(
    persona_id: PersonaIdPath,
    request: Request,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> HologramDesignAccepted:
    """Make a new hologram from the persona's identity, even if it has one.

    Always in the background: read the persona for ``hologram_status`` and the new
    ``hologram``. 404 for a missing or foreign persona, 503 when this deployment makes none
    or has no model for the caller. The user is never charged, so there is no credit check;
    the limits are one design at a time per persona, the user's designs per day (429, shared
    with the automatic ones) and the authoring rate limit. A hologram the owner chooses while
    this is being made wins over it.
    """
    state = request.app.state
    row = persona_service.get_persona(rls_engine=state.rls_engine, persona_id=persona_id)
    if not _hologram_generation_enabled(request):
        raise ModelBackendUnavailableError(
            "Making holograms is switched off on this deployment.",
            context={"persona_id": persona_id},
        )
    _require_hologram_model(request)
    stored_yaml = str(row["yaml"])
    pending = _hologram_status(
        request, owner_id=user.id, persona_id=persona_id, yaml_str=stored_yaml
    )
    if pending == "pending":  # before the count: a second press costs nothing
        return HologramDesignAccepted(started=False)
    _count_hologram(request, owner_id=user.id)
    replaces = persona_service.hologram_fingerprint(stored_yaml)
    if _hologram_queue_available(request):
        started = enqueue_hologram_remake(
            state.job_queue, owner_id=user.id, persona_id=persona_id, replaces=replaces
        )
    else:
        started = _start_hologram_inline(
            request,
            background_tasks,
            owner_id=user.id,
            persona_id=persona_id,
            replaces=replaces,
        )
    return HologramDesignAccepted(started=started)


@router.patch("/{persona_id}", response_model=PersonaDetail)
async def update_persona(
    persona_id: PersonaIdPath,
    body: UpdatePersonaRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaDetail:
    """Replace a persona's YAML (re-validated) and re-index its memory.

    R9-359: with ``expected_updated_at`` (the ``updated_at`` the editor loaded), a save over
    a persona changed elsewhere since answers 409 ``persona_changed_elsewhere`` and writes
    nothing. The response is the version this save wrote (its YAML and its ``updated_at``),
    taken inside the save's locked transaction, never a later read: a tool granted in chat
    after the save would otherwise hand the editor the grant's stamp with a document that
    has no grant. The editor's next save sends this ``updated_at``.
    """
    written = persona_service.update_persona(
        rls_engine=request.app.state.rls_engine,
        embedder=request.app.state.embedder,
        audit_root=request.app.state.audit_root,
        owner_id=user.id,
        persona_id=persona_id,
        yaml_str=body.yaml,
        avatar_url=body.avatar_url,
        expected_updated_at=body.expected_updated_at,
        # Edition's typed-memory backend (Chroma community / Postgres cloud) — see
        # create_persona; never a hardcoded PostgresBackend on the SQLite path.
        memory_backend=getattr(request.app.state, "memory_backend", None),
        # R5-D-2: app-selected store-mutation audit backend (JSONL default).
        audit_logger=getattr(request.app.state, "audit_logger", None),
    )
    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="persona.update",
        target=persona_id,
    )
    return _persona_detail(written, tier_registry=_tier_registry(request))


@router.patch("/{persona_id}/consent", response_model=PersonaDetail)
async def set_consent(
    persona_id: PersonaIdPath,
    body: SetConsentRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaDetail:
    """Set the persona's auto-dispatch consent (grant / decline / revoke).

    Spec 21 T09 (D-21-2/7/8): only this ``user``-sourced settings write may
    change consent; ``persona_self`` never can. Each transition stamps
    ``consent_updated_at`` and emits an ``AuditEvent`` naming the transition.
    """
    from datetime import UTC, datetime

    consent_service.set_consent(
        rls_engine=request.app.state.rls_engine,
        persona_id=persona_id,
        granted=body.granted,
        now=datetime.now(UTC),
    )
    transition = (
        "grant" if body.granted is True else "decline" if body.granted is False else "revoke"
    )
    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action=f"persona.consent.{transition}",
        target=persona_id,
    )
    row = persona_service.get_persona(
        rls_engine=request.app.state.rls_engine, persona_id=persona_id
    )
    return _persona_detail(row, tier_registry=_tier_registry(request))


def _persona_speciality(spec: SkillSpec, consent_state: str) -> PersonaSpecialitySummary:
    """Map a catalog ``SkillSpec`` + server-computed consent state to the response model."""
    prov = spec.provenance
    return PersonaSpecialitySummary(
        name=spec.name,
        description=spec.description,
        when_to_use=spec.when_to_use,
        trust=spec.trust.value,
        requires_consent=spec.trust.requires_consent,
        content_hash=prov.content_hash if prov else None,
        source=prov.source if prov else None,
        source_uri=prov.source_uri if prov else None,
        source_ref=prov.source_ref if prov else None,
        consent_state=consent_state,
    )


@router.get("/{persona_id}/specialities", response_model=list[PersonaSpecialitySummary])
async def list_persona_specialities(
    persona_id: PersonaIdPath,
    request: Request,
    _user: AuthenticatedUser = Depends(get_current_user),
) -> list[PersonaSpecialitySummary]:
    """List the specialities catalog with THIS persona's consent state (Spec S3, S3-D-3).

    The catalog facts (tier + ``content_hash``, T1) enriched with the server-computed
    ``consent_state`` per skill — the one security-authoritative bit the client cannot
    derive (it needs the consent store + the current hash). Enablement (the ``skills:``
    declaration) and ``unavailable`` stay client-derived from the edited draft.
    RLS-scoped: a persona the caller does not own → 404.
    """
    rls_engine = request.app.state.rls_engine
    persona_service.get_persona(rls_engine=rls_engine, persona_id=persona_id)  # 404 if not owned
    out: list[PersonaSpecialitySummary] = []
    for spec in catalog_service.list_specialities():
        content_hash = spec.provenance.content_hash if spec.provenance else None
        state = skill_consent_service.consent_state_for(
            rls_engine=rls_engine,
            persona_id=persona_id,
            skill_name=spec.name,
            current_hash=content_hash,
            requires_consent=spec.trust.requires_consent,
        )
        out.append(_persona_speciality(spec, state))
    return out


@router.post("/{persona_id}/skills/{skill_name}/consent", response_model=PersonaSpecialitySummary)
async def set_skill_consent(
    persona_id: PersonaIdPath,
    skill_name: str,
    body: SetSkillConsentRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaSpecialitySummary:
    """Record consent for a community/third-party speciality (Spec S3, S3-D-2).

    The client sends ONLY ``{granted}``. The ``content_hash`` consent binds to and the
    trust tier are resolved SERVER-SIDE from the catalog on every request — never from
    the client (forge-prevention: a stale/forged hash can't bypass the gate or the
    re-gating, S1-D-5; a claimed ``vetted`` tier can't skip the gate, S1-D-3). The
    request model forbids extra fields, so a client that tries to supply either → 422.
    Append-only consent event + an audit row naming the transition.
    """
    rls_engine = request.app.state.rls_engine
    persona_service.get_persona(rls_engine=rls_engine, persona_id=persona_id)  # 404 if not owned
    spec = {s.name: s for s in catalog_service.list_specialities()}.get(skill_name)
    if spec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="speciality not found")
    if not spec.trust.requires_consent:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="speciality does not require consent",
        )
    content_hash = spec.provenance.content_hash if spec.provenance else None
    if content_hash is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="speciality has no content hash to bind consent to",
        )
    skill_consent_service.record_consent(
        rls_engine=rls_engine,
        persona_id=persona_id,
        skill_name=skill_name,
        content_hash=content_hash,  # SERVER-derived — never the client's
        granted=body.granted,
        now=datetime.now(UTC),
    )
    audit_service.record(
        engine=rls_engine,
        user_id=user.id,
        action=f"persona.skill_consent.{'grant' if body.granted else 'revoke'}",
        target=persona_id,
        metadata={
            "skill_name": skill_name,
            "content_hash": content_hash,
            "trust": spec.trust.value,
        },
    )
    state = skill_consent_service.consent_state_for(
        rls_engine=rls_engine,
        persona_id=persona_id,
        skill_name=skill_name,
        current_hash=content_hash,
        requires_consent=True,
    )
    return _persona_speciality(spec, state)


@router.delete(
    "/{persona_id}", status_code=status.HTTP_202_ACCEPTED, response_model=PersonaErasureAccepted
)
async def delete_persona(
    persona_id: PersonaIdPath,
    request: Request,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaErasureAccepted:
    """Erase a persona (R9-284, D-R9-284-erase): gone at once, erased by a resumable job.

    Claimed in the ledger, fenced and its row deleted before this answers (see
    :mod:`persona_api.services.erasure_start`); its live turns and runs are cancelled; then its
    memory, files and remaining rows are erased by the ``persona_erase`` job, or in the
    background where this process runs no worker for it.
    """
    state = request.app.state
    deps = erasure_start.erase_deps_from_state(state)
    if deps is None:
        # Nothing could erase the memory: refuse rather than delete the row and strand it.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "persona erasure is unavailable")
    erasure = await asyncio.to_thread(
        erasure_start.begin_persona_erasure,
        rls_engine=state.rls_engine,
        platform_engine=deps.engine,
        owner_id=user.id,
        persona_id=persona_id,
    )
    _cancel_live_work(state, erasure.captured)
    if not erasure_start.dispatch_persona_erasure(state, erasure):
        background_tasks.add_task(erasure_start.run_persona_erasure_inline, deps, erasure)
    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="persona.delete",
        target=persona_id,
    )
    # R9-012: post-commit sidebar liveness ping (see create_persona).
    notifications_service.publish_sidebar_changed(
        getattr(request.app.state, "event_channel", None),
        owner_id=user.id,
        reason="persona.deleted",
    )
    return PersonaErasureAccepted(erasure_id=erasure.id)


def _cancel_live_work(state: object, captured: dict[str, list[str]]) -> None:
    """Cancel the erased persona's in-flight chat turns and runs (best effort, this process).

    Their writes would be refused anyway (the row is gone); this stops the model calls and the
    billing behind them. A voice session is not reached from here (registered follow-up).
    """
    turns = getattr(state, "chat_turn_registry", None)
    for conversation_id in captured.get("conversations", []):
        if turns is not None:
            turns.request_cancel(conversation_id)
    runs = getattr(state, "run_registry", None)
    for run_id in captured.get("runs", []):
        handle = runs.get(run_id) if runs is not None else None
        if handle is not None and handle.task is not None and not handle.task.done():
            handle.cancel_token.cancel()
            handle.task.cancel()
