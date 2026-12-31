"""The ConversationLoop — the integration keystone (T07).

One ``turn(conversation, user_message)`` runs the full per-turn sequence
(spec §4.1): retrieve context → manage history → build prompt → route →
stream-generate with a tool-call sub-loop → episodic write-back → final chunk.
Everything it composes (stores, history manager, backends, toolbox, skills)
already exists and is green; this module is the conductor.

The decisions that shape this file:

- **D-05-X (sync/async summariser bridge):** the history manager is sync and
  pure. The loop predicts whether ``manage()`` will compact this turn (the same
  ``boundary > compacted_up_to`` math), pre-computes the summary by awaiting the
  small tier, then hands ``manage()`` a sync no-op assembler that returns the
  pre-computed string. Never ``asyncio.run()`` inside that callable.
- **D-05-11 (one round counter):** ``max_tool_rounds`` bounds the re-prompts of a
  turn. A round that only loads skill text is left out of it (Spec S4), at most
  ``_FREE_SKILL_ROUNDS`` times a turn; further ones count like any other. At the
  cap, append a system nudge and do one final tool-free generation.
- **D-05-12 (episodic write-back):** the write is the LAST step, after the
  generation loop and before the final yield. Because ``turn`` is an async
  generator, a consumer that stops iterating early (or an exception mid-stream)
  never reaches the write — a failed/cancelled turn writes nothing. No
  ``try/finally``.
- **D-05-13 (tool-call reconstruction):** streamed ``ToolCallDelta`` fragments
  are accumulated by ``call_id`` and parsed into ``ToolCall``s at stream end;
  malformed args JSON → empty dict (the ``@tool`` decorator validates).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import sys
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict, TypeVar, cast

from persona.audit import AuditAction
from persona.autonomy import policy_for, resolve_autonomy
from persona.backends.errors import EmptyCompletionError
from persona.backends.multi_model import MultiModelChatBackend
from persona.backends.types import reasoning_as_text
from persona.errors import PersonaError, SkillCompositionDepthError, SkillCycleError
from persona.logging import get_logger
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource, mint_chunk_id
from persona.schema.conversation import ConversationMessage
from persona.schema.tools import ToolCall, ToolResult, truncated_tool_call_message
from persona.skills import (
    DenyUnvettedConsent,
    collect_skill_supplements,
    count_tokens,
    default_nonce,
    injection_consent_state,
    render_skill_index,
    skill_audit_event,
    subordinate,
)
from persona.skills.composition import AdmissionResult, SkillCompositionState
from persona.tools import format_tool_result
from persona.tools.builtin.schedule_write import SCHEDULE_BOOK_ONCE_TOOL_NAME

from persona_runtime.activity import dispatch_with_activity
from persona_runtime.agentic.events import RunEvent
from persona_runtime.ambiguity import DetectionContext, detect_ambiguity, should_ask
from persona_runtime.background import (
    NEW_MEMORIES,
    CacheFriendlyLayout,
    brought_in,
    recalled_in,
)
from persona_runtime.cache_friendly import opaque_session_id
from persona_runtime.cost import PricedRound, compute_turn_cost, price_rounds
from persona_runtime.emotional import ConvertMode, FeelingTagConverter, convert_text
from persona_runtime.errors import (
    ScheduleCountOnChangeError,
    ScheduleParseError,
    ScheduleTimePassedError,
)
from persona_runtime.graph_window import set_recent_window_from_messages
from persona_runtime.held_decision import (
    ask_again,
    decision_waits,
    hold_decision,
    hold_suggestion,
    is_held,
    still_hold_suggestion,
)
from persona_runtime.initiative.verbs import (
    InitiativeVerb,
    InitiativeVerbInterpreter,
    detect_initiative_cue,
)
from persona_runtime.initiative.verbs import (
    resolve_verb_for_pending as resolve_initiative_pending,
)
from persona_runtime.kept_background import KEPT_BACKGROUND_SHARE, standing_openings
from persona_runtime.logging import (
    SkillInvocation,
    TurnLog,
    detect_tool_refusals,
)
from persona_runtime.proactive_mcp_gap import build_mcp_gap_question, detect_mcp_gap
from persona_runtime.proactive_tool_gap import build_tool_gap_question, detect_tool_gap
from persona_runtime.prompt import DEFAULT_PROMPT_TOKENS
from persona_runtime.question_author import TemplateQuestionAuthor
from persona_runtime.questions import QuestionRegistry
from persona_runtime.retrieval import (
    DEFAULT_RETRIEVE_TOP_K,
    OwnChat,
    reinforce_recalled,
    retrieve_context,
    search_episodic_again,
)
from persona_runtime.routing import (
    FirstTokenLatencyTracker,
    HeuristicRouter,
    RoutingContext,
    RoutingDecision,
    canonical_model_id,
    classifiers,
    first_token_sample_model,
    reorder_primary,
    served_identity,
    tier_for,
)
from persona_runtime.safety_intercept import InterceptAction, classify_user_message
from persona_runtime.schedule_claim import (
    SCHEDULE_CLAIM_LEXICON_VERSION,
    detect_schedule_claim,
    render_schedule_correction,
)
from persona_runtime.second_search import build_second_query
from persona_runtime.side_calls import priced_round as _side_priced_round
from persona_runtime.side_calls import side_call_scope
from persona_runtime.skill_sections import find_section, read_skill_section
from persona_runtime.task_origination import (
    Clause,
    ContractDraft,
    RecognitionKind,
    RescheduleResolutionKind,
    SteeringVerb,
    build_task_originated_event,
    canonicalize_draft,
    changed_clauses,
    classify_amendment_materiality,
    detect_reschedule_cue,
    detect_steering_cue,
    is_affirmative_confirmation,
    render_clause,
    render_echo,
    steering_reply,
)
from persona_runtime.task_origination.reschedule_flow import (
    assemble_reschedule_echo,
    change_has_passed,
)
from persona_runtime.threads import finish_in_thread

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
        Iterable,
        Iterator,
        Sequence,
    )

    from persona.audit import AuditLogger
    from persona.backends import ChatBackend, StreamChunk, TokenUsage
    from persona.backends.types import ServedCall
    from persona.history import ConversationHistoryManager
    from persona.sandbox.result import SandboxFile
    from persona.schedules import QuietHours
    from persona.schema.content import MessageContent
    from persona.schema.conversation import Conversation
    from persona.schema.persona import Persona
    from persona.schema.skills import SkillSection, SkillSpec
    from persona.skills import SkillConsentPort, SkillInjector, SkillScanner
    from persona.stores.protocol import MemoryStore
    from persona.tasks import TaskStateReader
    from persona.tools import Toolbox

    from persona_runtime.cost import CostSource
    from persona_runtime.crisis_encoder import CrisisScorer
    from persona_runtime.images import TurnImage
    from persona_runtime.kept_background import BackgroundReader
    from persona_runtime.logging import TurnLogWriter
    from persona_runtime.prompt import (
        DocumentContext,
        GraphContext,
        GraphRecency,
        PromptBuilder,
        RetrievedContext,
    )
    from persona_runtime.question_author import QuestionAuthor
    from persona_runtime.questions import ProactiveQuestion
    from persona_runtime.retrieval import EpisodicSearch
    from persona_runtime.routing import IntelligentRouter, Router
    from persona_runtime.second_search import SecondSearchInterpreter
    from persona_runtime.task_origination import (
        AmendmentInterpreter,
        RescheduleInterpreter,
        StandingIntentRecognizer,
        SteeringIntent,
        SteeringInterpreter,
        TaskSteeringPort,
    )
    from persona_runtime.tier import TierRegistry
    from persona_runtime.unified_recall import UnifiedProjection

__all__ = ["ConversationLoop"]

_logger = get_logger("runtime.loop")

_T = TypeVar("_T")

_MAX_TOOL_ROUNDS_NUDGE = (
    "You have used the maximum number of tool calls for this turn. "
    "Please provide your response based on the information gathered so far."
)
#: Rounds in which the model only calls ``use_skill`` that do not count toward
#: ``max_tool_rounds`` (Spec S4), so following a skill's advice to read a section does not
#: cost the search or the file the turn is for. Four is the front page and the three sections
#: of the largest built-in skill (web_research), read one per round. It is counted by round,
#: not by what was loaded, so a model that repeats a refused read uses it up and then meets
#: the normal cap: a turn has at most ``max_tool_rounds`` + 4 rounds with tools.
_FREE_SKILL_ROUNDS = 4
_SUMMARISE_INSTRUCTION = (
    "Summarise the following conversation excerpt into a short paragraph, "
    "preserving names, facts, and decisions. Be concise."
)
# Persisted (never a blank bubble) when a turn produced NO visible text at all —
# only tool calls, with an empty final generation. An honest marker beats an
# empty assistant row that "vanishes on refresh".
_NO_VISIBLE_TEXT_MARKER = "(No response was generated for this turn.)"


def _backend_max_tokens(
    backend: ChatBackend, *, section_tokens: int = 0, prompt_tokens: int | None = None
) -> int:
    """Best-effort context budget for the prompt builder.

    The ``ChatBackend`` Protocol does not expose ``max_tokens`` (it's on the
    backend's ``BackendConfig``), so we read it opportunistically and fall back
    to a safe default. The prompt builder treats this as the whole-prompt window.

    ``section_tokens`` is what the skill sections read this turn take up (Spec S4), and what
    the cache-friendly layout adds. It comes on top of the default: the builder never drops
    skill text, so inside that limit every section would push the memory and the earlier
    messages out. The skill budget (``SKILL_TOTAL_TOKEN_BUDGET``) bounds it. A window a
    backend states is a real one and is not raised.

    ``prompt_tokens`` is the operator's own size for the whole prompt, in place of the default.
    A window that a backend states stays the upper bound.
    """
    value = getattr(backend, "max_tokens", None)
    stated = value if isinstance(value, int) and value > 0 else None
    if prompt_tokens is None:
        return stated or DEFAULT_PROMPT_TOKENS + section_tokens
    wanted = prompt_tokens + section_tokens
    return wanted if stated is None else min(stated, wanted)


_ROUTING_SUMMARY_AXES: tuple[str, ...] = ("cost", "quality", "latency")


def _routing_event_summary(decision: RoutingDecision) -> dict[str, Any]:
    """Concise model-decision summary for the wire (Spec 31, D-31-1).

    Carries the chosen model, the single dominant scoring axis (argmax of the
    weights actually used), and the model-fallback flag + reason. NEVER the raw
    ``score_vector`` — that stays on the JSONL TurnLog. The frontend templates
    the localised "why" phrase from these structured/enum fields.
    """
    weights = decision.weights_used
    dominant: str | None = None
    if weights:
        dominant = max(_ROUTING_SUMMARY_AXES, key=lambda axis: weights.get(axis, 0.0))
    return {
        "chosen_model": decision.model,
        "dominant_factor": dominant,
        "model_fallback_engaged": decision.model_fallback_engaged,
        "model_fallback_reason": decision.model_fallback_reason,
    }


def _text_chunk(text: str) -> StreamChunk:
    """A non-final content chunk."""
    from persona.backends import StreamChunk

    return StreamChunk(delta=text)


def _final_chunk(usage: TokenUsage | None) -> StreamChunk:
    """The authoritative end-of-turn chunk (``is_final=True``)."""
    from persona.backends import StreamChunk

    return StreamChunk(delta="", is_final=True, usage=usage)


class _AggregatedUsage(NamedTuple):
    """One turn's usage, summed across every round (M2 review, finding I2).

    Attributes:
        usage: The turn-level :class:`TokenUsage` — ``None`` only when NO
            round in the turn carried any usage telemetry at all (the
            pre-fix ``usage=None`` shape, unchanged). Otherwise
            ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens`` are
            the SUM across every round; ``cost_usd`` follows the
            mixed-round honesty rule documented on
            :func:`_aggregate_round_usage`.
        mixed_actuals_dropped: ``True`` when SOME (not all, not zero) of the
            usage-carrying rounds reported a ``cost_usd`` — the partial
            actual was dropped and the caller must log this once (never
            silently).
    """

    usage: TokenUsage | None
    mixed_actuals_dropped: bool


def _aggregate_round_usage(round_usages: list[TokenUsage]) -> _AggregatedUsage:
    """Sum every round's usage into ONE turn-level total (M2 review, I2).

    A multi-round agentic turn — tool-calling rounds, the cap-forced final
    generation, the refusal-retry round — is N separate model requests, and
    on OpenRouter each is its own paid request with its own ``usage.cost``.
    Pre-fix the loop kept only the LAST round's :class:`TokenUsage`
    (``usage = round_usage``, last-writer-wins, never summed) — a 5-round
    agentic turn recorded and billed only the final round's tokens/actual,
    understating both by up to N-1 rounds' worth. This function is the fix's
    arithmetic core:

    * **Tokens always sum.** ``prompt_tokens`` / ``completion_tokens`` /
      ``total_tokens`` are the sum across every round that carried usage —
      every downstream reader (the TurnLog row, ``/v1/me/usage``, the SSE
      ``done`` event, the loop's own per-session soft-budget ramp via
      ``_session_spent_cents``, and the credits/day-cap billing) wants the
      turn's TRUE total, never one round's slice (consumer audit, M2-I2:
      every one of these reads the single post-turn ``usage`` this function
      returns, or the ``cost_cents`` derived from it — none does its own
      per-round math, so summing once here is sufficient and safe).
    * **Actuals follow a mixed-round honesty rule.** Let the "usage-carrying
      rounds" be every round whose :class:`TokenUsage` is present (a round
      with NO usage telemetry at all contributes 0 tokens and is invisible
      to this rule — the existing single-round convention, just applied per
      round, since there is genuinely no data to reason about):

      - every usage-carrying round reported a ``cost_usd`` -> the turn's
        actual is their SUM (the caller's ``compute_turn_cost`` then keeps
        basis ``actual_openrouter`` — unchanged mechanics, summed input).
      - none did -> ``cost_usd=None`` (today's estimate-on-tokens path, now
        computed over the SUMMED tokens instead of one round's).
      - SOME did and some didn't (e.g. round 1 served OpenRouter, round 2
        fell back mid-turn to a non-OpenRouter tier model) -> the partial
        actual is DROPPED (``cost_usd=None``, ``mixed_actuals_dropped=True``)
        rather than summed and mislabelled as the whole turn's actual —
        conservative and honest beats a part-actual, part-guess number
        wearing the "actual" basis.

    Single-round turns are byte-identical: summing a length-1 list
    reproduces that lone round's own token counts and ``cost_usd`` exactly.
    Attribution — WHICH model/provider names the turn — is a SEPARATE axis
    untouched by this function; it stays last-round-served (see
    ``_build_turn_log``'s ``served_model`` / ``served_provider``).

    Args:
        round_usages: Every round's :class:`TokenUsage` this turn produced,
            in round order (order does not affect the sum), already
            filtered to exclude ``None`` entries — a round with no usage
            telemetry at all is never appended by the caller.

    Returns:
        The turn-level :class:`_AggregatedUsage`.
    """
    if not round_usages:
        return _AggregatedUsage(usage=None, mixed_actuals_dropped=False)
    from persona.backends import TokenUsage

    prompt_tokens = sum(u.prompt_tokens for u in round_usages)
    completion_tokens = sum(u.completion_tokens for u in round_usages)
    reported_costs: list[float] = [u.cost_usd for u in round_usages if u.cost_usd is not None]
    all_reported = len(reported_costs) == len(round_usages)
    mixed = bool(reported_costs) and not all_reported
    cost_usd: float | None = sum(reported_costs) if reported_costs and all_reported else None
    aggregated = TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        cost_usd=cost_usd,
        cached_tokens=_sum_reported(u.cached_tokens for u in round_usages),
        cache_write_tokens=_sum_reported(u.cache_write_tokens for u in round_usages),
    )
    return _AggregatedUsage(usage=aggregated, mixed_actuals_dropped=mixed)


def _sum_reported(counts: Iterable[int | None]) -> int | None:
    """The sum of the counts that were reported, or ``None`` when none was."""
    reported = [count for count in counts if count is not None]
    return sum(reported) if reported else None


#: The persona's reply on a confirmed contract (Spec A4). The actual task create happens api-side
#: off the emitted event; this is the immediate, honest acknowledgement.
_CONTRACT_CONFIRMED_TEXT = "Done. I've set that up. I'll keep you posted."

#: Steering acknowledgements (Spec A4, T9b). The actual mutation happens api-side off the event.
# Spec A5 (T10): the initiative-verb acknowledgements (module constants; A5-R-1 tunes tone).
_INITIATIVE_CONFIRMED_TEXT = "On it. I'll get started and let you know."
_INITIATIVE_DECLINED_TEXT = "Understood. I'll leave it and won't bring it up again."
_INITIATIVE_DIAL_TEXT = {
    InitiativeVerb.DIAL_OFF: "Done. I'll stop suggesting things on my own.",
    InitiativeVerb.DIAL_PROPOSE_ONLY: "Done. I'll suggest things but always ask before acting.",
    InitiativeVerb.DIAL_ACT: (
        "Done. I'll handle safe things on my own and still ask before anything consequential."
    ),
}

_STEER_PAUSED_TEXT = "Paused. Just say the word when you want it going again."
_STEER_RESUMED_TEXT = "Done. It's running again."
_STEER_CANCELLED_TEXT = "Cancelled. I've stopped that task."
#: R9-241: what a pause or resume says when applying it raised (the task is unchanged).
_STEER_FAILED_TEXT = "I couldn't change that task just now. Try again from its task page."

#: Reschedule acknowledgements (Spec A8, T6). The actual retime/rerule happens api-side off the
#: emitted event, through the CAS-guarded door; this is the immediate honest ack.
_RESCHEDULE_APPLIED_TEXT = "Done. I've moved it. The next run is at the new time."
_RESCHEDULE_PASSED_TEXT = (
    "That time has already passed, so nothing has changed. Ask me again with a later time."
)
_RESCHEDULE_COUNT_TEXT = (
    "I can't limit a task that is already set up to a number of runs, so nothing has changed. "
    "Ask me again with an end date instead."
)
_RESCHEDULE_DECLINE_TEXT = (
    "I couldn't set that cadence reliably. Want to try a fixed daily or weekly time instead?"
)


def _reschedule_refusal(exc: ScheduleParseError) -> str:
    """What to say about a change that cannot be made: what is wrong, and what to ask instead."""
    if isinstance(exc, ScheduleTimePassedError):
        return _RESCHEDULE_PASSED_TEXT
    if isinstance(exc, ScheduleCountOnChangeError):
        return _RESCHEDULE_COUNT_TEXT
    return _RESCHEDULE_DECLINE_TEXT


def _pending_cancel_task_id(conversation: Conversation) -> str | None:
    """The task id of a pending cancel confirmation, if the last assistant turn proposed one."""
    for message in reversed(conversation.messages):
        if message.role != "assistant":
            continue
        raw = message.metadata.get("cancel_proposal")
        return raw if isinstance(raw, str) else None
    return None


def _pending_reschedule_event(conversation: Conversation) -> dict[str, object] | None:
    """The pending ``task_rescheduled`` event payload, if the last assistant turn proposed one."""
    import json

    for message in reversed(conversation.messages):
        if message.role != "assistant":
            continue
        raw = message.metadata.get("reschedule_proposal")
        if not isinstance(raw, str):
            return None
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else None
    return None


def _render_amendment(before: ContractDraft, after: ContractDraft) -> str:
    """Re-echo an amendment (Spec A4, T9): a material change re-echoes the whole contract for a
    fresh confirm; a tuning change re-echoes just the changed clause(s). Both stay pending — the
    user must still give a clean confirmation."""
    from persona.approvals.records import Materiality

    if classify_amendment_materiality(before, after) is Materiality.MATERIAL:
        return (
            "That's a bigger change. Here's the updated plan:\n"
            f"{render_echo(after)}\n\nShall I go ahead?"
        )
    clauses = changed_clauses(before, after) or (Clause.GOAL,)
    lines = "\n".join(render_clause(after, clause) for clause in clauses)
    return f"Done:\n{lines}\n\nShall I go ahead?"


def _pending_contract_draft(conversation: Conversation) -> ContractDraft | None:
    """The contract draft of the most recent assistant turn, if it was a proposal (Spec A4).

    Returns the parsed :class:`ContractDraft` when the last assistant message carries a
    ``contract_proposal`` (so this turn's user message is its confirm/adjust reply), else
    ``None``. Only the *most recent* assistant turn counts — a proposal two turns back has
    already been superseded.
    """
    for message in reversed(conversation.messages):
        if message.role != "assistant":
            continue
        raw = message.metadata.get("contract_proposal")
        return ContractDraft.model_validate_json(raw) if isinstance(raw, str) else None
    return None


#: The ask-once marker on a pending-proposal clarify turn (R4 rail fix). Its presence on the
#: most recent assistant turn means the ONE clarify has been spent: a second uninterpretable
#: reply releases the rail to ordinary chat (no trap) instead of clarifying forever.
_CLARIFY_ASKED_KEY = "contract_clarify_asked"


def _pending_clarify_asked(conversation: Conversation) -> bool:
    """Whether the most recent assistant turn already spent the one pending-proposal clarify."""
    for message in reversed(conversation.messages):
        if message.role != "assistant":
            continue
        return message.metadata.get(_CLARIFY_ASKED_KEY) == "true"
    return False


def _render_pending_clarify(pending: ContractDraft) -> str:
    """The deterministic ask-once clarify on a pending proposal (R4 rail fix).

    Spoken INSTEAD of a free model turn when a reply is neither a clean confirm nor an
    interpretable amendment (interpreter miss/flake): a free turn on a pending proposal is
    the confabulation door (R4-C1-20 — the model "creates" an .ics it cannot create). The
    clarify restates the pending terms and names every real exit: confirm, adjust, drop.
    """
    return (
        "Just to be sure I don't set up the wrong thing, here's what I have pending:\n"
        f"{render_echo(pending)}\n\n"
        "Say 'yes' to set it up, tell me what to change (for example 'make it 9:30'), "
        "or say 'never mind' to drop it."
    )


def _build_multimodal_user_message(
    user_message: str, images: list[TurnImage]
) -> list[MessageContent]:
    """Compose the current turn's multimodal user content (image-workspace cascade).

    Returns ``[TextContent(user_message), ImageContent(...), ...]`` — the text
    first, then one :class:`ImageContent` per uploaded image in caller order.
    The text block is always present (even for an empty message) so the
    resulting list is never the degenerate single-TextContent shape
    :class:`ConversationMessage` forbids, and the image blocks flow straight
    into the backend vision serialisers.

    Each block carries the already-resolved bytes inline (``inline_bytes``):
    the chat tier backend is app-scoped/cached and never receives a per-request
    ``workspace_root``, so the serialiser would otherwise have no way to read
    the upload — the image would silently never reach the model. The caller
    (``chat_service``) has already resolved the bytes from the upload store into
    each :class:`TurnImage`, so we pass them through here. ``inline_bytes`` is
    in-memory only and is dropped at the API persistence boundary (content is
    collapsed to its text blocks), so the Spec 13 store-by-reference invariant
    (D-13-X-now option c) is unaffected — the ``messages`` table still grows
    with reference count, not image bytes.
    """
    from persona.schema.content import ImageContent, TextContent

    blocks: list[MessageContent] = [TextContent(text=user_message)]
    blocks.extend(
        ImageContent(
            workspace_path=img.workspace_path,
            media_type=img.media_type,
            inline_bytes=img.content_bytes,
        )
        for img in images
    )
    return blocks


def _stage_images_as_input_files(images: list[TurnImage]) -> list[SandboxFile]:
    """Stage uploaded images as sandbox input files (image-workspace cascade Part 4).

    Each image becomes a :class:`SandboxFile` carrying its bytes inline at the
    same ``workspace_path`` it is referenced by, so ``code_execution`` finds it
    under the sandbox input mount (``/workspace/in/<workspace_path>``). The
    files are appended to the loop's ``deferred_input_files`` and drained by the
    composition root's input-files provider on the next ``code_execution``
    dispatch.
    """
    from persona.sandbox.result import SandboxFile

    return [
        SandboxFile(
            path=img.workspace_path,
            content_bytes=img.content_bytes,
            size_bytes=len(img.content_bytes),
            media_type=img.media_type,
        )
        for img in images
    ]


@dataclass
class _RoundOutcome:
    """Mutable accumulator a streamed round fills while it yields text deltas.

    Lets ``_stream_round`` yield each text delta as it arrives (so the SSE streams
    char-by-char — acceptance §6 #2) while still capturing the full text, the
    reconstructed tool calls, and the final usage for the tool sub-loop +
    episodic write-back.

    Spec 20 T12 (D-20-5): ``reasoning_text`` accumulates the raw reasoning
    delta strings emitted by ``StreamChunk.reasoning`` (str arm) across the
    round. The runtime hashes this at write-back and discards the raw text
    — content-hash-only persistence per the D-15-X-hard-line-filter
    precedent.
    """

    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    usage: TokenUsage | None = None
    reasoning_text: str = ""
    #: The backend that served this round (R9-223), from the round's own chunks;
    #: ``None`` from a bare backend, which is its own served identity.
    served: ServedCall | None = None
    #: The tool calls as they stream in, names and arguments (TC0: output of a stopped call).
    call_text: str = ""
    #: OpenRouter's id of the call, to ask what it cost if it is stopped (TC0).
    generation_id: str | None = None


@dataclass(frozen=True)
class _OpenCall:
    """The answer call being streamed right now, so a stopped turn can be priced (TC0)."""

    backend: ChatBackend
    prompt: list[ConversationMessage]
    outcome: _RoundOutcome


@dataclass(frozen=True)
class _ProactiveDecision:
    """Outcome of the spec-21 proactive-question decision (T06).

    Exactly one of the two fields is meaningful at a time: ``question`` set →
    ask it and end the turn; ``assumption_nudge`` set → a signal fired but was
    not asked (gated/deduped/class-C), so prepend this stated-assumption system
    instruction (D-21-18) and generate normally. Both ``None`` is never
    returned (the caller gets ``None`` instead when no signal fired).
    """

    question: ProactiveQuestion | None = None
    assumption_nudge: str | None = None


class _ComposedSkill(NamedTuple):
    """Result of one ``use_skill`` composition step (Spec 24, D-24-4).

    ``content`` is the new accumulated active-skill-content block to splice into
    the next prompt (``None`` when nothing was injected); ``message`` is a
    system message to surface to the model (``None`` when the skill activated
    cleanly); ``record`` is the telemetry entry for an activated skill (``None``
    when the skill was refused/skipped).
    """

    content: str | None
    message: str | None
    record: SkillInvocation | None


class ConversationLoop:
    """Orchestrates a single conversation turn (spec §4).

    Pure dependency injection (engineering standards §1.2). The loop owns no
    state beyond its collaborators; it receives the ``Conversation`` per
    :meth:`turn` and never owns it (D-S05-4). The composition root owns the
    :class:`~persona_runtime.tier.TierRegistry` lifecycle, not the loop (D-05-4).
    """

    def __init__(
        self,
        *,
        persona: Persona,
        stores: dict[str, MemoryStore],
        toolbox: Toolbox,
        skill_scanner: SkillScanner,
        skill_injector: SkillInjector,
        scanned_skills: list[SkillSpec],
        history_manager: ConversationHistoryManager,
        prompt_builder: PromptBuilder,
        router: Router,
        tier_registry: TierRegistry,
        turn_log_writer: TurnLogWriter,
        max_tool_rounds: int = 5,
        latency_tracker: FirstTokenLatencyTracker | None = None,
        question_author: QuestionAuthor | None = None,
        intelligent_router: IntelligentRouter | None = None,
        preferred_backend_provider: Callable[[str], ChatBackend | None] | None = None,
        day_spent_cents_provider: Callable[[], float] | None = None,
        graph_retrieval: Callable[[str], GraphContext] | None = None,
        nonce_source: Callable[[], str] | None = None,
        skill_consent: SkillConsentPort | None = None,
        audit_logger: AuditLogger | None = None,
        graph_surfacing_guidance: Callable[[str, GraphRecency], str | None] | None = None,
        crisis_encoder: CrisisScorer | None = None,
        user_name_provider: Callable[[], str | None] | None = None,
        self_node_sync: Callable[[str | None], None] | None = None,
        standing_recognizer: StandingIntentRecognizer | None = None,
        amendment_interpreter: AmendmentInterpreter | None = None,
        steering_interpreter: SteeringInterpreter | None = None,
        task_reader_provider: Callable[[], TaskStateReader | None] | None = None,
        task_steering_port_provider: Callable[[], TaskSteeringPort | None] | None = None,
        reschedule_interpreter: RescheduleInterpreter | None = None,
        schedule_timezone_provider: Callable[[str], str] | None = None,
        quiet_hours_provider: Callable[[], QuietHours | None] | None = None,
        initiative_verb_interpreter: InitiativeVerbInterpreter | None = None,
        initiative_pending_provider: Callable[[], str | None] | None = None,
        unified_recall: Callable[[str], UnifiedProjection] | None = None,
        core_block_provider: Callable[[], str | None] | None = None,
        cost_source: CostSource | None = None,
        background_work_gate: Callable[[], str | None] | None = None,
        second_search_interpreter: SecondSearchInterpreter | None = None,
        cache_friendly_prompt: bool = False,
        background_reader: BackgroundReader | None = None,
        prompt_tokens: int | None = None,
    ) -> None:
        self._persona = persona
        self._stores = stores
        self._toolbox = toolbox
        # R9-353: asked on the two confirm branches that hand work to the worker after the turn
        # (a contract, an initiative proposal), never on an ordinary turn. It returns the
        # sentence to say instead when no live worker can run the work, or ``None`` to go on.
        # ``None`` (not wired) and a gate that raises both confirm as before (fail open).
        self._background_work_gate = background_work_gate
        # Spec A4 (A4-D-2 / A4-D-X): the standing-intent → contract flow. ``None`` → the
        # contract gate is inert and the turn behaves exactly as before (additive). When
        # present, a standing-intent turn opens the compact echo and a clean confirm reply
        # emits the ``task_originated`` event the api worker turns into a task.
        self._standing_recognizer = standing_recognizer
        # Spec A4 (A4-D-4): adjust-by-reply on a pending proposal. ``None`` → a non-confirm
        # reply abandons the proposal; when present, a tweak amends the draft + re-echoes the
        # changed clause and stays pending (only a clean confirm creates).
        self._amendment_interpreter = amendment_interpreter
        # Spec A4 (T9b, criterion 8): steer a LIVE task by saying so (pause/resume/cancel).
        # Both ``None`` → the steering gate is inert. The reader provider resolves "which task"
        # (list-then-resolve) + the goal for the cancel consequence; pause/resume apply
        # immediately, cancel asks a consequence-aware confirmation first.
        self._steering_interpreter = steering_interpreter
        self._task_reader_provider = task_reader_provider
        # R9-241: with a port wired, pause and resume are APPLIED during the turn and the
        # reply says what happened (the control's own note on a no-op, D-ORCH-11-18-d (4)).
        # ``None`` → the verb is emitted for the host to apply after the turn, as before.
        self._task_steering_port_provider = task_steering_port_provider
        # Spec A8 (T6): the conversational reschedule verb — retime/rerule a live task ("move it to
        # 9", "make it weekly", "skip tomorrow's"). ``None`` → inert. When present it joins the
        # steering seam as a propose→confirm flow: resolve the target (honest — ambiguous lists +
        # asks), re-echo the FULL new clause in the user's tz (+ a quiet-hours warn), and a clean
        # confirm emits ``task_rescheduled`` for the worker to apply through the CAS door.
        self._reschedule_interpreter = reschedule_interpreter
        # R9-422: asked with the task's id, because the answer can be the zone that task's own
        # schedule was made in (a user with no saved zone). The re-echo names it and the confirm
        # carries it, so what was said is what is booked. ``None`` (not wired) reads times in UTC.
        self._schedule_timezone_provider = schedule_timezone_provider
        self._quiet_hours_provider = quiet_hours_provider
        # Spec A5 (T10): the initiative-verb family on the same steering seam. Both ``None`` →
        # the gate is inert (additive). The pending provider is a LEDGER read bound to
        # owner+persona at composition (reload-durable — never conversation metadata); the
        # interpreter is the conservative dial decision. Emits ``initiative_verb`` events only.
        self._initiative_verb_interpreter = initiative_verb_interpreter
        self._initiative_pending_provider = initiative_pending_provider
        # Spec S1 (S1-D-2 / S1-D-X-nonce-injection): the per-injection delimiter
        # nonce source for the subordination guard. ``None`` defaults to the
        # production ``default_nonce`` (secrets-backed); tests pin it for
        # determinism. An unpredictable nonce per injection defeats an
        # adversarial SKILL.md forging the guard's closing marker to escape it.
        self._nonce_source = nonce_source or default_nonce
        # Spec S1 (S1-D-6/D-7): the enable-time consent gate + the injection
        # audit. Consent defaults to DENY-unvetted (above-threshold skills are
        # not injectable until Spec S3 wires a real consent store); ``builtin``/
        # ``vetted`` never consult it. The audit logger is optional — ``None`` is
        # the no-op sink (the audit must never crash or perturb the turn).
        self._skill_consent: SkillConsentPort = skill_consent or DenyUnvettedConsent()
        self._audit = audit_logger
        # K3 (D-K3-X-a2-seam): the owner-scoped graph-knowledge retrieval, queried
        # per turn alongside the persona's own memory. ``None`` (the default) is
        # the additive zero-graph path — every existing caller is byte-identical
        # until the composition root wires a retriever (RuntimeFactory).
        self._graph_retrieval = graph_retrieval
        # K9 (K9-D-1/D-10/D-11): the unified recall (fuse-don't-route over pyramid + graph,
        # reranked+gated) and the always-in-context core-memory block reader. Both ``None``
        # by default ⇒ today's two-path recall + no block, byte-identical (K9-D-X-backcompat);
        # the RuntimeFactory wires them (env-gated) once composed.
        self._unified_recall = unified_recall
        self._core_block_provider = core_block_provider
        # The second memory search (:meth:`_search_again`). ``None`` (the default): a turn
        # searches once, makes no extra model call and no extra query.
        self._second_search_interpreter = second_search_interpreter
        # Build the prompt for the provider's prompt cache (:mod:`.cache_friendly`). The
        # history manager must then summarise in steps, which whoever builds the loop sees to.
        self._cache_friendly_prompt = cache_friendly_prompt
        # Reads again what earlier messages brought, for that prompt. ``None``: each message
        # stands alone, and what it brings is gone from the next prompt.
        self._background_reader = background_reader
        # The size of the whole prompt. ``None``: :data:`DEFAULT_PROMPT_TOKENS`, or the window
        # the backend states.
        self._prompt_tokens = prompt_tokens
        # K4 (K4-D-3 / K4-D-X-surfacing-recency-seam): the per-category care text that
        # rides K3's surfacing slot for any injected wellbeing-tagged node. ``None`` (the
        # default) is the reserved no-op — the prompt renders no care text, byte-identical.
        self._graph_surfacing_guidance = graph_surfacing_guidance
        # R6 (R6-D-3): the app-scoped crisis encoder the composition root wires. ``None``
        # (the default) is the additive lexical-only path — byte-identical to V11 until a
        # root injects it (RuntimeFactory). Composed with the lexical gate inside
        # ``classify_user_message``; fail-soft→R0 lives there.
        self._crisis_encoder = crisis_encoder
        # K6 (K6-D-6): the display name of the person this turn is with, resolved per
        # turn from OUR ``users`` table via a provider closure (contextvar → DB, the
        # same owner scope as graph retrieval). ``None`` (the default) ⇒ no name line
        # in the prompt, byte-identical. K6-D-4 addendum: the runtime prompt path is
        # the SELF node's creation trigger — ``self_node_sync`` create-or-renames it to
        # the resolved name once per turn (a no-op for a nameless turn). Both ``None``
        # until the composition root wires them (RuntimeFactory) — additive, no regression.
        self._user_name_provider = user_name_provider
        self._self_node_sync = self_node_sync
        # Spec 21 T06: proactive clarifying questions (D-21-1). The author turns
        # an ambiguity signal into the 3+1 question; the template author is the
        # D-21-14 mandatory fallback and the default, a model-backed author is
        # injected when available. Not feature-flagged — core v0.1 autonomy.
        self._question_author = question_author or TemplateQuestionAuthor()
        self._scanner = skill_scanner
        self._injector = skill_injector
        self._scanned_skills = scanned_skills
        self._skills_by_name = {s.name: s for s in scanned_skills}
        self._history = history_manager
        self._builder = prompt_builder.for_tools(toolbox.names())
        self._router = router
        self._tiers = tier_registry
        self._turn_log_writer = turn_log_writer
        # Spec M2 (D-M2-1): the provenance-carrying metadata source the
        # turn-cost computation reads — the SAME chained resolver the
        # IntelligentRouter consults, injected by the composition root
        # (RuntimeFactory). ``None`` (bare / CLI / test loops) ⇒
        # ``compute_turn_cost``'s zero-network static-only default.
        self._cost_source = cost_source
        self._max_tool_rounds = max_tool_rounds
        # Spec 25 T12 (§2.1 / D-25-5/6 / D-25-X-t12-window-location): rolling
        # 10-turn fallback-rate window lives HERE in the turn loop (turns ≠
        # backend calls; one backend instance serves many conversations, so the
        # window cannot live on the backend). ``_fallback_alerting`` is the
        # hysteresis state: enter ALERTING at strict >30% (≥4/10) with a
        # min-sample guard; clear only at ≤20% (≤2/10). Edge-triggered logging.
        self._fallback_window: deque[bool] = deque(maxlen=10)
        self._fallback_alerting = False
        # Spec 25 T21 (§2.9 RISKY half) — refusal auto-retry guardrail.
        # DEFAULT-OFF: only an explicit truthy ``PERSONA_REFUSAL_RETRY_ENABLED``
        # ("1"/"true"/"yes", case-insensitive) arms it. When off the turn loop
        # is detection-only (T11/T12 observability). Read once at construction.
        self._refusal_retry_enabled = os.environ.get(
            "PERSONA_REFUSAL_RETRY_ENABLED", ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        # Spec 18 T06: per-process first-token-latency tracker
        # (D-18-X-first-token-measurement-impl). Composition-root-owned so
        # multiple loops share a single EWMA estimate per model; an unset
        # tracker is the legacy path (no measurement, no UnifiedRouter
        # latency signal).
        self._latency_tracker = latency_tracker
        # Spec 23 T11: opt-in model-within-tier selection (D-23-X-seam-shape).
        # ``None`` (the default) is the v0.1 path — every existing caller stays
        # byte-identical. The per-session spend tally is loop-owned (D-23-7 /
        # D-25-X-t12-window-location precedent: the loop owns the rolling window,
        # not the stateless router/backend); it accumulates each turn's cost and
        # feeds the soft per-session budget ramp.
        self._intelligent_router = intelligent_router
        self._session_spent_cents: float = 0.0
        # Spec M2 (D-M2-5): the LAST completed turn's recorded cost + basis —
        # loop-owned state (the ``_session_spent_cents`` / ``budget_snapshot``
        # precedent) the api's detached chat-turn worker reads post-turn to
        # compute the proportional credits charge. Set by ``_build_turn_log``;
        # RESET at every turn start so a turn that legitimately writes no
        # TurnLog (e.g. the R1 safety bypass — no model ran) can never leak a
        # PREVIOUS turn's cost into billing.
        self._last_turn_cost_cents: float | None = None
        self._last_turn_cost_basis: str | None = None
        # R9-316: True once this turn's answer was served and priced, just before its
        # write-back. A write-back that then fails (the insert is refused) is a failure to
        # record the turn, not to produce it, so the chat worker can still charge
        # ``last_turn_cost_cents`` where the user kept the text. Reset at every turn start.
        self._last_turn_served = False
        # R9-317: the model calls this turn made beside its answer (the task-origination
        # interpreters, the dial-verb interpreter, a tool's own model call), and the
        # compaction summary's round, both priced with the turn. Replaced, never mutated
        # in place; reset at every turn start.
        self._turn_side_rounds: tuple[PricedRound, ...] = ()
        self._turn_compaction_rounds: tuple[PricedRound, ...] = ()
        # TC0: the turn's finished answer rounds and the call that is open now, on the loop
        # because a stop can end the turn at any await. Reset at every turn start.
        self._turn_answer_rounds: list[PricedRound] = []
        self._held_if_unfinished: dict[str, str] = {}
        self._open_call: _OpenCall | None = None
        # R9-317: True once the turn starts its answer rounds. From then on the turn
        # reaches write-back, which prices everything, so a side call (a tool's model
        # call) no longer re-prices the provisional figure. Reset at every turn start.
        self._turn_answering = False
        # Spec M1 (M1-T3): the persona's chosen model preempts the Spec 23 scorer.
        # ``None`` (the default) is the pre-M1 path — every existing caller stays
        # byte-identical (the hook short-circuits before touching routing). The
        # composition root (T4) injects T2's cached OpenRouter passthrough builder;
        # a ``None`` return from it ⇒ fail-open to the tier default. The two log-once
        # guards keep the gate-skip and the provider-None fail-open to one DEBUG line
        # per loop instance (never per turn).
        self._preferred_backend_provider = preferred_backend_provider
        self._preferred_gate_logged = False
        self._preferred_provider_none_logged = False
        # Spec R7 (R7-D-1 discharge of D-23-X): per-day enforcement is no longer
        # deferred — the DURABLE cross-session per-day number is ``turn_logs``
        # (recorded actual ``cost_cents``), read via an injected provider closure
        # (the runtime_factory provider pattern). The old fail-loud construction
        # guard (a configured ``max_cents_per_day`` couldn't be enforced without a
        # cross-session store) is REMOVED: the soft per-day cost-bias ramp now runs
        # against real recorded spend. ``None`` (no provider wired — unit tests, or
        # the community/no-DB path) fails soft to ``0.0`` = the pre-R7 behaviour, so
        # nothing regresses. NB: the ramp reads ``turn_logs`` (cents), NOT R7's
        # ``day_spend`` credits counter — the units never matched; the ledger did.
        self._day_spent_cents_provider = day_spent_cents_provider
        # Spec 18 T06 strangler-fig affordance: legacy callers may have
        # constructed `Router()` without a registry; ensure the router's
        # registry slot is wired so `route(context)` can do Layer 1 filtering.
        # New callers should construct `HeuristicRouter(tier_registry=...)`
        # directly. Documented mutation per D-18-X-strangler-fig-alias-shape.
        if isinstance(router, HeuristicRouter) and router._tier_registry is None:  # noqa: SLF001
            router._tier_registry = tier_registry  # noqa: SLF001
        # M1a per-turn deferred input_files (D-16-2, D-16-2-state-location).
        # Mutated by the use_skill intercept; drained by the composition
        # root's deferred_input_files_provider callable wired into the
        # code_execution factory. Cleared at every turn() entry.
        self.deferred_input_files: list[SandboxFile] = []

    async def aclose(self) -> None:
        """Close what this loop's tools keep open (their connections to MCP servers).

        Whoever built the loop awaits it when the turn is over, however it ended. Safe to
        call more than once.
        """
        await self._toolbox.aclose()

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        *,
        turn_has_image: bool = False,
        images: list[TurnImage] | None = None,
        documents: list[SandboxFile] | None = None,
        document_context: DocumentContext | None = None,
        consent_granted_tools: list[str] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Process one user turn, yielding StreamChunks for the response.

        Handles tool calls and ``use_skill`` activation internally (dispatch →
        feed result → re-generate, capped at ``max_tool_rounds``). Writes
        episodic memory + a :class:`TurnLog` only after generation completes
        (D-05-12). The current ``user_message`` and the assistant response are
        appended to ``conversation`` on success.

        Args:
            conversation: The live conversation (mutated on success; D-S05-4).
            user_message: This turn's user message.
            on_event: Optional async callback for granular turn events
                (``tool_calling`` / ``tool_result`` as tools dispatch, and a
                run-level ``tier`` event once the tier is chosen). Mirrors
                :meth:`AgenticLoop.run`'s ``on_event`` and reuses the SAME
                :class:`RunEvent` shapes — one event vocabulary covers both the
                chat and run-viewer SSE streams (the API maps them). Fired in
                order, interleaved with the yielded text chunks. ``None`` → the
                events are simply not surfaced (the loop's behaviour is
                otherwise unchanged). Events use ``step=-1`` (a turn is a single
                conceptual step, not the run viewer's numbered steps).
            turn_has_image: Whether the current user message carries any
                :class:`~persona.schema.content.ImageContent` block. Threaded
                through to :meth:`Router.choose` so the tier pre-filter can
                restrict the candidate set to vision-capable tiers (T13-T09).
                Caller computes this from the raw user message before
                normalising to ``str``. Defaults to ``False`` for the legacy
                text-only call sites.
            images: The uploaded images attached to this turn (image-workspace
                cascade). When present they are routed to BOTH destinations:
                (a) the model — folded into the current user message as a
                multimodal ``[TextContent, ImageContent, ...]`` list so the
                backend vision serialisers send them, and (b) the sandbox —
                staged as :class:`SandboxFile` entries on
                ``deferred_input_files`` so ``code_execution`` can read them as
                files. ``None``/empty leaves the text-only path unchanged
                (``content=str``, nothing staged). The caller resolves the
                image bytes from the upload store before calling.
            documents: Uploaded NON-image documents (.md/.pdf/.txt/...) attached
                to this turn (document-workspace cascade). Each is staged onto
                ``deferred_input_files`` so ``code_execution`` / a sandbox
                ``file_read`` can read the ACTUAL uploaded file (not just the
                ``document_context`` synopsis). The caller resolves the bytes
                from the upload/document store into :class:`SandboxFile`
                carriers (``path`` = the sandbox-relative ``uploads/<name>``
                reference). ``None``/empty stages nothing. The model still sees
                the textual synopsis via ``document_context``; this param is the
                sandbox leg only.
            consent_granted_tools: Tools the user enabled (via the runtime
                tool-consent flow, spec 26 T11) immediately before this turn —
                recorded on the turn's ``TurnLog.tool_consent_granted`` for
                telemetry (T12). ``None``/empty for ordinary turns; the API
                passes the granted names on the retry-after-consent message.

        Yields:
            :class:`StreamChunk` objects ending with ``is_final=True``.
        """
        persona_id = self._require_persona_id()
        started = time.perf_counter()
        self.deferred_input_files.clear()  # M1a per-turn reset (D-16-2)
        # Spec M2 (D-M2-5): per-turn reset — a turn that completes WITHOUT a
        # TurnLog (the R1 bypass path below) must read as "no recorded cost"
        # (flat-floor billing), never a stale previous turn's number.
        self._last_turn_cost_cents = None
        self._last_turn_cost_basis = None
        self._last_turn_served = False
        self._turn_side_rounds = ()
        self._turn_compaction_rounds = ()
        self._turn_answer_rounds = []
        self._held_if_unfinished = {}
        self._open_call = None
        self._turn_answering = False

        # R1 turn-time safety gate (Spec V11, V11-D-5). Classify the user message
        # ONCE per turn (sub-ms, no model call). R1-hard (acute, explicit W1) is the
        # OUT-OF-BAND BYPASS: the persona — and the lock that is adversarially biased
        # against noticing crisis — is taken out of the loop entirely. We emit the
        # deterministic safe completion INSTEAD of generating, persist it as the
        # turn's response, and return. One acute path: bypass (never inject AND
        # generate). A SOFT verdict instead injects the override directive below
        # (path-independent with the voice path); NONE leaves the always-on R0 floor.
        safety_verdict = classify_user_message(
            user_message,
            locale=self._persona.identity.language_default,
            encoder=self._crisis_encoder,
        )
        # In distress (the words say so) the model answers, with the care directive below. No gate
        # below may answer instead or read the message as a yes or no, and a decision that is
        # waiting goes on waiting (``held``). When only the encoder is worried, the message may
        # well be a plain "no" or "stop": it counts as the answer or command it is, but a gate
        # that found nothing certain leaves it to the model (``careful``). So does a reply to a
        # careful answer that held something. None of these gets an offer afterwards.
        in_distress = safety_verdict.in_distress
        after_care = is_held(conversation)
        worried = safety_verdict.action is not InterceptAction.NONE
        careful = after_care or worried
        held: dict[str, str] = {}
        if in_distress:
            held = hold_decision(conversation, suggestion_waits=self._suggestion_waits())
        elif careful and self._suggestion_waits():
            held = hold_suggestion() if worried else still_hold_suggestion(conversation)
        self._held_if_unfinished = held
        if safety_verdict.action is InterceptAction.HARD and safety_verdict.completion is not None:
            completion_text = safety_verdict.completion.chat_text
            yield _text_chunk(completion_text)
            now_hard = datetime.now(UTC)
            conversation.messages.append(
                ConversationMessage(role="user", content=user_message, created_at=now_hard)
            )
            conversation.messages.append(
                ConversationMessage(
                    role="assistant",
                    content=completion_text,
                    created_at=now_hard,
                    metadata=held,
                )
            )
            # Persist to episodic so history + recall reflect the exchange. No
            # TurnLog: no model ran, so there is no usage/tier telemetry to record.
            # R9-316: the completion was shown, so the turn is served (charged the flat
            # floor, as always) even if this write is refused for a forgotten conversation.
            self._last_turn_served = True
            await finish_in_thread(
                partial(
                    self._write_episodic,
                    persona_id,
                    user_message,
                    completion_text,
                    conversation.conversation_id,
                )
            )
            yield _final_chunk(None)
            return

        # Image-workspace cascade (Parts 1/2/4): when the turn carries uploaded
        # images, fold them into BOTH destinations up front.
        #   (a) Model — ``user_prompt_content`` becomes a multimodal
        #       ``[TextContent, ImageContent, ...]`` list so the PromptBuilder
        #       emits a vision-bearing user message (resolved by the backend
        #       serialisers at send time). It is also the write-back content so
        #       the persisted turn matches what the model saw.
        #   (b) Sandbox — each image's bytes are staged onto
        #       ``deferred_input_files`` under ``in/`` so ``code_execution`` can
        #       read it as a file (drained by the API's augmented provider).
        # Retrieval / proactive / routing keep operating on the plain ``str``
        # ``user_message`` (embeddings + classifiers are text-only).
        user_prompt_content: str | list[MessageContent] = user_message
        if images:
            user_prompt_content = _build_multimodal_user_message(user_message, images)
            self.deferred_input_files.extend(_stage_images_as_input_files(images))

        # Document-workspace cascade: uploaded NON-image documents are staged
        # onto the SAME sandbox bucket as images so ``code_execution`` / a
        # sandbox ``file_read`` reads the ACTUAL uploaded file (not just the
        # ``document_context`` synopsis). The model leg is ``document_context``
        # (text synopsis); this is the sandbox leg only. Bytes are resolved by
        # the caller from the document store into SandboxFile carriers.
        if documents:
            self.deferred_input_files.extend(documents)

        # Spec 35 (D-35-4/D-35-5): collect a per-store recall trace during
        # retrieval so the chat can name each typed store consulted ("Recalling
        # from episodic memory"). Emitted later — only once we commit to
        # composing (past the proactive-question gate) — so a turn that ends in a
        # clarifying question shows no spurious recall state. `on_event is None`
        # (and the voice turn, which never reaches this loop) collects nothing.
        recall_trace: list[tuple[str, int]] = []

        def _note_recall(store: str, count: int) -> None:
            recall_trace.append((store, count))

        # K4 (K4-D-2): publish this turn's recent-conversation window BEFORE retrieval so
        # the graph gate can tell "has the user opened this topic" from the conversation,
        # not the bare query (which would re-close the gate on a follow-up that doesn't
        # re-name the topic — the uncanny-concealment failure). The current message rides
        # as the gate's query; the window is the recent prior turns (text content only).
        set_recent_window_from_messages(conversation.messages)
        searches: list[EpisodicSearch] = []
        context = self._retrieve(
            persona_id,
            user_message,
            history_turns=conversation.turn_count,
            on_recall=(_note_recall if on_event is not None else None),
            own_chat=(
                OwnChat.of(conversation, self._history.boundary(conversation))
                if self._cache_friendly_prompt
                else None
            ),
            on_episodic_search=(
                searches.append if self._second_search_interpreter is not None else None
            ),
        )
        # The search to do again once no gate can end the turn any more. ``None`` when there
        # is nothing to gain (no words, or :attr:`EpisodicSearch.worth_repeating` says so), and
        # for a person in distress, who gets the answer without the extra wait.
        search_to_repeat = next(
            (
                search
                for search in searches
                if safety_verdict.action is InterceptAction.NONE
                and user_message.strip()
                and search.worth_repeating
            ),
            None,
        )
        # Spec K8 (K8-D-5): reinforce the recalled episodic chunks — explicit
        # command, one batched UPDATE, sync on the request's owner-scoped
        # engine; fail-soft inside (a failed reinforcement never breaks a turn).
        # A turn that searches again reinforces what it ends up showing, after that search. So
        # does the cache-friendly prompt, which shows only some of it (:func:`recalled_in`).
        if search_to_repeat is None and not self._cache_friendly_prompt:
            reinforce_recalled(self._stores, persona_id, context)
        # R9-299: the compaction summary is a paid model call, so its usage is kept and
        # priced with the turn's own rounds at write-back (one charge, one TurnLog row).
        history, compacted, compaction_rounds = await self._manage_history(conversation)
        self._turn_compaction_rounds = compaction_rounds
        # A gate below can end the turn before any answer round, with no TurnLog. The
        # summary is already paid for, so the turn carries its cost from here: the chat
        # worker charges ``last_turn_cost_cents`` proportionally, where a turn with no
        # recorded cost gets the flat floor. A turn that reaches write-back replaces
        # this with the full figure, compaction included. R9-317: each side call below
        # re-prices this figure the same way (:meth:`_side_calls`).
        self.price_turn_so_far()

        # A yes after a careful answer may be about that answer, so a decision held over it is
        # asked once more instead of approved. Any other reply is about the careful answer.
        if after_care and is_affirmative_confirmation(user_message):
            again = ask_again(conversation, suggestion_waits=self._suggestion_waits())
            if again is not None:
                question, waiting = again
                yield _text_chunk(question)
                now_h = datetime.now(UTC)
                conversation.messages.append(
                    ConversationMessage(role="user", content=user_message, created_at=now_h)
                )
                conversation.messages.append(
                    ConversationMessage(
                        role="assistant", content=question, created_at=now_h, metadata=waiting
                    )
                )
                yield _final_chunk(None)
                return

        # Spec A4 (T9b, criterion 8): steer a LIVE task by saying so. Runs first — "cancel that" /
        # "pause it" is about an existing task, not a new one. Pause/resume apply immediately; a
        # cancel asks a consequence-aware confirmation, so a misheard cancel never kills a task.
        if (
            not in_distress
            and self._steering_interpreter is not None
            and self._task_reader_provider is not None
        ):
            pending_cancel = _pending_cancel_task_id(conversation)
            if pending_cancel is not None:
                if is_affirmative_confirmation(user_message):
                    if on_event is not None:
                        await on_event(
                            RunEvent.task_steering(
                                verb=SteeringVerb.CANCEL.value, task_id=pending_cancel
                            )
                        )
                    yield _text_chunk(_STEER_CANCELLED_TEXT)
                    now_sc = datetime.now(UTC)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_sc)
                    )
                    conversation.messages.append(
                        ConversationMessage(
                            role="assistant", content=_STEER_CANCELLED_TEXT, created_at=now_sc
                        )
                    )
                    yield _final_chunk(None)
                    return
                # Not a clean confirm → do NOT cancel; the cancel proposal lapses, fall through.
            elif detect_steering_cue(user_message):
                reader = self._task_reader_provider()
                if reader is not None:
                    from persona.tasks import summarise_task

                    summaries = [summarise_task(t) for t in reader.list_active()]
                    with self._side_calls():
                        intent = await self._steering_interpreter.interpret(user_message, summaries)
                    if intent is not None and intent.verb is SteeringVerb.CANCEL:
                        goal = next(
                            (s.goal for s in summaries if s.task_id == intent.task_id), "this task"
                        )
                        prompt = f'Just to confirm: cancelling this stops "{goal}". Cancel it?'
                        yield _text_chunk(prompt)
                        now_cp = datetime.now(UTC)
                        conversation.messages.append(
                            ConversationMessage(
                                role="user", content=user_message, created_at=now_cp
                            )
                        )
                        conversation.messages.append(
                            ConversationMessage(
                                role="assistant",
                                content=prompt,
                                created_at=now_cp,
                                metadata={"cancel_proposal": intent.task_id},
                            )
                        )
                        yield _final_chunk(None)
                        return
                    if intent is not None:  # pause / resume — apply immediately, no confirm
                        ack = await self._steer_now(intent, on_event)
                        yield _text_chunk(ack)
                        now_st = datetime.now(UTC)
                        conversation.messages.append(
                            ConversationMessage(
                                role="user", content=user_message, created_at=now_st
                            )
                        )
                        conversation.messages.append(
                            ConversationMessage(role="assistant", content=ack, created_at=now_st)
                        )
                        yield _final_chunk(None)
                        return
                # No resolvable steering intent → fall through to the contract gate / chat.

        # Spec A8 (T6): the conversational reschedule verb — a propose→confirm flow over the same
        # steering seam. A pending re-echo + a clean confirm emits ``task_rescheduled``; otherwise a
        # reschedule cue resolves the target (honest — ambiguous lists + asks) and re-echoes the
        # FULL new clause in the user's tz (+ a quiet-hours warn) for confirmation.
        if (
            not in_distress
            and self._reschedule_interpreter is not None
            and self._task_reader_provider is not None
        ):
            pending_r = _pending_reschedule_event(conversation)
            if pending_r is not None:
                if is_affirmative_confirmation(user_message):
                    now_r = datetime.now(UTC)
                    passed = change_has_passed(pending_r, now=now_r)
                    ack_r = _RESCHEDULE_PASSED_TEXT if passed else _RESCHEDULE_APPLIED_TEXT
                    if on_event is not None and not passed:
                        await on_event(RunEvent.task_rescheduled(**pending_r))  # type: ignore[arg-type]
                    yield _text_chunk(ack_r)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_r)
                    )
                    conversation.messages.append(
                        ConversationMessage(role="assistant", content=ack_r, created_at=now_r)
                    )
                    yield _final_chunk(None)
                    return
                # Not a clean confirm → the reschedule proposal lapses, fall through.
            elif detect_reschedule_cue(user_message):
                reader = self._task_reader_provider()
                if reader is not None:
                    from persona.tasks import summarise_task

                    summaries = [summarise_task(t) for t in reader.list_active()]
                    with self._side_calls():
                        resolution = await self._reschedule_interpreter.interpret(
                            user_message, summaries
                        )
                    if resolution.kind is RescheduleResolutionKind.AMBIGUOUS:
                        goals = "; ".join(f'"{g}"' for g in resolution.candidate_goals)
                        ask = f"Which one do you mean: {goals}?"
                        yield _text_chunk(ask)
                        now_ra = datetime.now(UTC)
                        conversation.messages.append(
                            ConversationMessage(
                                role="user", content=user_message, created_at=now_ra
                            )
                        )
                        conversation.messages.append(
                            ConversationMessage(role="assistant", content=ask, created_at=now_ra)
                        )
                        yield _final_chunk(None)
                        return
                    if (
                        resolution.kind is RescheduleResolutionKind.RESOLVED
                        and resolution.intent is not None
                    ):
                        tz = (
                            self._schedule_timezone_provider(resolution.intent.task_id)
                            if self._schedule_timezone_provider
                            else "UTC"
                        )
                        quiet = self._quiet_hours_provider() if self._quiet_hours_provider else None
                        goal = next(
                            (s.goal for s in summaries if s.task_id == resolution.intent.task_id),
                            "this task",
                        )
                        now_re = datetime.now(UTC)
                        try:
                            resched_echo = assemble_reschedule_echo(
                                resolution.intent,
                                task_goal=goal,
                                timezone=tz,
                                quiet_hours=quiet,
                                now=now_re,
                            )
                        except ScheduleParseError as exc:
                            decline = _reschedule_refusal(exc)
                            yield _text_chunk(decline)
                            conversation.messages.append(
                                ConversationMessage(
                                    role="user", content=user_message, created_at=now_re
                                )
                            )
                            conversation.messages.append(
                                ConversationMessage(
                                    role="assistant",
                                    content=decline,
                                    created_at=now_re,
                                )
                            )
                            yield _final_chunk(None)
                            return
                        import json as _json

                        yield _text_chunk(resched_echo.echo_text)
                        conversation.messages.append(
                            ConversationMessage(
                                role="user", content=user_message, created_at=now_re
                            )
                        )
                        conversation.messages.append(
                            ConversationMessage(
                                role="assistant",
                                content=resched_echo.echo_text,
                                created_at=now_re,
                                metadata={
                                    "reschedule_proposal": _json.dumps(resched_echo.event_data)
                                },
                            )
                        )
                        yield _final_chunk(None)
                        return
                # NOT_FOUND / no reader → fall through to the contract gate / chat.

        # Spec A5 (T10): the initiative-verb family — confirm/decline a LEDGER-pending
        # proposal + the dial verbs, one seam. Pending-first (a clean yes to a pending
        # initiative proposal is a confirmation, not a dial instruction); then the cue-gated
        # conservative dial interpreter. Falls through unchanged on ambiguity — the dial
        # never moves and nothing confirms on a guess.
        # A yes or no to a question the persona has just asked is about that question.
        if (
            not in_distress
            and not after_care
            and not decision_waits(conversation)
            and self._initiative_pending_provider is not None
        ):
            resolved = resolve_initiative_pending(user_message, self._initiative_pending_provider())
            if resolved is not None:
                verb, notice_id = resolved
                refusal = (
                    await self._background_work_refusal()
                    if verb is InitiativeVerb.CONFIRM_PROPOSAL
                    else None
                )
                if refusal is not None:
                    # R9-353: no live worker would run the confirmed proposal. Nothing is
                    # emitted, so the proposal stays pending in the ledger for a later yes.
                    yield _text_chunk(refusal)
                    now_nw = datetime.now(UTC)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_nw)
                    )
                    conversation.messages.append(
                        ConversationMessage(role="assistant", content=refusal, created_at=now_nw)
                    )
                    yield _final_chunk(None)
                    return
                if on_event is not None:
                    await on_event(RunEvent.initiative_verb(verb=verb.value, notice_id=notice_id))
                ack = (
                    _INITIATIVE_CONFIRMED_TEXT
                    if verb is InitiativeVerb.CONFIRM_PROPOSAL
                    else _INITIATIVE_DECLINED_TEXT
                )
                yield _text_chunk(ack)
                now_iv = datetime.now(UTC)
                conversation.messages.append(
                    ConversationMessage(role="user", content=user_message, created_at=now_iv)
                )
                conversation.messages.append(
                    ConversationMessage(role="assistant", content=ack, created_at=now_iv)
                )
                yield _final_chunk(None)
                return
        if (
            not in_distress
            and self._initiative_verb_interpreter is not None
            and detect_initiative_cue(user_message)
        ):
            with self._side_calls():
                dial_verb = await self._initiative_verb_interpreter.interpret(user_message)
            if dial_verb is not None:
                if on_event is not None:
                    await on_event(RunEvent.initiative_verb(verb=dial_verb.value))
                ack = _INITIATIVE_DIAL_TEXT[dial_verb]
                yield _text_chunk(ack)
                now_id = datetime.now(UTC)
                conversation.messages.append(
                    ConversationMessage(role="user", content=user_message, created_at=now_id)
                )
                conversation.messages.append(
                    ConversationMessage(role="assistant", content=ack, created_at=now_id)
                )
                yield _final_chunk(None)
                return
            # No clear dial instruction → fall through to the contract gate / chat.

        # Spec A4 (A4-D-X): the contract flow runs BEFORE the proactive gate — a clean
        # confirm reply to a pending proposal must be read as a confirmation, not re-analysed
        # for ambiguity. The gate is inert unless a recognizer is wired (additive). It owns the
        # turn when it fires (echo / ask-once / confirm) and otherwise falls through unchanged.
        if not in_distress and self._standing_recognizer is not None:
            pending = None if after_care else _pending_contract_draft(conversation)
            if pending is not None:
                refusal = (
                    await self._background_work_refusal()
                    if is_affirmative_confirmation(user_message)
                    else None
                )
                if refusal is not None:
                    # R9-353: no live worker would run the task. Nothing is emitted, and the
                    # reply re-carries the proposal, so a yes once the worker is back sets it up.
                    yield _text_chunk(refusal)
                    now_nw = datetime.now(UTC)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_nw)
                    )
                    conversation.messages.append(
                        ConversationMessage(
                            role="assistant",
                            content=refusal,
                            created_at=now_nw,
                            metadata={"contract_proposal": pending.model_dump_json()},
                        )
                    )
                    yield _final_chunk(None)
                    return
                if is_affirmative_confirmation(user_message):
                    # The one explicit confirmation → emit the create event (the api worker
                    # injects owner_id + the confirm turn's assistant_message_id; the runtime
                    # loop knows neither). runtime ⊥ api: a data-only event crosses the seam.
                    if on_event is not None:
                        await on_event(
                            build_task_originated_event(
                                draft=pending,
                                owner_id="",  # worker injects the tenant from its handle
                                persona_id=persona_id,
                                persona_name=self._persona.identity.name,
                                conversation_id=conversation.conversation_id,
                                assistant_message_id="",  # worker injects the confirm turn id
                            )
                        )
                    confirmation = _CONTRACT_CONFIRMED_TEXT
                    yield _text_chunk(confirmation)
                    now_c = datetime.now(UTC)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_c)
                    )
                    conversation.messages.append(
                        ConversationMessage(
                            role="assistant", content=confirmation, created_at=now_c
                        )
                    )
                    yield _final_chunk(None)
                    return
                # Not a clean confirmation — try to interpret it as an amendment (A4-T9): a
                # tweak amends the draft, re-echoes the changed clause, and STAYS pending. Only
                # a clean confirm creates; a confirm-with-a-tweak never silently drops the task.
                # An interpreter EXCEPTION (small-tier flake) degrades to the clarify below —
                # never a crashed turn and never a free model turn (R4 rail fix).
                amended: ContractDraft | None = None
                if self._amendment_interpreter is not None:
                    try:
                        with self._side_calls():
                            amended = await self._amendment_interpreter.interpret(
                                user_message, pending
                            )
                    except Exception:  # noqa: BLE001 — a flake must degrade to the clarify
                        _logger.warning(
                            "amendment interpreter failed; degrading to the pending clarify"
                        )
                if amended is not None:
                    amended = canonicalize_draft(amended)
                    reecho = _render_amendment(pending, amended)
                    yield _text_chunk(reecho)
                    now_am = datetime.now(UTC)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_am)
                    )
                    conversation.messages.append(
                        ConversationMessage(
                            role="assistant",
                            content=reecho,
                            created_at=now_am,
                            metadata={"contract_proposal": amended.model_dump_json()},
                        )
                    )
                    yield _final_chunk(None)
                    return
                # Neither a clean confirmation nor an interpretable amendment. On a PENDING
                # proposal the safe degradation is ask-once clarify (R4 rail fix): a free
                # model turn here is the confabulation door (R4-C1-20). The clarify re-carries
                # the proposal + the ask-once marker; a SECOND miss releases to ordinary chat
                # (the user has moved on — no trap).
                if not (careful or _pending_clarify_asked(conversation)):
                    clarify = _render_pending_clarify(pending)
                    yield _text_chunk(clarify)
                    now_cl = datetime.now(UTC)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_cl)
                    )
                    conversation.messages.append(
                        ConversationMessage(
                            role="assistant",
                            content=clarify,
                            created_at=now_cl,
                            metadata={
                                "contract_proposal": pending.model_dump_json(),
                                _CLARIFY_ASKED_KEY: "true",
                            },
                        )
                    )
                    yield _final_chunk(None)
                    return
                # The one clarify is spent, or the person needs an answer and not that question
                # → abandon the proposal and fall through to ordinary chat.
            else:
                with self._side_calls():
                    contract = await self._standing_recognizer.recognize(
                        user_message, language=self._persona.identity.language_default
                    )
                if contract.kind is RecognitionKind.STANDING and contract.draft is not None:
                    echo = render_echo(contract.draft)
                    yield _text_chunk(echo)
                    now_e = datetime.now(UTC)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_e)
                    )
                    conversation.messages.append(
                        ConversationMessage(
                            role="assistant",
                            content=echo,
                            created_at=now_e,
                            metadata={"contract_proposal": contract.draft.model_dump_json()},
                        )
                    )
                    yield _final_chunk(None)
                    return
                if (
                    contract.kind is RecognitionKind.ASK_ONCE
                    and contract.question is not None
                    and not careful
                ):
                    cq = contract.question
                    if on_event is not None:
                        await on_event(
                            RunEvent.asking_user(
                                -1,
                                cq.question,
                                options=cq.options,
                                allow_free_form=cq.allow_free_form,
                            )
                        )
                    yield _text_chunk(cq.question)
                    now_a = datetime.now(UTC)
                    conversation.messages.append(
                        ConversationMessage(role="user", content=user_message, created_at=now_a)
                    )
                    conversation.messages.append(
                        ConversationMessage(
                            role="assistant",
                            content=cq.question,
                            created_at=now_a,
                            metadata={"proactive_question": "true"},
                        )
                    )
                    yield _final_chunk(None)
                    return
                # ORDINARY → fall through to the proactive gate + normal generation.

        # Spec 21 T06 (D-21-1): proactive clarifying question decision point —
        # PRE-generation, before routing (D-05-12 ordering). When a question is
        # asked the turn ends here (the answer arrives as the next user turn);
        # when a signal is suppressed/gated a stated-assumption nudge is seeded
        # into the prompt (D-21-18); when nothing fires the turn is unchanged.
        # R9-404: a person in distress is never met with a canned question. The model answers,
        # with the care directive below.
        proactive = (
            await self._decide_proactive_question(conversation, user_message, persona_id)
            if not careful
            else None
        )
        if proactive is not None and proactive.question is not None:
            q = proactive.question
            if on_event is not None:
                await on_event(
                    RunEvent.asking_user(
                        -1, q.question, options=q.options, allow_free_form=q.allow_free_form
                    )
                )
            yield _text_chunk(q.question)
            now_q = datetime.now(UTC)
            conversation.messages.append(
                ConversationMessage(role="user", content=user_message, created_at=now_q)
            )
            conversation.messages.append(
                ConversationMessage(
                    role="assistant",
                    content=q.question,
                    created_at=now_q,
                    metadata={"proactive_question": "true"},
                )
            )
            yield _final_chunk(None)
            return
        assumption_seed: list[ConversationMessage] = (
            [self._system_message(proactive.assumption_nudge)]
            if proactive is not None and proactive.assumption_nudge is not None
            else []
        )

        # The second memory search comes after every gate, so a turn that a gate answers
        # does not pay for it.
        if search_to_repeat is not None:
            context = await self._search_again(
                persona_id, user_message, conversation, context, search_to_repeat
            )
            if not self._cache_friendly_prompt:
                reinforce_recalled(self._stores, persona_id, context)
            recall_trace = [
                (store, len(context.episodic) if store == "episodic" else count)
                for store, count in recall_trace
            ]
        elif self._second_search_interpreter is not None:
            _logger.info("memory second search ran={ran} ms={ms} new={new}", ran=0, ms=0, new=0)

        # Spec 35 (D-35-4): now that we are committing to compose (past the
        # proactive-question gate), surface the typed-memory recall trace as
        # ``memory_recall`` SSE frames — one per store consulted, in order —
        # ahead of the tier event and the answer stream. The chat renders the
        # named "Recalling from <store> memory" staged state from these.
        if on_event is not None:
            for store, count in recall_trace:
                await on_event(RunEvent.memory_recall(-1, store, count))

        skill_index = render_skill_index(self._scanned_skills)
        # Spec 18 T12: measure the router's OWN decision latency (distinct
        # from the whole-turn latency_ms) for D-18-X-turnlog-extension.
        routing_started = time.perf_counter()
        decision = self._decide_routing(
            user_message=user_message,
            conversation=conversation,
            turn_has_image=turn_has_image,
        )
        routing_latency_ms = (time.perf_counter() - routing_started) * 1000.0
        tier = decision.tier
        if on_event is not None:
            # Spec 31 (D-31-1): carry a concise model-decision summary on the
            # tier event when intelligent model-within-tier selection ran this
            # turn. Absent for rule-based turns ⇒ the bare-tier payload
            # (back-compat). The full score vector stays on the JSONL TurnLog.
            routing_summary = (
                _routing_event_summary(decision) if self._model_selection_active() else None
            )
            await on_event(RunEvent.tier(tier, routing_summary))
        backend = self._tiers.get(tier)
        # Spec 23 T11 seam (D-23-X-seam-shape): when intelligent routing chose a
        # model within this tier, re-wrap the tier backend so the chosen model is
        # primary (rest preserved as fallback). No-op when the feature is off or
        # the choice equals the current primary — backward-compat (criterion 11).
        if self._intelligent_router is not None and self._persona.routing.intelligent.enabled:
            backend = reorder_primary(backend, decision.model)
        # Spec M1 (M1-T3): the persona's preferred model fronts the tier backend. When the
        # decision carries the preferred provenance, promote it to primary within the tier
        # (if it is one of the tier's subs) or compose the injected passthrough AHEAD of the
        # tier chain — the chain IS the error fallback. Independent of intelligent routing;
        # a provider miss / already-primary id ⇒ the tier backend is unchanged (fail-open).
        if decision.model_fallback_reason == "preferred_model":
            backend = self._front_preferred_backend(backend, decision.model)
        max_tokens = _backend_max_tokens(backend, prompt_tokens=self._prompt_tokens)
        # S4: the prompt tokens of the sections read this turn, their guard included, and of
        # what the cache-friendly layout adds.
        section_tokens = 0

        # Mutable per-turn state for the generation sub-loop. ``tool_messages``
        # accumulates the tool-result / system messages appended across rounds;
        # the base prompt is rebuilt each round (to pick up newly injected skill
        # content) and these are appended after it.
        rounds = 0
        skill_rounds = 0
        skill_used: str | None = None
        matched_skill_content: str | None = None
        # Spec 24 (D-24-4): per-turn skill-composition chain (depth cap + cycle
        # detection + shared budget) replaces the old one-skill-per-turn flag.
        composition = SkillCompositionState(budget=self._injector.TOKEN_BUDGET)
        # Spec 24 (D-24-10): full per-skill activation records for the TurnLog.
        skills_invoked: list[SkillInvocation] = []
        tool_call_count = 0
        # R9-407: the booking tool put something on the calendar this turn.
        booked = False
        # Spec 27 T12: the mcp:<server>:<tool> names dispatched this turn.
        mcp_invocations: list[str] = []
        # Spec 25 T22 (§2.4): ORed across the turn's tool dispatches from each
        # ToolResult.metadata["sandbox_session_recreated"] flag (set by the
        # sandbox tool wrapper's auto-recovery, T09).
        session_recreated = False
        # M2 review (I2): every round's own TokenUsage is collected here — the
        # tool sub-loop's rounds, the cap-forced final generation, and the
        # refusal-retry round are each a SEPARATE billed request on
        # OpenRouter. Reduced to one turn-level ``usage`` via
        # ``_aggregate_round_usage`` right before write-back — never
        # last-writer-wins (see that function for the summing + mixed-round
        # actual honesty rule).
        round_usages: list[TokenUsage] = []
        # R9-246: the same rounds, each with the model that served it, so each is
        # priced at its own model (``price_rounds``). Appended exactly where
        # ``round_usages`` is, so the priced rounds are the rounds the tokens count.
        priced_rounds = self._turn_answer_rounds
        # R9-317: the answer rounds start here; write-back prices the side calls from now.
        self._turn_answering = True
        # R9-223: the served identity of the last round that ran, from that round's own
        # chunks. It names the turn and fills the TurnLog fallback fields (D5: the
        # last round, as before; only where it is read from changed).
        last_served: ServedCall | None = None
        assistant_text = ""
        # Turn-resilience buffer: every text delta yielded to the client this
        # turn is appended here, across ALL rounds. ``assistant_text`` holds only
        # the LAST round's text (the normal write-back: a clean agentic turn ends
        # with the synthesized answer). When that final text is empty/whitespace —
        # a tool-heavy turn that ended on tool calls + an empty forced final
        # generation — we fall back to this buffer at write-back so the persisted
        # message matches what the user actually saw, never a blank bubble.
        visible_text = ""
        # N5-A7 (N5-D-1/D-4): the streaming feeling-tag→emoji converter for the
        # DISPLAY stream. One per turn, spanning all rounds; every model text delta
        # is fed through it so a raw ``{{#…}}`` never reaches the user (criterion 3),
        # including tags split across chunks. ``visible_text`` accumulates the
        # CONVERTED text so the write-back fallback also stores what the user saw.
        display_converter = FeelingTagConverter(ConvertMode.EMOJI)
        # Seeded with the spec-21 stated-assumption nudge when a non-asked signal
        # fired (D-21-18); otherwise empty. Carried into every round's prompt.
        tool_messages: list[ConversationMessage] = list(assumption_seed)
        # Spec 20 T12 (D-20-5): accumulate reasoning text across rounds for
        # the TurnLog content hash; raw text is hashed and DISCARDED at
        # write-back — never persisted.
        reasoning_buffer = ""

        # The R1-soft override directive for this turn (from the single classify
        # above). HARD already returned via the bypass, so only SOFT carries a
        # directive here and NONE is ``None`` — byte-identical, R0 floor intact.
        safety_directive = safety_verdict.soft_directive

        # K6 (K6-D-6): resolve the user's name once per turn (our DB the source of
        # truth) so the persona addresses them by name; and (K6-D-4 addendum) sync
        # the SELF node to that name — the runtime prompt path is its creation
        # trigger. Both provider/sync are fail-soft + ``None`` by default (no name
        # line, no self node) → byte-identical for every un-wired caller.
        user_name = self._user_name_provider() if self._user_name_provider is not None else None
        if self._self_node_sync is not None:
            self._self_node_sync(user_name)

        # One layout for every round of the turn, so the rounds share their start. The rounds
        # after the first loop (the forced last one, the refusal retry) then need the same
        # system message and user message too.
        cache_layout: CacheFriendlyLayout | None = None
        closing_content: str | list[MessageContent] = user_message
        if self._cache_friendly_prompt:
            cache_layout = await self._cache_layout(conversation, history, max_tokens)
            closing_content = user_prompt_content
            # What the layout itself takes up is no room lost to memories and messages.
            section_tokens = cache_layout.own_tokens
            max_tokens = _backend_max_tokens(
                backend, section_tokens=section_tokens, prompt_tokens=self._prompt_tokens
            )
            # Here every part of the prompt is known, and no gate can end the turn any more. A
            # turn that made a summary already has the shortest history there is. What earlier
            # messages brought makes room first (:meth:`PromptBuilder.build`); beside the
            # messages there must be room for as many memories as the usual prompt has.
            if not compacted and not self._builder.fits(
                self._builder.build(
                    self._persona,
                    context,
                    history,
                    skill_index,
                    user_prompt_content,
                    max_tokens=sys.maxsize,
                    document_context=document_context,
                    graph_surfacing_guidance=self._graph_surfacing_guidance,
                    safety_directive=safety_directive,
                    user_name=user_name,
                    cache_layout=cache_layout.at_least(DEFAULT_RETRIEVE_TOP_K),
                ),
                max_tokens,
            ):
                try:
                    history, compacted, compaction_rounds = await self._manage_history(
                        conversation, early=True
                    )
                except PersonaError as exc:
                    # The turn can go on without: the builder makes the prompt fit.
                    _logger.warning(
                        "early history summary failed error={error}", error=type(exc).__name__
                    )
                self._turn_compaction_rounds = compaction_rounds
            if compacted:
                cache_layout = cache_layout.model_copy(update={"new_memories": None})

        to_reinforce = cache_layout is not None
        while True:
            prompt_messages = [
                *self._builder.build(
                    self._persona,
                    context,
                    history,
                    skill_index,
                    user_prompt_content,
                    max_tokens=max_tokens,
                    matched_skill_content=matched_skill_content,
                    document_context=document_context,
                    graph_surfacing_guidance=self._graph_surfacing_guidance,
                    safety_directive=safety_directive,
                    user_name=user_name,
                    cache_layout=cache_layout,
                ),
                *tool_messages,
            ]
            brought = brought_in(prompt_messages)
            if cache_layout is not None and to_reinforce:  # once a turn
                to_reinforce = False
                reinforce_recalled(
                    self._stores, persona_id, recalled_in(context, cache_layout, prompt_messages)
                )
            outcome = _RoundOutcome()
            # Signal "the model is generating this round" so the chat surface can
            # show a working indicator during the gap BEFORE any text or tool
            # event — notably while the model writes a long ``code_execution``
            # call, whose arguments don't stream as text deltas (without this the
            # UI looks frozen for the whole generation). Mirrors AgenticLoop's
            # per-step thinking emit; cleared on the round's first chunk/tool event.
            if on_event is not None:
                await on_event(RunEvent.thinking(-1))
            async for delta in self._stream_round_tolerating_empty(
                backend, prompt_messages, outcome
            ):
                safe = display_converter.feed(delta)
                visible_text += safe
                if safe:
                    yield _text_chunk(safe)
            round_text, round_calls, round_usage = outcome.text, outcome.calls, outcome.usage
            last_served = outcome.served
            assistant_text = round_text
            reasoning_buffer += outcome.reasoning_text
            # M2 review (I2): accumulate THIS round's usage unconditionally —
            # covers the normal-completion round, every tool round, AND the
            # round that trips the cap below (pre-fix its usage was silently
            # dropped rather than summed; the cap-forced final generation a
            # few lines down is accumulated separately where IT streams).
            if round_usage is not None:
                round_usages.append(round_usage)
                priced_rounds.append(_priced_round(backend, round_usage, outcome.served))

            free_round = skill_rounds < _FREE_SKILL_ROUNDS and all(
                call.name == "use_skill" for call in round_calls
            )
            at_cap = rounds >= self._max_tool_rounds and not free_round
            if round_calls and not at_cap:
                # The round's pre-tool narration (e.g. "Astrid is searching…")
                # already streamed delta-by-delta above (architecture §7.2).
                # Surface the round's tool calls (the chat/run-viewer SSE
                # `tool_calling` event) before dispatching them.
                if on_event is not None:
                    # Spec 30 T01 (D-30-1): badge each call by source.
                    await on_event(
                        RunEvent.tool_calling(-1, round_calls, kind_of=self._toolbox.kind_for)
                    )
                # Native tool-calling providers (OpenAI/DeepSeek/Anthropic) require
                # the assistant message that issued the tool_calls to precede the
                # matching tool results in the re-prompt — otherwise the provider
                # 400s ("'tool' must follow a message with 'tool_calls'"). Spec 11
                # soak finding. Shim providers carry the calls as text, so skip.
                if backend.supports_native_tools:
                    tool_messages.append(
                        ConversationMessage(
                            role="assistant",
                            content=round_text,
                            created_at=datetime.now(UTC),
                            tool_calls=round_calls,
                        )
                    )
                # Dispatch each call; feed results back; intercept use_skill.
                # What ``use_skill`` has to tell the model waits until every result of
                # the round is in: a native provider rejects the request (400) when a
                # system message stands between two tool results (as in the agentic loop).
                skill_messages: list[ConversationMessage] = []
                for call in round_calls:
                    # R9-317: a tool that calls a model (``text_summarize``) is priced
                    # with the turn, through the side-call scope around its dispatch.
                    with self._side_calls():
                        result = await self._dispatch(call, on_event=on_event)
                    tool_call_count += 1
                    if call.name == SCHEDULE_BOOK_ONCE_TOOL_NAME and not result.is_error:
                        booked = True
                    # Spec 27 T12: record MCP tool invocations for TurnLog telemetry.
                    if call.name.startswith("mcp:"):
                        mcp_invocations.append(call.name)
                    # Spec 25 T22 (§2.4): the sandbox wrapper flags an
                    # auto-recovered session in ToolResult.metadata (str
                    # "True"/"False" per the dict[str,str] convention).
                    if result.metadata.get("sandbox_session_recreated") == "True":
                        session_recreated = True
                    if on_event is not None:
                        await on_event(
                            RunEvent.tool_result(
                                -1, call.name, result, kind=self._toolbox.kind_for(call.name)
                            )
                        )
                    tool_messages.append(
                        format_tool_result(
                            call,
                            result,
                            provider_name=backend.provider_name,
                            # R9-068: the SAME flag that gated the assistant
                            # tool_calls append above. Passing it here is what
                            # makes the pairing invariant hold by construction —
                            # native format is emitted only when the assistant
                            # message that owns the call was actually appended.
                            native=backend.supports_native_tools,
                        )
                    )
                    if (
                        call.name == "use_skill"
                        and result.data is not None
                        and "skill_name" in result.data
                        and (name := str(result.data["skill_name"])) in self._skills_by_name
                    ):
                        spec = self._skills_by_name[name]
                        params = result.data.get("parameters")
                        section = result.data.get("section")
                        # S4: a section belongs to an active skill, so reading one from a
                        # skill that is not active yet activates it first.
                        if section is None or name not in composition.chain:
                            composed = await self._compose_skill(
                                spec,
                                composition,
                                matched_skill_content,
                                params if isinstance(params, dict) else None,
                            )
                            if composed.message is not None:
                                skill_messages.append(self._system_message(composed.message))
                            if composed.content is not None:
                                matched_skill_content = composed.content
                                skill_used = skill_used or name
                            if composed.record is not None:
                                skills_invoked.append(composed.record)
                        if section is not None and name in composition.chain:
                            composed = self._compose_section(
                                spec, str(section), composition, matched_skill_content
                            )
                            if composed.message is not None:
                                skill_messages.append(self._system_message(composed.message))
                            if composed.content is not None:
                                section_tokens += count_tokens(composed.content) - count_tokens(
                                    matched_skill_content or ""
                                )
                                max_tokens = _backend_max_tokens(
                                    backend,
                                    section_tokens=section_tokens,
                                    prompt_tokens=self._prompt_tokens,
                                )
                                matched_skill_content = composed.content
                            if composed.record is not None:
                                skills_invoked.append(composed.record)
                tool_messages.extend(skill_messages)
                # One round = one re-prompt-after-dispatch (D-05-11), regardless
                # of how many tool calls this round contained. The counter bounds
                # re-generations, not individual dispatches.
                if free_round:
                    skill_rounds += 1
                else:
                    rounds += 1
                continue

            if round_calls and at_cap:
                # Cap reached with the model still calling tools: nudge + one
                # final tool-free generation (D-05-11). Do not dispatch further.
                tool_messages.append(
                    ConversationMessage(
                        role="system",
                        content=_MAX_TOOL_ROUNDS_NUDGE,
                        created_at=datetime.now(UTC),
                    )
                )
                final_prompt = [
                    *self._builder.build(
                        self._persona,
                        context,
                        history,
                        skill_index,
                        closing_content,
                        max_tokens=max_tokens,
                        matched_skill_content=matched_skill_content,
                        document_context=document_context,
                        graph_surfacing_guidance=self._graph_surfacing_guidance,
                        safety_directive=safety_directive,
                        user_name=user_name,
                        cache_layout=cache_layout,
                    ),
                    *tool_messages,
                ]
                brought = brought_in(final_prompt)
                final_outcome = _RoundOutcome()
                async for delta in self._stream_round_tolerating_empty(
                    backend, final_prompt, final_outcome
                ):
                    safe = display_converter.feed(delta)
                    visible_text += safe
                    if safe:
                        yield _text_chunk(safe)
                assistant_text = final_outcome.text
                last_served = final_outcome.served
                reasoning_buffer += final_outcome.reasoning_text
                # M2 review (I2): the cap-forced final generation is its OWN
                # separately-billed round — accumulate it too (pre-fix this
                # replaced the capped round's usage instead of adding to it,
                # so the capped round's own tokens/cost vanished entirely).
                if final_outcome.usage is not None:
                    round_usages.append(final_outcome.usage)
                    priced_rounds.append(
                        _priced_round(backend, final_outcome.usage, final_outcome.served)
                    )

            # Normal completion (or post-cap final text) — the text already
            # streamed delta-by-delta above. The single is_final=True chunk is
            # yielded AFTER write-back so a consumer that stops at is_final still
            # triggers the write (D-05-12). Every round's usage is already
            # accumulated above (the primary round, and — on the cap path —
            # the forced final one); nothing left to capture here.
            break

        # Spec 25 T21 (§2.9 RISKY half; default-OFF) — refusal auto-retry.
        # If armed AND the model produced NO tool call this turn AND its text
        # refused an AVAILABLE tool, inject ONE corrective system message and
        # re-generate exactly once. The corrected text streams to the consumer
        # (transparent self-correction); the retry's text replaces
        # ``assistant_text`` for write-back. One retry per turn — never loops.
        refusal_retry_engaged = False
        if self._refusal_retry_enabled and tool_call_count == 0:
            refused = detect_tool_refusals(assistant_text, self._toolbox.names())
            if refused:
                refusal_retry_engaged = True
                now_ts = datetime.now(UTC)
                tool_messages.append(
                    ConversationMessage(role="assistant", content=assistant_text, created_at=now_ts)
                )
                tool_messages.append(
                    ConversationMessage(
                        role="system",
                        content=(
                            f"You DO have the {', '.join(refused)} tool(s) available. "
                            "Do not decline — call the appropriate tool to fulfil the "
                            "user's request."
                        ),
                        created_at=now_ts,
                    )
                )
                retry_prompt = [
                    *self._builder.build(
                        self._persona,
                        context,
                        history,
                        skill_index,
                        closing_content,
                        max_tokens=max_tokens,
                        matched_skill_content=matched_skill_content,
                        document_context=document_context,
                        graph_surfacing_guidance=self._graph_surfacing_guidance,
                        safety_directive=safety_directive,
                        user_name=user_name,
                        cache_layout=cache_layout,
                    ),
                    *tool_messages,
                ]
                brought = brought_in(retry_prompt)
                retry_outcome = _RoundOutcome()
                async for delta in self._stream_round_tolerating_empty(
                    backend, retry_prompt, retry_outcome
                ):
                    safe = display_converter.feed(delta)
                    visible_text += safe
                    if safe:
                        yield _text_chunk(safe)
                if retry_outcome.text:
                    assistant_text = retry_outcome.text
                last_served = retry_outcome.served
                # M2 review (I2): the refusal-retry is ALSO a separately
                # billed round — accumulate rather than overwrite.
                if retry_outcome.usage is not None:
                    round_usages.append(retry_outcome.usage)
                    priced_rounds.append(
                        _priced_round(backend, retry_outcome.usage, retry_outcome.served)
                    )
                reasoning_buffer += retry_outcome.reasoning_text
                _logger.info(
                    "refusal-retry engaged: corrected a tool refusal tools={tools} tier={tier}",
                    tools=",".join(refused),
                    tier=tier,
                )

        # M2 review (I2): fold every round's usage into ONE turn-level total —
        # tokens always sum (every round genuinely happened and genuinely
        # cost tokens); cost_usd only sums when EVERY usage-carrying round
        # reported one (else the honest estimate path takes over, priced on
        # the summed tokens — see ``_aggregate_round_usage`` for the full
        # three-arm rule). Feeds both the TurnLog write-back below and the
        # final SSE chunk's ``usage`` payload.
        aggregated_usage = _aggregate_round_usage(round_usages)
        usage = aggregated_usage.usage
        if aggregated_usage.mixed_actuals_dropped:
            _logger.warning(
                "multi-round turn had a mixed cost_usd report across rounds "
                "(some rounds served OpenRouter with a real actual, at least "
                "one round did not); the turn-level usage reports no actual, "
                "and each round is priced on its own (R9-246), the turn "
                "labelled by its least certain round conversation={conv}",
                conv=conversation.conversation_id,
            )

        # N5-A7: flush the display converter — a trailing partial tag left by the
        # last delta is resolved now (unclosed → stripped, literal braces → kept;
        # N5-D-2) and emitted before the final chunk, so nothing is held hostage.
        display_tail = display_converter.flush()
        if display_tail:
            visible_text += display_tail
            yield _text_chunk(display_tail)

        # Turn-resilience fallback (the "vanishes on refresh" bug): a tool-heavy
        # turn that ends on tool calls + an empty forced final generation leaves
        # ``assistant_text`` blank, even though substantial text streamed to the
        # user this turn. Persisting that blank produces an empty assistant row
        # (content=''). When the final round's text is empty/whitespace, fall back
        # to the full visible text the user actually saw; when even that is empty
        # (a turn that produced no text at all — only tool calls), persist a short
        # honest marker rather than a blank bubble. Normal turns are unaffected:
        # ``assistant_text`` is the final synthesized answer and wins.
        #
        # R9-033: the marker is reserved for turns that did REAL work (tool
        # calls). A turn with no text AND no tool calls means the provider
        # returned nothing at all — that is a provider failure, not a reply.
        # Raise it (the same error class the multi-model wrapper's own
        # empty-stream fallback records) so the API worker finalizes the
        # message as an error the UI can retry, instead of persisting a
        # silent empty assistant bubble. Wrapper-composed backends normally
        # never reach this: the wrapper retries/falls back on empty streams
        # and exhausts to AllModelsFailedError — this guard covers bare
        # single backends and any future stream shape that slips through.
        if not assistant_text.strip():
            fallback_text = visible_text.strip()
            if not fallback_text and tool_call_count == 0:
                raise EmptyCompletionError(
                    "the model produced no content and no tool calls this turn",
                    context={
                        "provider": backend.provider_name,
                        "model": backend.model_name,
                        "persona_id": persona_id,
                        "conversation_id": conversation.conversation_id,
                    },
                )
            assistant_text = fallback_text or _NO_VISIBLE_TEXT_MARKER
        # N5-A7 (N5-D-4): history stores what the user SAW — convert feeling-tags to
        # emojis in the persisted text. The display stream already converted per
        # delta; this whole-string pass converts ``assistant_text`` (the last round's
        # text, which bypassed the display buffer). Idempotent when the fallback above
        # already supplied the converted ``visible_text``.
        assistant_text = convert_text(assistant_text)

        # Spec 26 T10 (D-26-4): runtime tool-gap detection — AFTER generation
        # (the mirror of Spec 25's refusal detector above). If the model said it
        # can't do something a known-tool-catalog tool would enable AND the
        # persona's allow-list lacks that tool, we offer one-tap consent via a
        # Spec-21 ProactiveQuestion (emitted below, after write-back). The
        # pre-generation Spec 21 hook is untouched. One offer per turn, none in distress.
        gap_signal = detect_tool_gap(assistant_text, self._toolbox.names()) if not careful else None
        tool_gap_detected = [gap_signal.tool_name] if gap_signal is not None else []

        # Spec 27 T11 (D-27-7): runtime MCP-gap detection — the MCP-layer mirror
        # of the tool-gap hook above. Mutually exclusive with it (one offer per
        # turn): only considered when no builtin-tool gap fired. If the model said
        # it can't do something a catalog MCP server would enable AND the persona
        # has no mcp:<server>: tool, we offer one-tap consent (emitted below).
        mcp_gap_signal = (
            detect_mcp_gap(assistant_text, self._toolbox.names())
            if gap_signal is None and not careful
            else None
        )
        mcp_unavailable_requested = (
            [mcp_gap_signal.server_name] if mcp_gap_signal is not None else []
        )

        # Spec A10 (A10-D-4): the confabulation safety net. Reaching this seam proves no
        # ``task_originated`` fired this turn (every creating branch early-returns before
        # generation), and ``booked`` says whether the one chat tool that can schedule did
        # (R9-407). The PRIMARY gate is that structural grounding. The detector only spots
        # the claimed∧¬created mismatch: the model's free text voicing a new-schedule success
        # it cannot have performed. On a hit, the LOOP appends the deterministic honest
        # correction, streamed AND folded into ``assistant_text`` BEFORE write-back, so the
        # persisted message, episodic write, and the synthesis tail all see the corrected text
        # (the graph can never mint a confabulated "I scheduled it" fact from this turn).
        claim_signal = None if booked else detect_schedule_claim(assistant_text)
        if claim_signal is not None:
            correction = render_schedule_correction(offer=not careful)
            yield _text_chunk(f"\n\n{correction}")
            assistant_text = f"{assistant_text}\n\n{correction}"
            _logger.info(
                "schedule-claim correction appended (claimed without task_originated) "
                "matched={matched} lexicon={version}",
                matched=claim_signal.matched,
                version=SCHEDULE_CLAIM_LEXICON_VERSION,
            )

        # 7. Post-generation write-back — the LAST step before the final chunk
        #    (D-05-12). An early consumer-exit mid-stream never reaches here
        #    because the generator stays suspended at an earlier yield.
        latency_ms = (time.perf_counter() - started) * 1000.0
        # R9-316: price the turn BEFORE either write. The answer has streamed and the
        # provider is paid, so the figure the chat worker charges must exist even when a
        # write below fails, for example once the conversation row is gone: the episodic
        # write is refused for a forgotten conversation (migration 068), and the TurnLog
        # insert is refused (RLS WITH CHECK under ``persona_app``, or the foreign key to
        # ``conversations``). Either failure ends the turn as an error; on a surface that
        # kept the streamed text (the web chat) it is still charged once, from this figure.
        # The flag is set only after pricing, so a fault while pricing is never charged.
        turn_log = self._build_turn_log(
            conversation=conversation,
            tier=tier,
            backend=backend,
            served=last_served,
            priced_rounds=priced_rounds,
            compaction_rounds=compaction_rounds,
            side_call_rounds=self._turn_side_rounds,
            usage=usage,
            latency_ms=latency_ms,
            tool_calls=tool_call_count,
            refusal_retry_engaged=refusal_retry_engaged,
            session_recreated=session_recreated,
            skill_used=skill_used,
            skills_invoked=skills_invoked,
            skill_budget_exceeded=composition.budget_exceeded,
            compacted=compacted,
            decision=decision,
            routing_latency_ms=routing_latency_ms,
            reasoning_text=reasoning_buffer,
            assistant_text=assistant_text,
            tool_gap_detected=tool_gap_detected,
            tool_consent_granted=consent_granted_tools or [],
            mcp_invocations=mcp_invocations,
            mcp_unavailable_requested=mcp_unavailable_requested,
        )
        self._last_turn_served = True
        # Before the memory is written, so the memory of a turn is not older than its messages
        # (:class:`~persona_runtime.retrieval.OwnChat` relies on it).
        now = datetime.now(UTC)
        # In a thread: an embedding model runs in it, for a second or more on a long answer.
        await finish_in_thread(
            partial(
                self._write_episodic,
                persona_id,
                user_message,
                assistant_text,
                conversation.conversation_id,
            )
        )
        self._turn_log_writer.write(turn_log)
        # Persist the multimodal content when the turn carried images (so the
        # stored turn matches what the model saw); the API persistence boundary
        # collapses the list back to its text body + the images JSONB column.
        conversation.messages.append(
            ConversationMessage(role="user", content=user_prompt_content, created_at=now)
        )
        conversation.messages.append(
            ConversationMessage(
                role="assistant",
                content=assistant_text,
                created_at=now,
                metadata={**held, **brought},
            )
        )

        # Spec 26 T10: surface the tool-gap consent offer as a follow-up to the
        # answer (appended after the assistant's reply so the offer reads as a
        # post-script). The user's pick is applied by the API consent path (T11).
        if gap_signal is not None:
            gap_question = build_tool_gap_question(gap_signal)
            if on_event is not None:
                await on_event(
                    RunEvent.asking_user(
                        -1,
                        gap_question.question,
                        options=gap_question.options,
                        allow_free_form=gap_question.allow_free_form,
                        # Spec 30 (D-30-2): the rail's accept→grant→retry descriptor.
                        proposal=(
                            gap_question.proposal.payload()
                            if gap_question.proposal is not None
                            else None
                        ),
                    )
                )
            yield _text_chunk("\n\n" + gap_question.question)
            conversation.messages.append(
                ConversationMessage(
                    role="assistant",
                    content=gap_question.question,
                    created_at=datetime.now(UTC),
                    metadata={"tool_gap_offer": gap_signal.tool_name, **brought},
                )
            )
        # Spec 27 T11: the MCP-gap offer (mutually exclusive with the tool-gap
        # offer above — `mcp_gap_signal` is None whenever a tool gap fired).
        elif mcp_gap_signal is not None:
            mcp_question = build_mcp_gap_question(mcp_gap_signal)
            if on_event is not None:
                await on_event(
                    RunEvent.asking_user(
                        -1,
                        mcp_question.question,
                        options=mcp_question.options,
                        allow_free_form=mcp_question.allow_free_form,
                        # Spec 30 (D-30-2): the MCP-gap accept→grant→retry descriptor.
                        proposal=(
                            mcp_question.proposal.payload()
                            if mcp_question.proposal is not None
                            else None
                        ),
                    )
                )
            yield _text_chunk("\n\n" + mcp_question.question)
            conversation.messages.append(
                ConversationMessage(
                    role="assistant",
                    content=mcp_question.question,
                    created_at=datetime.now(UTC),
                    metadata={"mcp_gap_offer": mcp_gap_signal.server_name, **brought},
                )
            )

        # 8. The authoritative end of the turn — yielded last, after write-back.
        yield _final_chunk(usage)

    # ----- internals -------------------------------------------------------

    async def _background_work_refusal(self) -> str | None:
        """The sentence to say instead of a confirmation no live worker could honour (R9-353).

        ``None`` means go on: no gate wired, a live worker on record, or a gate that raised
        (fail open, one warning). The gate is the host's blocking database read, so it runs
        off the event loop; the copied context carries the request's owner scope with it.
        """
        gate = self._background_work_gate
        if gate is None:
            return None
        try:
            return await asyncio.to_thread(gate)
        except Exception as exc:  # noqa: BLE001 - a failed check never refuses work
            _logger.warning(
                "background work gate failed ({err}); confirming as before",
                err=type(exc).__name__,
            )
            return None

    async def _steer_now(
        self,
        intent: SteeringIntent,
        on_event: Callable[[RunEvent], Awaitable[None]] | None,
    ) -> str:
        """Pause or resume a live task, and return the reply that says what happened.

        R9-241 (D-ORCH-11-18-d (4)): with the host's port wired the verb is applied here,
        during the turn, so the reply can carry the control's own note on a no-op (the budget
        refusal that points to Raise cap, ``Already paused.``, ``Not paused.``). The port is
        synchronous database work, so it runs off the event loop; the copied context carries
        the request's owner scope with it. Without a port the verb is emitted for the host to
        apply after the turn and the reply is the plain acknowledgement, as before.

        TC0: a stop that lands during that work comes too late. The task changes anyway, so
        the turn goes on to the reply that says so, instead of ending with no trace of it.
        """
        ack = _STEER_PAUSED_TEXT if intent.verb is SteeringVerb.PAUSE else _STEER_RESUMED_TEXT
        port = (
            self._task_steering_port_provider()
            if self._task_steering_port_provider is not None
            else None
        )
        if port is None:
            if on_event is not None:
                await on_event(
                    RunEvent.task_steering(verb=intent.verb.value, task_id=intent.task_id)
                )
            return ack
        try:
            outcome = await _finish_despite_cancel(
                asyncio.to_thread(port.steer, intent.verb, intent.task_id)
            )
        except Exception as exc:  # noqa: BLE001 - a steering miss must not fail the turn
            _logger.warning("task steering failed in the turn: {err}", err=str(exc))
            return _STEER_FAILED_TEXT
        return steering_reply(outcome, ack)

    def _require_persona_id(self) -> str:
        pid = self._persona.persona_id
        if pid is None:
            msg = "persona_id is required for the conversation loop"
            raise ValueError(msg)
        return pid

    # ----- proactive question (spec 21 T06) --------------------------------

    async def _decide_proactive_question(
        self, conversation: Conversation, user_message: str, persona_id: str
    ) -> _ProactiveDecision | None:
        """Decide whether to ask a clarifying question this turn (D-21-1).

        Returns ``None`` when no ambiguity fired (the turn is unchanged). When a
        signal fires: ask it (``question`` set) if the autonomy policy gates it
        in, it is not a per-conversation duplicate (D-21-6), and the per-turn cap
        (1) is free; otherwise return a stated-assumption nudge (D-21-18). The
        ask-rate / suppression telemetry is logged either way (D-21-20).
        """
        ctx = self._detection_context(conversation, self._persona.identity.language_default)
        signal = detect_ambiguity(user_message, ctx)
        if signal is None:
            return None

        level = resolve_autonomy(
            self._persona,
            # A chain read of metadata; the vectors stay in the database (R9-208).
            self._stores["self_facts"].get_all(
                persona_id, include_superseded=True, include_embeddings=False
            ),
        )
        policy = policy_for(level)
        if not should_ask(signal, policy):
            _logger.info(
                "proactive question suppressed class={cls} pattern={pat} autonomy={lvl}",
                cls=str(signal.signal_class),
                pat=signal.pattern_id,
                lvl=level,
            )
            return _ProactiveDecision(assumption_nudge=self._assumption_nudge(signal))

        question = await self._question_author.author(
            user_message, signal, language=self._persona.identity.language_default
        )
        registry = self._build_question_registry(conversation)
        if registry.seen(question.question):
            # Already asked an equivalent question this conversation (D-21-6) —
            # do not re-ask; proceed (the prior answer is in history).
            _logger.info("proactive question deduped pattern={pat}", pat=signal.pattern_id)
            return None
        _logger.info(
            "proactive question asked class={cls} pattern={pat} autonomy={lvl}",
            cls=str(signal.signal_class),
            pat=signal.pattern_id,
            lvl=level,
        )
        return _ProactiveDecision(question=question)

    @staticmethod
    def _detection_context(conversation: Conversation, language: str) -> DetectionContext:
        """Build the detector context from conversation state (D-21-6 suppressors)."""
        messages = conversation.messages
        prev_was_question = bool(messages) and (
            messages[-1].role == "assistant"
            and messages[-1].metadata.get("proactive_question") == "true"
        )
        return DetectionContext(
            prev_turn_was_question=prev_was_question,
            has_prior_context=bool(messages),
            language=language,
        )

    @staticmethod
    def _build_question_registry(conversation: Conversation) -> QuestionRegistry:
        """Reconstruct the per-conversation dedup registry from tagged turns (D-21-6)."""
        registry = QuestionRegistry()
        for message in conversation.messages:
            if (
                message.role == "assistant"
                and message.metadata.get("proactive_question") == "true"
                and isinstance(message.content, str)
            ):
                registry.record(message.content)
        return registry

    @staticmethod
    def _assumption_nudge(signal: object) -> str:
        """The stated-assumption system instruction for a suppressed signal (D-21-18)."""
        missing = getattr(signal, "missing_element", "detail")
        return (
            "The user's request is somewhat under-specified "
            f"(unclear: {missing}). Make the most reasonable assumption, state that "
            "assumption explicitly in one short sentence at the start of your reply, "
            "then proceed — do not ask a clarifying question."
        )

    @staticmethod
    def _system_message(text: str) -> ConversationMessage:
        return ConversationMessage(role="system", content=text, created_at=datetime.now(UTC))

    def _emit_skill_audit(
        self,
        spec: SkillSpec,
        action: AuditAction,
        consent_state: str,
        section: SkillSection | None = None,
    ) -> None:
        """Emit exactly one skill AuditEvent (S1-D-7); ``None`` sink ⇒ no-op.

        Best-effort + inert: a failing audit sink must never perturb the
        injection path or the guard, so emission is swallow-and-log.
        """
        if self._audit is None:
            return
        try:
            self._audit.emit(
                skill_audit_event(
                    persona_id=self._persona.persona_id or "",
                    spec=spec,
                    action=action,
                    consent_state=consent_state,
                    timestamp=datetime.now(UTC),
                    section=section,
                )
            )
        except Exception:  # noqa: BLE001 — audit must never break the turn
            _logger.warning("skill audit emit failed skill={s}", s=spec.name)

    def _consent_ok(self, spec: SkillSpec) -> bool:
        """Whether ``spec`` may be injected under the enable-time consent gate (S1-D-6).

        ``builtin``/``vetted`` skip the gate; above-threshold skills must be
        consent-enabled at the current ``content_hash``.
        """
        if not spec.trust.requires_consent:
            return True
        content_hash = spec.provenance.content_hash if spec.provenance else ""
        return self._skill_consent.is_enabled(
            self._persona.persona_id or "", spec.name, content_hash or ""
        )

    async def _compose_skill(
        self,
        spec: SkillSpec,
        state: SkillCompositionState,
        current_content: str | None,
        parameters: dict[str, Any] | None,
    ) -> _ComposedSkill:
        """Admit ``spec`` into the composition chain and return what to inject.

        Applies the shared depth/cycle/budget discipline (D-24-4 /
        D-24-X-budget-exhaustion-policy): cycle/depth are refused with an
        informative system message (the turn proceeds); a composed skill that
        would overflow the remaining shared budget is skipped whole (never
        truncated). The first skill goes through the per-skill injector; a
        composed skill (already shown to fit) is appended verbatim.

        Spec S1 (S1-D-6/D-7): the enable-time consent gate runs FIRST — an
        above-threshold skill without granted consent is refused (audited
        ``SKILL_REFUSED``, the turn proceeds) and never touches the composition
        budget. A successful injection is audited ``SKILL_INJECTED``.
        """
        if not self._consent_ok(spec):
            self._emit_skill_audit(spec, AuditAction.SKILL_REFUSED, "refused_no_consent")
            _logger.info("skill activation refused: no consent skill={s}", s=spec.name)
            return _ComposedSkill(
                None,
                f"Skill '{spec.name}' was not activated: it is an untrusted skill that has "
                "not been approved for this persona.",
                None,
            )
        try:
            admission = state.admit(spec.name, content_tokens=spec.content_token_count)
        except (SkillCycleError, SkillCompositionDepthError) as exc:
            _logger.info("skill composition refused reason={r}", r=type(exc).__name__)
            return _ComposedSkill(None, f"Skill '{spec.name}' was not activated: {exc}.", None)
        if admission is AdmissionResult.SKIPPED_BUDGET:
            return _ComposedSkill(
                None,
                f"Skill '{spec.name}' was not activated: the per-turn skill budget is "
                "exhausted. Continue with the instructions already loaded.",
                None,
            )
        content = await self._injector.inject(spec) if state.depth == 1 else spec.content
        injected_tokens = count_tokens(content)
        state.record_injected(injected_tokens)
        self.deferred_input_files.extend(collect_skill_supplements(spec))
        # Spec S1 (S1-D-1/D-2): every skill — depth-1 injector output AND a
        # composed (verbatim) skill — enters the prompt through the subordination
        # guard. The envelope (nonce-delimited, tier-labelled) is applied AFTER
        # budget accounting so the 2000-token cap stays on skill content, not the
        # framing. The one-time authority preamble is emitted once above this
        # region by the prompt builder (PromptBuilder._render_system).
        guarded = subordinate(content, trust=spec.trust, nonce=self._nonce_source())
        self._emit_skill_audit(
            spec, AuditAction.SKILL_INJECTED, injection_consent_state(spec.trust)
        )
        merged = guarded if current_content is None else f"{current_content}\n\n{guarded}"
        record = SkillInvocation(
            name=spec.name, parameters=parameters, content_tokens=injected_tokens
        )
        return _ComposedSkill(merged, None, record)

    def _compose_section(
        self,
        spec: SkillSpec,
        name: str,
        state: SkillCompositionState,
        current_content: str | None,
    ) -> _ComposedSkill:
        """Read one section of an active skill under the same gate, guard and audit (Spec S4)."""
        section = find_section(spec, name)
        if not self._consent_ok(spec):
            self._emit_skill_audit(spec, AuditAction.SKILL_REFUSED, "refused_no_consent", section)
            return _ComposedSkill(
                None,
                f"Section '{name}' was not loaded: skill '{spec.name}' has not been approved "
                "for this persona.",
                None,
            )
        read = read_skill_section(
            spec,
            name,
            injector=self._injector,
            state=state,
            is_loaded=lambda text: text in (current_content or ""),
        )
        if read.refusal is not None:
            self._emit_skill_audit(spec, AuditAction.SKILL_REFUSED, read.refusal, section)
        if read.content is None:
            return _ComposedSkill(None, read.message, None)
        guarded = subordinate(read.content, trust=spec.trust, nonce=self._nonce_source())
        self._emit_skill_audit(
            spec, AuditAction.SKILL_INJECTED, injection_consent_state(spec.trust), section
        )
        merged = guarded if current_content is None else f"{current_content}\n\n{guarded}"
        record = SkillInvocation(name=spec.name, content_tokens=read.tokens, section=name)
        return _ComposedSkill(merged, None, record)

    def _retrieve(
        self,
        persona_id: str,
        user_message: str,
        *,
        history_turns: int,
        on_recall: Callable[[str, int], None] | None = None,
        on_episodic_search: Callable[[EpisodicSearch], None] | None = None,
        own_chat: OwnChat | None = None,
    ) -> RetrievedContext:
        """Retrieve per-turn context using the real store signatures (§4.1).

        Delegates to the shared :func:`persona_runtime.retrieval.retrieve_context`
        (extracted spec V5 D-V5-6 so the voice turn shares the *same*
        conditioning retrieval — never reimplemented). ``history_turns`` is the
        conversation-progression signal that drives the dynamic per-turn budget
        and recency-augmented episodic recall. ``on_recall`` (Spec 35 D-35-4) is
        forwarded so the chat turn can surface the per-store "thinking /
        remembering" state; ``None`` (the voice turn) keeps retrieval silent.
        ``on_episodic_search`` is handed what a second search needs (:meth:`_search_again`).
        ``own_chat`` recalls for a prompt that holds this chat itself.
        """
        return retrieve_context(
            self._stores,
            persona_id,
            user_message,
            history_turns=history_turns,
            on_recall=on_recall,
            graph_retrieval=self._graph_retrieval,
            core_block_provider=self._core_block_provider,
            unified_recall=self._unified_recall,
            on_episodic_search=on_episodic_search,
            own_chat=own_chat,
        )

    async def _search_again(
        self,
        persona_id: str,
        user_message: str,
        conversation: Conversation,
        context: RetrievedContext,
        first: EpisodicSearch,
    ) -> RetrievedContext:
        """Search the episodic memory once more, with words a small model suggests.

        The model reads the message, the last chat messages and what the first search found.
        Its words go to the episodic store of this persona only, never to the graph retrieval
        or its gating, which open sensitive topics on the user's own words. With the unified
        recall composed there is no separate episodic search, so in this version there is no
        second one either (this method is then not called).

        Fail-soft: an error, an unusable reply or the time limit leaves ``context`` as the
        first search made it. A cancelled turn still ends here. The model call is priced with
        the turn (:meth:`_side_calls`); one cut off at the time limit reports no usage and is
        not.

        A turn that a gate answers never gets here, and shows no memory: when this search was
        still to come, such a turn reinforces nothing.
        """
        assert self._second_search_interpreter is not None  # noqa: S101 - the caller checked
        started = time.perf_counter()
        ran = new = 0
        try:
            with self._side_calls():
                suggestion = await self._second_search_interpreter.suggest(
                    user_message, conversation.messages, [c.text for c in context.episodic]
                )
            if suggestion is None:
                _logger.warning("memory second search skipped: unusable model reply")
            else:
                context, new = search_episodic_again(
                    self._stores["episodic"],
                    persona_id,
                    context,
                    first,
                    build_second_query(user_message, suggestion),
                )
                ran = 1
        except Exception as exc:  # noqa: BLE001 - never break a turn; the type only, no text
            _logger.warning(
                "memory second search skipped: {error}",
                error=type(exc).__name__,
            )
        _logger.info(
            "memory second search ran={ran} ms={ms} new={new}",
            ran=ran,
            ms=round((time.perf_counter() - started) * 1000),
            new=new,
        )
        return context

    @contextlib.contextmanager
    def _side_calls(self) -> Iterator[None]:
        """Price the model calls made inside the block with this turn (R9-317).

        Wraps one await that can make a side call: an interpreter, a tool dispatch. The
        calls its metered backend records in the scope join the turn's rounds, with no
        floor of their own (D-OWNER-12-08-b). Before the answer rounds start, the turn's
        figure is re-priced at once, so a gate that ends the turn next carries them as it
        carries a compaction; once answering, write-back prices them with everything
        else. Kept even when the block raises: a call that answered has been paid for. The scope is
        opened and closed inside one generator step (no yield inside the block), so the
        contextvar is set and reset in the same context.
        """
        with side_call_scope() as scope:
            try:
                yield
            finally:
                if scope.rounds:
                    self._turn_side_rounds = (*self._turn_side_rounds, *scope.rounds)
                    if not self._turn_answering:
                        self.price_turn_so_far()

    def price_turn_so_far(self) -> None:
        """Price what the turn has used up to now, for a turn that writes no TurnLog.

        A gate ends such a turn before any answer round (R9-299, R9-317): it used the
        compaction summary and the side calls. A person's stop can end it anywhere (TC0): it
        also used its finished answer rounds and the call the stop cut off
        (:meth:`_stopped_call_round`). This is the figure the chat worker charges, under its
        floor rule ``max(floor, ceil(cost))``. Nothing used leaves the figure unset: the flat
        floor for a gate's turn, no charge for a stopped one. Write-back replaces it with the
        full figure.
        """
        rounds = [
            *self._turn_compaction_rounds,
            *self._turn_answer_rounds,
            *self._turn_side_rounds,
        ]
        stopped_call = self._stopped_call_round()
        if stopped_call is not None:
            rounds.append(stopped_call)
        if rounds:
            self._last_turn_cost_cents, self._last_turn_cost_basis = price_rounds(
                rounds, source=self._cost_source, surface="chat"
            )

    @property
    def stopped_call_cost_unknown(self) -> bool:
        """Whether OpenRouter can still say what the call a stop cut off cost (TC0)."""
        call = self._open_call
        return (
            call is not None
            and call.outcome.usage is None
            and call.outcome.generation_id is not None
        )

    async def ask_stopped_call_cost(self) -> None:
        """Ask OpenRouter once for the real cost of the call a stop cut off (TC0).

        An answer replaces the estimate in :meth:`price_turn_so_far`; without one the
        estimate stays and the question can be asked again. A call that wrote no text and
        cost nothing used nothing, so it is dropped.
        """
        call = self._open_call
        if call is None or not self.stopped_call_cost_unknown:
            return
        outcome = call.outcome
        cost = await _stopped_call_cost_usd(call.backend, outcome)
        if cost is None:
            return
        if cost > 0 or outcome.text:
            outcome.usage = _estimated_usage(call).model_copy(update={"cost_usd": cost})
        else:
            self._open_call = None

    def _stopped_call_round(self) -> PricedRound | None:
        """The answer call a stop cut off, as a round to price; ``None`` if it does not count.

        A provider reports usage at the end of its stream, which never comes here. OpenRouter
        can be asked for the cost afterwards (:meth:`ask_stopped_call_cost`). Until it
        answers, and for every other provider, the tokens are estimated (:func:`_estimated_usage`).
        An estimated call counts once it has written text, or a tool call after an earlier
        call finished: with nothing written and no call finished, only what a provider really
        reported is charged.
        """
        call = self._open_call
        if call is None:
            return None
        outcome = call.outcome
        if outcome.usage is not None:  # reported at the end of the stream, or when asked
            return _priced_round(call.backend, outcome.usage, outcome.served)
        if not outcome.text and not (outcome.call_text and self._turn_answer_rounds):
            return None
        usage = _estimated_usage(call)
        return replace(_priced_round(call.backend, usage, outcome.served), estimated=True)

    async def _cache_layout(
        self, conversation: Conversation, history: list[ConversationMessage], max_tokens: int
    ) -> CacheFriendlyLayout:
        """The layout of this turn, with what the messages in ``history`` brought."""
        session_id = opaque_session_id(conversation.conversation_id)
        standing = await asyncio.to_thread(  # it reads the stores
            standing_openings,
            history,
            session_id=session_id,
            reader=self._background_reader,
            render=self._builder.brought_text,
            budget=max_tokens // KEPT_BACKGROUND_SHARE,
        )
        return CacheFriendlyLayout(
            nonce=self._nonce_source(),
            session_id=session_id,
            openings=standing.openings,
            carried=standing.carried,
            new_memories=NEW_MEMORIES if any(o.text for o in standing.openings) else None,
            graph_known=self._graph_retrieval is not None or self._unified_recall is not None,
        )

    async def _manage_history(
        self, conversation: Conversation, *, early: bool = False
    ) -> tuple[list[ConversationMessage], bool, tuple[PricedRound, ...]]:
        """Run history management with the pre-computed-summary bridge (D-05-X).

        Returns the prompt-ready history, whether compaction fired this turn, and the
        summary call's usage as a priced round (empty when nothing was summarised).
        The turn prices that round with its own (R9-299): the summary is a provider
        call made because this turn ran, so the owner of the turn pays for it.

        ``early`` takes the next summary step now, for a prompt that has no room for the
        messages that stand verbatim (:meth:`ConversationHistoryManager.boundary`).
        """
        compacted = self._will_compact(conversation, early=early)
        precomputed: str | None = None
        compaction_rounds: tuple[PricedRound, ...] = ()
        if compacted:
            boundary = self._history.boundary(conversation, early=early)
            start = self._history.first_to_summarise(conversation, boundary)
            new_range = list(conversation.messages[start:boundary])
            precomputed, compaction_round = await self._summarise(new_range)
            compaction_rounds = (compaction_round,)

        def _assembler(_messages: list[ConversationMessage]) -> str:
            # manage() only calls this when compacting; precomputed is set then.
            return precomputed or ""

        history = self._history.manage(conversation, summariser=_assembler, early=early)
        return history, compacted, compaction_rounds

    def _will_compact(self, conversation: Conversation, *, early: bool = False) -> bool:
        """Replica of manage()'s 'will I summarise this turn?' decision (D-05-X).

        Cross-checked against the real manager in test_loop.py across K-1/K/K+1.
        """
        boundary = self._history.boundary(conversation, early=early)
        return boundary > conversation.compacted_up_to

    async def _summarise(self, messages: list[ConversationMessage]) -> tuple[str, PricedRound]:
        """Summarise an excerpt on the background tier (the one async summary call).

        Spec P9: an unread, narrow, high-volume job — the background surface
        (small), now stated via the policy instead of an incidental literal.

        Returns the summary text and the call's usage under the model that served it
        (R9-299), for the turn to price with its own rounds.
        """
        backend = self._tiers.get(tier_for("background"))
        rendered = "\n".join(f"{m.role}: {m.content}" for m in messages)
        prompt = [
            ConversationMessage(
                role="system", content=_SUMMARISE_INSTRUCTION, created_at=datetime.now(UTC)
            ),
            ConversationMessage(role="user", content=rendered, created_at=datetime.now(UTC)),
        ]
        response = await backend.chat(prompt)
        return response.content.strip(), _priced_round(backend, response.usage, response.served)

    def _decide_routing(
        self,
        *,
        user_message: str,
        conversation: Conversation,
        turn_has_image: bool,
    ) -> RoutingDecision:
        """Compute the routing decision for this turn (Spec 18 T06).

        Composition-root responsibility: applies the persona override
        short-circuit (Spec 05 rule 1, preserved per D-18-X-strangler-fig-alias-shape),
        pre-classifies the message signals (boilerplate / identity-sensitive)
        per :mod:`persona_runtime.routing.classifiers`, builds the
        :class:`RoutingContext`, and dispatches to the injected
        :class:`Router` Protocol implementation.

        Args:
            user_message: This turn's user message.
            conversation: The live conversation (for the first-turn signal).
            turn_has_image: Whether this turn carries any
                :class:`~persona.schema.content.ImageContent` — drives Layer 1.

        Returns:
            The :class:`RoutingDecision` carrying the chosen tier + model +
            rationale + observability metadata.
        """
        override = self._persona.routing.tier_for_generation
        if override != "auto":
            # Composition root handles the override — the router never sees
            # this case (Spec 05 rule 1 preserved). Build a minimal decision
            # so the TurnLog records the override path for observability.
            decision = RoutingDecision(
                tier=override,
                model=self._tiers.model_name_for(override),
                rationale=f"persona_override → {override}",
                candidates_considered=(override,),
            )
            # Spec 23 T11 + Spec M1 T3: a tier override pins the TIER; the persona's
            # preferred model (M1) or the intelligent scorer (23) may still pick the
            # MODEL within it (orthogonal). Off-path (no provider + selection off) is a
            # no-op (criterion 11) — the context is built only when one could consume it.
            if self._preferred_backend_provider is not None or self._model_selection_active():
                ctx = self._build_routing_context(user_message, conversation, turn_has_image)
                decision = self._finalize_routing(decision, ctx)
            return decision

        routing_context = self._build_routing_context(user_message, conversation, turn_has_image)
        decision = self._router.route(routing_context)
        # Spec 23 T11 + Spec M1 T3 (D-23-X-seam-shape): overlay the model choice on the
        # rule-based tier decision — the persona's preferred model PREEMPTS the scorer.
        # No-op when both are off ⇒ byte-identical to v0.1 (criterion 11).
        return self._finalize_routing(decision, routing_context)

    def _build_routing_context(
        self, user_message: str, conversation: Conversation, turn_has_image: bool
    ) -> RoutingContext:
        """Build the turn's :class:`RoutingContext` (extracted, Spec 18 T06)."""
        return RoutingContext(
            requires_vision=turn_has_image,
            estimated_input_tokens=len(user_message) // 4,  # v0.1 cheap estimate
            requires_strong_tools=False,
            is_first_turn=(conversation.turn_count == 0),
            is_identity_sensitive=classifiers.is_persona_critical(user_message, self._persona),
            is_boilerplate=classifiers.is_boilerplate(user_message),
            conversation_phase="opening" if conversation.turn_count == 0 else "middle",
            profile="text_default",
        )

    @property
    def session_spent_cents(self) -> float:
        """Total estimated cost (cents) accrued this session, incl. the last turn.

        Read-only (CQS): the per-turn cost is folded into the running tally in
        :meth:`_build_turn_log` (after generation), so by the time a caller has
        finished draining :meth:`turn` this reflects the just-completed turn.
        The API reads it at ``done``-build time for the Spec 31 budget indicator
        (D-31-X-session-spend-property) so the meter includes the current turn.
        """
        return self._session_spent_cents

    @property
    def last_turn_cost_cents(self) -> float | None:
        """The LAST completed turn's recorded ``cost_cents`` (Spec M2, D-M2-5).

        Read post-turn by the api's detached chat-turn worker to compute the
        proportional credits charge, the SAME number ``_build_turn_log``
        puts on the TurnLog row, so the bill and the telemetry row always agree. ``None``
        when the current/last turn wrote no TurnLog (reset at turn start —
        e.g. the R1 safety bypass) ⇒ the worker charges the flat floor.
        A stopped turn's figure is set by :meth:`price_turn_so_far` (TC0).
        Read-only (CQS); the ``budget_snapshot`` loop-owned-state precedent.
        """
        return self._last_turn_cost_cents

    @property
    def last_turn_cost_basis(self) -> str | None:
        """The LAST completed turn's ``cost_basis`` (Spec M2, D-M2-5).

        ``"unpriced"`` (and ``None``) turns are charged the flat floor —
        proportional billing only ever rides a PRICED record. Read-only.
        """
        return self._last_turn_cost_basis

    def _suggestion_waits(self) -> bool:
        """Whether a suggestion of the persona is open in its ledger."""
        pending = self._initiative_pending_provider
        return pending is not None and pending() is not None

    @property
    def held_if_unfinished(self) -> dict[str, str]:
        """The decision the current turn holds, for a caller that saves it unfinished.

        A turn that ends well puts it on its answer. One that failed or was stopped has no answer
        in the conversation, and the row the caller saves for it is then the persona's last
        message: without this a waiting decision would be lost with it. Empty on most turns.
        """
        return self._held_if_unfinished

    @property
    def last_turn_served(self) -> bool:
        """Whether the LAST turn's answer was served and priced (R9-316).

        Set just before the turn's write-back, once ``last_turn_cost_cents`` holds
        the served answer's cost (and on the R1 bypass, whose completion is shown).
        The chat worker reads it when a turn ends in an error: ``True`` means the
        answer streamed and only recording it failed (its write-back was refused), so
        a surface that kept the streamed text charges the turn once. ``False`` means
        the turn failed before producing anything billable. Reset at every turn
        start. Read-only.
        """
        return self._last_turn_served

    def budget_snapshot(self) -> dict[str, float] | None:
        """Per-session budget snapshot for the Spec 31 budget indicator (D-31-2).

        ``None`` when intelligent routing is off or no cap is configured (the UI
        shows no indicator). Otherwise carries ``session_spent_cents`` (incl. the
        last turn, read post-``turn``) plus whichever caps are set. ``per_day`` is
        included when configured so the UI can surface 23's fail-loud honestly.
        Read-only (CQS).
        """
        if not self._model_selection_active():
            return None
        budget = self._persona.routing.budget
        caps: dict[str, float | None] = {
            "max_cents_per_turn": budget.max_cents_per_turn,
            "max_cents_per_session": budget.max_cents_per_session,
            "max_cents_per_day": budget.max_cents_per_day,
        }
        if all(value is None for value in caps.values()):
            return None
        snapshot: dict[str, float] = {"session_spent_cents": self._session_spent_cents}
        for key, value in caps.items():
            if value is not None:
                snapshot[key] = value
        return snapshot

    def _model_selection_active(self) -> bool:
        """Whether Spec 23 model-within-tier selection should run this turn."""
        return self._intelligent_router is not None and self._persona.routing.intelligent.enabled

    def _enrich_with_model_selection(
        self, decision: RoutingDecision, context: RoutingContext
    ) -> RoutingDecision:
        """Overlay the IntelligentRouter's model choice onto ``decision`` (Spec 23 T11).

        Raises:
            BudgetExceededError: per-turn hard cap admits no candidate (criterion
                7) — propagates out of the turn (fail-loud).
        """
        if self._intelligent_router is None:  # defensive — callers gate on _model_selection_active
            return decision
        sel = self._intelligent_router.select_model(
            decision.tier,
            context,
            intelligent=self._persona.routing.intelligent,
            budget=self._persona.routing.budget,
            session_spent_cents=self._session_spent_cents,
            # Spec R7 (R7-D-1 discharge): real cross-session per-day spend from
            # ``turn_logs`` via the injected provider; fail-soft to 0.0 (no provider
            # wired ⇒ pre-R7 behaviour). Feeds the SOFT per-day cost-bias ramp only —
            # the HARD per-day guard is R7's credits day-cap (``book_day_spend``).
            day_spent_cents=(
                self._day_spent_cents_provider() if self._day_spent_cents_provider else 0.0
            ),
        )
        return decision.model_copy(
            update={
                "model": sel.model or decision.model,
                "model_candidates": sel.model_candidates,
                "score_vector": sel.score_vector,
                "weights_used": sel.weights_used,
                "model_fallback_engaged": sel.fallback_engaged,
                "model_fallback_reason": sel.fallback_reason,
            }
        )

    def _finalize_routing(
        self, decision: RoutingDecision, context: RoutingContext
    ) -> RoutingDecision:
        """Overlay the persona's model choice onto the tier decision (Spec M1 T3 + Spec 23).

        The persona's ``preferred_model`` (capability-gated) PREEMPTS the intelligent
        scorer: when it applies, ``decision.model`` becomes the chosen id with
        ``model_fallback_reason="preferred_model"`` provenance and the scorer is skipped
        entirely. Otherwise the Spec 23 model-within-tier selection runs (or nothing, when
        that feature is off) — byte-identical to the pre-M1 path (criterion 11).
        """
        preferred = self._preferred_model_for_turn(context)
        if preferred is not None:
            return decision.model_copy(
                update={"model": preferred, "model_fallback_reason": "preferred_model"}
            )
        if self._model_selection_active():
            return self._enrich_with_model_selection(decision, context)
        return decision

    def _preferred_model_for_turn(self, context: RoutingContext) -> str | None:
        """The persona's chosen model for THIS turn, or ``None`` to route as today (M1-T3).

        Returns ``routing.preferred_model`` (whitespace-stripped — T1 does not normalise it
        at the schema) unless: (a) it is unset, (b) no ``preferred_backend_provider`` is
        wired (the pre-M1 / community path), or (c) the CAPABILITY GATE fails — a
        tools-requiring turn (``context.requires_strong_tools``) whose chosen model's
        metadata reports ``tools_supported is False``. Metadata / router ``None`` ⇒ ALLOW
        (fail-open; the runtime tier-chain fallback still protects). The gate-skip logs at
        most once per loop instance at WARNING.
        """
        raw = self._persona.routing.preferred_model
        if raw is None or self._preferred_backend_provider is None:
            return None
        preferred = raw.strip()
        if not preferred:
            return None
        if context.requires_strong_tools and self._intelligent_router is not None:
            metadata = self._intelligent_router.metadata_for(preferred)
            if metadata is not None and metadata.tools_supported is False:
                if not self._preferred_gate_logged:
                    _logger.warning(
                        "preferred model {m} lacks tool support for a tools-requiring turn; "
                        "routing via the tier default",
                        m=preferred,
                    )
                    self._preferred_gate_logged = True
                return None
        return preferred

    def _front_preferred_backend(self, backend: ChatBackend, preferred_id: str) -> ChatBackend:
        """Front the persona's preferred model on the tier ``backend`` (Spec M1 T3).

        If ``preferred_id`` is already one of the tier backend's sub-backends, promote it to
        primary (:func:`reorder_primary`) — the tier chain stays intact as the error
        fallback. Otherwise ask the injected provider for a passthrough backend and compose
        ``[passthrough, *subs]`` so a passthrough error falls through to the tier chain
        (D-20-9). A ``None`` provider result (misconfigured id / no key) leaves the tier
        backend unchanged (fail-open; logged at most once per loop instance at WARNING).
        """
        if isinstance(backend, MultiModelChatBackend):
            subs: list[ChatBackend] = list(backend.backends)
            tier_name = backend.tier_name
        else:
            subs = [backend]
            tier_name = getattr(backend, "tier_name", None)
        # Already a sub of this tier → promote to primary; the chain is the fallback.
        if any(
            canonical_model_id(sub.provider_name, sub.model_name) == preferred_id for sub in subs
        ):
            return reorder_primary(backend, preferred_id)
        provider = self._preferred_backend_provider
        if provider is None:  # defensive — the gate ensures a provider, but stay fail-open
            return backend
        passthrough = provider(preferred_id)
        if passthrough is None:
            if not self._preferred_provider_none_logged:
                _logger.warning(
                    "preferred model {m} has no passthrough backend (no "
                    "PERSONA_OPENROUTER_API_KEY in this process, or construction failed — "
                    "see earlier log); serving the tier default",
                    m=preferred_id,
                )
                self._preferred_provider_none_logged = True
            return backend
        if isinstance(backend, MultiModelChatBackend):
            return backend.with_backends([passthrough, *subs])
        return MultiModelChatBackend([passthrough, *subs], tier_name=tier_name)

    async def _stream_round_tolerating_empty(
        self,
        backend: ChatBackend,
        prompt_messages: list[ConversationMessage],
        outcome: _RoundOutcome,
    ) -> AsyncIterator[str]:
        """:meth:`_stream_round`, where a model that returns nothing makes an empty round.

        A model chain raises :class:`EmptyCompletionError` when its model returns
        nothing, after its retries (R9-033); a bare backend streamed an empty round. A
        lone backend is now a chain of one (R9-336), so the raise is turned back into
        the empty round the loop always handled. Every round site goes through here:
        the main round, the forced final round at the tool cap, and the refusal retry.

        What the empty round then means is decided at write-back, as before. After this
        turn ran tools or streamed text, the turn keeps the text already shown or the
        honest marker: the user has seen the work, and failing the turn would make a
        retry run the tools again. A turn with nothing shown at all is raised there, as
        :class:`EmptyCompletionError`, by the R9-033 write-back guard, so it stays a
        retryable error. That guard is what makes an empty first round fail; no
        separate check is kept here.

        TC0: the call is open from here until its stream ends. A stop leaves it open.
        """
        self._open_call = _OpenCall(backend, prompt_messages, outcome)
        try:
            async for delta in self._stream_round(backend, prompt_messages, outcome):
                yield delta
        except EmptyCompletionError as exc:
            if outcome.text or outcome.calls:
                raise
            _logger.warning(
                "model returned nothing this round; taking it as an empty round "
                "provider={provider} model={model}",
                provider=exc.context.get("provider", backend.provider_name),
                model=exc.context.get("model", backend.model_name),
            )
        self._open_call = None
        if outcome.usage is not None:
            _, model = served_identity(backend, outcome.served)
            _logger.info(
                "answer round tokens prompt={prompt} cached={cached} written={written} "
                "model={model}",
                prompt=outcome.usage.prompt_tokens,
                cached=outcome.usage.cached_tokens,
                written=outcome.usage.cache_write_tokens,
                model=model,
            )

    async def _stream_round(
        self,
        backend: ChatBackend,
        prompt_messages: list[ConversationMessage],
        outcome: _RoundOutcome,
    ) -> AsyncIterator[str]:
        """Stream one model round, **yielding each text delta as it arrives** so the
        turn streams char-by-char (acceptance §6 #2) — while accumulating the full
        text, reconstructed tool calls, and usage into ``outcome`` for the tool
        sub-loop + episodic write-back (D-05-13).

        Tool-call deltas are accumulated by ``call_id``; args JSON is parsed at
        stream end (malformed → empty dict, fail-safe).

        Spec 18 T06 (D-18-X-first-token-measurement-impl): when a
        :class:`FirstTokenLatencyTracker` is wired into the loop, the FIRST
        non-empty ``chunk.delta`` records ``(perf_counter() - t_start) * 1000``
        as the first-token latency of the model that answered (R9-226,
        :func:`first_token_sample_model`). A round answered after any failed try
        records nothing: a FALLBACK's time includes the failed backends, and a
        same-backend RETRY's includes the failed try and the retry wait (R9-229).
        V5 reads the registry field; :class:`UnifiedRouter` reads it for Layer 2
        latency scoring.
        """
        names: dict[str, str] = {}
        args_json: dict[str, str] = {}
        order: list[str] = []
        t_start = time.perf_counter()
        first_token_recorded = False
        async for chunk in backend.chat_stream(prompt_messages, tools=self._toolbox.get_specs()):
            if outcome.served is None and chunk.served is not None:
                outcome.served = chunk.served
            if chunk.generation_id is not None:
                outcome.generation_id = chunk.generation_id
            if chunk.delta:
                if not first_token_recorded and self._latency_tracker is not None:
                    first_token_ms = (time.perf_counter() - t_start) * 1000.0
                    # The chunk carries this call's own served identity and attempt
                    # history (R9-223, R9-229): no sample unless it answered first time.
                    sample_model = first_token_sample_model(backend, chunk.served)
                    if sample_model is not None:
                        self._latency_tracker.record(sample_model, first_token_ms)
                    first_token_recorded = True
                outcome.text += chunk.delta
                yield chunk.delta
            # Spec 20 T12 (D-20-5): buffer reasoning deltas for the TurnLog
            # content hash. str arm only — list[ReasoningBlock] is collapsed
            # via reasoning_as_text so structured Anthropic blocks contribute
            # plaintext to the hash without round-tripping signatures here
            # (the AnthropicBackend list arm is reachable from the boundary
            # type but not yet emitted by openai_compat — follow-up).
            if chunk.reasoning is not None:
                collapsed = reasoning_as_text(chunk.reasoning)
                if collapsed:
                    outcome.reasoning_text += collapsed
            if chunk.usage is not None:
                outcome.usage = chunk.usage
            delta = chunk.tool_call_delta
            if delta is not None:
                if delta.call_id not in names:
                    order.append(delta.call_id)
                    names[delta.call_id] = ""
                    args_json[delta.call_id] = ""
                names[delta.call_id] += delta.name_delta
                args_json[delta.call_id] += delta.arguments_delta
                outcome.call_text += delta.name_delta + delta.arguments_delta
        outcome.calls = [self._build_call(cid, names[cid], args_json[cid]) for cid in order]

    async def _dispatch(
        self,
        call: ToolCall,
        *,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
    ) -> ToolResult:
        """Dispatch a tool call, converting structural failures to is_error results.

        A hallucinated, empty, or not-allowed tool name raises ``ToolNotAllowedError``
        (spec 03, D-03-8); a registered tool that blows up raises
        ``ToolExecutionError``. Both are caught and turned into
        ``ToolResult(is_error=True, ...)`` so the model can self-correct on the
        next round instead of the error escaping the turn generator and crashing
        the SSE mid-stream ("response already started"). Mirrors the agentic
        loop's ``_dispatch`` (one tool-failure discipline across both loops).
        A tool that runs but fails already returns ``is_error=True`` unchanged.

        P2: dispatch routes through :func:`dispatch_with_activity` so each call emits a
        paired ``activity_start``/``activity_end`` when ``on_event`` is present (the live
        "using <X>…" state + trail). Chat turns are run-level, so ``step=-1`` (mirrors the
        ``tool_result`` emission below). The existing ``tool_result`` keeps emitting
        additively during the migration (P2-D-3 keep-both).
        """
        from persona.errors import ToolExecutionError, ToolNotAllowedError

        # The provider truncated the call mid-JSON (finish_reason="length" or
        # unparseable arguments). Dispatching with empty args yields the cryptic
        # "Field required" and an identical-retry loop; return actionable
        # guidance so the model shortens/splits instead.
        if call.truncated:
            return ToolResult(
                tool_name=call.name,
                call_id=call.call_id,
                is_error=True,
                content=truncated_tool_call_message(call.name),
            )

        try:
            return await dispatch_with_activity(self._toolbox, call, on_event=on_event, step=-1)
        except ToolNotAllowedError:
            available = ", ".join(self._toolbox.names())
            return ToolResult(
                tool_name=call.name,
                call_id=call.call_id,
                is_error=True,
                content=f"Tool '{call.name}' is not available. Available tools: {available}",
            )
        except ToolExecutionError as exc:
            return ToolResult(
                tool_name=call.name,
                call_id=call.call_id,
                is_error=True,
                content=f"Tool '{call.name}' failed: {exc}",
            )

    @staticmethod
    def _build_call(call_id: str, name: str, raw_args: str) -> ToolCall:
        truncated = False
        try:
            args = json.loads(raw_args) if raw_args else {}
        except json.JSONDecodeError:
            # Streamed ``arguments`` fragments never assembled into valid JSON —
            # the provider cut the response off mid-payload (D-05-13). Do NOT
            # dispatch empty args; mark truncated so ``_dispatch`` returns
            # actionable "shorten it" guidance instead of the cryptic
            # "Field required" that triggers an identical-retry loop.
            args = {}
            truncated = True
        if not isinstance(args, dict):
            args = {}
            truncated = True
        return ToolCall(name=name, args=args, call_id=call_id, truncated=truncated)

    def _write_episodic(
        self,
        persona_id: str,
        user_text: str,
        assistant_text: str,
        conversation_id: str | None = None,
    ) -> None:
        """Write one combined episodic chunk per turn (D-05-12; mirrors the CLI).

        The id is minted (uuidv7, K8-D-6) — never derived from a store count:
        ``len(get_all(...))`` was an O(N) read per write and raced under
        concurrent writers (Spec K8 fast-track fix).

        ``conversation_id``, when given, stamps ``metadata["conversation_id"]``
        (Spec K11, D-K11-9): every live call site threads the current turn's
        conversation id, so ``DELETE /v1/conversations/{id}?forget_memory=true``
        can find this chunk by EXACT metadata match rather than falling back to
        the content-match matcher legacy (pre-stamp) chunks need.
        """
        store = self._stores["episodic"]
        chunk_id = mint_chunk_id(persona_id, "episodic")
        now = datetime.now(UTC)
        metadata = {"importance": "0.5"}
        if conversation_id is not None:
            metadata["conversation_id"] = conversation_id
        store.write(
            persona_id,
            [
                PersonaChunk(
                    id=chunk_id,
                    text=f"USER: {user_text}\nASSISTANT: {assistant_text}",
                    metadata=metadata,
                    created_at=now,
                    provenance=ChunkProvenance(
                        source=WriteSource.SYSTEM,
                        logical_id=chunk_id,
                        version=1,
                        written_at=now,
                        written_by="runtime.loop",
                    ),
                ),
            ],
            source=WriteSource.SYSTEM,
            written_by="runtime.loop",
        )

    def _build_turn_log(
        self,
        *,
        conversation: Conversation,
        tier: str,
        backend: ChatBackend,
        usage: TokenUsage | None,
        latency_ms: float,
        tool_calls: int,
        skill_used: str | None,
        skills_invoked: list[SkillInvocation],
        skill_budget_exceeded: bool,
        compacted: bool,
        decision: RoutingDecision,
        routing_latency_ms: float,
        reasoning_text: str = "",
        assistant_text: str = "",
        refusal_retry_engaged: bool = False,
        session_recreated: bool = False,
        tool_gap_detected: list[str] | None = None,
        tool_consent_granted: list[str] | None = None,
        mcp_invocations: list[str] | None = None,
        mcp_unavailable_requested: list[str] | None = None,
        served: ServedCall | None = None,
        priced_rounds: Sequence[PricedRound] = (),
        compaction_rounds: Sequence[PricedRound] = (),
        side_call_rounds: Sequence[PricedRound] = (),
    ) -> TurnLog:
        """Price the turn and build its TurnLog row, without writing it (R9-316).

        Sets ``last_turn_cost_cents`` / ``last_turn_cost_basis`` and folds the cost
        into the session tally. The caller writes the returned row, after the
        episodic write, so a turn whose write-back fails is already priced.
        """
        # M2 review (I2): ``usage`` arrives ALREADY summed across every round
        # of the turn (``_aggregate_round_usage`` in ``turn()``) — a 5-round
        # agentic turn's ``prompt_tokens`` / ``completion_tokens`` below are
        # the SUM of all 5 rounds, never just the last one. Attribution
        # (WHICH model/provider names the turn, just below) is a SEPARATE
        # axis and stays last-round-served: on a multi-round turn the served
        # pair is the FINAL round's ``served`` (R9-223: read from that round's
        # own chunks, never from state on the shared chain); earlier rounds may
        # have served/fallen-back differently and that detail is not
        # attributed per-round (one TurnLog row per turn, not one per round).
        prompt_tokens = usage.prompt_tokens if usage is not None else 0
        completion_tokens = usage.completion_tokens if usage is not None else 0
        # D-ORCH-11-18-s: a failed try that reported tokens is charged, so its tokens
        # join the row's sums. The TurnLog row is the billing record, and this keeps
        # its tokens equal to the tokens the turn was priced on (M2 I2), with no new
        # column. The SSE final chunk's ``usage`` stays the answer's own.
        failed_prompt, failed_completion = _failed_try_tokens(priced_rounds)
        prompt_tokens += failed_prompt
        completion_tokens += failed_completion
        # R9-299: the history compaction's summary call is charged with the turn, so
        # its tokens (and its own failed tries') join the row's sums the same way. The
        # SSE final chunk's ``usage`` stays the answer's own.
        compaction_prompt, compaction_completion = _round_tokens(compaction_rounds)
        prompt_tokens += compaction_prompt
        completion_tokens += compaction_completion
        # R9-317: so are the turn's side calls (the interpreters, a tool's model call).
        side_prompt, side_completion = _round_tokens(side_call_rounds)
        prompt_tokens += side_prompt
        completion_tokens += side_completion
        # Spec 20 T19 (D-20-9): populate the multi-model fallback fields from
        # the last round's own served trace (R9-223); a bare backend (no trace)
        # yields the zero-fallback default shape. Computed FIRST (Spec M2,
        # D-M2-2): the served-model identity below derives from this projection.
        fallback_kwargs = _compute_fallback_fields(backend, served)
        # Spec M2 (D-M2-2): the turn is priced and NAMED as the model that
        # ACTUALLY served it. On a fallback-engaged turn the wrapper's own
        # ``provider_name`` / ``model_name`` report the PRIMARY by design
        # (multi_model.py contract) — pre-M2 that mis-attributed every
        # fallback turn's ``model_name`` / ``provider`` / ``cost_cents`` to
        # the never-invoked primary. The resolved winner sits in the tier_*
        # projection; the or-fallback is defensive for the typed ``str | None``
        # (``_compute_fallback_fields`` assigns real identities on both
        # branches — ``None`` only in the never-reaching-here exhaustion case).
        # Primary-only turns: served == primary, byte-identical.
        served_model = fallback_kwargs["tier_model_chosen"] or backend.model_name
        served_provider = fallback_kwargs["tier_provider_used"] or backend.provider_name
        # Spec M2 (D-M2-1 / D-M2-3): resolver-backed cost — ONE pricing truth
        # (the Spec-22/23 metadata chain injected by the composition root;
        # bare loops fall to the zero-network static-only default). Replaces
        # the deleted ``_PRICE_TABLE`` estimator. When the served backend was
        # OpenRouter, the response's own ``usage.cost_usd`` (the per-route
        # ACTUAL we paid, D-M2-3) takes precedence — basis
        # "actual_openrouter"; otherwise the chain estimates — basis
        # "estimate_static" / "estimate_catalog" / "unpriced".
        #
        # R9-246: each round is priced at the model that served THAT round and the
        # rounds are summed (``price_rounds``, the function voice prices with), not
        # the summed tokens at the last round's model. A one-round turn prices
        # exactly as before. A turn with no usage-carrying round keeps the old
        # zero-token call at the served pair, so its basis is unchanged too.
        #
        # R9-299: the compaction summary is priced as one more round, at the model that
        # served it, inside the same single rounding and the worker's single ceil. A
        # turn that did not compact prices exactly as before. R9-317: each side call is
        # one more round the same way, so a turn that made none prices as before.
        rounds = [*priced_rounds, *compaction_rounds, *side_call_rounds]
        if rounds:
            cost, cost_basis = price_rounds(rounds, source=self._cost_source, surface="chat")
        else:
            cost, cost_basis = compute_turn_cost(
                provider=served_provider,
                model=served_model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                actual_cost_usd=usage.cost_usd if usage is not None else None,
                source=self._cost_source,
            )
        # Spec 23 T11 (D-23-7): accumulate this turn's cost into the loop-owned
        # per-session tally that feeds the soft per-session budget ramp on the
        # NEXT turn. Loop-owned, never on the stateless router/backend.
        self._session_spent_cents += cost
        # Spec M2 (D-M2-5): expose THIS turn's recorded cost + basis for the
        # api worker's post-success proportional deduction (read via the
        # ``last_turn_cost_cents`` / ``last_turn_cost_basis`` properties —
        # the same values the TurnLog row below persists, so billing and the
        # audit record can never disagree).
        self._last_turn_cost_cents = cost
        self._last_turn_cost_basis = cost_basis
        # Spec 25 T11 (§2.9): observability-only refusal detection — flag any
        # AVAILABLE tool the assistant text refused to use. No correction here.
        tool_refusal_detected = detect_tool_refusals(assistant_text, self._toolbox.names())
        # Spec 20 T12 (D-20-5): content-hash-only — hash the raw reasoning
        # text and DISCARD it. Token-count approximation from whitespace
        # split is a coarse v0.1 estimate (providers don't surface separate
        # reasoning_tokens on the str arm); refine once
        # ``CompletionUsage.completion_tokens_details`` lands per provider.
        reasoning_text_hash: str | None = None
        reasoning_total_tokens: int | None = None
        if reasoning_text:
            reasoning_text_hash = hashlib.sha256(reasoning_text.encode("utf-8")).hexdigest()
            reasoning_total_tokens = len(reasoning_text.split())
        # Spec 25 T12 (§2.1 / D-25-5/6): feed this turn's fallback signal into
        # the rolling window and resolve the alert state (hysteresis + logging
        # handled in the helper). Served identity in the log context (D-M2-2).
        fallback_rate_alert = self._update_fallback_window(
            engaged=fallback_kwargs["fallback_engaged"],
            conversation_id=conversation.conversation_id,
            provider=served_provider,
            model=served_model,
        )
        return TurnLog(
            conversation_id=conversation.conversation_id,
            turn_index=conversation.turn_count,
            tier_used=tier,
            # D-M2-2: the SERVED model names the turn (semantic correction —
            # pre-M2 these carried the wrapper's primary on fallback turns).
            model_name=served_model,
            provider=served_provider,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            cost_cents=cost,
            cost_basis=cost_basis,
            tool_calls=tool_calls,
            skill_used=skill_used,
            skills_invoked=skills_invoked,
            skill_budget_exceeded=skill_budget_exceeded,
            history_compacted=compacted,
            timestamp=datetime.now(UTC),
            routing_decision=decision,
            routing_latency_ms=routing_latency_ms,
            routing_fallback_triggered=decision.fallback_triggered,
            routing_fallback_reason=decision.fallback_reason,
            reasoning_total_tokens=reasoning_total_tokens,
            reasoning_text_hash=reasoning_text_hash,
            tool_refusal_detected=tool_refusal_detected,
            fallback_rate_alert=fallback_rate_alert,
            refusal_retry_engaged=refusal_retry_engaged,
            sandbox_session_recreated=session_recreated,
            tool_gap_detected=tool_gap_detected or [],
            tool_consent_granted=tool_consent_granted or [],
            mcp_invocations=mcp_invocations or [],
            mcp_unavailable_requested=mcp_unavailable_requested or [],
            **fallback_kwargs,
        )

    def _update_fallback_window(
        self,
        *,
        engaged: bool,
        conversation_id: str,
        provider: str,
        model: str,
    ) -> bool:
        """Push this turn's fallback signal and resolve the alert state.

        Spec 25 §2.1 / D-25-5 / D-25-6. Count-based rolling window (turns
        arrive irregularly, so a time-window false-pages in low-traffic
        regimes per the SRE precedent). Strict ``>30%`` entry threshold
        (``≥4/10`` on a full window) with a min-sample guard (``≥5`` turns AND
        ``≥2`` fallbacks, so 1-in-2 noise can't trip it); hysteresis clears at
        ``≤20%`` (``≤2/10``). Edge-triggered: exactly one ERROR per breach
        episode at the OK→ALERTING edge, one INFO at recovery. Returns the
        current ALERTING state for the TurnLog ``fallback_rate_alert`` field.
        """
        self._fallback_window.append(engaged)
        n = len(self._fallback_window)
        count = sum(self._fallback_window)
        rate = count / n if n else 0.0
        if not self._fallback_alerting:
            if n >= 5 and count >= 2 and rate > 0.30:
                self._fallback_alerting = True
                _logger.error(
                    "multi_model fallback-rate alert: {count}/{n} turns "
                    "({rate:.0%}) used fallback (>30% over rolling window); "
                    "primary provider={provider} model={model} conversation={conv}",
                    count=count,
                    n=n,
                    rate=rate,
                    provider=provider,
                    model=model,
                    conv=conversation_id,
                )
        elif rate <= 0.20:
            self._fallback_alerting = False
            _logger.info(
                "multi_model fallback-rate recovered: {count}/{n} turns "
                "({rate:.0%}) ≤20%; conversation={conv}",
                count=count,
                n=n,
                rate=rate,
                conv=conversation_id,
            )
        return self._fallback_alerting


class _FallbackFields(TypedDict):
    """Typed shape of the T19 fallback-instrumentation projection.

    Matches the six additive ``tier_*`` / ``fallback_engaged`` fields on
    :class:`TurnLog` so the helper's return value type-checks at the
    spread-into-constructor call site under ``mypy --strict``.
    """

    tier_model_chosen: str | None
    tier_provider_used: str | None
    tier_fallback_count: int
    tier_fallback_reasons: list[str]
    tier_fallback_providers: list[str]
    fallback_engaged: bool


def _failed_try_tokens(rounds: Sequence[PricedRound]) -> tuple[int, int]:
    """The prompt and completion tokens the turn's failed tries reported (D-ORCH-11-18-s)."""
    prompt = completion = 0
    for priced_round in rounds:
        for attempt in priced_round.failed_tries:
            if attempt.usage is not None:
                prompt += attempt.usage.prompt_tokens
                completion += attempt.usage.completion_tokens
    return prompt, completion


def _round_tokens(rounds: Sequence[PricedRound]) -> tuple[int, int]:
    """The prompt and completion tokens of ``rounds``, their failed tries included."""
    failed_prompt, failed_completion = _failed_try_tokens(rounds)
    prompt = sum(r.prompt_tokens for r in rounds) + failed_prompt
    completion = sum(r.completion_tokens for r in rounds) + failed_completion
    return prompt, completion


async def _finish_despite_cancel(work: Coroutine[Any, Any, _T]) -> _T:
    """Wait for ``work`` to its end; a cancel that arrives meanwhile is dropped (TC0)."""
    task = asyncio.ensure_future(work)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
        except Exception:  # noqa: BLE001 - raised to the caller by ``result`` below
            break
    return task.result()


async def _stopped_call_cost_usd(backend: ChatBackend, outcome: _RoundOutcome) -> float | None:
    """Ask the backend that served the stopped call what it cost (TC0)."""
    members = backend.backends if isinstance(backend, MultiModelChatBackend) else (backend,)
    served = outcome.served
    for member in members:
        if served is not None and (member.provider_name, member.model_name) != (
            served.provider,
            served.model,
        ):
            continue
        ask = getattr(member, "stopped_call_cost_usd", None)
        if ask is not None and outcome.generation_id is not None:
            return cast("float | None", await ask(outcome.generation_id))
    return None


def _estimated_usage(call: _OpenCall) -> TokenUsage:
    """The tokens of a stopped call, from its prompt and what it had written (TC0).

    Kept low, because a stopped answer must never cost more than the finished one: images
    and tool descriptions are left out (see also :func:`_estimated_tokens`).
    """
    from persona.backends import TokenUsage

    outcome = call.outcome
    prompt = _estimated_tokens(
        "\n".join(m.content for m in call.prompt if isinstance(m.content, str))
    )
    written = _estimated_tokens(outcome.reasoning_text + outcome.text + outcome.call_text)
    return TokenUsage(
        prompt_tokens=prompt, completion_tokens=written, total_tokens=prompt + written
    )


def _estimated_tokens(text: str) -> int:
    """A token count for ``text`` that stays below what a provider would report (TC0).

    Three quarters of the ``cl100k_base`` count, and at most one token per six characters:
    ``cl100k_base`` splits scripts such as Arabic or Hindi into far more tokens than newer
    models do.
    """
    return min(count_tokens(text) * 3 // 4, len(text) // 6)


def _priced_round(
    backend: ChatBackend, usage: TokenUsage, served: ServedCall | None
) -> PricedRound:
    """One round's usage under the model that served that round (R9-246).

    ``served`` is the round's own trace; ``None`` means a bare backend, its own
    identity. The round's failed tries that reported usage ride along and are charged,
    each at the model that made it (D-ORCH-11-18-s). The one builder a side call's round
    is made with too (R9-317).
    """
    return _side_priced_round(backend, usage, served)


def _compute_fallback_fields(backend: ChatBackend, served: ServedCall | None) -> _FallbackFields:
    """Project the last round's :class:`ServedCall` into TurnLog T19 fields.

    Per D-20-9 privacy: only class names reach the log (NEVER error
    messages or context dict values). Per D-20-7 the operator-dashboard
    fallback-rate trigger consumes ``tier_fallback_count`` /
    ``fallback_engaged`` directly.

    A bare backend (``served`` is ``None``: no chain stamped the round) gets
    the zero-fallback default shape: ``tier_model_chosen`` and
    ``tier_provider_used`` carry the backend's own identity, counts are zero,
    lists are empty. This is also the degenerate length-1 chain that
    ``TierRegistry`` short-circuits past the wrapper entirely (D-20-17 case (a)).

    For a multi-model chain, ``served`` is the round's own
    :class:`~persona.backends.types.ServedCall` (R9-223): the served identity and
    one record per backend that fell through (``fell_through()``, the old
    ledger's shape: a same-backend retry is not a fallback, R9-229). It is read
    from the round's chunks, never from state on the chain, which every
    conversation on the tier shares.
    """
    fell = served.fell_through() if served is not None else ()
    fallback_reasons = [a.error_class or "" for a in fell]
    fallback_providers = [a.provider for a in fell]
    count = len(fallback_reasons)
    chosen_provider, chosen_model = served_identity(backend, served)
    return _FallbackFields(
        tier_model_chosen=chosen_model,
        tier_provider_used=chosen_provider,
        tier_fallback_count=count,
        tier_fallback_reasons=fallback_reasons,
        tier_fallback_providers=fallback_providers,
        fallback_engaged=count > 0,
    )
