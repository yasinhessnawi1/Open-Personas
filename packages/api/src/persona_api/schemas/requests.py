"""Request models for the hosted API (spec 08, T06).

Frozen Pydantic v2, ``extra="forbid"`` on every input boundary (fail-fast on
unexpected fields). The OpenAPI spec FastAPI derives from these is the contract
the web app's TypeScript client (spec 09) is generated from — keep them clean.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 — a runtime Pydantic field type
from typing import Literal

from persona.schedules import RecurrencePattern  # noqa: TC001 — a runtime Pydantic field type
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

__all__ = [
    "ApprovalDecisionRequest",
    "AuthorPersonaRequest",
    "AutoTopupRequest",
    "BudgetExtendRequest",
    "ChannelContext",
    "CreateConversationRequest",
    "ScheduleCreateRequest",
    "ScheduleRescheduleRequest",
    "CreateMCPServerRequest",
    "CreatePersonaRequest",
    "EditMessageRequest",
    "ForgetEpisodicRef",
    "ForgetRequest",
    "ImageRef",
    "MemoryCorrectionRequest",
    "PostMessageRequest",
    "RefinePersonaRequest",
    "RespondToRunRequest",
    "SetInitiativeHoldRequest",
    "StartRunRequest",
    "TaskAttachmentIn",
    "TurnIntoFileRequest",
    "UpdateMCPServerRequest",
    "UpdatePersonaRequest",
    "UpdateProfileRequest",
]

#: BYO-MCP auth methods (spec 30, D-30-3; Spec R8 adds ``oauth``). ``none`` and
#: ``bearer`` are user-supplied; ``oauth`` (R8) obtains the token via the OAuth dance
#: (no credential supplied at create — an ``oauth_provider`` is required instead).
#: ``header`` is reserved in the DB column for a later increment.
MCPAuthMethod = Literal["none", "bearer", "oauth"]


class _Input(BaseModel):
    """Base for request bodies: frozen, reject unknown fields (fail-fast)."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class ChannelContext(_Input):
    """Opaque connector context passed through the chat endpoint (D-08-3).

    The API stores this on the message row and never interprets it — ``platform``
    is a free-form string, NEVER an enum the API branches on. All connector logic
    lives in the future spec-12 connectors. Null/absent is the web-UI case.
    """

    platform: str
    platform_user_id: str | None = None
    platform_chat_id: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)


class MemoryCorrectionRequest(_Input):
    """Correct a Memory node's content (Spec K5, K5-D-7 / K5-D-5).

    The user's edit to what a node says — the highest-quality write the graph gets.
    Content-only (per K5-D-7): it flows through K0's update path (re-embed, re-index,
    semantic links re-evaluated) and records provenance as ``user``-edited.
    """

    content: str = Field(min_length=1, max_length=8000)


class ForgetEpisodicRef(_Input):
    """One piece of confirmed episodic evidence to forget (Spec K11, D-K11-1).

    A raw chunk id the owner kept from a ``forget-preview`` response, labelled with
    the persona whose episodic store it lives in (episodic is per-persona; D-K11-3).
    """

    persona_id: str = Field(min_length=1)
    chunk_id: str = Field(min_length=1)


class ForgetRequest(_Input):
    """Commit a cross-layer forget (Spec K11, D-K11-2): confirmed episodic evidence.

    The confirmed subset of a prior ``forget-preview`` response — deselectable, so
    ``episodic`` may be a strict subset of (or empty relative to) what was shown.
    Deleting this evidence (cascading its covering gists, K8-D-14) is what starves
    the sleep-time engine's re-distillation; the concept node is deleted alongside it.
    """

    episodic: list[ForgetEpisodicRef] = Field(default_factory=list)


class CreatePersonaRequest(_Input):
    """Create a persona from a YAML document (validated against the v1.0 schema).

    ``avatar_url`` is an optional presentation field (not part of the YAML
    schema) — the persona-list / chat-header visual identity.
    """

    yaml: str
    avatar_url: str | None = None


class UpdatePersonaRequest(_Input):
    """Replace a persona's YAML (re-validated against the v1.0 schema).

    ``expected_updated_at`` (R9-359) is the ``updated_at`` the editor loaded, sent back as
    the ISO 8601 string ``PersonaDetail`` gave it (every microsecond; a client keeps it as a
    string, never a millisecond clock). When it is not the stored stamp the save is refused
    with 409 ``persona_changed_elsewhere`` and nothing is written. Absent, the save goes
    through as before.
    """

    yaml: str
    avatar_url: str | None = None
    expected_updated_at: datetime | None = None


class SetConsentRequest(_Input):
    """Set a persona's auto-dispatch consent (spec 21 T09, D-21-7/2).

    ``granted``: ``True`` = grant (auto-dispatch), ``False`` = decline (stable,
    no re-prompt), ``None`` = revoke back to "ask" (the settings-toggle OFF
    path, which re-arms the prompt on the next autonomous dispatch).
    """

    granted: bool | None = None


class SetSkillConsentRequest(_Input):
    """Record consent for a community/third-party speciality (Spec S3, S3-D-2).

    ``granted``: ``True`` = grant (the skill may inject at its current hash),
    ``False`` = revoke. That is the ONLY field a client may send — the
    ``content_hash`` consent binds to and the trust ``tier`` are **server-derived**
    from the catalog on every request, never accepted from the client (the
    forge-prevention invariant, S3-D-2). ``extra="forbid"`` (inherited from
    ``_Input``) rejects a client that tries to supply either → 422.
    """

    granted: bool


class AuthorPersonaRequest(_Input):
    """LLM-assisted authoring from a natural-language description (§5.1, §6.3)."""

    description: str = Field(min_length=1, max_length=4000)


class GrantToolRequest(_Input):
    """Enable a tool on a persona's allow-list via runtime consent (spec 26 T11).

    Sent when the user accepts a runtime tool-gap offer. ``turn_index`` is the
    conversation turn the offer came from (recorded in the persona_self audit).
    """

    tool_name: str = Field(min_length=1, max_length=128)
    turn_index: int | None = None


class RefinePersonaRequest(_Input):
    """Refine a draft persona by answering a clarifying question (spec 10, §4 / D-10-2).

    Stateless: ``round`` is the count of refinements already applied (the UI owns
    the counter); the server rejects ``round > 3`` as the backstop on the
    3-round cap (D-10-5).
    """

    current_yaml: str = Field(min_length=1)
    question: str = Field(min_length=1)
    answer: str = Field(min_length=1)
    round: int = Field(default=0, ge=0)


class CreateConversationRequest(_Input):
    """Start a new conversation against a persona.

    ``origin`` is the conversation's immutable birth-marker (Spec V9, V9-D-3):
    ``'chat'`` (the default — every text-path conversation) or ``'call'`` (the
    web sets this when it creates a conversation to host a voice call,
    V9-D-X-marker-writer-web). It is the ONLY seam between chat and voice; the
    closed ``Literal`` keeps the vocabulary shut at the request boundary
    (``extra="forbid"`` means the field must be declared, not silently passed).
    """

    title: str = ""
    origin: Literal["chat", "call"] = "chat"


# Defined as a sibling Pydantic v2 frozen model on the API request surface
# (NOT imported from ``persona_api.services.image_service.ImageRef``): the
# image-service dataclass is the internal upload-return type; this Pydantic
# model is the external request-body shape — matching the rest of the
# request-model conventions in this file (frozen, ``extra="forbid"``,
# OpenAPI-derivable).
class ImageRef(_Input):
    """Image reference carried on a chat message (spec 13, D-13-X-now option c).

    Refers to a previously-uploaded image in the persona's workspace (Spec 03).
    Image bytes live exactly once in the workspace; the chat body and the
    persisted ``messages`` row carry only ``workspace_path`` + ``media_type``
    so storage scales with reference count, not with image bytes.

    Attributes:
        workspace_path: Workspace-relative path returned by the uploads route
            (``uploads/<ref>.<ext>``). Resolved against
            ``workspace_root/owner_id/persona_id`` at backend send time.
        media_type: One of the four supported image MIME types per D-13-3:
            ``image/png``, ``image/jpeg``, ``image/webp``, ``image/gif``.
            Any other value is rejected at validation time.
    """

    workspace_path: str = Field(min_length=1)
    media_type: Literal["image/png", "image/jpeg", "image/webp", "image/gif"]


class PostMessageRequest(_Input):
    """Send a user message; the response streams over SSE (§5.2).

    ``channel`` is the optional connector passthrough (D-08-3) — null for the
    web UI. The runtime ignores it in v0.1; the API just stores it on the
    message row and echoes ``format_hints`` on the ``done`` event.

    ``images`` is the optional spec-13 multimodal extension (D-13-X-now option
    c, D-13-5): up to 4 :class:`ImageRef` per message. ``None`` (the default)
    keeps the text-only path byte-for-byte unchanged. An empty list is
    equivalent to ``None`` semantically but rejected as a validation error so
    callers don't accidentally send ``images=[]`` and skip the cap check; pass
    ``None`` or omit the field.

    The cap is enforced via :class:`Field`'s built-in ``min_length`` /
    ``max_length`` (D-13-5) so the failure surfaces as a structured
    ``too_long`` / ``too_short`` Pydantic v2 error — JSON-serialisable through
    the API's ``_request_422`` handler in :mod:`persona_api.errors` (a custom
    ``field_validator`` would attach a raw :class:`ValueError` to ``ctx`` and
    break the response body's ``json.dumps``).

    ``last_message_id`` is the last message of the persona on the page. A yes or no
    decides an approval only when that is the question (R9-405). Without it the
    persona asks again.
    """

    content: str = Field(min_length=1)
    channel: ChannelContext | None = None
    images: list[ImageRef] | None = Field(default=None, min_length=1, max_length=4)
    last_message_id: str | None = Field(default=None, max_length=200)


class EditMessageRequest(_Input):
    """Edit the LAST user message's content + immediately re-run (R9-025 leg C).

    ``content`` is bounded the same way :class:`PostMessageRequest`'s is
    (non-blank; ``min_length=1`` is the whole bound — the API has never capped a
    message's max length beyond that). v1 is text-only: no ``images`` /
    ``channel`` fields — editing only ever changes the wording, never the
    attachments (see ``chat_service.edit_and_rerun_turn``'s module docstring for
    the supersede+new-row representation decision).
    """

    content: str = Field(min_length=1)


class TaskReplyRequest(_Input):
    """Answer a task that is waiting on you (Spec W1, T6): the reply lands in its next leg."""

    reply: str = Field(min_length=1)


class TaskAttachmentIn(_Input):
    """One file the user attached to a task or routine hand-off (issue #16).

    The same workspace-relative ref a chat upload returns (``uploads/<hash>.<ext>``), so the
    file the persona opens when the task runs is the very file the person dropped on the
    dialog. The API stores the reference on the task contract; the bytes never travel in
    this body.
    """

    ref: str = Field(min_length=1, max_length=512)
    filename: str = Field(default="", max_length=255)
    media_type: str = Field(default="", max_length=255)


class StartRunRequest(_Input):
    """Start an agentic run for a task (§5.3)."""

    task: str = Field(min_length=1)
    #: Issue #16: files handed over with the task. Capped so one dialog cannot post a
    #: thousand refs; the web dialog caps at the same number.
    attachments: list[TaskAttachmentIn] = Field(default_factory=list, max_length=10)


class RespondToRunRequest(_Input):
    """Answer an ask-user question raised by a running agentic loop (§5.3)."""

    answer: str


class TurnIntoFileRequest(_Input):
    """ "Turn into file" (R9-025b) — extract one assistant message into a document.

    ``format`` is optional; ``"auto"`` (the default, the calm popover pick) lets
    the extraction job decide pdf vs xlsx from the content's shape. An explicit
    choice is honoured verbatim regardless of the content's natural shape (the
    renderer degrades honestly on a mismatch — see ``file_extract``'s
    ``_tabular_rows``).
    """

    format: Literal["auto", "pdf", "md", "xlsx", "csv"] = "auto"


class CreateMCPServerRequest(_Input):
    """Add a bring-your-own MCP server (spec 30, D-30-3/4).

    ``url`` is SSRF-validated (https-only, public target) at the route AND on
    every live connect. ``credential`` (a bearer token for ``auth_method =
    "bearer"``) is encrypted at rest (T07) and NEVER returned or logged; it is
    required when ``auth_method`` is not ``"none"``.
    """

    name: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=1, max_length=2048)
    auth_method: MCPAuthMethod = "none"
    credential: str | None = Field(default=None, max_length=4096, repr=False)
    # Spec R8: required when ``auth_method = "oauth"`` — the provider-registry key
    # (e.g. ``github``). No credential is supplied for oauth; the token is obtained
    # via ``POST /mcp-servers/{id}/oauth/authorize`` then the callback.
    oauth_provider: str | None = Field(default=None, max_length=64)


class MCPOAuthAuthorizeRequest(_Input):
    """Start an OAuth flow for a BYO MCP server (Spec R8, T4).

    ``redirect_after`` is an OPTIONAL app-relative path the web callback returns the
    user to once connected — it is stored SERVER-SIDE against the state (never encoded
    in the OAuth ``state`` value) and is never an external redirect target.

    R9-048 (defense-in-depth): every current caller derives this from
    ``window.location.pathname + search`` at click time, never attacker input,
    so there is no live exploit today. But nothing here PREVENTS a future or
    crafted caller from setting an absolute/external URL, which would open a
    redirect once the OAuth dance completes — so it is validated as a bare
    relative in-app path at the request boundary, not trusted verbatim.
    """

    redirect_after: str | None = Field(default=None, max_length=512)

    @field_validator("redirect_after")
    @classmethod
    def _redirect_after_must_be_relative(cls, v: str | None) -> str | None:
        """Reject anything but a single-leading-slash, same-origin path.

        - must start with exactly one ``/`` (not zero, not ``//`` — the
          protocol-relative form browsers treat as an absolute URL);
        - no scheme (``http://``, ``https://``, ``javascript:``, …) — implied
          by the leading-``/`` rule above, since a scheme never starts with ``/``;
        - no backslash — browsers normalize ``\\`` to ``/``, so ``/\\evil.com``
          would otherwise become the protocol-relative form after normalization;
        - no control characters (e.g. embedded newlines/tabs).
        """
        if v is None:
            return v
        if not v.startswith("/") or v.startswith("//"):
            raise ValueError(
                "redirect_after must be a relative in-app path starting with a single '/'"
            )
        if "\\" in v:
            raise ValueError("redirect_after must not contain a backslash")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in v):
            raise ValueError("redirect_after must not contain control characters")
        return v


class MCPOAuthCallbackRequest(_Input):
    """Complete an OAuth flow (Spec R8, T5): the web callback relays ``state`` + ``code``.

    Sent by the authenticated web callback page (which received the provider redirect).
    ``state`` is the opaque CSRF token minted at authorize; ``code`` the provider's
    one-time authorization code. Both are consumed server-side and never returned.
    """

    state: str = Field(min_length=1, max_length=512, repr=False)
    code: str = Field(min_length=1, max_length=4096, repr=False)


class AdoptCatalogAppRequest(_Input):
    """Self-adopt a catalog app for a persona (Spec N4, the B2-③ setup-form target).

    The connection ``url`` and ``auth_method`` are derived from the catalog entry
    server-side (N4-D-10 — the catalog is the trust anchor for *where* it connects); the
    caller supplies ONLY ``credential`` (when the app declares a secret). ``credential`` is
    ``repr=False`` (redacted in logs), encrypted at rest via the store, and NEVER returned.
    """

    catalog_name: str = Field(min_length=1, max_length=128)
    credential: str | None = Field(default=None, max_length=4096, repr=False)


class UpdateMCPServerRequest(_Input):
    """Patch a BYO MCP server (spec 30). All fields optional; omitted = unchanged.

    Setting ``credential`` replaces the stored secret (re-encrypted); to clear a
    credential, set ``auth_method = "none"``. ``enabled`` toggles the server
    without deleting it.
    """

    name: str | None = Field(default=None, min_length=1, max_length=128)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    auth_method: MCPAuthMethod | None = None
    credential: str | None = Field(default=None, max_length=4096, repr=False)
    enabled: bool | None = None


class SensitiveDataConsentRequest(_Input):
    """The user's answer to the sensitive-data question (D-OWNER-12-10-b, ruling 8).

    ``choice`` is ``agreed`` (explicit consent under GDPR Article 9(2)(a)) or ``declined``
    (the "Not now" button: the user may still chat and is asked not to share such data).
    ``wording_version`` is the id of the explanation the web showed, so the record names
    exactly what was consented to; only an id in
    :data:`persona_api.sensitive_data.KNOWN_SENSITIVE_DATA_VERSIONS` is accepted, so a record
    never names a wording that does not exist. The time is the server's, never the client's.
    """

    choice: Literal["agreed", "declined"]
    wording_version: str = Field(max_length=40)

    @field_validator("wording_version")
    @classmethod
    def _a_known_wording(cls, value: str) -> str:
        from persona_api.sensitive_data import KNOWN_SENSITIVE_DATA_VERSIONS  # noqa: PLC0415

        if value not in KNOWN_SENSITIVE_DATA_VERSIONS:
            raise ValueError("unknown wording version: answer the question as it is shown now")
        return value


class UpdateProfileRequest(_Input):
    """Set the caller's optional name + timezone + model preference (Spec K6/A8/M1).

    PATCH semantics. All fields optional; **omitted = unchanged**, explicit ``null`` =
    **clear** (distinguished server-side via ``model_dump(exclude_unset=True)``).
    ``max_length`` fails fast at the boundary on egregious input; the service then
    strips control characters and treats whitespace-only as unset (names,
    :func:`persona_api.services.user_service.normalize_name`). ``timezone`` (Spec A8,
    A8-D-9) is an IANA zone name whose validity is checked in the route handler
    (:func:`persona.timezone.validate_timezone` → 422) — the ``max_length`` here is
    only a cheap egregious-input guard, not the IANA check (a custom ``field_validator``
    would break the 422 body's ``json.dumps``, cf. ``SendMessageRequest``). ``null``
    clears it → schedule computation falls back to ``PERSONA_DEFAULT_TIMEZONE``.
    Nothing is required — an empty PATCH is a valid no-op read.
    """

    first_name: str | None = Field(default=None, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)
    timezone: str | None = Field(default=None, max_length=64)
    #: Quiet hours (Spec A8, A8-D-6): local minutes-of-day [start, end). Send both to set,
    #: both ``null`` to clear (off-until-set). Coherence (both-or-neither, start != end) is
    #: validated in the route handler (a 422), like the timezone IANA check.
    quiet_hours_start: int | None = Field(default=None, ge=0, le=1439)
    quiet_hours_end: int | None = Field(default=None, ge=0, le=1439)
    #: Sticky last-choice model preference (Spec M1, M1-T6): the OpenRouter model id
    #: the caller picked in the web model picker. ``null`` clears it → the runtime
    #: loop falls back to the tier-resolved default. Catalog validity (does this id
    #: exist / is it chat-capable) is the WEB picker's concern (M1-T5) — the API only
    #: stores the preference, it never calls the catalog here. ``min_length=1`` +
    #: ``pattern=r"\\S"`` reject blank/whitespace-only as a structured 422 via Field
    #: constraints alone (no custom ``field_validator`` — same rationale as the
    #: ``timezone`` note above: a raised ``ValueError`` risks the 422 body's
    #: ``json.dumps``).
    preferred_model: str | None = Field(default=None, min_length=1, max_length=256, pattern=r"\S")


class ScheduleRescheduleRequest(_Input):
    """A calendar-initiated reschedule (Spec A8, T9 — the twin of the chat verb).

    **Picker-state in — NO raw RRULE from the client** (bar 1): the web sends a structured
    :class:`~persona.schedules.RecurrencePattern` (or a one-time instant) and the SERVER maps it to
    the rule, so there is no client-side recurrence math. Exactly one of ``pattern`` /
    ``one_time_at`` (XOR, checked in the route). Applied through the SAME CAS door as chat.
    """

    pattern: RecurrencePattern | None = None
    one_time_at: datetime | None = None
    timezone: str = Field(min_length=1, max_length=64)


class ScheduleCreateRequest(_Input):
    """A user-initiated schedule create (Spec A10, A10-D-1 — the third verb on A8's door).

    The A8 reschedule envelope + the create-only fields. **Picker-state in — NO raw RRULE
    from the client** (the A8 bar): exactly one of ``pattern`` / ``one_time_at`` (XOR,
    checked in the route); the SERVER maps pattern → rule. The user is the originator; the
    named persona is the executor who delivers each fire. ``idempotency_key`` is minted by
    the client once per create dialog (A10-D-6): retries/double-clicks converge on one
    task+schedule, while two deliberate submits (two dialog-opens) stay distinct.
    """

    pattern: RecurrencePattern | None = None
    one_time_at: datetime | None = None
    timezone: str = Field(min_length=1, max_length=64)
    persona_id: str = Field(min_length=1, max_length=128)
    subject: str = Field(min_length=1, max_length=500)
    idempotency_key: str = Field(min_length=8, max_length=128)
    # Opt into the coalesced fire bell (default True — this door is always a user reminder;
    # the dialog's "Notify me in the bell" checkbox is checked by default and can be unset).
    notify_on_fire: bool = True
    # R11-B2: what the backing task IS. "reminder" (the A10 default) composes the
    # remind-and-update contract; "task" schedules the subject AS the goal verbatim —
    # the Activity dialog's "Schedule for later" leg (same one-door underneath).
    intent: Literal["reminder", "task"] = "reminder"
    #: Issue #16: files handed over with the routine. Every occurrence's leg reads the same
    #: ones, because they ride the backing task's contract rather than a single fire.
    attachments: list[TaskAttachmentIn] = Field(default_factory=list, max_length=10)


class BudgetExtendRequest(_Input):
    """Raise a budget-paused task's cap by ``amount_micros`` (Spec A6, B2) — bounded server-side."""

    amount_micros: int = Field(gt=0)


class InitiativeDialRequest(_Input):
    """Set a persona's initiative restraint level (Spec A6, B4 — the dial switch).

    ``off`` silences the scan, ``propose_only`` converts acts to proposals, ``act_within_envelope``
    lets all-safe plans execute. The level persists regardless of the platform initiative flag; the
    route reflects whether initiative is globally enabled so the UX is honest about when it acts.
    """

    dial: Literal["off", "propose_only", "act_within_envelope"]


class ApprovalDecisionRequest(_Input):
    """An inbox approval decision (Spec A6, criterion 5) — the structured twin of a chat reply.

    ``edited_arguments`` is required for (and only meaningful on) a ``modify`` — the inbox's
    modify-inline edit; the resolver's floor decides materiality (a material edit re-confirms). A
    material change presented as instantly-applied would be a lie, so the client reflects the
    resolver's outcome, never assumes. ``note`` is optional free text, recorded as the decision's
    durable verbatim reply.

    ``version`` is the ``version`` of the approval the person was looking at. An approve or a modify
    of an older one does nothing and answers ``note="changed"``.
    """

    decision: Literal["approve", "deny", "modify"]
    edited_arguments: dict[str, JsonValue] | None = None
    note: str = Field(default="", max_length=2000)
    # Left out means the first version, which is right as long as nobody has edited the action.
    version: int = Field(default=1, ge=1)


#: The 422 message for a purchase without the buyer's request for an immediate start.
_IMMEDIATE_START_REQUIRED = (
    "immediate start consent is required: tick the box that asks for the service to start "
    "now, which also states the 14-day withdrawal right"
)


def _require_immediate_start(value: bool) -> bool:  # noqa: FBT001 (a validator's value)
    """Refuse an unticked box with the reason, not a bare type error."""
    if value is not True:
        raise ValueError(_IMMEDIATE_START_REQUIRED)
    return value


class AutoTopupRequest(_Input):
    """Turn Pro auto-top-up on or off for the caller (Spec M5, B1).

    Carries the INTENT only. The threshold and the top-up amount are owner-locked
    constants (D-M4-R5) resolved server-side, never sent by the client — a client that
    could name its own top-up amount would be naming its own charge.

    Arming it asks once for the buyer's request for an immediate start (D-OWNER-12-10-b,
    ruling 7): every top-up is a purchase made with nobody present, so the request has to
    be on record before the first one. Turning it off never needs it.
    """

    enabled: bool
    immediate_start_consent: bool = False

    @model_validator(mode="after")
    def _arming_asks_for_an_immediate_start(self) -> AutoTopupRequest:
        if self.enabled and not self.immediate_start_consent:
            raise ValueError(_IMMEDIATE_START_REQUIRED)
        return self


class BackgroundLimitRequest(_Input):
    """What the caller decides about their limit for background work (R9-094).

    PATCH semantics: an omitted field, or ``null``, leaves that choice as it is. ``enabled``
    switches the limit on or off until it is changed again. ``continue_month`` lets background
    work go on for the rest of one month, named by its start as ``GET /v1/me/usage/month``
    gave it. Naming the month keeps a page left open over the turn of the month from lifting
    the next month's limit too.
    """

    enabled: bool | None = None
    continue_month: AwareDatetime | None = None


class CheckoutRequest(_Input):
    """Start a subscribe Checkout Session for a purchasable plan (Spec M4, T2b).

    ``plan_code`` is the plan to subscribe to — only ``plus`` / ``pro`` are Stripe
    subscriptions (``free`` is not purchasable → 400). The plan's Stripe Price id is
    resolved from config (``PERSONA_STRIPE_PRICE_<PLAN>``), never sent by the client.

    ``immediate_start_consent`` is required and must be true: the buyer asks for the plan to
    start now, inside the 14-day withdrawal window (D-OWNER-12-10-b, ruling 7).
    """

    plan_code: Literal["plus", "pro"]
    immediate_start_consent: bool

    @field_validator("immediate_start_consent")
    @classmethod
    def _immediate_start_asked(cls, value: bool) -> bool:  # noqa: FBT001 (a validator's value)
        return _require_immediate_start(value)


class PackCheckoutRequest(_Input):
    """Start a one-time PAYG dollar-pack Checkout Session (Spec M4, T4a).

    ``pack`` is the dollar amount ``'5'`` / ``'10'`` / ``'25'`` / ``'50'``; the pack's
    Stripe Price id + credit amount are resolved server-side from config + the registry.

    ``immediate_start_consent`` is required and must be true (ruling 7, as for a plan).
    """

    pack: Literal["5", "10", "25", "50"]
    immediate_start_consent: bool

    @field_validator("immediate_start_consent")
    @classmethod
    def _immediate_start_asked(cls, value: bool) -> bool:  # noqa: FBT001 (a validator's value)
        return _require_immediate_start(value)


class SetInitiativeHoldRequest(_Input):
    """Release a conversation for initiative, or hold it back again (D-ORCH-11-18-u).

    ``released`` true says the persona may draw on what it learned in the conversation when it
    reaches out unprompted; false undoes that. A release carries ``version``, the opaque token
    the control's read returned, so a disclosure recorded since is never released unseen.
    """

    released: bool
    version: str | None = Field(default=None, pattern=r"^v1\.[0-9a-f]{32}$")

    @model_validator(mode="after")
    def _a_release_names_what_was_seen(self) -> SetInitiativeHoldRequest:
        if self.released and self.version is None:
            msg = "a release needs the version the control was read at"
            raise ValueError(msg)
        return self
