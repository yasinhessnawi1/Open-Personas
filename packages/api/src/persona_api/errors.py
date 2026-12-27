"""API-domain exceptions and FastAPI exception handlers (spec 08, T02).

Every API-domain failure is a subclass of ``persona.errors.PersonaError`` so it
carries the project's structured ``context: dict[str, str]`` (D-01-12) and the
existing log idioms apply. The handlers translate each exception — ours, the
re-used core/runtime ones, and Pydantic ``ValidationError`` — into the right HTTP
status with a structured JSON body. Stack traces and internal messages are never
leaked to the client (security-first, ENGINEERING_STANDARDS §1.1); a generic 500
hides unexpected errors while the real detail goes to the logs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from persona.errors import (
    BackgroundWorkUnavailableError,
    CreditsExhaustedError,
    DailySpendCapExceededError,
    PersonaError,
    PersonaNotFoundError,
    RuntimeWriteForbiddenError,
    ScheduleStateError,
    SchemaVersionMismatchError,
    ToolNotAllowedError,
)
from persona.files.paths import NonCanonicalRefError
from persona.imagegen.errors import ImageGenUnavailableError, SyntheticPersonaHasNoPortraitError
from persona.logging import get_logger
from persona.sandbox.errors import (
    SandboxQuotaExceededError,
    SandboxUnavailableError,
)
from pydantic import ValidationError

if TYPE_CHECKING:
    from fastapi import FastAPI

_log = get_logger("api.errors")

#: What a person reads when they write while the answer before is still being written.
TURN_ALREADY_ACTIVE_DETAIL = (
    "This conversation is still getting an answer. Wait until it is done, then try again."
)

__all__ = [
    "TURN_ALREADY_ACTIVE_DETAIL",
    "AuthenticationError",
    "BillingProviderUnavailableError",
    "CloudConfigRefusedError",
    "ErasureRecordError",
    "CommunityDbError",
    "ChainHeadIndexInvalidError",
    "ChainHeadsConflictError",
    "CommunitySchemaUpgradeError",
    "DocumentReadError",
    "ApprovalPendingError",
    "ConcurrencyCappedError",
    "LegGateMissingTaskError",
    "WorkBriefTooLongError",
    "ConnectorServiceUnavailableError",
    "ConversationNotFoundError",
    "CreditsExhaustedError",
    "DailySpendCapExceededError",
    "MCPAppAlreadyAdoptedError",
    "MCPAppNotAdoptableError",
    "MCPCredentialError",
    "MCPOAuthError",
    "MCPOAuthProviderError",
    "MCPOAuthStateError",
    "MCPOAuthUnavailableError",
    "MCPRuntimeCapacityError",
    "MCPServerNotFoundError",
    "MemoryNodeNotFoundError",
    "InviteInvalidError",
    "OwnInviteError",
    "SensitiveDataAnswerRequiredError",
    "ShareLimitError",
    "SharedPersonaNotFoundError",
    "SharingOffError",
    "SharingEndedError",
    "PersonaChangedElsewhereError",
    "MCPServerValidationError",
    "ModelBackendUnavailableError",
    "PublicNoAuthRefusedError",
    "RateLimitExceededError",
    "RefinementLimitError",
    "RunNotFoundError",
    "RunPersonaOwnerMismatchError",
    "ScheduleStateError",
    "SubscriptionSyncError",
    "TurnAlreadyActiveError",
    "TurnNotActiveError",
    "TurnTargetInvalidError",
    "VoiceServiceUnavailableError",
    "register_exception_handlers",
]


# AuthenticationError was relocated to ``persona.errors`` at spec V1 T03
# (D-V1-X-jwt-verifier-extraction) so persona-voice can raise it from the
# extracted ``persona.auth.jwt_verifier.make_jwt_verifier`` without taking a
# persona-api dependency. Re-exported here for back-compat with the existing
# persona-api import sites (``from persona_api.errors import AuthenticationError``).
# Spec R2 F-07 (R2-D-8): the PROVIDER-key auth error — a subclass of
# ``ProviderError(PersonaError)``, NOT of the ``persona.errors.AuthenticationError``
# above. A rotated/invalid model key surfaces this mid-request; without a dedicated
# handler it falls through the catch-all ``_domain_500`` → 500. Aliased to avoid
# shadowing the auth class; mapped to 401 below.
from persona.backends.errors import AuthenticationError as BackendAuthenticationError  # noqa: E402
from persona.errors import AuthenticationError  # noqa: E402, F401

# CreditsExhaustedError was relocated to ``persona.errors`` at Spec 19 L6c
# (D-19-X-credits-service-domain-relocation) alongside the credits_service
# move so persona-voice can raise it from
# :func:`persona.credits.service.require_credits` without taking a persona-api
# dependency. Imported above (``from persona.errors import ...``) and listed
# in ``__all__`` for back-compat with the existing persona-api import sites
# (``from persona_api.errors import CreditsExhaustedError``).


class PublicNoAuthRefusedError(PersonaError):
    """Raised at startup when community/no-auth detects a public bind (Spec 33, D-33-4).

    The fail-safe against an accidentally-exposed open, unauthenticated instance
    that would burn the operator's model keys. ``context`` carries the offending
    ``host``. Set ``PERSONA_ALLOW_PUBLIC_NOAUTH=1`` to override, or run the
    ``cloud`` edition for a public/shared deploy.
    """


class BillingProviderUnavailableError(PersonaError):
    """Raised when the Stripe API call behind a billing route fails (Spec M5, T3-fix).

    The checkout + portal routes call Stripe over the network, and any Stripe error
    (auth, rate limit, connection, provider outage) previously escaped the route raw
    and surfaced as a **500 with a stack trace**. That leaks internals on a dependency
    outage and gives the web no structured error to render, so the user sees a dead
    spinner instead of "nothing was charged".

    Catching at the route boundary and re-raising as a domain error is the standard
    adapter-boundary discipline (ENGINEERING_STANDARDS §1): provider exceptions never
    travel past the seam that owns the provider. The route maps this to a 502, which
    says truthfully that the payment provider is unreachable and NOT that the caller
    did something wrong (a 4xx would blame the user for an outage).

    Nothing is charged when this is raised: the session was never created, so there is
    no partial state to reconcile.
    """


class SubscriptionSyncError(PersonaError):
    """Raised when a Stripe webhook could not bring a subscription row up to date (R9-395).

    Left to the 500 of an unmapped domain error on purpose: Stripe then delivers the event
    again, so it is not lost.
    """


class CloudConfigRefusedError(PersonaError):
    """Raised at startup when a ``cloud`` deploy is misconfigured (Spec R2, R2-D-1).

    The fail-fast for the highest-severity audit findings — a cloud edition must
    not silently ship authless (F-01) or run the request path as an
    RLS-bypassing superuser (F-06) or skip the JWT audience check (F-05). The
    guard refuses to start unless, for ``PERSONA_EDITION=cloud``:

    - ``APP_DATABASE_URL`` is set AND distinct from ``DATABASE_URL`` (the request
      path must use the non-superuser ``persona_app`` role, not the superuser DSN);
    - ``PERSONA_API_JWT_AUDIENCE`` is non-empty (cloud forces the ``aud`` check);
    - a defense-in-depth probe finds the rls_engine's role is NOT a superuser.

    ``context`` carries the offending ``edition`` (+ ``reason`` for which check
    tripped). There is intentionally NO request-time exception handler: like its
    sibling guards (:class:`PublicNoAuthRefusedError`,
    :class:`CloudGatewayNotVettedError`) this must crash the boot, never degrade.
    """


class DocumentReadError(PersonaError):
    """An attached document's text could not be read back (Spec WIN T2).

    Raised by ``document_service.get_document_text`` instead of returning an empty
    string: a document that silently vanished from the prompt would look, to the model
    and the user, as if it had been read. The turn says so instead. ``context["reason"]``
    is ``stored_text_missing``, ``original_missing``, or why the re-parse failed or was
    refused (the parser's own reason, or the error's type).
    """


class CommunityDbError(PersonaError):
    """Raised when the community managed-Postgres substrate cannot be provisioned (Spec K10, T1).

    The fail-fast for the invisible product-managed database (D-K10-1/-9/-10): a
    misconfigured mode (``PERSONA_COMMUNITY_DB_MODE=external`` with no
    ``DATABASE_URL``), a datadir whose ``PG_VERSION`` disagrees with the bundled
    Postgres major (refuse-don't-corrupt — D-K10-10), a unix-socket datadir path
    that would exceed the AF_UNIX ``sun_path`` cap (D-K10-10), or the embedded
    Postgres package being unavailable. ``context`` carries the offending
    ``reason`` (+ the ``mode`` / ``path`` / ``major`` at fault). Like the sibling
    startup guards this crashes the boot rather than degrading to an unusable
    store.
    """


class ChainHeadIndexInvalidError(PersonaError):
    """Raised by migration 059 when an INVALID index already has the head index's name.

    A failed ``CREATE INDEX CONCURRENTLY`` leaves one. It enforces nothing, and
    ``IF NOT EXISTS`` would take it for the finished index, so the upgrade refuses instead and
    says to drop it. ``context`` carries the ``index`` name.
    """


class AccountEraseConfirmationError(PersonaError):
    """The account delete's confirmation did not match the account (→ 422; R9-284 T9)."""


class AccountErasureUnavailableError(PersonaError):
    """This process cannot run an account erasure (no runner or platform engine) (→ 503)."""


class ClerkWebhookRejectedError(PersonaError):
    """A Clerk webhook delivery failed verification or could not be read (→ 400; R9-284 T9).

    ``context`` carries a short ``reason`` code, never the body or a header value.
    """


class ClerkCallError(PersonaError):
    """A call to Clerk's Backend API failed (R9-284 T9 account erasure).

    ``context`` carries the HTTP ``status`` only: a response body may hold personal data.
    """


class ErasureRecordError(PersonaError):
    """The erasure ledger refused a write (R9-284).

    It holds ids, step names and counts and nothing else, and a finished erasure is final, so
    this is a bug in the caller rather than something a user did. ``context`` carries a
    ``reason`` and never the refused value, which may be the very content being kept out.
    """


class ChainHeadsConflictError(PersonaError):
    """Raised by migration 059 when a memory version chain has two current versions (R9-205).

    The index that prevents this cannot be built over rows that already break it. A schema step
    has no dry run and no audit trail, so it refuses rather than repairs, and refusing changes
    nothing: it runs in the migration's one transaction. ``context`` carries the ``chains``
    count and ``by_kind``, and never row content, because this reaches deploy logs.
    """


class CommunitySchemaUpgradeError(PersonaError):
    """Raised when a community SQLite database cannot be brought to the current schema (R9-174).

    The community edition creates its SQLite schema with ``metadata.create_all``
    and deliberately skips the cloud Alembic chain (Postgres-only DDL), so an
    existing database is reconciled column by column at boot instead. SQLite can
    only ADD a column: it cannot add a PRIMARY KEY or UNIQUE column, cannot add a
    NOT NULL column that would be NULL on the rows already there, and cannot add
    one whose default is not a literal. Those shapes need a full table rebuild,
    which this code will not do behind the operator's back, so it refuses with a
    message naming the table, the column and the two ways out. ``context`` carries
    the ``table``, ``column`` and ``reason``. Like the sibling startup guards this
    crashes the boot rather than serving a half-upgraded database.
    """


class CloudGatewayNotVettedError(PersonaError):
    """Raised at startup when cloud has a Docker MCP Gateway URL but no vetting ack (N1, D-N1-7).

    A cloud (multi-tenant) gateway is connect-only to an operator-run gateway whose
    aggregated tools are SHARED across tenants — so it must be operator-vetted. Mirroring
    the D-33-4 public-noauth guard, the operator must acknowledge the vetted-shared
    posture via ``PERSONA_ALLOW_CLOUD_GATEWAY=1``; per-tenant gateways, per-tenant
    container-running, and per-user secret injection are deferred (D-N1-7). Unset the
    gateway URL or set the ack flag.
    """


class PerTenantMCPNotAckedError(PersonaError):
    """Raised at startup when cloud has the per-tenant MCP runtime on but no ack (N6, N6-D-5).

    The per-tenant runtime runs a user's chosen image-MCP server per tenant (a Fly Machine)
    with their secret injected — third-party code executed per-tenant, at a per-active-tenant
    cost. Like :class:`CloudGatewayNotVettedError` / :class:`PublicNoAuthRefusedError`, cloud
    refuses to start with the runtime configured (a Fly app set) unless the operator
    acknowledges the vetted, per-active-tenant-cost posture via
    ``PERSONA_ALLOW_PER_TENANT_MCP=1``. Community is never gated (no per-tenant runtime).
    Unset the Fly app or set the ack flag. There is NO request handler — this crashes the
    boot, never degrades.
    """


class ConversationNotFoundError(PersonaError):
    """Raised when a conversation is not visible to the current user (→ 404)."""


class RunNotFoundError(PersonaError):
    """Raised when a run is not visible to the current user (→ 404)."""


class RunPersonaOwnerMismatchError(PersonaError):
    """Raised when a run's persona does not belong to the run's owner (→ 500).

    The ``runs`` table carries a composite FK ``(persona_id, owner_id) → personas(id,
    owner_id)``: a run's persona MUST be the same owner's. A background writer that hits
    it has a broken invariant upstream, so the write fails loudly instead of skipping the
    record — an unrecorded run is invisible, which is the failure mode this guards.
    ``context`` carries ``run_id`` / ``owner_id`` / ``persona_id``.
    """


class RunRecordEmptyError(PersonaError):
    """Raised when a terminal run record has no step to carry a note (→ 500).

    A completed run always ends on its final step, so a stamp that finds no steps has a
    broken caller upstream, not a runtime condition; raising is what keeps the origination
    stamp from silently vanishing. ``context`` carries ``run_id`` / ``conversation_id``.
    """


class AccountErasedError(PersonaError):
    """The account this request authenticates as was erased, or is being erased (→ 410).

    D-R9-284-account-erase: an erased account's id is refused for good. Clerk never reuses a
    user id, so a token issued before the erasure is the only way to arrive with one, and it
    must not provision the account again. ``context`` is empty: the id is not echoed back.
    """


class MemoryNodeChangedError(PersonaError):
    """A Memory node changed while it was being written, every try (→ 409; R9-284).

    The graph's node writes are a compare-and-set on what the writer read
    (D-R9-284-node-cas); the store re-reads and retries a few times, and when another writer
    keeps winning the user is asked to try again. ``context`` carries the ``node_id``.
    """


class PersonaChangedElsewhereError(PersonaError):
    """An editor save sent a stamp that is no longer the persona's (→ 409; R9-359).

    The editor sends the ``updated_at`` it loaded as ``expected_updated_at``. Something else
    wrote the persona since (a tool granted in chat, a voice set, another save), so the
    editor's whole document would write over that change. Nothing is written; the editor
    keeps the user's edits and offers to reload. ``context`` carries the persona ``id``.
    """


class InviteInvalidError(PersonaError):
    """An invite to a shared persona cannot be used (→ 404).

    One answer for a token that is wrong, used, canceled or expired, so nobody learns which of
    them they hold.
    """


class OwnInviteError(PersonaError):
    """The owner of a shared persona opened their own invite (→ 409)."""


class SensitiveDataAnswerRequiredError(PersonaError):
    """The person has not answered the question about sensitive information (→ 409)."""


class ShareLimitError(PersonaError):
    """A shared persona has as many members or open invites as it can (→ 409)."""


class SharingOffError(PersonaError):
    """The operator has switched sharing off, which ends nothing: invites keep working (→ 404)."""


class SharedPersonaNotFoundError(PersonaError):
    """No share, or no copy, of this person's with that id (→ 404)."""


class SharingEndedError(PersonaError):
    """A turn was asked of a copy whose sharing has ended. The Claude connector answers it."""


class MemoryNodeNotFoundError(PersonaError):
    """Raised when a Memory (graph) node is not the current user's (→ 404; Spec K5).

    The Memory read/edit/delete surface (``/v1/memory/nodes/{id}``) 404s when the
    node id is unknown or belongs to another user — RLS already scopes the read, so
    a miss is indistinguishable from "not yours," which is the correct, leak-free
    signal. ``context`` carries the ``node_id``.
    """


class TurnAlreadyActiveError(PersonaError):
    """Raised when a chat turn is already running for the conversation (→ 409).

    Spec P1 (D-P1-one-active-turn): exactly one active chat turn per
    conversation. A second
    ``POST /messages`` while a turn is in flight is **blocked** (not queued) so
    the standard chat UX (composer disabled while the persona answers) is
    honest. ``context`` carries ``conversation_id``. Backstopped at the DB by the
    partial-unique index on ``messages(conversation_id) WHERE
    streaming_status='running'``.
    """


class TurnTargetInvalidError(PersonaError):
    """Raised when a regenerate/edit target isn't the conversation's current TAIL (→ 422).

    R9-025 leg C: v1 scope is conversation-tail-only — ``regenerate``'s target must be
    the LAST assistant message; ``edit``'s target must be the LAST user message (or the
    second-to-last message when the last is that user message's own assistant reply —
    the normal completed-turn shape). No branching of older history (a future tree-
    semantics feature). Checked AFTER :class:`TurnAlreadyActiveError` (a genuinely
    active turn always 409s first) and covers three cases: the id doesn't belong to
    this conversation at all, it belongs but isn't at the tail (an older turn), or it
    was already superseded (a duplicate click / a race with a concurrent regenerate or
    edit). ``context`` carries ``conversation_id``, ``message_id``, and ``reason``
    (``not_last_assistant_message`` | ``not_last_user_message`` | ``already_superseded``).
    """


class TurnNotActiveError(PersonaError):
    """Raised when a conversation has no live chat turn to reattach to (→ 404; spec P1).

    The reattach surface (``GET …/active-turn``, ``…/active-turn/events``,
    ``…/active-turn/cancel``) returns 404 when no turn is in flight — the turn
    finished, was interrupted, or never started. The web client treats this as
    "reconcile via the conversation history" rather than tailing. ``context``
    carries ``conversation_id``. Mirrors the runs ``RunNotFoundError("run is not
    active")`` signal.
    """


class RateLimitExceededError(PersonaError):
    """Raised when a user exceeds an endpoint's per-minute limit (→ 429).

    ``context`` carries the rate-limit metadata the handler turns into
    ``X-RateLimit-*`` / ``Retry-After`` headers: ``limit``, ``remaining`` (0),
    ``reset`` (epoch seconds when the window resets).
    """


class RefinementLimitError(PersonaError):
    """Raised when an authoring-refinement request exceeds the 3-round cap (→ 422; D-10-5)."""


class ConcurrencyCappedError(PersonaError):
    """Raised when a per-user in-flight cap is exhausted (→ 429; D-15-X-concurrency-cap).

    Distinct from :class:`RateLimitExceededError` (per-minute count window):
    a concurrency cap is the *in-flight* bound — the user already has one
    image-generation request running and a second arrived before the first
    completed. The cap is enforced via Postgres advisory transactional
    locks (``pg_try_advisory_xact_lock`` keyed by ``hash(user_id)``) so
    the bound holds across multiple API workers (D-15-X-concurrency-cap;
    async-semaphore rejected). ``context`` always carries ``user_id`` and
    may carry ``retry_after_s`` to feed the HTTP ``Retry-After`` header.
    """


class ApprovalPendingError(PersonaError):
    """A reply was sent to a task whose wait is a pending approval (Spec W1, T6; → 409).

    The approval is the one referent that resolves that wait; a free-text reply would either
    be lost or resume past the gate without an answer. The body names the proposal.
    """


class WorkBriefTooLongError(PersonaError):
    """A one-off brief over the dispatch cap (Spec W1, D-W1-7 / D-W1-28; → 413).

    Raised by ``work_dispatch_service`` with the human sentence as its message, so the
    handler answers with words a person reads, never a raw validation body.
    """


class LegGateMissingTaskError(PersonaError):
    """A policy-gated leg runner was asked to build without its task (Spec W1, D-W1-1).

    The gate derives from the task's contract; building without it would silently run the
    leg ungated, which is the exact regression the guard exists to prevent. Fail fast.
    """


class MCPServerNotFoundError(PersonaError):
    """Raised when a BYO MCP server is not visible to the current user (→ 404; spec 30)."""


class MCPServerValidationError(PersonaError):
    """Raised when a user-supplied MCP server URL is rejected (→ 422; spec 30, D-30-4).

    Covers the SSRF guard (private/loopback/link-local/metadata target, non-https
    scheme, unresolvable host) and basic field validation. ``context`` carries a
    redacted ``reason`` — never the resolved internal IP in a way that aids
    reconnaissance beyond the category.
    """


class MCPCredentialError(PersonaError):
    """Raised when BYO-MCP credential encryption is unavailable/misconfigured (→ 503; D-30-4).

    The operator did not configure ``MCP_CREDENTIAL_KEY`` but a server carrying
    credentials was submitted. Fail loud (never store a secret in plaintext);
    the message never leaks the key or the credential.
    """


class MCPRuntimeSubstrateError(PersonaError):
    """Raised when the per-tenant MCP runtime substrate (Fly Machines) fails (Spec N6, T2b).

    A transport/API failure creating, starting, stopping, or querying a per-tenant
    Machine. The runtime catches this and fails SOFT to
    ``not_connected(reason="fly_outage")`` (N6-D-6) — it never propagates into the persona
    load. ``context`` carries only the method + HTTP status; **never a response body**
    (a Machine-create echoes its ``env``, which holds the injected secret).
    """


class MCPAppNotAdoptableError(PersonaError):
    """Raised when a persona may not self-adopt a catalog app (→ 403; Spec N4, N4-D-6).

    The vetted-set gate refused the entry BEFORE any write (fail-closed): it is not a
    ``type: remote`` app with a ``remote_url`` (local-container / deferred, N4-D-2), or —
    in cloud — it is not in the operator allowlist (``PERSONA_MCP_ADOPT_VETTED``). Nothing
    was written or assigned. ``context`` names the app; never a secret.
    """


class MCPRuntimeCapacityError(PersonaError):
    """Raised when a tenant is at its per-tenant image-runtime cap (→ 409; Spec N6, N6-D-3).

    Enforced at ASSIGN (enable), never lazily at spawn: the (N+1)th image-runtime enable is
    denied here BEFORE any row/Machine is created, so a single tenant can't trigger a
    spawn-storm. The user-facing state is ``not_connected(reason="runtime_capacity")``
    (N6-D-6). ``context`` carries the cap; disable/remove another image server first.
    """


class MCPAppAlreadyAdoptedError(PersonaError):
    """Raised when the caller already has a server by this app's name (→ 409; Spec N4).

    A clear conflict (not a 500): re-adopting an app the user already set up. Update or
    remove the existing server first. ``context`` names the app; never a secret.
    """


class MCPOAuthError(PersonaError):
    """Base for a fail-closed MCP OAuth failure (→ 400; Spec R8, R8-D-6).

    Every OAuth failure — bad ``state``, redirect mismatch, code-exchange error,
    refresh failure, an unconfigured provider — surfaces here (or a subclass) and
    leaves the server **not connected**, never half-authenticated. Handlers emit a
    GENERIC body; ``message``/``context`` are author-controlled and carry a redacted
    category only, NEVER a token, code, verifier, or client secret.
    """


class MCPOAuthProviderError(MCPOAuthError):
    """The requested OAuth provider is unknown or not configured (→ 400; R8-D-1/7).

    GitHub is offered only when the operator set its client_id/secret (T9.5 runbook);
    an unconfigured / misspelled provider fails closed here before any redirect.
    """


class MCPOAuthUnavailableError(MCPOAuthProviderError):
    """The sign-in server could not be reached, or cannot serve now (5xx, 429, a redirect).

    It said nothing about the user's connection, so a refresh keeps the stored tokens and
    tries again later instead of dropping the server to not-connected. If the refresh token
    was spent after all, the next try is refused and the tokens are dropped then. Everywhere
    else it is an ordinary provider error.
    """


class MCPOAuthStateError(MCPOAuthError):
    """The callback ``state`` is missing / expired / not the caller's (→ 400; R8-D-6).

    The CSRF gate. Any ``state`` that does not map to a live, un-consumed, in-TTL row
    owned by the current user is rejected — no token is written (fail-closed). The
    body never distinguishes the sub-reason to callers (no oracle).
    """


class ModelBackendUnavailableError(PersonaError):
    """No usable model backend for a model-required write path (→ 503; R1-D-2).

    Raised by the route-local runtime guard at the authoring / chat / run paths
    when the deployment has no usable model backend — either the runtime was
    never wired (no model configured at all) or a configured tier cannot
    construct a backend because no API key is set (community keyless boot). A
    deliberate, documented unavailability (mirrors :class:`ImageGenUnavailableError`),
    NOT a leaked 500. Route-local by design: a cloud bad-key still surfaces
    through the normal provider path, so the global ``AuthenticationError``
    (401) mapping is untouched (R1-D-5 stays a tracked follow-up).
    """


class ConnectorServiceUnavailableError(PersonaError):
    """The connector service could not be reached to issue a link (→ 503; Spec C6, C6-D-0).

    The web front-door (``POST /v1/me/connectors/{platform}/link``) proxies link
    initiation to the separate connector service. When that service is unreachable
    (unset ``PERSONA_CONNECTOR_SERVICE_URL``, connection refused, timeout, or a non-2xx
    upstream), the front-door **fails soft** with this first-class 503 so the surface can
    show the platform "temporarily unavailable" — never a dead spinner or a leaked 500.
    ``context`` carries the ``platform`` only; never the caller's bearer or any secret.
    """


class VoiceServiceUnavailableError(PersonaError):
    """The voice service could not synthesize/transcribe (→ 503; R9-025a).

    Mirrors :class:`ConnectorServiceUnavailableError` verbatim: the tts/stt
    proxy routes (``POST /v1/personas/{id}/tts`` + ``POST /v1/stt``) fail
    soft on an unset ``PERSONA_VOICE_SERVICE_URL``, an unreachable service, a
    timeout, or a non-2xx upstream (other than a client-input-shaped 413,
    which passes through as its own 413 — see ``routes/voice.py``) — never a
    dead spinner or a leaked 500. ``context`` never carries the caller's
    bearer or any provider secret.

    R9-025 reopen leg A: a persona with no configured voice no longer raises
    THIS error directly — ``routes/voice.py`` proxies ``voice_id=null``
    through and lets persona-voice apply its own ``PERSONA_TTS_VOICE_DEFAULT``
    fallback. This error (with persona-voice's own ``no_voice_configured``
    503 collapsed into the uniform envelope here, per the fail-soft opacity
    above) is reachable only when persona-voice ALSO has nothing to fall back
    to, or is itself unreachable/unconfigured.
    """


def _body(error: str, detail: str, context: dict[str, str]) -> dict[str, Any]:
    """The structured error body shape every handler returns."""
    payload: dict[str, Any] = {"error": error, "detail": detail}
    if context:
        payload["context"] = context
    return payload


def register_exception_handlers(app: FastAPI) -> None:
    """Attach the exception → HTTP-response handlers to ``app``."""
    # Spec M4 (T5b): the free-tier fail-closed surface (an empty free registry raises this).
    from persona_runtime.errors import TierNotConfiguredError

    from persona_api.services.file_edit_service import StagedCopyError
    from persona_api.services.file_version_store import PathInUseError

    @app.exception_handler(AuthenticationError)
    async def _auth(_: Request, exc: AuthenticationError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content=_body(
                "authentication_error", exc.message or "authentication required", exc.context
            ),
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(BackendAuthenticationError)
    async def _provider_auth(_: Request, exc: BackendAuthenticationError) -> JSONResponse:
        # Spec R2 F-07 (R2-D-8): a provider/model-key auth failure (rotated or invalid
        # key) is a 401, not a leaked 500. GENERIC body — never echo the provider
        # message or context (it can carry the key); the detail is logged server-side
        # only. FastAPI dispatches by the exception's MRO and picks this specific
        # handler over the ``PersonaError`` ``_domain_500``, regardless of order.
        # Log the type only — the exception message/context can carry the key.
        _log.warning("provider authentication failed ({kind})", kind=type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content=_body("provider_auth_failed", "upstream authentication failed", {}),
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(CreditsExhaustedError)
    async def _credits(_: Request, exc: CreditsExhaustedError) -> JSONResponse:
        # Spec M4 (T5b, Tension-5): a real upgrade prompt — the copy lives HERE (api layer),
        # never the core "contact support" message. Rides M3's exhaustion cutoff; the
        # structured ``action`` lets the web render the plan-appropriate CTA (Upgrade for a
        # Free user, Add credits for a paid user). ``exc.context`` (balance) is preserved.
        from persona_api.billing.messages import CREDITS_EXHAUSTED_DETAIL, UPGRADE_ACTION

        body = _body("credits_exhausted", CREDITS_EXHAUSTED_DETAIL, exc.context)
        body["action"] = UPGRADE_ACTION
        return JSONResponse(status_code=status.HTTP_402_PAYMENT_REQUIRED, content=body)

    @app.exception_handler(DailySpendCapExceededError)
    async def _daily_cap_429(_: Request, exc: DailySpendCapExceededError) -> JSONResponse:
        """Per-UTC-day spend cap reached (Spec R7, R7-D-5).

        Distinct from :class:`CreditsExhaustedError` (→ 402, "out of credits
        forever"): this is "capped for *today*, back tomorrow", so it maps to
        **429 + ``Retry-After`` = seconds until the next UTC midnight** (the honest
        "come back later" — 402 would wrongly imply a permanent state). The body
        carries ``cap`` / ``spent`` / ``reset_epoch`` for client-side messaging;
        no internal detail leaks. The refusal is audited durably at the policy seam
        (``MeteredCreditsPolicy._audit_daily_cap_refusal``), not here.
        """
        import time

        reset_epoch = int(exc.context.get("reset_epoch", "0") or "0")
        retry_after = max(1, reset_epoch - int(time.time())) if reset_epoch else 60
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content=_body(
                "daily_spend_cap_exceeded",
                exc.message or "daily spend cap reached",
                exc.context,
            ),
            headers={"Retry-After": str(retry_after)},
        )

    @app.exception_handler(ToolNotAllowedError)
    async def _forbidden_tool(_: Request, exc: ToolNotAllowedError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content=_body("tool_not_allowed", exc.message or "tool not permitted", exc.context),
        )

    @app.exception_handler(PersonaNotFoundError)
    async def _persona_404(_: Request, exc: PersonaNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body("persona_not_found", exc.message or "persona not found", exc.context),
        )

    @app.exception_handler(ConversationNotFoundError)
    async def _conv_404(_: Request, exc: ConversationNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body(
                "conversation_not_found", exc.message or "conversation not found", exc.context
            ),
        )

    @app.exception_handler(RunNotFoundError)
    async def _run_404(_: Request, exc: RunNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body("run_not_found", exc.message or "run not found", exc.context),
        )

    @app.exception_handler(AccountEraseConfirmationError)
    async def _account_erase_confirm_422(
        _: Request, exc: AccountEraseConfirmationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_body(
                "account_erase_unconfirmed",
                exc.message or "the confirmation does not match",
                {},
            ),
        )

    @app.exception_handler(AccountErasureUnavailableError)
    async def _account_erasure_503(_: Request, exc: AccountErasureUnavailableError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_body(
                "account_erasure_unavailable",
                exc.message or "account deletion is not available",
                {},
            ),
        )

    @app.exception_handler(ClerkWebhookRejectedError)
    async def _clerk_webhook_400(_: Request, exc: ClerkWebhookRejectedError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=_body("webhook_rejected", exc.message or "the webhook was rejected", {}),
        )

    @app.exception_handler(AccountErasedError)
    async def _account_erased_410(_: Request, exc: AccountErasedError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_410_GONE,
            content=_body("account_erased", exc.message or "this account was deleted", {}),
        )

    @app.exception_handler(MemoryNodeChangedError)
    async def _memory_node_changed_409(_: Request, exc: MemoryNodeChangedError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body(
                "memory_node_changed",
                exc.message or "this memory changed, try again",
                exc.context,
            ),
        )

    @app.exception_handler(PersonaChangedElsewhereError)
    async def _persona_changed_409(_: Request, exc: PersonaChangedElsewhereError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body(
                "persona_changed_elsewhere",
                exc.message or "this persona changed somewhere else after it was loaded",
                exc.context,
            ),
        )

    @app.exception_handler(InviteInvalidError)
    async def _invite_404(_: Request, exc: InviteInvalidError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body("invite_invalid", exc.message, {}),
        )

    @app.exception_handler(SharingOffError)
    async def _sharing_off_404(_: Request, exc: SharingOffError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND, content=_body("sharing_off", exc.message, {})
        )

    @app.exception_handler(SharedPersonaNotFoundError)
    async def _shared_404(_: Request, exc: SharedPersonaNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body("shared_persona_not_found", exc.message, {}),
        )

    @app.exception_handler(OwnInviteError)
    async def _own_invite_409(_: Request, exc: OwnInviteError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT, content=_body("own_invite", exc.message, {})
        )

    @app.exception_handler(ShareLimitError)
    async def _share_limit_409(_: Request, exc: ShareLimitError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT, content=_body("share_limit", exc.message, {})
        )

    @app.exception_handler(SensitiveDataAnswerRequiredError)
    async def _answer_first_409(_: Request, exc: SensitiveDataAnswerRequiredError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body("sensitive_data_answer_required", exc.message, {}),
        )

    @app.exception_handler(MemoryNodeNotFoundError)
    async def _memory_node_404(_: Request, exc: MemoryNodeNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body("memory_node_not_found", exc.message or "memory not found", exc.context),
        )

    @app.exception_handler(TurnNotActiveError)
    async def _turn_not_active_404(_: Request, exc: TurnNotActiveError) -> JSONResponse:
        # Spec P1 reattach: no live turn to reattach to → the client reconciles
        # via the conversation history instead of tailing.
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body("turn_not_active", exc.message or "no active turn", exc.context),
        )

    @app.exception_handler(TurnAlreadyActiveError)
    async def _turn_conflict_409(_: Request, exc: TurnAlreadyActiveError) -> JSONResponse:
        # Spec P1 D-P1-one-active-turn: a turn is already running for this
        # conversation — block (don't queue) so the client disables the composer
        # while the persona answers. The chat shows this sentence as it is (R9-430).
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body(
                "turn_already_active",
                TURN_ALREADY_ACTIVE_DETAIL,
                exc.context,
            ),
        )

    @app.exception_handler(TurnTargetInvalidError)
    async def _turn_target_422(_: Request, exc: TurnTargetInvalidError) -> JSONResponse:
        # R9-025 leg C: a regenerate/edit target that isn't the conversation's
        # current tail — an older turn, or already superseded by a race.
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_body(
                "turn_target_invalid", exc.message or "invalid regenerate/edit target", exc.context
            ),
        )

    @app.exception_handler(ScheduleStateError)
    async def _schedule_state_409(_: Request, exc: ScheduleStateError) -> JSONResponse:
        """An illegal schedule-state transition (→ 409; R9-023).

        Chiefly: re-arming (setting a non-null ``next_fire_at``) on a one-time
        schedule that has already fired — ``Schedule.with_next_fire``'s
        model-level guard raises this for every edit/reschedule write path
        (calendar PATCH, the chat reschedule verb, a persona-proposed apply). A
        genuine conflict with the resource's current state, not a leaked 500; the
        message is author-controlled (set at the raise site) and safe to show —
        never a raw provider/internal detail.
        """
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body(
                "schedule_state_conflict", exc.message or "invalid schedule state", exc.context
            ),
        )

    @app.exception_handler(MCPServerNotFoundError)
    async def _mcp_server_404(_: Request, exc: MCPServerNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body(
                "mcp_server_not_found", exc.message or "mcp server not found", exc.context
            ),
        )

    @app.exception_handler(MCPServerValidationError)
    async def _mcp_server_422(_: Request, exc: MCPServerValidationError) -> JSONResponse:
        # SSRF / URL-policy rejection (spec 30, D-30-4). The detail names the
        # category only (e.g. "private/loopback target"), never the resolved IP.
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=_body("mcp_server_invalid", exc.message or "mcp server rejected", exc.context),
        )

    @app.exception_handler(MCPCredentialError)
    async def _mcp_credential_503(_: Request, exc: MCPCredentialError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_body(
                "mcp_credential_unavailable",
                exc.message or "credential encryption is not configured",
                exc.context,
            ),
        )

    @app.exception_handler(MCPAppNotAdoptableError)
    async def _mcp_app_not_adoptable_403(_: Request, exc: MCPAppNotAdoptableError) -> JSONResponse:
        # N4-D-6 vetted gate refused the app (fail-closed; nothing written).
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content=_body("mcp_app_not_adoptable", exc.message or "app not adoptable", exc.context),
        )

    @app.exception_handler(MCPAppAlreadyAdoptedError)
    async def _mcp_app_conflict_409(_: Request, exc: MCPAppAlreadyAdoptedError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body(
                "mcp_app_already_adopted", exc.message or "app already adopted", exc.context
            ),
        )

    @app.exception_handler(MCPRuntimeCapacityError)
    async def _mcp_runtime_capacity_409(_: Request, exc: MCPRuntimeCapacityError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body(
                "mcp_runtime_capacity", exc.message or "per-tenant runtime cap reached", exc.context
            ),
        )

    @app.exception_handler(MCPOAuthError)
    async def _mcp_oauth_400(_: Request, exc: MCPOAuthError) -> JSONResponse:
        # Spec R8 (R8-D-6): every OAuth failure is fail-closed → 400, GENERIC body.
        # FastAPI dispatches by MRO so this base handler catches every subclass
        # (provider/state/exchange). The context is dropped to ``{}`` deliberately —
        # no sub-reason oracle on the CSRF/state path, and never a token/code/secret.
        # The type is logged server-side for diagnosis; the message is not (it is
        # author-controlled but we keep the surface minimal).
        _log.warning("mcp oauth failed ({kind})", kind=type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=_body("mcp_oauth_failed", "the authorization could not be completed", {}),
        )

    @app.exception_handler(RateLimitExceededError)
    async def _rate(_: Request, exc: RateLimitExceededError) -> JSONResponse:
        headers = {}
        if "limit" in exc.context:
            headers["X-RateLimit-Limit"] = exc.context["limit"]
            headers["X-RateLimit-Remaining"] = exc.context.get("remaining", "0")
        if "reset" in exc.context:
            headers["X-RateLimit-Reset"] = exc.context["reset"]
            headers["Retry-After"] = exc.context.get("retry_after", exc.context["reset"])
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content=_body("rate_limit_exceeded", exc.message or "rate limit exceeded", exc.context),
            headers=headers,
        )

    @app.exception_handler(ApprovalPendingError)
    async def _approval_pending_409(_: Request, exc: ApprovalPendingError) -> JSONResponse:
        """A reply where a yes or no is due (Spec W1, T6): point at the approval, plainly."""
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body("approval_pending", exc.message, exc.context),
        )

    @app.exception_handler(BackgroundWorkUnavailableError)
    async def _background_work_503(_: Request, exc: BackgroundWorkUnavailableError) -> JSONResponse:
        """A new task no live worker would run (R9-363): refused before anything is written."""
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_body("background_work_unavailable", exc.message, {}),
        )

    @app.exception_handler(WorkBriefTooLongError)
    async def _brief_too_long_413(_: Request, exc: WorkBriefTooLongError) -> JSONResponse:
        """A one-off brief over the cap (Spec W1, D-W1-28): a human sentence, never a raw 422."""
        return JSONResponse(
            status_code=413,
            content=_body("brief_too_long", exc.message, exc.context),
        )

    @app.exception_handler(ConcurrencyCappedError)
    async def _imagegen_concurrency_429(_: Request, exc: ConcurrencyCappedError) -> JSONResponse:
        """Per-user image-generation in-flight cap exhausted (spec 15 T14, D-15-X-concurrency-cap).

        Distinct from :class:`RateLimitExceededError` (per-minute window) and
        :class:`SandboxQuotaExceededError` (per-tenant sandbox slots): the
        concurrency cap is the *in-flight* bound on a single capability for a
        single user. Returning 429 + ``Retry-After`` lets the client back off
        until the user's first in-flight generation completes (typical p95
        latency for `gpt-image-1` / Flux 1.1 [pro] is single-digit seconds —
        the 5s hint matches the lower bound of the expected wait).
        """
        retry_after = exc.context.get("retry_after_s", "5")
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content=_body(
                "concurrency_capped",
                exc.message or "image generation already in flight for this user",
                exc.context,
            ),
            headers={"Retry-After": retry_after},
        )

    @app.exception_handler(SandboxQuotaExceededError)
    async def _sandbox_quota_429(_: Request, exc: SandboxQuotaExceededError) -> JSONResponse:
        """Per-user sandbox cap exhausted (spec 12 T09c, D-12-17 quota path).

        Distinct from :class:`RateLimitExceededError` (general per-endpoint
        rate limit): the sandbox cap is a per-tenant concurrent-session policy
        (D-12-17; bounds SCP-12-1 multi-tenant attack surface). A 429 with
        ``Retry-After`` lets the client back off; the structured ``context``
        body (``user_id``, ``current_count``, ``cap``) surfaces the cap state
        for client-side messaging.

        ``Retry-After: 60`` is a coarse hint — quota frees whenever one of the
        user's existing sessions is released or reaped (D-12-17 idle_timeout
        default 300s; reap cadence 60s). The 60s value matches the reaper
        cadence so the next reap-window is the worst-case wait for a slot
        freed by idle reap; sessions released sooner via ``pool.release()``
        free the slot immediately.
        """
        _log.info(
            "sandbox quota rejection user={user} count={count} cap={cap}",
            user=exc.context.get("user_id", "?"),
            count=exc.context.get("current_count", "?"),
            cap=exc.context.get("cap", "?"),
        )
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content=_body(
                "sandbox_quota_exceeded",
                exc.message or "sandbox quota exceeded for this user",
                exc.context,
            ),
            headers={"Retry-After": "60"},
        )

    @app.exception_handler(ImageGenUnavailableError)
    async def _imagegen_unavailable_503(_: Request, exc: ImageGenUnavailableError) -> JSONResponse:
        """Image-generation backend unreachable (spec 15 T16, D-15-X-construction-time-fail-fast).

        Fires when the deployment did not set ``PERSONA_IMAGEGEN_API_KEY``
        OR when the provider rejected our credentials at call time (401/403
        from the SDK). Distinct from :class:`ImageProviderError` (502 — the
        provider is reachable but rejected us for non-credential reasons)
        and :class:`SandboxUnavailableError` (503 — the sandbox substrate
        is down).
        """
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_body(
                "imagegen_unavailable",
                exc.message or "image generation backend is not configured",
                exc.context,
            ),
            headers={"Retry-After": "30"},
        )

    @app.exception_handler(SyntheticPersonaHasNoPortraitError)
    async def _no_portrait_422(_: Request, exc: SyntheticPersonaHasNoPortraitError) -> JSONResponse:
        """Someone asked for the portrait of a persona that is not a person (R9-155).

        A persona authored ``presentation.form: synthetic`` is drawn as its own
        generated mark, so there is no portrait to draw or redraw. Answered
        honestly rather than accepted and dropped: the create path never asks
        (it gates before enqueuing), so this is the owner pressing "regenerate"
        on a persona whose button should not have been offered.
        """
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_body(
                "no_portrait_for_synthetic_persona",
                exc.message or "this persona is drawn as its own mark, not a portrait",
                exc.context,
            ),
        )

    @app.exception_handler(ModelBackendUnavailableError)
    async def _model_unavailable_503(_: Request, exc: ModelBackendUnavailableError) -> JSONResponse:
        """Model-required write path with no usable model backend (R1-D-2).

        Fires on a keyless/unconfigured boot (authoring/chat/run) — the runtime
        was never wired, or a configured tier has no API key. A first-class 503
        (mirrors ``ImageGenUnavailableError``), not a leaked 500.
        """
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_body(
                "model_unavailable",
                exc.message or "model backend is not configured",
                exc.context,
            ),
            headers={"Retry-After": "30"},
        )

    @app.exception_handler(TierNotConfiguredError)
    async def _tier_unavailable_503(_: Request, exc: TierNotConfiguredError) -> JSONResponse:
        """No model tier resolves — the graceful surface, never a 500 (Spec M4, T5b).

        Fires on the fail-closed free-tier path (a Free user whose ``PERSONA_FREE_*_MODELS``
        is unconfigured → the T5a free registry is empty → ``get`` raises), and on a
        misconfigured paid tier. Either way a first-class 503 + upgrade hint, never a leaked
        stack trace / a silent paid completion. Type-only log (never the context). Of the
        context only the help line goes out (R9-493), not the names of tiers.
        """
        from persona_api.billing.messages import (
            FREE_CAPACITY_UNAVAILABLE_DETAIL,
            UPGRADE_ACTION,
        )

        _log.warning("model tier unavailable ({kind})", kind=type(exc).__name__)
        shown = {k: v for k, v in exc.context.items() if k == "help_line"}
        body = _body("model_capacity_unavailable", FREE_CAPACITY_UNAVAILABLE_DETAIL, shown)
        body["action"] = UPGRADE_ACTION
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=body,
            headers={"Retry-After": "30"},
        )

    @app.exception_handler(ConnectorServiceUnavailableError)
    async def _connector_unavailable_503(
        _: Request, exc: ConnectorServiceUnavailableError
    ) -> JSONResponse:
        """Connector service unreachable for link initiation (Spec C6, C6-D-0 fail-soft).

        The surface maps ``connector_unavailable`` to a "temporarily unavailable" chip +
        retry — never a dead spinner. ``Retry-After: 15`` is a brief back-off hint.
        """
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_body(
                "connector_unavailable",
                exc.message or "the connector service is temporarily unavailable",
                exc.context,
            ),
            headers={"Retry-After": "15"},
        )

    @app.exception_handler(VoiceServiceUnavailableError)
    async def _voice_unavailable_503(_: Request, exc: VoiceServiceUnavailableError) -> JSONResponse:
        """Voice service unreachable/unconfigured, or persona has no voice (R9-025a).

        The web maps ``voice_unavailable`` to hiding/disabling the read-aloud
        + mic-dictation affordances — never a dead spinner, never a crash.
        ``Retry-After: 15`` mirrors the connector-service precedent (a brief
        back-off hint, not a guarantee of recovery on an unset config).
        """
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_body(
                "voice_unavailable",
                exc.message or "the voice service is temporarily unavailable",
                exc.context,
            ),
            headers={"Retry-After": "15"},
        )

    @app.exception_handler(SandboxUnavailableError)
    async def _sandbox_unavailable_503(_: Request, exc: SandboxUnavailableError) -> JSONResponse:
        """Substrate unreachable (spec 12 T09c, D-12-5 no-degraded-fallback path).

        Distinct from quota-exceeded (above): substrate-unavailability is an
        infrastructure outage (E2B API down; pool closed; SDK missing), not
        a per-tenant policy decision. Per D-12-5 there is no degraded fallback
        — the client retries later. ``Retry-After: 30`` is a brief back-off
        hint; the substrate-status dashboard is the authoritative recovery
        signal.
        """
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_body(
                "sandbox_unavailable",
                exc.message or "sandbox substrate is unavailable",
                exc.context,
            ),
            headers={"Retry-After": "30"},
        )

    @app.exception_handler(RefinementLimitError)
    async def _refine_limit_422(_: Request, exc: RefinementLimitError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_body(
                "refinement_limit_exceeded", exc.message or "refinement limit reached", exc.context
            ),
        )

    @app.exception_handler(SchemaVersionMismatchError)
    async def _schema_422(_: Request, exc: SchemaVersionMismatchError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_body(
                "schema_version_mismatch", exc.message or "unsupported schema_version", exc.context
            ),
        )

    @app.exception_handler(RuntimeWriteForbiddenError)
    async def _write_forbidden(_: Request, exc: RuntimeWriteForbiddenError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content=_body("write_forbidden", exc.message or "write not permitted", exc.context),
        )

    @app.exception_handler(ValidationError)
    async def _pydantic_422(_: Request, exc: ValidationError) -> JSONResponse:
        # Invalid persona YAML / request body → structured 422 (acceptance #2).
        # jsonable_encoder so a non-JSON-native value in errors() (e.g. a datetime
        # in the offending `input`) can't turn the intended 422 into a 500.
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=jsonable_encoder(
                {"error": "validation_error", "detail": exc.errors(include_url=False)}
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def _request_422(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=jsonable_encoder({"error": "validation_error", "detail": exc.errors()}),
        )

    @app.exception_handler(NonCanonicalRefError)
    async def _non_canonical_ref_404(_: Request, exc: NonCanonicalRefError) -> JSONResponse:
        # Review B, B-H3: a workspace ref another spelling could alias is refused, never
        # normalised, so no second spelling reaches bytes a file's version names. 404, as
        # a traversal attempt always answered (it names no file), with the reason.
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body("non_canonical_ref", exc.message, exc.context),
        )

    @app.exception_handler(PathInUseError)
    async def _path_in_use_409(_: Request, exc: PathInUseError) -> JSONResponse:
        # Review B third pass, D-1: a persona's edit or write would land on a path an
        # upload's or another producer's version uses. Nothing was written.
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body("path_in_use", exc.message, exc.context),
        )

    @app.exception_handler(StagedCopyError)
    async def _staged_copy_422(_: Request, exc: StagedCopyError) -> JSONResponse:
        # Review B, B-M1 (D-FV0-02): a document's staged copy is never a file.
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_body("staged_copy", exc.message, exc.context),
        )

    @app.exception_handler(PersonaError)
    async def _domain_500(_: Request, exc: PersonaError) -> JSONResponse:
        # Any other domain error we didn't specifically map: 500, logged, body
        # generic (don't leak internal detail to the client).
        _log.error("unhandled domain error: {err}", err=str(exc))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": "internal_error", "detail": "an internal error occurred"},
        )
