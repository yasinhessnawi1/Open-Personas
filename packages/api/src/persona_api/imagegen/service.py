"""Image-generation composition (spec 15 T15).

This module is the hosted-service composition root for image generation.
It glues together the four cost-discipline + safety primitives the
preceding tasks delivered:

* **Concurrency cap** (T14 :func:`persona_api.imagegen.concurrency.acquire_user_concurrency`)
  — Postgres advisory transactional lock keyed by ``hash(user_id)``;
  multi-worker-correct from day one (D-15-X-concurrency-cap).
* **Pre-deduct credits** (:func:`persona.credits.deduct_idempotent`)
  — credits acquired BEFORE the provider call so a parallel-fire
  denial-of-wallet attacker cannot burn N generations before the first
  deduction lands (D-15-X-pre-deduct-credits).
* **Backend dispatch** (T06 / T07 :class:`persona.imagegen.protocol.ImageBackend`)
  — provider-agnostic generation call. SDK exceptions are caught and
  re-raised as :mod:`persona.imagegen.errors` domain types at the adapter
  boundary; the service layer maps them through the refund-on-failure
  funnel.
* **Workspace persistence** (D-13-4 layout via
  :func:`persona.tools._sandbox.resolve_sandbox_path`) — bytes land at
  ``{workspace_root}/{owner_id}/{persona_id}/uploads/{blake2b}.{ext}``,
  the same layout :func:`persona_api.services.image_service.upload`
  produces so the existing ``GET /v1/personas/:id/uploads/:ref`` route
  serves generated images provenance-blindly (D-15-X-workspace-coordination).
* **Refund-on-failure** (T13 :func:`persona_api.services.credits_service.refund`)
  gives the hold back to where it was taken from (R9-487), with a reverse-deduct
  ledger entry, on backend or post-gen moderation failure;
  pattern (a) per D-15-X-credit-flow-semantics (no Alembic migration
  required; ``credit_transactions.delta`` is ``Integer, nullable=False``
  with no ``CheckConstraint`` so positive deltas are physically allowed).

**Transactional shape.** The cap acquisition and the pre-deduct land in a
single ``rls_engine.begin()`` transaction so the cap is HELD while the
deduction is observed by Postgres; the backend ``await`` happens *inside*
that same context manager so the lock persists across the provider call
(the lock auto-releases on commit/rollback at the surrounding ``with``
exit). When the backend raises, we exit the original transaction (which
rolls back — releasing the lock) and then open a *separate*
``credits_service.refund`` transaction to issue the reverse-deduct
ledger entry. The two-transaction shape is intentional: the refund must
NOT share a transaction with the cap lock because rolling back the
original transaction is what releases the lock — collapsing the refund
into that transaction would either keep the lock during the refund
(wrong) or commit the deduct prematurely (wrong).

**Why credits_service.deduct/refund instead of inline SQL?** T13 owns
the ledger semantics; this module composes. Going through
:mod:`persona_api.services.credits_service` ensures the two ledger
writes (deduct + refund) are byte-for-byte symmetric with the rest of
the credits machinery — a future audit query summing ``delta`` by user
keeps reconstructing the running balance correctly.

References:
    docs/specs/phase2/spec_15/decisions.md gate paragraph #3 (cost
    discipline = pre-deduct + cap + refund); D-15-X-pre-deduct-credits,
    D-15-X-credit-flow-semantics, D-15-X-concurrency-cap,
    D-15-X-workspace-coordination, D-13-4 (workspace layout);
    docs/specs/phase2/spec_15/tasks.md §T15.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime
from functools import partial
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from persona.billing import BillingConfig
from persona.errors import CreditsExhaustedError, DailySpendCapExceededError
from persona.imagegen import (
    ContentRejectedError,
    GeneratedImage,
    GenerationResult,
    ImageGenError,
    ImageGenOptions,
    SyntheticPersonaHasNoPortraitError,
    craft_avatar_prompt,
    final_prompt,
)
from persona.logging import get_logger
from persona.tools.audit import ToolAuditEvent

from persona_api.editions import MeteredCreditsPolicy
from persona_api.errors import ConcurrencyCappedError
from persona_api.imagegen.concurrency import acquire_user_concurrency
from persona_api.services.artifact_storage import artifact_key
from persona_api.services.image_cost import generation_cost_cents, saved_images_charge
from persona_api.workspace_paths import persona_prefix

if TYPE_CHECKING:
    from persona.imagegen.protocol import ImageBackend
    from persona.imagegen.result import ImageMediaType
    from persona.tools.audit import ToolAuditLogger
    from persona_runtime.cost import CostSource
    from sqlalchemy import Engine

    from persona_api.editions import CreditsPolicy
    from persona_api.jobs.handlers.avatar import AvatarResult
    from persona_api.services.avatar_billing import AvatarPayment
    from persona_api.services.file_registry import FileRegistrar
    from persona_api.storage import FileStorage

__all__ = [
    "ImagegenAvatarGenerator",
    "generate",
    "generate_avatar",
]


#: The avatar tool-name recorded on the audit event. Distinct from
#: ``generate_image`` so an operator can separate build-time auto-avatar
#: events from model-/operator-requested image generation.
_AVATAR_TOOL_NAME: str = "generate_avatar"

#: Fixed avatar generation preset (D-29-3). A single square portrait —
#: ``count=1`` (one face per persona), ``1024x1024`` (square avatar), and
#: the ``standard`` quality preset. Deterministic + minimal (the avatar is
#: a stable function of the persona; multi-image variation is out of scope).
_AVATAR_OPTIONS: ImageGenOptions = ImageGenOptions(size="1024x1024", count=1, quality="standard")


_LOG = get_logger("imagegen.service")

#: What a hold's key becomes when it is trued up or given back, so only one of them counts.
_CLOSE: Final = ":close"


#: Fallback per-image CEILING pre-deducted before the provider call (Spec M3,
#: T3a — the denial-of-wallet guard). The api route passes
#: ``config.image_ceiling_credits`` (default 50); this bare default keeps a
#: direct call (no config) guarded. The charge is trued-up to the real provider
#: cost after generation (deduct the delta / refund the overage).
_DEFAULT_IMAGE_CEILING_CREDITS: int = 50
#: Fallback minimum image charge (Spec M3, T3a) — infra rides the floor (D-M3-4
#: amendment). The route passes ``config.image_credit_floor`` (default 1).
_DEFAULT_IMAGE_FLOOR_CREDITS: int = 1


#: Mapping from supported IANA media types to filename extensions used in
#: the workspace layout. Mirrors :data:`persona_api.services.image_service._EXT_BY_MEDIA_TYPE`
#: (intentionally redeclared here so the imagegen service does not import a
#: private symbol from the upload service — both modules write to the same
#: ``uploads/`` directory but neither is the other's authority on what an
#: extension means; the value is the same in both modules and any drift
#: would surface as a route-layer 404 because the serve path maps ext back
#: to media type).
_EXT_BY_MEDIA_TYPE: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


#: Workspace sub-directory holding a persona's image assets (D-13-4 +
#: D-15-X-workspace-coordination). Generated images and user uploads share
#: this directory provenance-blindly; provenance lives in the audit log
#: (``ToolAuditEvent.metadata["outcome"]`` ∈
#: ``{ok, content_rejected_provider, content_rejected_hard_line, error}``)
#: and the per-turn observability surface (``turn_logs.metadata`` with
#: ``kind=image_generation`` per D-15-X-observability-shape), NOT the path.
_UPLOAD_DIR_NAME: str = "uploads"


async def generate(
    *,
    rls_engine: Engine,
    credits_policy: CreditsPolicy | None = None,
    file_storage: FileStorage,
    backend: ImageBackend,
    user_id: str,
    persona_id: str,
    persona_visual_style: str | None,
    prompt: str,
    options: ImageGenOptions,
    cost_source: CostSource | None = None,
    billing_config: BillingConfig | None = None,
    ceiling_per_image: int = _DEFAULT_IMAGE_CEILING_CREDITS,
    floor: int = _DEFAULT_IMAGE_FLOOR_CREDITS,
    concurrency_slots: int = 1,
    registrar: FileRegistrar | None = None,
) -> GenerationResult:
    """Run one full image-generation flow: cap → ceiling-deduct → backend → persist → true-up.

    On the happy path the returned :class:`GenerationResult` carries
    persisted images: each :attr:`persona.imagegen.result.GeneratedImage.workspace_path`
    is populated with the workspace-relative path
    (``uploads/<blake2b><ext>``) and :attr:`image_bytes` is zeroed so the
    response envelope does not double-carry the payload. The credits
    ledger shows a ceiling pre-deduct + a real-cost true-up entry; the audit
    log will carry the persona-layer
    :class:`persona.tools.audit.ToolAuditEvent` emitted by the
    ``generate_image`` tool factory (T12 owns that emission — the
    service layer composes the cap + deduct + persistence around the
    backend call but the audit is the tool's; the route layer's
    ``audit_service.record`` adds the HTTP-layer event).

    On a backend failure (:class:`ContentRejectedError` from provider
    moderation or :class:`ImageGenError` family for auth / rate / etc.)
    the credits are refunded via :func:`credits_service.refund` in a
    fresh transaction (the original transaction rolled back, releasing
    the cap lock) and the original exception is re-raised so the route
    layer can map it to the appropriate HTTP status. A request cancelled
    while the provider works is refunded the same way, and stays cancelled.

    An image that cannot be saved is left out of the result and is not paid
    for (R9-310). When none can be, the true-up gives every credit back and
    the storage's error is raised.

    On a concurrency-capped path
    (:class:`ConcurrencyCappedError`) NO credits are deducted — the
    cap fires before the deduct in the same transaction so the rollback
    leaves the balance untouched.

    Args:
        rls_engine: The per-request RLS-scoped SQLAlchemy
            :class:`~sqlalchemy.Engine`. Both the cap+deduct transaction
            and the refund-on-failure transaction open through this
            engine so the per-request user_id RLS scope is preserved.
        workspace_root: Per-deployment workspace root (typically
            ``settings.persona_workspace_root``). Generated bytes land
            at ``workspace_root / user_id / persona_id / uploads / <blake2b><ext>``.
        backend: A concrete
            :class:`persona.imagegen.protocol.ImageBackend` implementation
            (OpenAI gpt-image-1 via
            :class:`persona.imagegen.openai_image.OpenAIImageBackend` or
            Flux 1.1 [pro] via
            :class:`persona.imagegen.fal_image.FalImageBackend` for v0.1;
            composition root selects via
            :func:`persona.imagegen.load_image_backend`).
        user_id: Authenticated tenant identifier — feeds the advisory-
            lock key (hashed via md5 in the concurrency helper) AND the
            workspace path's ``owner_id`` segment AND the credits ledger
            ``user_id`` column.
        persona_id: Persona owning this generation. Workspace path
            segment + audit payload.
        persona_visual_style: The persona's
            :attr:`persona.schema.persona.PersonaIdentity.visual_style`
            (T10). Merged into the prompt by :func:`persona.imagegen.final_prompt`
            per D-15-4; ``None`` / empty / whitespace-only yields the
            identity branch (no merge).
        prompt: The user / runtime prompt as supplied. The visual-style
            merge runs at the service layer (here) so the backend sees
            the merged prompt; this is structurally important because a
            misconfigured tool wrapper would otherwise let the model
            bypass the merge by calling the backend directly.
        options: Closed-preset image-generation knobs
            (:class:`persona.imagegen.result.ImageGenOptions`). The
            ``count <= 4`` cap (D-15-3) is already enforced by the
            Pydantic field; this service trusts that.
        cost_source: The provenance-carrying resolver chain for real-cost
            pricing (Spec M3, T3a — ``app.state.metadata_resolver``). ``None``
            uses ``compute_turn_cost``'s static-only default; an OpenRouter
            ``usage.cost`` actual is priced regardless of source.
        billing_config: The credit-formula config (``PERSONA_CREDIT_MARKUP``);
            ``None`` reads the environment.
        ceiling_per_image: The per-image CEILING pre-deducted before the
            provider call (the denial-of-wallet guard); the charge is trued-up
            to the real cost after generation. The api route passes
            ``config.image_ceiling_credits``.
        floor: The minimum image charge (infra rides the floor, D-M3-4
            amendment). The route passes ``config.image_credit_floor``.

    Returns:
        :class:`GenerationResult` with images whose ``workspace_path``
        is populated and ``image_bytes`` is zeroed.

    Raises:
        ConcurrencyCappedError: The per-user cap is already held by a
            concurrent in-flight generation for this ``user_id`` — the
            route layer surfaces 429 + ``Retry-After``. No credits are
            touched.
        ContentRejectedError: The content check refused the final text
            (``reason="hard_line"``), before any credits were touched. Or
            provider moderation refused the prompt (input stage) or flagged
            the generated bytes (output stage,
            D-15-X-flagged-image-policy). Credits are refunded before
            the exception propagates.
        ImageGenError: Other backend failure (auth, rate limit,
            transient, timeout, unsupported option). Credits are refunded
            before the exception propagates.
    """
    # Spec 33 (D-33-X-creditspolicy-di): production passes the edition's policy;
    # default to the metered policy so a direct call keeps today's behavior.
    credits_policy = credits_policy or MeteredCreditsPolicy()
    billing_config = billing_config or BillingConfig()
    # Spec M3 (T3a, D-15-X-pre-deduct-credits): pre-deduct a per-image CEILING
    # (the denial-of-wallet guard), NOT the real cost — the real cost is only
    # known AFTER the token-metered provider call. The charge is trued-up to the
    # real cost below (deduct the delta / refund the overage).
    ceiling_total = options.count * ceiling_per_image
    # Before the cap and the credits: a refused text costs nothing (R9-396).
    merged_prompt = final_prompt(prompt, persona_visual_style)

    # Phase 1: cap + pre-deduct + backend call inside one transaction.
    # The advisory lock is held by the transaction; the await suspends
    # the coroutine but the underlying connection's transaction stays
    # open (sync SQLAlchemy on psycopg3 — the connection is a Python
    # object holding a server-side transaction; nothing about ``await``
    # closes it). On either branch the ``with`` exits, releasing the
    # lock — commit on success, rollback on exception.
    # The hold has a key so that what is not used goes back to where it came from (R9-487).
    hold_key = f"image_gen:{uuid.uuid4().hex}:pre"
    deduct_succeeded = False
    try:
        with (
            rls_engine.begin() as conn,
            acquire_user_concurrency(
                conn=conn, user_id=user_id, slots=concurrency_slots
            ) as acquired,
        ):
            if not acquired:
                # Cap held — raise BEFORE pre-deduct so the rollback
                # leaves credits untouched.
                raise ConcurrencyCappedError(
                    "image generation already in flight for this user",
                    context={"user_id": user_id, "retry_after_s": "5"},
                )

            # Pre-deduct credits inside the same transaction. The
            # deduct opens its own ``rls_engine.begin()`` internally;
            # that nested transaction commits immediately because
            # the ledger's own ``deduct_idempotent`` uses a fresh connection from
            # the pool so the deduct lands in its own transaction. The
            # TWO transactions share the same engine + the same RLS
            # scope; if the backend call later raises, we manually
            # refund (the deduct's transaction already committed).
            credits_policy.deduct_idempotent(
                rls_engine=rls_engine,
                user_id=user_id,
                amount=ceiling_total,
                reason="image_gen_pre",
                billing_key=hold_key,
            )
            deduct_succeeded = True

            # Backend dispatch happens inside the cap context so the
            # lock holds for the full provider latency (else parallel-
            # fire bypasses the cap by deducting concurrently while
            # the first generation is in flight). The deduct above
            # already committed on its own connection, so even if the
            # backend raises the deduct is observable; we refund
            # explicitly in the failure branch.
            result = await backend.generate(merged_prompt, options=options)
    except ConcurrencyCappedError:
        # Cap-capped path: no deduct happened (the raise is BEFORE the
        # deduct call) — re-raise unchanged. The ``with`` already exited
        # and the lock auto-released on rollback.
        raise
    except BaseException:
        # Every way out, not a list of types: a chain whose models all failed raises
        # AllModelsFailedError, which is not an ImageGenError, and a cancel is not even
        # an Exception (R9-388). Both kept the credits.
        # Backend-failure path: the deduct committed (own transaction),
        # the cap lock auto-released on rollback. Refund the credits in
        # a fresh transaction so the ledger captures both legs of the
        # round trip.
        if deduct_succeeded:
            credits_policy.refund(
                rls_engine=rls_engine,
                user_id=user_id,
                amount=ceiling_total,
                reason="image_gen_refund:backend_failure",
                hold_key=hold_key,
                billing_key=f"{hold_key}{_CLOSE}",
            )
        raise

    # Phase 2: persist bytes to the workspace (D-13-4 layout), before the charge:
    # the person pays for the images they can open.
    stored_images, failure = _store_images(
        result.images,
        file_storage=file_storage,
        owner_id=user_id,
        persona_id=persona_id,
        registrar=registrar,
    )

    # Spec M3 (T3a): true-up the ceiling pre-deduct to the REAL provider cost now
    # that the token-metered response is in hand (prefers the OpenRouter
    # ``usage.cost`` actual; else the resolver-chain estimate; else the floor).
    # Net charge = ceil(MARKUP × real_cost) floored: infra rides the floor.
    _true_up_image_charge(
        credits_policy,
        rls_engine,
        user_id,
        result=result,
        saved=len(stored_images),
        hold_key=hold_key,
        ceiling=ceiling_total,
        floor=floor,
        cost_source=cost_source,
        billing_config=billing_config,
    )
    if failure is not None and not stored_images:
        raise failure

    _LOG.info(
        "image generation completed",
        user_id=user_id,
        persona_id=persona_id,
        provider=result.provider,
        model=result.model,
        image_count=len(stored_images),
        latency_ms=result.latency_ms,
    )

    return result.model_copy(update={"images": stored_images})


def _true_up_image_charge(
    policy: CreditsPolicy,
    rls_engine: Engine,
    user_id: str,
    *,
    result: GenerationResult,
    saved: int,
    hold_key: str,
    ceiling: int,
    floor: int,
    cost_source: CostSource | None,
    billing_config: BillingConfig,
) -> None:
    """True-up the ceiling pre-deduct to the real image cost (Spec M3, T3a — D-M3-10).

    Prices the generation like a chat turn (``compute_turn_cost`` over the served
    model's token usage; the OpenRouter ``usage.cost`` actual takes precedence,
    basis ``actual_openrouter``; else the resolver-chain estimate; else the
    registry's per-image price times the images RETURNED, R9-198; else the
    floor), then reconciles against the ``ceiling`` already pre-deducted:

    * ``real > ceiling`` (a misconfigured-too-low ceiling) — capture the extra,
      floored at 0 so a short balance never overdraws;
    * ``real < ceiling`` (the common case) — refund the overage;
    * ``real == ceiling`` — record the real cost with a zero adjustment.

    Only the ``saved`` images are paid for (R9-310); with none the whole ceiling
    is the overage. What the row records is still the cost of the whole call.

    The true ``cost_cents`` + ``cost_basis`` land on the true-up ledger row
    (D-M3-12). Basis-agnostic: works whether the price is an actual or an
    estimate (D-M3-R4).
    """
    # Only the OpenRouter backend reports its own cost; openai, fal, nvidia and cloudflare
    # leave the result's defaults, and per-token pricing over zero tokens floored every one of
    # their images. ``generation_cost_cents`` falls back to the registry's per-image price for
    # those, multiplied by the images actually returned (R9-198: a two-image call used to pay
    # for one). A provider actual or a token estimate is for the whole call and is never
    # multiplied.
    cost_cents, basis = generation_cost_cents(result, cost_source=cost_source)
    if basis == "unpriced":
        # Still nothing: we genuinely do not know what this image cost. Keep the floor rather
        # than invent a price (a guess overcharges a person; the floor undercharges us), but
        # say which provider and model so the gap is visible. The original defect survived
        # because an unpriced image was indistinguishable from a cheap one.
        _LOG.warning(
            "image billed at the floor: no provider cost and no pricing row "
            "provider={provider} model={model}",
            provider=result.provider,
            model=result.model,
        )
    real_charge = saved_images_charge(
        result,
        cost_cents=cost_cents,
        saved=saved,
        markup=billing_config.credit_markup,
        floor=floor,
    )
    delta = real_charge - ceiling
    if delta > 0:
        policy.capture_up_to(
            rls_engine=rls_engine,
            user_id=user_id,
            amount=delta,
            reason=f"image_gen:{basis}",
            cost_cents=cost_cents,
            cost_basis=basis,
        )
    elif delta < 0:
        policy.refund(
            rls_engine=rls_engine,
            user_id=user_id,
            amount=-delta,
            reason=f"image_gen_trueup:{basis}",
            hold_key=hold_key,
            billing_key=f"{hold_key}{_CLOSE}",
            cost_cents=cost_cents,
            cost_basis=basis,
        )
    else:
        policy.deduct(
            rls_engine=rls_engine,
            user_id=user_id,
            amount=0,
            reason=f"image_gen:{basis}",
            cost_cents=cost_cents,
            cost_basis=basis,
        )


def _store_images(
    images: list[GeneratedImage],
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    registrar: FileRegistrar | None = None,
) -> tuple[list[GeneratedImage], Exception | None]:
    """Save each image on its own: one that cannot be saved does not take the others away.

    Returns the saved images, each with ``workspace_path`` populated and ``image_bytes``
    zeroed for the response envelope, and the last storage error if there was one.
    """
    stored: list[GeneratedImage] = []
    failure: Exception | None = None
    for img in images:
        try:
            relative = _persist_bytes(
                file_storage=file_storage,
                owner_id=owner_id,
                persona_id=persona_id,
                image_bytes=img.image_bytes,
                media_type=img.media_type,
                registrar=registrar,
            )
        except Exception as exc:  # noqa: BLE001 (any storage fault leaves this image out)
            failure = exc
            _LOG.warning(
                "generated image could not be saved",
                user_id=owner_id,
                persona_id=persona_id,
                error=str(exc),
            )
        else:
            stored.append(img.model_copy(update={"workspace_path": relative, "image_bytes": b""}))
    return stored, failure


def _persist_bytes(
    *,
    file_storage: FileStorage,
    owner_id: str,
    persona_id: str,
    image_bytes: bytes,
    media_type: ImageMediaType,
    conversation_id: str | None = None,
    registrar: FileRegistrar | None = None,
) -> str:
    """Write image bytes to the persona workspace; return the workspace-relative path.

    Layout per D-13-4 (reused unchanged via D-15-X-workspace-coordination):
    ``{sandbox_root}/uploads/{blake2b(bytes)}{ext}``. The blake2b digest
    is content-addressed so two generations producing the same bytes
    collapse to one file (idempotent: the upload path relies on it too).

    Args:
        sandbox_root: ``{workspace_root}/{user_id}/{persona_id}``.
        image_bytes: Raw decoded image bytes from the backend.
        media_type: IANA media type of the bytes (drives extension).
        registrar: Records the image as a file, and stores its bytes; an avatar has none.

    Returns:
        Workspace-relative path (``uploads/<blake2b><ext>``) suitable for
        :attr:`GeneratedImage.workspace_path`.
    """
    ext = _EXT_BY_MEDIA_TYPE[media_type]
    ref = hashlib.blake2b(image_bytes, digest_size=16).hexdigest()
    relative = f"{_UPLOAD_DIR_NAME}/{ref}{ext}"

    key = artifact_key(owner_id, persona_id, relative)

    # F5 T05 — D-F5-X-artifact-metadata-convention: write the sidecar so the
    # F5 artifact-list endpoint can filter generated images. Best-effort —
    # failure logs but does not abort the generation (the bytes are the
    # primary deliverable; metadata is enrichment).
    from persona_api.services.artifact_metadata import WorkspaceArtifactMetadata, utcnow
    from persona_api.services.artifact_storage import put_once, write_sidecar

    metadata = WorkspaceArtifactMetadata(
        source="generated",
        type="image",
        producing_spec="15",
        conversation_id=conversation_id,
        created_at=utcnow(),
        original_name=None,
    )

    def _sidecar() -> None:
        # Through the SAME backend as a sibling object (R5-D-4), so listing works on S3.
        # ``write_sidecar`` is best-effort (suppresses failures).
        write_sidecar(file_storage, key, metadata)

    # R5-D-4: through the storage backend. The path may be a file's version already (the
    # same picture uploaded or made before), so the bytes are never written over.
    if registrar is None:
        put_once(file_storage, key, image_bytes, content_type=media_type)
        _sidecar()
    else:
        # Spec FV0 T9a, ruling U1 (P16): a user-asked generation is a produced file of kind
        # ``other``, the user its actor, no conversation; version 1 is its content-addressed
        # path. The registration stores the bytes. An avatar never registers (U2).
        registrar.register_at(
            relative,
            image_bytes,
            name=PurePosixPath(relative).name,
            origin="produced",
            source="user",
            actor=owner_id,
            media_type=media_type,
            kind_other=True,
            then=_sidecar,
        )
    return relative


async def generate_avatar(
    *,
    file_storage: FileStorage,
    backend: ImageBackend,
    user_id: str,
    persona_id: str,
    prompt: str,
    audit_logger: ToolAuditLogger | None = None,
    payment: AvatarPayment | None = None,
) -> GenerationResult:
    """Generate + persist a persona avatar at build time (Spec 29, D-29-2/3).

    The build-time sibling of :func:`generate`. It composes the SAME backend
    + persistence + hard-line filter primitives but takes **no** per-user
    concurrency advisory lock (D-29-2): auto-avatar-gen is system-initiated at
    create, not a user-requested generation. ``payment`` moves the owner's
    credits (D-M3-11): held after the content check and before the provider
    call and given back when nothing is saved, a cancel included. **With a saved
    picture it comes back still held**: the caller settles it once the persona points
    at the picture, and releases it when that fails. Each call emits exactly one JSONL
    :class:`~persona.tools.audit.ToolAuditEvent` (no migration) tagged
    ``system_initiated=true`` / ``credits_charged=0`` so an operator can
    count auto-gen outcomes without touching the ledger.

    Unlike :func:`generate`, the prompt is **already crafted** by
    :func:`persona.imagegen.craft_avatar_prompt` (which has merged
    ``visual_style`` per D-29-1), so this entry does NOT re-merge a visual
    style. It passes the crafted text through
    :func:`persona.imagegen.final_prompt`, as every image request does: the
    D-29-1 backstop for whatever a user declares, since the crafter reflects
    it verbatim and is otherwise clean by construction.

    The function **raises** the imagegen domain exceptions on failure
    (``ContentRejectedError`` for the hard-line trigger or provider
    moderation; ``ImageGenError`` family for auth/rate/transient/timeout) —
    the build-time hook (Spec 29 T3) catches the full surface and fail-softs
    to ``avatar_url=null`` so persona-create never fails (D-29-X-fail-soft).
    The ``backend is None`` and wall-clock-timeout cases are the hook's to
    handle (the hook guards ``app.state.image_backend`` and wraps this call
    in ``asyncio.wait_for``); this entry requires a live backend.

    Args:
        workspace_root: Per-deployment workspace root. Bytes land at
            ``workspace_root / user_id / persona_id / uploads / <blake2b><ext>``,
            served by the existing uploads route (provenance-blind).
        backend: A live :class:`~persona.imagegen.protocol.ImageBackend`.
        user_id: Authenticated owner — workspace path segment + audit.
        persona_id: The persona being built — workspace path + audit.
        prompt: The already-crafted avatar prompt (incl. the ``visual_style``
            merge). Passed to the backend verbatim; NOT re-merged.
        audit_logger: Optional JSONL tool-audit sink. When provided, one
            ``ToolAuditEvent`` is emitted per call recording the outcome.
        payment: What the owner pays for the picture; ``None`` charges nothing.

    Returns:
        A :class:`GenerationResult` whose single image has
        ``workspace_path`` populated and ``image_bytes`` zeroed.

    Raises:
        ContentRejectedError: The hard-line filter tripped (prompt never
            persisted — hash only) OR provider moderation refused the
            prompt/bytes.
        ImageGenError: Other backend failure (auth/rate/transient/timeout/
            unsupported option).
        CreditsExhaustedError: The owner cannot pay for it; the provider was not called.
        DailySpendCapExceededError: The same, for the owner's daily limit.
    """
    options = _AVATAR_OPTIONS

    # 1. Hard-line categorical filter: the D-29-1 defense-in-depth backstop.
    #    Runs BEFORE the provider call; on trigger the provider is never
    #    consulted, the prompt is NEVER persisted (hash only), and it raises
    #    so the hook fail-softs to null.
    try:
        prompt = final_prompt(prompt)
    except ContentRejectedError as exc:
        category = exc.context["category"]
        prompt_sha256 = exc.context["prompt_sha256"]
        _emit_avatar_audit(
            audit_logger=audit_logger,
            persona_id=persona_id,
            provider=backend.provider_name,
            model=backend.model_name,
            outcome="content_rejected_hard_line",
            is_error=True,
            resource=f"sha256:{prompt_sha256}",
            extra={"category": category, "prompt_sha256": prompt_sha256},
        )
        _LOG.warning(
            "generate_avatar hard-line trigger; provider not called",
            persona_id=persona_id,
            category=category,
            prompt_sha256=prompt_sha256,
        )
        raise

    # 2. The owner's credits, before the provider is called.
    if payment is not None:
        try:
            payment.hold(backend)
        except (CreditsExhaustedError, DailySpendCapExceededError) as exc:
            _emit_avatar_audit(
                audit_logger=audit_logger,
                persona_id=persona_id,
                provider=backend.provider_name,
                model=backend.model_name,
                outcome="error",
                is_error=True,
                resource="credits",
                extra={"error_type": type(exc).__name__, "reason": "not_paid"},
            )
            raise
    # 3. Backend dispatch, cap-free (no advisory lock). Provider exceptions are audited then
    #    re-raised for the hook.
    try:
        try:
            result = await backend.generate(prompt, options=options)
        except ContentRejectedError as exc:
            _emit_avatar_audit(
                audit_logger=audit_logger,
                persona_id=persona_id,
                provider=backend.provider_name,
                model=backend.model_name,
                outcome="content_rejected_provider",
                is_error=True,
                resource=backend.provider_name,
                extra={
                    "stage": exc.context.get("stage", ""),
                    "reason": exc.context.get("reason", "provider_moderation"),
                },
            )
            raise
        except ImageGenError as exc:
            error_type = type(exc).__name__
            _emit_avatar_audit(
                audit_logger=audit_logger,
                persona_id=persona_id,
                provider=backend.provider_name,
                model=backend.model_name,
                outcome="error",
                is_error=True,
                resource=backend.provider_name,
                extra={"error_type": error_type, "reason": exc.context.get("reason", error_type)},
            )
            raise

        # 4. Persist bytes to the workspace (D-13-4 layout), same content-
        #    addressed write as ``generate``; the avatar is one square image.
        # R5-D-4: persistence now routes through file_storage (the backend owns the
        # path resolution + dir creation); no local sandbox_root needed here.
        stored_images: list[GeneratedImage] = []
        for img in result.images:
            relative = _persist_bytes(
                file_storage=file_storage,
                owner_id=user_id,
                persona_id=persona_id,
                image_bytes=img.image_bytes,
                media_type=img.media_type,
                conversation_id=None,
            )
            stored_images.append(
                img.model_copy(update={"workspace_path": relative, "image_bytes": b""})
            )
    except BaseException:
        # Also a cancel, which is how the caller's time limit arrives.
        if payment is not None:
            payment.release()
        raise
    if payment is not None and not stored_images:
        payment.release()

    # 5. Success: one zero-cost system audit event.
    _emit_avatar_audit(
        audit_logger=audit_logger,
        persona_id=persona_id,
        provider=result.provider,
        model=result.model,
        outcome="ok",
        is_error=False,
        resource=result.provider,
        extra={"image_count": str(len(stored_images)), "latency_ms": f"{result.latency_ms:.1f}"},
    )
    _LOG.info(
        "avatar generation completed",
        user_id=user_id,
        persona_id=persona_id,
        provider=result.provider,
        model=result.model,
    )
    return result.model_copy(update={"images": stored_images})


def _emit_avatar_audit(
    *,
    audit_logger: ToolAuditLogger | None,
    persona_id: str,
    provider: str,
    model: str,
    outcome: str,
    is_error: bool,
    resource: str,
    extra: dict[str, str] | None = None,
) -> None:
    """Emit one avatar-gen :class:`ToolAuditEvent` (JSONL, no migration).

    Tagged ``system_initiated=true`` / ``credits_charged=0`` so the free,
    system-initiated nature of build-time avatar generation (D-29-2) is
    visible in the audit trail. ``outcome`` mirrors the ``generate_image``
    tool-factory vocabulary (``ok`` / ``content_rejected_hard_line`` /
    ``content_rejected_provider`` / ``error``). No-ops when no logger is
    wired (CLI / tests that don't assert on audit). A write that fails is logged:
    it must not lose a picture, or hide why there is none.
    """
    if audit_logger is None:
        return
    metadata: dict[str, str] = {
        "outcome": outcome,
        "provider": provider,
        "model": model,
        "system_initiated": "true",
        "credits_charged": "0",
    }
    if extra:
        metadata.update(extra)
    event = ToolAuditEvent(
        timestamp=datetime.now(UTC),
        persona_id=persona_id,
        tool_name=_AVATAR_TOOL_NAME,
        action="execute",
        resource=resource,
        is_error=is_error,
        metadata=metadata,
    )
    try:
        audit_logger.emit(event)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        _LOG.warning(
            "avatar audit write failed",
            persona_id=persona_id,
            outcome=outcome,
            error=type(exc).__name__,
        )


@runtime_checkable
class _ToolAuditForgetter(Protocol):
    """A tool audit logger that can remove a persona's events: the JSONL one only.

    The Postgres one has no ``forget``: the request role it runs on may only insert into
    ``tool_audit_events``. Those rows are removed by the erasure and the erase sweep, on the
    platform engine (R9-383).
    """

    def forget(self, persona_id: str) -> int: ...


class ImagegenAvatarGenerator:
    """The real :class:`~persona_api.jobs.handlers.avatar.AvatarGenerator` (R9-013).

    The durable-queue counterpart of the inline create hook
    (``routes/personas.py::_maybe_generate_avatar``), composed at the worker root
    whenever the image backend + file storage are present (the worker then
    carries the handler, and the routes enqueue because it does). It reuses the
    SAME generation + persistence + billing implementation the inline path runs:
    the demographic-safe crafted prompt (D-29-1) over the persona's declared
    identity, then the build-time entry :func:`generate_avatar` (hard-line
    filter, the owner's credits, provider dispatch, D-13-4 workspace persist, one
    system-initiated audit event), bounded by the same ``avatar_gen_timeout_s`` wall
    clock. The credits move through
    :class:`~persona_api.services.avatar_billing.AvatarPayment` (Spec M3 D-M3-11, the
    one seam both paths share).

    Outcome mapping onto the ``AvatarGenerator`` Protocol:

    - **content rejection** (hard-line backstop or provider moderation) →
      ``None`` — a deterministic decline, NOT a failure: the persona simply
      keeps no avatar (the handler's documented no-op outcome); nothing is billed;
    - **synthetic persona** (R9-155: it is drawn as its own mark, not a face) →
      ``None``, the same deterministic decline. The routes do not enqueue for
      one at all; this covers the job that was already in flight when the
      persona was edited, and it must never take the retry arm below;
    - **timeout** → raise; the handler ends the job, as the picture may be billed to us;
    - **other provider error** → raise: the A0 retry policy retries the
      transient class with backoff, then dead-letters honestly (the durable
      queue's improvement over the inline hook's single fail-soft shot);
    - **the owner cannot pay** (no credits, or the daily limit) → raise, before the
      provider is called; the handler ends the job without another try;
    - **success** → the bare workspace ref (``uploads/<blake2b>.<ext>``) —
      exactly the value the inline hook stores, which the web's authed-image
      hook resolves; ``cost_micros`` carries the provider cost (0 when no billing
      seam is composed). The owner's credits are still held then: the handler calls
      ``settle`` or ``release`` on it, after its write of ``avatar_url``.
    """

    def __init__(
        self,
        *,
        backend: ImageBackend,
        file_storage: FileStorage,
        audit_logger: ToolAuditLogger | None = None,
        timeout_s: float = 25.0,
        credits_policy: CreditsPolicy | None = None,
        rls_engine: Engine | None = None,
        cost_source: CostSource | None = None,
        image_credit_floor: int = 1,
    ) -> None:
        self._backend = backend
        self._file_storage = file_storage
        self._audit_logger = audit_logger
        self._timeout_s = timeout_s
        self._credits_policy = credits_policy
        self._rls_engine = rls_engine
        self._cost_source = cost_source
        self._image_credit_floor = image_credit_floor

    def discard(self, *, persona_id: str, owner_id: str) -> None:
        """Remove everything stored for a persona that was deleted during its generation.

        Its stored objects, and its JSONL tool log, which :func:`generate_avatar` writes on every
        outcome and which the erasure may already have removed (R9-383). On the Postgres tool
        audit backend this removes no rows: the erasure's late_writes step and the erase sweep
        do, on the platform engine.
        """
        try:
            self._file_storage.delete_prefix(persona_prefix(owner_id, persona_id))
        finally:
            if isinstance(self._audit_logger, _ToolAuditForgetter):
                self._audit_logger.forget(persona_id)

    async def generate(
        self, *, persona_id: str, owner_id: str, yaml_str: str, billing_key: str
    ) -> AvatarResult | None:
        # Local imports: AvatarResult lives in the handler module (which this
        # module must not import at module scope — the handler seam stays
        # mechanism-agnostic) and persona_service pulls the store stack.
        from persona_api.jobs.handlers.avatar import AvatarResult
        from persona_api.services import persona_service
        from persona_api.services.avatar_billing import AvatarPayment

        persona = persona_service.load_persona_from_yaml(
            yaml_str, persona_id=persona_id, owner_id=owner_id
        )
        try:
            prompt = craft_avatar_prompt(persona.identity)
        except SyntheticPersonaHasNoPortraitError:
            # This persona is drawn as its own mark (R9-155). A decline, not a
            # failure: returning None settles the job SUCCEEDED, where raising
            # would burn all three attempts and dead-letter a job that was
            # right the first time. Reachable when a persona was edited to
            # synthetic after its job was already enqueued.
            _LOG.info("avatar declined: persona is synthetic", persona_id=persona_id)
            return None
        payment = (
            AvatarPayment(
                credits_policy=self._credits_policy,
                rls_engine=self._rls_engine,
                cost_source=self._cost_source,
                image_credit_floor=self._image_credit_floor,
                owner_id=owner_id,
                billing_key=billing_key,
            )
            if self._rls_engine is not None
            else None
        )
        try:
            result = await asyncio.wait_for(
                generate_avatar(
                    file_storage=self._file_storage,
                    backend=self._backend,
                    user_id=owner_id,
                    persona_id=persona_id,
                    prompt=prompt,
                    audit_logger=self._audit_logger,
                    payment=payment,
                ),
                timeout=self._timeout_s,
            )
        except ContentRejectedError:
            # Deterministic decline (hard-line / provider moderation) — already
            # audited inside generate_avatar. No avatar, no error, no retry.
            return None
        # ImageGenError (auth/rate/transient) and TimeoutError propagate: the handler
        # ends the job on a timeout, and the executor's retry policy owns the rest
        # (R9-013 keeps genuinely-transient failures retryable).
        workspace_path = result.images[0].workspace_path if result.images else None
        if not workspace_path:
            return None  # defensive — nothing to point at (mirrors the inline hook)
        if payment is None:
            return AvatarResult(avatar_url=workspace_path, provider=result.provider)
        return AvatarResult(
            avatar_url=workspace_path,
            cost_micros=payment.cost_micros(result),
            provider=result.provider,
            settle=partial(payment.settle, result),
            release=payment.release,
        )
