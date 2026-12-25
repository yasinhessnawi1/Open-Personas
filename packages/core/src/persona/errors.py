"""Domain exceptions for persona-core.

Every exception raised from persona-core domain logic is a subclass of
:class:`PersonaError`. Provider-specific exceptions (chromadb, httpx, etc.)
are caught at the adapter boundary and re-raised as domain exceptions so
callers depend on our types rather than on a transitive dependency.

Every domain exception accepts a ``context`` dictionary that is included in
``str(self)``. This makes log messages structured without forcing callers to
build a message-template every time — the exception carries the data it needs
to be useful in a log line.

See ``docs/specs/spec_01/decisions.md`` D-01-12 for the structured-context
rationale and ``docs/specs/spec_01/spec_01_core.md`` §11.7.
"""

from __future__ import annotations

import errno
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    "AuditWriteError",
    "AuthenticationError",
    "BackgroundWorkUnavailableError",
    "BrokenVersionChainError",
    "CalculatorError",
    "ChainConflictError",
    "ChannelUnreachableError",
    "CheckpointTooLargeError",
    "ChunkIntegrityError",
    "CreditsExhaustedError",
    "DailySpendCapExceededError",
    "ApprovalNotFoundError",
    "DuplicateJobTypeError",
    "FileExtractionError",
    "ForgottenEvidenceError",
    "GatedActionProposedError",
    "InvalidRecurrenceRuleError",
    "InvalidScheduleScopeError",
    "InvalidTimezoneError",
    "JobPostponedError",
    "JobStateError",
    "MCPBuiltinServerError",
    "MCPConnectionError",
    "MCPServerUnavailableError",
    "MessageDeliveryError",
    "MemoryOwnerMissingError",
    "OriginationForbiddenError",
    "PermanentJobError",
    "PersonaError",
    "PersonaNotFoundError",
    "PersonaSelfWriteForbiddenError",
    "RuntimeWriteForbiddenError",
    "SandboxViolationError",
    "ScheduleConcurrentEditError",
    "ScheduleNeverFiresError",
    "ScheduleNotFoundError",
    "ScheduleStateError",
    "ScheduleTimePhraseError",
    "SchemaVersionMismatchError",
    "SkillArgumentValidationError",
    "SkillCompositionDepthError",
    "SkillCycleError",
    "SkillSectionError",
    "SkillManifestError",
    "SkillNameCollisionError",
    "StoreNotFoundError",
    "TaskLegFailedError",
    "TaskNotFoundError",
    "TaskStateError",
    "ToolExecutionError",
    "ToolNotAllowedError",
    "UnknownDocumentFormatError",
    "UnknownDocumentTemplateError",
    "UnknownJobTypeError",
    "VettedSourceAuthenticityError",
    "WorkspaceLinkRefusedError",
]


class PersonaError(Exception):
    """Base exception for all persona-core errors.

    Args:
        message: Human-readable error description.
        context: Structured context that gets appended to ``str(self)`` so
            log records carry the data callers need to debug. Keys and values
            are stringified at format time.
    """

    def __init__(
        self,
        message: str = "",
        *,
        context: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, str] = dict(context) if context else {}

    def __str__(self) -> str:
        if not self.context:
            return self.message
        ctx = " ".join(f"{k}={v}" for k, v in self.context.items())
        if self.message:
            return f"{self.message} [{ctx}]"
        return f"[{ctx}]"


class SchemaVersionMismatchError(PersonaError):
    """Raised when a persona YAML's ``schema_version`` is not supported.

    The message includes a hint about migration paths.
    """


class PersonaNotFoundError(PersonaError):
    """Raised when a persona cannot be located (by id or by path)."""


class RuntimeWriteForbiddenError(PersonaError):
    """Raised when a write violates a store's per-source policy.

    Common contexts: identity-store writes from any source, self_facts /
    worldview writes without ``force=True``. See spec 01 §5.2.
    """


class PersonaSelfWriteForbiddenError(RuntimeWriteForbiddenError):
    """Raised specifically when a ``persona_self`` write fails policy.

    Subclass of :class:`RuntimeWriteForbiddenError` so callers can either
    catch the broader error or disambiguate the persona-self path (e.g., to
    log a more specific reason or skip a self-update retry loop).
    """


class StoreNotFoundError(PersonaError):
    """Raised when a store kind is requested that the registry does not know."""


class SummarizerError(PersonaError):
    """A gist summarization failed or was fed invalid input (Spec K8, K8-D-10).

    The engine's per-cluster failure boundary: raised for empty/garbage output,
    provider failures (re-raised at the adapter, never leaked raw), and
    from-originals violations at input assembly. The engine skips the cluster
    and reports — a summarizer hiccup degrades to recall-over-raw-chunks.
    """


class GistMembershipError(PersonaError):
    """A gist write named invalid members (empty, or a gist offered as a member).

    Spec K8 (K8-D-2/8): gists summarise RAW chunks only — a gist may never be
    another gist's member (from-originals is structural, never summary-of-summary).
    """


class BrokenVersionChainError(PersonaError):
    """Raised when a version chain is malformed.

    Common causes: duplicate version numbers within one ``logical_id``,
    a ``superseded_by`` pointer that does not match the next version's id,
    or a rollback target that does not exist.
    """


class ForgottenEvidenceError(PersonaError):
    """Raised when a write or a rollback would land text built from evidence that was forgotten.

    A write that names the memories it was built from (a core block, a gist) lands only if they
    are all still there, and nothing of it is written otherwise (R9-271): the text was written
    during a model call, and a forget can land inside it. A rollback to a core block is refused
    the same way when its target cites evidence that has gone: checked before the write, which
    catches restored data (R9-209), and required by the write itself on every attempt, which
    catches a forget landing while the rollback retries a lost race. Either way the summary of
    deleted evidence would go back in the prompt. ``context`` carries counts and never the text.
    """


class ChainConflictError(PersonaError):
    """Raised when another writer landed on a version chain first (R9-205).

    A versioned write reads the chain, computes the next version and writes it. Two writers
    that read the same chain both compute the same next version, and the partial unique index
    on chain heads makes the second one fail rather than leave a chain with two current
    versions. :class:`persona.stores.base.TypedStore` handles this by reading the chain again
    and appending on top of what won, so a caller sees it only once those attempts run out, or
    when it asked to decide for itself (``retry_on_conflict=False``).

    It also means a version this write supersedes was deleted, renumbered or superseded after
    it was read (R9-271), on every transport: a forget landed in between, and the re-read
    starts from what the forget left. Chroma has no head index, so two FIRST writes to a new
    chain do not raise this there.
    """


class ChunkIntegrityError(PersonaError):
    """Raised when a chunk about to be written does not match its own ``content_hash`` (R9-210).

    The usual cause is ``chunk.model_copy(update={"text": ...})``, which does not re-run
    validation and so keeps the hash of the text it no longer holds. Refused at the transport,
    before anything is embedded or stored, because the alternative is the tamper check firing
    on some later read, about a row written long ago, from a call site that did nothing wrong.

    ``context`` carries the ``chunk_id`` and never the text: this message reaches logs.
    """


class AuditWriteError(PersonaError):
    """Raised when the audit logger fails to record an event.

    The store does not swallow this — failing to audit a mutation is a
    correctness issue, not an operational one.
    """


class ToolNotAllowedError(PersonaError):
    """Raised when a tool call targets a tool not in the persona's allow-list."""


class ApprovalNotFoundError(PersonaError):
    """Raised when an approval proposal/decision lookup misses (no oracle — A3 store reads)."""


class GatedActionProposedError(PersonaError):
    """Raised by the A3 ``PolicyGatedToolbox`` when an unattended leg hits a *gated* action.

    The control-flow signal that ends a leg into ``waiting(on_user)`` (A3-D-X-gate-mechanism):
    the wrapper records the :class:`persona.approvals.ActionProposal` durably, then raises
    this so it propagates through the **unmodified** agentic loop (whose ``_dispatch`` catches
    only :class:`ToolNotAllowedError` / :class:`ToolExecutionError`) to the A2 leg executor,
    which catches it and maps it to a ``WAITING_APPROVAL`` disposition. Carries
    ``context["proposal_id"]`` so the executor / continuation can drive the approval flow.

    Lives in the central error module (not ``persona.tools`` or ``persona.approvals``) so the
    raiser (approvals) and the catcher (runtime executor) share the type without a tools ↔
    approvals import cycle (A3-D-X-import-boundary). A *gated* action raises; a *denied* one
    does not — denial stays a recoverable ``ToolResult(is_error=True)`` the model adapts to.

    Carries ``activity_status = "awaiting_approval"`` (the ActivityStatusCarrier seam): P2's
    outer ``ObservedToolbox`` reads it to emit an awaiting-approval activity end before the
    exception propagates (the merge-back composition — P2 outermost, A3 inner).
    """

    #: The activity-status marker P2's ObservedToolbox reads on an awaiting-approval gate.
    activity_status: str = "awaiting_approval"


class CalculatorError(PersonaError):
    """Raised when the ``calculator`` tool rejects an expression.

    Spec 26 (D-26-X-calculator-ast-scope). The ``calculator`` tool evaluates a
    strict whitelist of arithmetic AST nodes (no ``eval``); this exception
    surfaces a disallowed node type (e.g. attribute access, a non-whitelisted
    function/name), a parse error, or a DoS-guard violation (expression too
    long, exponent/AST too large, factorial argument too big). The ``@tool``
    decorator boundary turns it into a ``ToolResult(is_error=True)`` so the
    model sees a recoverable error rather than a raised exception. ``context``
    carries the offending fragment + the guard that tripped.
    """


class ToolExecutionError(PersonaError):
    """Raised when a tool execution fails inside the toolbox."""


class UnknownDocumentFormatError(PersonaError):
    """Raised when ``document_generation`` is asked for a format with no handler.

    Carries ``context={"format": ..., "available": ...}`` so the caller (and
    logs) name the rejected format and the registered alternatives. Reading-B
    dispatch error (D-24-1); the format catalogue lives in
    :mod:`persona.skills.document_generation.registry`.
    """


class UnknownDocumentTemplateError(PersonaError):
    """Raised when ``document_generation`` is asked for an unregistered template.

    Carries ``context={"template": ..., "available": ...}``. Templates are
    bundled Markdown files registered in
    :mod:`persona.skills.document_generation.registry` (D-24-2).
    """


class FileExtractionError(PersonaError):
    """Raised by the ``file_extract`` background job on an unrecoverable pass (R9-025b).

    "Turn into file": an LLM extraction + doc-gen sandbox render that failed and
    produced NO partial file. ``context={"reason": ...}`` from a fixed, closed
    vocabulary so job failures are grep-able/observable:

    - ``"llm_extraction_failed"`` — the extraction call raised, timed out, or
      returned content the lenient parser could not turn into usable structured
      output (empty/malformed JSON).
    - ``"sandbox_execution_failed"`` — the sandbox was unavailable, or the
      generated render code exited non-ok (error/timeout/oom/killed).
    - ``"empty_output"`` — the sandbox run exited ``ok`` but produced no file
      (or only a 0-byte one) — a silent-failure guard, never surfaced as success.

    An ordinary exception (not :class:`PermanentJobError`): the job retries per
    the job system's default :class:`~persona.jobs.RetryPolicy`, exactly like
    any other transient background failure. Raising this never touches the
    conversation/message rows — the feature is additive-only, out of band.
    """


class SandboxViolationError(PersonaError):
    """Raised when a file operation attempts to escape its sandbox directory."""


class WorkspaceLinkRefusedError(PersonaError, OSError):
    """Raised when a workspace file operation meets a link it will not follow (Spec WIN, T1).

    The Windows no-follow opener refuses a symbolic link, a junction or any other
    reparse point below the workspace root, and a file with more than one name (a
    hard link). It is an :class:`OSError` with ``errno == errno.ELOOP`` so every
    caller that already maps the POSIX ``O_NOFOLLOW`` refusal (an ``OSError``
    carrying ``ELOOP``) handles it unchanged, and a :class:`PersonaError` so it
    carries structured ``context`` and a human message. POSIX never raises it: the
    POSIX opener is byte-identical and still raises the kernel's own ``OSError``.

    Args:
        message: Human-readable explanation, safe to show to a user or a model.
        context: Structured context (``reason`` and a control-stripped path preview).
        filename: The path that was refused, as ``OSError.filename``.
    """

    def __init__(
        self,
        message: str,
        *,
        context: dict[str, str] | None = None,
        filename: str | None = None,
    ) -> None:
        OSError.__init__(self, errno.ELOOP, message, filename)
        self.message = message
        self.context = dict(context) if context else {}


class MCPConnectionError(PersonaError):
    """Raised when an MCP server cannot be reached in fail-loud mode.

    Spec 03 §7.3: the Toolbox auto-load path catches connection errors and
    logs a warning instead (graceful degradation per D-03-20), but explicit
    callers that invoke ``MCPClient.connect(strict=True)`` get this exception.
    """


class MCPServerUnavailableError(PersonaError):
    """Raised when a registered MCP server is unreachable in strict mode.

    Subclass of :class:`PersonaError` (flat hierarchy per D-03-1). Used by
    :class:`persona.tools.mcp.client.MCPClient` when ``strict=True`` and the
    underlying transport fails.
    """


class MCPBuiltinServerError(PersonaError):
    """Raised for a built-in MCP server problem (Spec 27, flat per D-03-1).

    Covers an unknown built-in server name at the serve entrypoint and the
    launcher's spawn/health-probe failures. Distinct from
    :class:`MCPServerUnavailableError` (a *configured external* server is
    unreachable) — this is about a *built-in* server Persona ships and launches.
    """


class MCPUrlNotAllowedError(PersonaError):
    """Raised when a user-supplied MCP server URL fails the SSRF guard (Spec 30, D-30-4).

    The bring-your-own MCP surface lets a user supply an outbound URL the runtime
    connects to — a server-side request forgery surface (the live MCP-SSRF CVE
    class). The guard (:mod:`persona.tools.mcp.ssrf`) rejects a non-``https``
    scheme, a missing/unresolvable host, or a host resolving to a
    private/loopback/link-local/cloud-metadata/CGNAT/reserved address (incl.
    IPv4-mapped + NAT64-embedded forms). ``context["reason"]`` carries the
    *category* only — never the resolved internal IP (no reconnaissance aid).
    Enforced at add/test time AND on every live connect (resolve-then-pin) so a
    rebind between check and use cannot slip through.
    """


class AuthenticationError(PersonaError):
    """Raised when a request has no valid bearer token (→ 401 at the API edge).

    Relocated from ``persona_api.errors`` to persona-core at spec V1 T03
    (D-V1-X-jwt-verifier-extraction) so persona-voice can raise it from the
    extracted :func:`persona.auth.jwt_verifier.make_jwt_verifier` without taking
    a persona-api dependency. ``persona_api.errors`` re-exports for back-compat.
    """


class SigningKeysUnavailableError(AuthenticationError):
    """The keys to check a token with could not be fetched, so nothing is known about the token.

    Still an :class:`AuthenticationError`: every caller refuses the request as before. A caller
    that wants to say "try again" rather than "sign in again" catches this one first.
    """


class CreditsExhaustedError(PersonaError):
    """Raised when a user's credit balance cannot cover an operation (→ 402).

    Relocated from ``persona_api.errors`` to persona-core at Spec 19 L6c
    (D-19-X-credits-service-domain-relocation) so persona-voice can raise it
    from :func:`persona.credits.service.require_credits` without taking a
    persona-api dependency (voice surface is latency-critical per R-V1-1 — no
    HTTP/RPC hop). ``persona_api.errors`` re-exports for back-compat.
    """


class DailySpendCapExceededError(PersonaError):
    """Raised when a user hits the per-UTC-day spend cap (→ 429; Spec R7, R7-D-5).

    The primary denial-of-wallet guard: an operation would push the user's
    same-day credit spend past ``CREDITS_MAX_PER_DAY``. Raised by
    :func:`persona.credits.service.deduct` when its atomic conditional day-spend
    write (:func:`persona.credits.service.book_day_spend`) rejects the booking
    ``WHERE spent + :cost <= :cap`` — BEFORE any credits are decremented (the
    enclosing transaction rolls back, so nothing is booked; FAIL-CLOSED).

    Distinct from :class:`CreditsExhaustedError` (→ 402, "out of credits
    forever"): this is "capped for *today*, back tomorrow", so the API edge maps
    it to **429 + ``Retry-After`` = seconds until the next UTC midnight**.
    ``context`` carries ``cap``, ``spent``, ``requested_cost``, and
    ``reset_epoch`` (the UTC-midnight epoch) — never any internal leakage. Home
    in persona-core (alongside :class:`CreditsExhaustedError`) so persona-voice
    can raise it too without a persona-api dependency; ``persona_api.errors``
    re-exports for back-compat.
    """


class SkillManifestError(PersonaError):
    """Raised when a ``SKILL.md`` file is malformed.

    Spec 04 (D-04-3). Surfaces from
    :func:`persona.skills._frontmatter.parse_skill_markdown` for: missing
    opening/closing front-matter delimiter, malformed YAML in the front
    matter, or a non-mapping YAML value where the front-matter dict was
    expected.

    The ``context`` always carries ``{"path": "<absolute path>"}`` and may
    carry ``{"reason": "<truncated yaml.YAMLError detail>"}`` when the
    underlying problem was a YAML parse failure. The scanner's per-skill
    envelope (D-04-4) catches this exception and logs a structured warning;
    the persona keeps loading with the offending skill omitted.
    """


class VettedSourceAuthenticityError(PersonaError):
    """Raised when a ``vetted``-tier external source fails provenance verification.

    Spec S2 (S2-D-4, the B1 carve-out). ``vetted`` is the consent-bypass tier
    (``SkillTrust.requires_consent`` is ``False``), so it has **no downstream
    backstop** — its integrity rests entirely on the source being *genuinely* the
    pinned canonical coordinate. If the fetched checkout is not the canonical repo
    or is not at the pinned commit (S2-D-5's code-constant pin), the adapter
    **refuses to stamp ``vetted``** and raises this — a vetted-source failure is a
    **sync error, never a silent downgrade** to a consent-gated tier (fail-closed,
    not fail-quiet). ``context`` carries the expected vs. fetched coordinate.
    """


class SkillArgumentValidationError(PersonaError):
    """Raised when ``use_skill`` arguments fail a skill's ``parameters`` schema.

    Spec 24 (D-24-8). The skill's declared JSON Schema is compiled to a frozen
    ``extra="forbid"`` Pydantic model and the call arguments are validated
    strictly at activation time. ``context`` carries
    ``{"skill": ..., "errors": ...}``. The ``use_skill`` tool catches this and
    returns ``ToolResult(is_error=True)`` so the model can self-correct.
    """


class SkillNameCollisionError(PersonaError):
    """Raised when the ``skills.toml`` catalog has a name clash (D-24-6).

    Spec 24. A collection name that duplicates a skill id is ambiguous under the
    uniform ``kind:ref`` addressing scheme and is rejected at catalog load
    (fail-loud, per R-24-1 — unlike Semantic Kernel's silent last-write-wins).
    ``context`` carries ``{"name": ...}``.
    """


class SkillCycleError(PersonaError):
    """Raised when a ``use_skill`` activation would revisit a skill already in
    the active composition chain (A→B→A).

    Spec 24 (D-24-4). Cycle detection is a visited-set of skill names along the
    active chain; the check runs **before** the depth check so a cycle is
    diagnosed as a cycle, not a depth overflow. ``context`` carries
    ``{"requested": ..., "chain": "A→B"}``. The runtime intercept catches this
    and informs the model with a system message rather than failing the turn.
    """


class SkillSectionError(PersonaError):
    """Raised when a skill section cannot be read as the text that was hashed (Spec S4).

    The section is unknown, too large, a link, gone, or changed since the skill was loaded.
    The runtime catches this and tells the model to continue from the front page.
    """


class SkillCompositionDepthError(PersonaError):
    """Raised when a ``use_skill`` activation would exceed the composition depth cap.

    Spec 24 (D-24-4). The cap (``MAX_SKILL_COMPOSITION_DEPTH`` = 3) bounds skill
    chaining (research→draft→format) without enabling runaway. ``context``
    carries ``{"requested": ..., "chain": ..., "max_depth": ...}``. The runtime
    intercept catches this and informs the model rather than failing the turn.
    """


class InvalidAutonomyLevelError(PersonaError):
    """Raised when an autonomy value is not one of the three supported levels.

    Spec 21 (D-21-1 / D-21-11). Surfaces from
    :func:`persona.autonomy.resolve_autonomy` when a persona_self autonomy
    chain head stores a value outside ``{"cautious", "balanced", "decisive"}``
    (a corrupted or hand-edited chain). Fail-loud rather than silently falling
    back to the YAML default — a malformed learned-autonomy value is a data
    integrity problem the caller must see. ``context`` carries the offending
    value, the ``logical_id``, and the ``persona_id``.
    """


class MessageDeliveryError(PersonaError):
    """Raised when delivering an originated message fails as a FAULT (Spec C0, T1).

    The base for delivery faults the routing layer re-raises at its boundary
    (a deliverer raising, a serialisation failure, an unexpected channel error).
    Ordinary unreachability is NOT a fault — that is reported as
    ``DeliveryOutcome.pending`` (criterion 6), never raised. ``context`` carries
    the ``owner_user_id`` / channel descriptor so the log line is structured.
    """


class ChannelUnreachableError(MessageDeliveryError):
    """Raised when no channel can reach the user and the caller demanded delivery.

    Subclass of :class:`MessageDeliveryError` so callers can catch the broad
    delivery error or disambiguate the unreachable case. Distinct from the v1
    fail-soft path where an undeliverable message is queued/present-on-next-open
    (D-C0-4): this is the explicit-failure variant a caller opts into.
    """


class OriginationForbiddenError(PersonaError):
    """Raised when a persona attempts to originate to a user that is not its owner.

    Spec C0 criterion 9 (the hard ownership boundary, D-C0-X-rls-ownership). A
    persona may originate ONLY to the user who owns it; a cross-tenant attempt is
    a privacy breach and is rejected rather than half-written. NOT a
    :class:`MessageDeliveryError` — this is an authorisation failure, not a
    delivery failure. ``context`` carries the owning + target user ids (never any
    further tenant data).
    """


class AutonomyCooldownError(PersonaError):
    """Raised when a ``persona_self`` autonomy update is attempted within cooldown.

    Spec 21 (D-21-4). The learner rate-limits self-revision to at most once
    per session and once per UTC day; a second attempt inside either window
    raises this rather than appending a churn version. ``context`` carries the
    ``persona_id``, the cooldown window that tripped (``session`` | ``day``),
    and the head version's ``written_at`` timestamp.
    """


class JobStateError(PersonaError):
    """Raised when an illegal job state transition is attempted.

    Spec A0 (D-A0-2). The durable job state machine
    (``queued → claimed → running → succeeded | failed | dead``) rejects any
    move not in its transition table — e.g. resurrecting a terminal job or
    claiming a job that is already running. ``context`` carries ``from`` and
    ``to`` so the log line names the rejected edge.
    """


class DuplicateJobTypeError(PersonaError):
    """Raised when a job type is registered twice in a :class:`JobRegistry`.

    Spec A0 (D-A0-2). The registry is Toolbox-style and explicit; a duplicate
    registration would let a second runtime silently shadow a handler, so it
    fails loud at composition time. ``context`` carries the offending ``type``.
    """


class UnknownJobTypeError(PersonaError):
    """Raised when an unregistered job type is resolved from a :class:`JobRegistry`.

    Spec A0 (D-A0-2). ``context`` carries the requested ``type`` and the
    ``known`` registered types so the miss is debuggable.
    """


class BackgroundWorkUnavailableError(PersonaError):
    """Raised by a chat door that will not queue work no live worker could run (R9-353).

    The worker publishes the job types it runs (``persona.jobs.worker_presence``); a door
    that finds none of them live refuses before it writes anything. The message is the
    sentence the user is told (``NO_LIVE_WORKER_NOTE``, or ``SQLITE_NO_WORKER_NOTE`` on a
    database no worker can run on); ``context`` carries the ``job_types`` the door asked
    about. A failed check never raises this: it fails open.
    """


class PermanentJobError(PersonaError):
    """Raised by a job handler to signal a NON-retryable (permanent) failure.

    Spec A0 (T6). The durable queue is at-least-once: a handler that raises an
    ordinary exception is retried with backoff and dead-letters at exhaustion.
    A handler raises this when the failure will never succeed on retry (malformed
    input, a permanent provider rejection) — the executor moves the job straight
    to the terminal ``failed`` state, no retries. ``context`` carries the cause.
    """


class JobPostponedError(PersonaError):
    """Raised by a job handler whose work cannot start yet: try the same job again later (R9-420).

    Neither a failure nor a success. The executor returns the job to the queue, due at
    ``until``, and gives back the attempt, because nothing ran: a job may wait as often as
    it has to and keeps every retry it had. It stays the same job, so its idempotency key
    still absorbs a duplicate while it waits. Raise it before the first side effect.

    Args:
        message: Why the work cannot start now, kept in ``jobs.last_error``.
        until: When to try again (timezone-aware).
        gives_way_to: The trigger kind of a job of the same type and task that does this
            one's work: when one is there, this job is retired instead of waiting beside it.
        priority: The job's place in the queue from now on. ``None`` keeps the one it has.
        context: Structured context for the log line.
    """

    def __init__(
        self,
        message: str,
        *,
        until: datetime,
        gives_way_to: str | None = None,
        priority: int | None = None,
        context: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message, context=context)
        self.until = until
        self.gives_way_to = gives_way_to
        self.priority = priority


class MemoryOwnerMissingError(PermanentJobError):
    """A memory row was refused because its persona or conversation no longer exists (R9-284).

    Migration 062's guard refuses the write, and the database's error carries the row, so this
    replaces it ``from None``: a job stores ``str(exc)`` in ``jobs.last_error``, and that row
    must not be written back after the erasure that caused the refusal. Permanent, because the
    owner is gone and retrying cannot bring it back. ``context`` carries the store kind only.
    """


class InvalidRecurrenceRuleError(PersonaError):
    """Raised when an RFC-5545 recurrence rule is malformed or unsupported.

    Spec A1 (D-A1-1). A :class:`~persona.schedules.RecurrenceRule` parsed from an
    RRULE string that is unparseable, or that names a ``FREQ`` outside A1's
    supported set, fails loud at the boundary rather than mis-firing in the tick.
    ``context`` carries the offending rule string and/or the rejected token.
    """


class InvalidTimezoneError(PersonaError):
    """Raised when a timezone value is not a resolvable IANA zone.

    Spec A8 (A8-D-9). The per-user ``users.timezone`` (and any reschedule tz) is
    validated at the write boundary — a value that ``zoneinfo`` cannot resolve is
    rejected (→ 422 at the API edge) rather than stored to mis-fire in the tick.
    ``context`` carries the offending ``timezone``. Read-time resolution
    (:func:`persona.timezone.resolve_timezone`) fails soft to the config default
    instead of raising. Consolidates the IANA check the config default validator
    and the ``Schedule`` captured-zone validator each did inline.
    """


class ScheduleNotFoundError(PersonaError):
    """Raised when a schedule id is looked up and does not exist (or is not visible).

    Spec A1. The durable schedule store raises this on a miss — including a
    cross-tenant lookup that RLS scopes to zero rows, so a missing row and a
    foreign row are indistinguishable to the caller (no existence oracle).
    ``context`` carries the requested ``schedule_id``.
    """


class ScheduleStateError(PersonaError):
    """Raised when an illegal operation is attempted on a schedule's state.

    Spec A1. E.g. recording a fire against a one-time schedule that has already
    completed, or otherwise driving a schedule through a transition its current
    state forbids. ``context`` carries the schedule id and the rejected operation.
    """


class ScheduleNeverFiresError(PersonaError):
    """Raised when a proposed cadence has no future occurrence at creation time.

    Spec A10 (A10-D-1, fail-fast). A create whose engine ``next_fire_after(now)``
    is ``None`` — a one-time instant already in the past, or a bounded rule whose
    ``until``/``count`` is already exhausted — is rejected at the boundary rather
    than persisted as a dead row the tick would ignore forever. ``context`` carries
    the offending cadence description.
    """


class ScheduleConcurrentEditError(PersonaError):
    """Raised when a schedule edit loses its optimistic-CAS race too many times.

    Spec A8 (A8-D-7). The store retries an edit a bounded number of times on a
    ``revision`` compare-and-swap miss (a concurrent write landed between the read
    and the update); if every attempt is beaten, it raises this rather than
    blindly overwriting — the caller (a reschedule) can re-fetch and re-propose.
    ``context`` carries the ``schedule_id`` and the attempt count. Rare by
    construction (contention is one schedule's edit coinciding with its own tick
    re-arm); a persistent failure signals genuine hot contention, not a lost edit.
    """


class InvalidScheduleScopeError(PersonaError):
    """Raised when a schedule-introspection scope name is not one this system knows.

    R9-075. The read-only ``schedule_introspect`` tool takes a ``scope``
    (``mine`` = this persona's own schedules, ``all`` = everything the user has
    scheduled). A model-supplied value outside that vocabulary is rejected here
    rather than silently coerced to a default — a persona must never answer "your
    whole calendar" when it in fact looked at one persona's slice. ``context``
    carries the rejected ``scope`` and the ``supported`` vocabulary so the tool
    can hand the model a corrective message.
    """


class ScheduleTimePhraseError(PersonaError):
    """Raised when a spoken one-off time cannot be read as an instant.

    The persona write door (``schedule_book_once``) takes the time in the words the
    user used. :func:`persona.schedules.whenphrase.resolve_when_phrase` resolves the
    supported forms and raises this for everything else, including a time that has
    already passed or one further out than the calendar horizon. Deliberately not
    approximated: booking a commitment at a time nobody meant is worse than asking
    for the date again. ``context`` carries the rejected ``phrase`` and the
    ``supported`` vocabulary, so the tool can offer it back in its decline.
    """


class TaskNotFoundError(PersonaError):
    """Raised when a task (or one of its checkpoints) is not found for the owner.

    Spec A2. RLS-scoped: a cross-tenant id is indistinguishable from a missing one
    (both raise this — no existence oracle). ``context`` carries the ``task_id``.
    """


class TaskStateError(PersonaError):
    """Raised when an illegal operation is attempted on a task's lifecycle state.

    Spec A2. E.g. completing a task that never started, resuming a task that is not
    waiting, or any transition the state machine forbids. ``context`` carries the
    rejected ``from``/``to`` states (or the offending operation).
    """


class TaskLegFailedError(PersonaError):
    """Raised when a task leg's run failed — a TRANSIENT signal for the job to retry.

    Spec A2. A single leg error is not terminal: the handler raises this so A0 re-delivers
    (the leg made no durable progress — no checkpoint was appended, so the head is
    unadvanced and the retry re-runs the same leg). Only A0's exhaustion (dead-letter after
    the retry cap) is terminal; the task→FAILED/``waiting(on_user)`` reaction to a dead-letter
    is A3/T9. ``context`` carries the ``task_id``.
    """


class CheckpointTooLargeError(PersonaError):
    """Raised when a task checkpoint's accumulating core exceeds its token budget.

    Spec A2 (D-A2-1, the architectural lock). The checkpoint's bounded fields
    (``progress_conclusions`` + ``decisions`` + ``lessons``) must stay *intent,
    not history*; a write that still exceeds the budget after reflect-and-compact
    raises this at the boundary rather than persisting an unbounded, ossifying
    checkpoint. ``context`` carries the task/leg/sequence ids plus the offending
    ``token_count`` and the ``token_budget`` it breached.
    """
