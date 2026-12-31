"""The AgenticLoop — the plan-act-reflect keystone (spec §4; T06).

One ``run(task)`` executes a task to completion via the simplest possible agent
loop (architecture §5.2): a ``for step in range(max_steps)`` where one model call
per step is classified — ``tool_call`` / ``ask_user`` / ``final`` / ``reasoning``
— tools are dispatched and fed back, errors are surfaced for the *model* to
recover from, the step history is compacted near the tier budget, and the run
terminates on a final marker, cancellation, or the step cap. No planner, no DAG,
no multi-agent orchestration.

The decisions that shape this file:

- **D-06-2 (status-based termination):** the loop NEVER raises ``MaxStepsReached``
  / ``RunCancelled`` — every terminal outcome returns a ``Run`` with the right
  ``RunStatus``. A best-effort max-steps summary is an *output*, never a
  ``completed`` signal. An unrecoverable failure is a terminal outcome too: it
  returns a ``Run`` with ``RunStatus.ERROR``, the failure on ``error``, and a
  closing ``StepType.ERROR`` step carrying the same text, so a run opened later
  can point at the step it stopped on. The A3 approval gate is the one exception,
  because it is a control signal rather than a failure: it travels on untouched.
- **D-06-5 (loop-appends the agentic framing):**
 the persona block, the task, and
  the ``[ASK_USER]``/``[FINAL]`` marker instructions are merged into ONE floor
  system message (``context[0]``) — the compactor's invariant. ``PromptBuilder``
  stays chat-focused.
- **D-06-6 (step-tier policy in the loop):** ``_tier_for_step`` grades the tier
  (planning/final → frontier, tool continuation → mid); ``force_frontier_tier``
  is the spec §11 marker-mitigation escape hatch. The chat ``Router`` is untouched.
- **D-06-7 (no inner tool-round cap):** a step is exactly one ``chat()`` call; all
  the tool calls it requests are dispatched and fed into the next step. ``max_steps``
  is the only budget.
- **D-06-8 (episodic write-back tags a skill candidate):** the end-of-run episodic
  chunk carries ``source=agentic_run`` + run/task/tools/steps/status metadata.
- **D-06-9 (reuse, don't subclass):** ``format_tool_result``, the ``use_skill``
  intercept (D-04-10), and the D-05-X compaction idiom are reused; the top-level
  loop is owned.
- **D-06-10 (``user_respond`` is an awaited callback):** the loop ``await``\\ s it;
  spec 08 owns the blocking wiring.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

from persona.audit import AuditAction
from persona.autonomy import policy_for, resolve_autonomy
from persona.backends.errors import EmptyCompletionError
from persona.backends.types import ChatResponse, TokenUsage
from persona.errors import (
    GatedActionProposedError,
    SkillCompositionDepthError,
    SkillCycleError,
)
from persona.logging import get_logger
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource, mint_chunk_id
from persona.schema.conversation import ConversationMessage
from persona.schema.tools import ToolResult
from persona.skills import (
    DenyUnvettedConsent,
    collect_skill_supplements,
    count_tokens,
    default_nonce,
    injection_consent_state,
    render_skill_index,
    self_framed,
    skill_audit_event,
)
from persona.skills.composition import AdmissionResult, SkillCompositionState
from persona.tools import format_tool_result

from persona_runtime.agentic.call_ledger import CallLedger
from persona_runtime.agentic.compactor import StepHistoryCompactor
from persona_runtime.agentic.context_window import (
    compaction_budget,
    warn_summariser_unavailable,
)
from persona_runtime.agentic.events import RunEvent
from persona_runtime.agentic.pruner import PROTECTED_STEPS, ToolResultPruner
from persona_runtime.agentic.run import (
    CancelToken,
    Run,
    RunGatedError,
    RunStatus,
    StepUsage,
    UsageCall,
)
from persona_runtime.agentic.step import (
    CallSkippedNote,
    ContextPrunedNote,
    MemoryRecallNote,
    Step,
    StepNote,
    StepType,
)
from persona_runtime.errors import TierNotConfiguredError
from persona_runtime.prompt import RetrievedContext
from persona_runtime.question_author import TemplateQuestionAuthor
from persona_runtime.questions import QuestionRegistry
from persona_runtime.routing import served_identity, tier_for
from persona_runtime.safety_intercept import InterceptAction, classify_user_message
from persona_runtime.side_calls import side_call_scope
from persona_runtime.skill_sections import LoadedSkillText, find_section, read_skill_section
from persona_runtime.threads import finish_in_thread

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from persona.audit import AuditLogger
    from persona.backends import ChatBackend
    from persona.backends.types import BackendAttempt
    from persona.sandbox.result import SandboxFile
    from persona.schema.persona import Persona
    from persona.schema.skills import SkillSection, SkillSpec
    from persona.schema.tools import ToolCall
    from persona.skills import SkillConsentPort, SkillInjector
    from persona.stores.protocol import MemoryStore
    from persona.tools import Toolbox

    from persona_runtime.cost import CostSource, PricedRound
    from persona_runtime.crisis_encoder import CrisisScorer
    from persona_runtime.prompt import PromptBuilder

    # Spec 18 T06: type-hint widened to the Router Protocol; behaviour
    # untouched per D-18-X-agentic-loop-routing-coupling (step-tier is
    # task-decomposition driven via _tier_for_step, NOT consulted via
    # Router.route). The chat ``Router`` is untouched at this seam.
    from persona_runtime.question_author import QuestionAuthor
    from persona_runtime.routing import Router
    from persona_runtime.tier import TierRegistry

__all__ = ["AgenticLoop"]

_logger = get_logger("agentic.loop")

_RETRIEVE_TOP_K = 3
_DEFAULT_MAX_TOKENS = 4096
_ASK_USER_MARKER = "[ASK_USER]"
#: The typed-store recall order for the P2 memory_recall bridge (mirrors
#: ``persona_runtime.retrieval._RECALL_ORDER``); identity / self_facts / worldview /
#: episodic are the four stores ``_retrieve`` consults for a run's initial context.
_RECALL_ORDER = ("identity", "self_facts", "worldview", "episodic")
_FINAL_MARKER = "[FINAL]"
_NO_CALLBACK_REPLY = "Please proceed with your best judgment."
_HALLUCINATION_NUDGE = "You must use only the tools listed as available. Do not invent tool names."
# A reasoning step (text-only — no tool call, no marker) ends the context on an
# assistant message. The next chat() call would then end on an assistant
# message, which Anthropic (and any provider without assistant-prefill) rejects
# with a 400 ("the conversation must end with a user message"). Appending this
# user-role continuation BOTH fixes the 400 AND pushes the plan-act-reflect loop
# forward: it tells the model to take a concrete next action (call a tool) or
# emit [FINAL] if done. The wording echoes the marker-floor instructions
# (_AGENTIC_INSTRUCTIONS) so the marker contract stays consistent.
_REASONING_CONTINUE_NUDGE = (
    "Continue the task: take the next concrete action by calling one of the "
    f"available tools, or if the task is complete, give your final deliverable "
    f"prefixed with {_FINAL_MARKER}."
)
# R9-336: what the model is shown in place of an empty step's assistant message.
# Anthropic rejects a non-final assistant message with empty content (400), and the
# OpenAI-compatible APIs read it as nothing; the run's own record keeps the step empty.
_EMPTY_STEP_PLACEHOLDER = "(no response)"
# R9-336: consecutive empty steps after which the run stops nudging and ends on its
# best-effort salvage. On a chain of one each empty step is three paid model calls.
_MAX_CONSECUTIVE_EMPTY_STEPS = 2
_AGENTIC_INSTRUCTIONS = (
    "You are completing a task end to end. Plan before acting, and use the tools "
    "available to you rather than guessing. When you need information from the user "
    f"to proceed, ask exactly one question prefixed with {_ASK_USER_MARKER}. When the "
    f"task is complete, give your final deliverable prefixed with {_FINAL_MARKER}."
)
_SUMMARISE_INSTRUCTION = (
    "Summarise the following step history from an in-progress task into a short "
    "paragraph, preserving what was searched, fetched, decided, and produced. Be concise."
)
#: After this many CONSECUTIVE failed compaction summaries a run stops attempting
#: compaction and relies on the pruner trimming at the compaction trigger (R9-335 review).
#: A successful summary resets the count.
_MAX_CONSECUTIVE_SUMMARY_FAILURES = 2
# A short, tool-call-free response containing a question mark is treated as an
# implicit ask-user (the heuristic fallback when the model omits the marker).
_ASK_USER_HEURISTIC_MAX_CHARS = 300


def _protected_boundary(context: list[ConversationMessage], step_message_counts: list[int]) -> int:
    """Index where the last :data:`PROTECTED_STEPS` steps begin (Spec W1, D-W1-41).

    Never 0: the floor is protected by the pruner itself, and a boundary of 0 would claim
    the whole context is old. With fewer steps than that on record, everything after the
    floor is recent, which is the honest answer for a run that has barely started.
    """
    protected = sum(step_message_counts[-PROTECTED_STEPS:])
    return max(1, len(context) - protected)


def _with_notes(step: Step, notes: Sequence[StepNote]) -> Step:
    """The step with those notes appended to whatever it already carries (R9-157).

    :class:`Step` is frozen, and a disclosure that belongs to a step is often known only
    after the step is built: the pruner fires at the step's boundary, and the run's memory
    recall happens before step 0 exists. Both land as a replacement rather than a mutation,
    and both append, so one never writes over the other.
    """
    if not notes:
        return step
    return step.model_copy(update={"notes": [*step.notes, *notes]})


def _with_note(step: Step, note: StepNote) -> Step:
    """The step with one more guard note on it (Spec W1; R9-157)."""
    return _with_notes(step, [note])


def _failed_tries(response: ChatResponse) -> tuple[BackendAttempt, ...]:
    """The call's failed tries that reported tokens: the pricer charges them (D-ORCH-11-18-s)."""
    served = response.served
    if served is None:
        return ()
    return served.charged_failed_tries()


def _usage_of(
    step: int, backend: ChatBackend, response: ChatResponse, *, call: UsageCall = "step"
) -> StepUsage:
    """One model call's usage, under the model that SERVED it (R9-296).

    The step's own call and the two summary calls (R9-299) are reported through this
    one builder, so the api prices all three from the same fields.
    """
    provider, model = served_identity(backend, response.served)
    return StepUsage(
        step=max(step, 0),
        provider=provider,
        model=model,
        prompt_tokens=response.usage.prompt_tokens,
        completion_tokens=response.usage.completion_tokens,
        cost_usd=response.usage.cost_usd,
        failed_tries=_failed_tries(response),
        call=call,
    )


def _tool_usage(step: int, priced: PricedRound) -> StepUsage:
    """A dispatched tool's own model call, as a ``tool`` usage of ``step`` (R9-317)."""
    return StepUsage(
        step=max(step, 0),
        provider=priced.provider,
        model=priced.model,
        prompt_tokens=priced.prompt_tokens,
        completion_tokens=priced.completion_tokens,
        cost_usd=priced.cost_usd,
        failed_tries=priced.failed_tries,
        call="tool",
    )


async def _report(
    on_step_usage: Callable[[StepUsage], Awaitable[None]] | None, usage: StepUsage
) -> None:
    """Hand ``usage`` to the caller's meter; no meter means an unmetered run."""
    if on_step_usage is not None:
        await on_step_usage(usage)


class AgenticLoop:
    """Runs a task to completion via plan-act-reflect (spec §4).

    Pure dependency injection (engineering standards §1.2). The loop owns no
    state beyond its collaborators; it produces a serialisable :class:`Run` and
    emits :class:`RunEvent`\\ s. It never persists the ``Run`` (spec 08 does) and
    never owns the :class:`TierRegistry` lifecycle (D-05-4).
    """

    def __init__(
        self,
        *,
        persona: Persona,
        stores: dict[str, MemoryStore],
        toolbox: Toolbox,
        skill_injector: SkillInjector,
        scanned_skills: list[SkillSpec],
        prompt_builder: PromptBuilder,
        router: Router,
        tier_registry: TierRegistry,
        compactor: StepHistoryCompactor | None = None,
        pruner: ToolResultPruner | None = None,
        max_steps: int = 20,
        force_frontier_tier: bool = False,
        question_author: QuestionAuthor | None = None,
        nonce_source: Callable[[], str] | None = None,
        skill_consent: SkillConsentPort | None = None,
        audit_logger: AuditLogger | None = None,
        crisis_encoder: CrisisScorer | None = None,
        park_on_question: bool = False,
        metadata_source: CostSource | None = None,
        compaction_budget_tokens: int | None = None,
    ) -> None:
        # Spec W1 (D-W1-34): what to do when the model asks and there is nobody here to
        # answer. The default is the long-standing behaviour: proceed with best judgment,
        # which is right for a run whose caller is not present (an initiative, a scheduled
        # nudge). A TASK LEG sets this: its user IS reachable, just not synchronously, so
        # the honest move is to stop and let the task park on the question until they
        # answer. Off, this file behaves exactly as it did before.
        self._park_on_question = park_on_question
        self._persona = persona
        self._stores = stores
        self._toolbox = toolbox
        # R6 (R6-D-3): the app-scoped crisis encoder (RuntimeFactory-wired). ``None`` is
        # the additive lexical-only path — byte-identical to V11. Composed inside
        # ``classify_user_message``; fail-soft→R0 lives there.
        self._crisis_encoder = crisis_encoder
        # Spec 21 T07: proactive-question scaffold + caps (D-21-9/5/6). The
        # author wraps the model's [ASK_USER] question with 3+1 options; the
        # per-run cap + dedup registry are reset per run() (mirrors the
        # deferred_input_files per-run reset — one run per loop instance).
        self._question_author = question_author or TemplateQuestionAuthor()
        self._question_registry = QuestionRegistry()
        self._questions_asked = 0
        self._question_cap = 0
        self._injector = skill_injector
        self._scanned_skills = scanned_skills
        self._skills_by_name = {s.name: s for s in scanned_skills}
        # Spec S1 (S1-D-2): per-injection nonce source for the subordination
        # guard; defaults to production ``default_nonce`` (tests pin it).
        self._nonce_source = nonce_source or default_nonce
        # Spec S1 (S1-D-6/D-7): enable-time consent gate (default DENY-unvetted)
        # + the optional injection audit sink (``None`` ⇒ no-op).
        self._skill_consent: SkillConsentPort = skill_consent or DenyUnvettedConsent()
        self._audit = audit_logger
        self._builder = prompt_builder.for_tools(toolbox.names())
        self._router = router  # reserved for chat-style routing; step-tier is _tier_for_step
        self._tiers = tier_registry
        self._compactor = compactor or StepHistoryCompactor()
        # R9-314, R9-335: the compactor's budget. ``None`` (the default) is half the
        # smallest known window of the step and summariser chains, so compaction starts
        # at 40% of the window; a number is the owner's absolute override, used as
        # min(override, window bound). The windows come from the same metadata chain the
        # turn pricer uses (``None``: the zero-network static tables); an unknown window
        # pins the budget to the conservative 4,096 fallback.
        if compaction_budget_tokens is not None and compaction_budget_tokens <= 0:
            msg = f"compaction_budget_tokens must be positive, got {compaction_budget_tokens}"
            raise ValueError(msg)
        self._metadata_source = metadata_source
        self._compaction_budget_tokens = compaction_budget_tokens
        # Spec W1 (D-W1-13): the cost-keyed pruner. The composition root passes one
        # carrying the configured ceiling; by default (R9-335) its ceiling follows the
        # compaction budget each step, so it never trims before compaction would fire.
        self._pruner = pruner or ToolResultPruner()
        # Spec W1 (D-W1-11): what this run has already tried. Replaced at each run()
        # entry, like the question registry: a ledger never outlives its run.
        self._ledger = CallLedger()
        # R9-335 review: consecutive failed compaction summaries in this run. Reset at
        # each run() entry and by every successful summary.
        self._summary_failures = 0
        self._max_steps = max_steps
        self._force_frontier = force_frontier_tier
        # M1a per-step deferred input_files (D-16-2, D-16-2-state-location).
        # Mutated by the use_skill intercept; drained by the composition
        # root's deferred_input_files_provider callable wired into the
        # code_execution factory. Cleared at every run() entry.
        self.deferred_input_files: list[SandboxFile] = []
        # Spec 24 (D-24-4): per-run skill-composition chain; re-created at each
        # run() entry (declared here so the attribute is always present).
        self._composition = SkillCompositionState(budget=self._injector.TOKEN_BUDGET)
        # S4: the skill texts counted in ``_composition``, to release what a compaction drops.
        self._loaded_skill_texts: list[LoadedSkillText] = []
        # Set at each run() entry, from the safety check of the task.
        self._care_directive: str | None = None

    async def aclose(self) -> None:
        """Close what this loop's tools keep open (their connections to MCP servers).

        Whoever built the loop awaits it when the run is over, however it ended. Safe to
        call more than once.
        """
        await self._toolbox.aclose()

    async def run(
        self,
        task: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        user_respond: Callable[[str], Awaitable[str]] | None = None,
        cancel_token: CancelToken | None = None,
        on_step_usage: Callable[[StepUsage], Awaitable[None]] | None = None,
    ) -> Run:
        """Execute ``task`` to completion, returning the final :class:`Run`.

        Emits events via ``on_event`` (the API serialises them to SSE). Blocks on
        ``user_respond`` when the model asks a question (D-06-10). Respects
        ``cancel_token`` at each step boundary (D-06-7; never mid-step).

        A failure the run cannot recover from ends it the same way every other
        terminal condition does (D-06-2): status ``ERROR``, the failure on
        ``error``, its class on ``error_class``, an ``error`` event on the stream,
        and a closing ``StepType.ERROR`` step whose text is that same failure. The
        paths that reach it are enumerated at the handler below. The A3 approval
        gate's ``GatedActionProposedError`` still ends the run as an exception: it
        means the leg is waiting for a person, not that the run broke. It leaves as
        a :class:`RunGatedError`, which adds the steps that were finished (R9-419).

        Args:

            task: The task to execute.
            on_event: Optional async callback for each :class:`RunEvent`.
            user_respond: Optional async callback the loop ``await``\\ s on an
                ask-user step; ``None`` → the loop proceeds with best judgment.
            cancel_token: Optional caller-held cancellation control.
            on_step_usage: Optional async billing callback (Spec M3, T4a) — invoked
                with a :class:`StepUsage` right after each step's model call so the
                caller can meter the step's real cost incrementally and flip
                ``cancel_token`` to cut the run off at the NEXT step boundary on
                exhaustion. NOT an SSE event (stays off the client stream);
                ``None`` → no metering (byte-unchanged for non-billing callers).

        Returns:
            The :class:`Run` with all steps, the final status, and the output.
        """
        persona_id = self._require_persona_id()
        started_at = datetime.now(UTC)
        self.deferred_input_files.clear()  # M1a per-run reset (D-16-2)

        # R1-hard out-of-band bypass (Spec V11, V11-D-5) — the same gate as the chat
        # loop and the voice path. An acute, explicit W1 task takes the persona (and
        # the lock that suppresses crisis-noticing) out of the loop entirely: emit the
        # deterministic safe completion as the run output with NO steps, never running
        # the agentic loop. Agentic output is text (no TTS), so the chat rendering is
        # used. One acute path: bypass.
        safety_verdict = classify_user_message(
            task,
            locale=self._persona.identity.language_default,
            encoder=self._crisis_encoder,
        )
        if safety_verdict.action is InterceptAction.HARD and safety_verdict.completion is not None:
            await self._emit(on_event, RunEvent.started(task))
            run = Run(
                persona_id=persona_id,
                task=task,
                status=RunStatus.COMPLETED,
                steps=[],
                output=safety_verdict.completion.chat_text,
                error=None,
                started_at=started_at,
                finished_at=datetime.now(UTC),
            )
            await finish_in_thread(partial(self._write_episodic_summary, persona_id, run))
            await self._emit(on_event, RunEvent.finished(run))
            return run
        # The care directive for a person in distress, for every prompt of this run whose text
        # they may read. An answer they give during the run can add it.
        self._care_directive = safety_verdict.soft_directive
        # Spec 24 (D-24-4): per-run skill-composition chain (depth cap + cycle
        # detection + shared budget). Reset each run, like deferred_input_files.
        self._composition = SkillCompositionState(budget=self._injector.TOKEN_BUDGET)
        self._loaded_skill_texts = []
        # Spec 21 T07: per-run proactive-question state. Cap is autonomy-scaled
        # (D-21-5: cautious 5 / balanced 3 / decisive 1); resolved from the
        # self_facts learning chain overlay (D-21-8/11). Questions consume a
        # step regardless (D-21-15).
        self._question_registry = QuestionRegistry()
        self._questions_asked = 0
        # Spec W1 (D-W1-11): a fresh ledger per run. Nothing a previous run learned about
        # a tool is true now, so nothing carries over.
        self._ledger = CallLedger()
        # R9-335 review: a stopped compaction never outlives its run.
        self._summary_failures = 0
        level = resolve_autonomy(
            self._persona,
            # A chain read of metadata; the vectors stay in the database (R9-208).
            self._stores["self_facts"].get_all(
                persona_id, include_superseded=True, include_embeddings=False
            ),
        )
        self._question_cap = policy_for(level).questions_per_run
        run_id = ""  # set once we build the Run below
        steps: list[Step] = []
        status = RunStatus.RUNNING
        output: str | None = None
        error: str | None = None
        error_class: str | None = None
        # Bound before the try, because the recall notes are attached below on EVERY path
        # out of the loop and the very read that produces them can be what fails.
        recall_notes: list[MemoryRecallNote] = []

        # `started` first (the run began), then build the initial context — which
        # emits the P2 memory_recall events for the stores it consults (so the recall
        # signals follow `started`, mirroring the chat turn's ordering).
        await self._emit(on_event, RunEvent.started(task))
        try:
            context, recall_notes = await self._build_initial_context(persona_id, task, on_event)

            last_bad_tool: str | None = None  # for the hallucinated-twice escalation (§5.2)
            # Spec W1 (D-W1-41): how many messages each step appended, newest last. The pruner
            # protects whole STEPS, and only the loop knows where one begins: a step that batches
            # six lookups is six or seven messages, and a tail counted in messages would cut the
            # oldest results of a step the model has not been sent yet.
            step_message_counts: list[int] = []
            # part3 F12: the tier the last frame announced, so the stream carries changes
            # and not restatements. ``None`` until step 0 announces the first one.
            announced_tier: str | None = None
            # R9-336: empty steps in a row (synthetic, from ``_step_call``), and whether
            # the run stopped on them.
            empty_streak = 0
            stalled = False

            for step_num in range(self._max_steps):
                if cancel_token is not None and cancel_token.is_cancelled:
                    status = RunStatus.CANCELLED
                    # R9-109: salvage the work before stopping. Max-steps already summarises
                    # (see this loop's ``else`` branch); cancellation is the same situation,
                    # real work done and a terminal condition reached, but it used to discard
                    # everything. In production a task leg is cancelled by its wall-clock box,
                    # and every such leg left ``output`` empty: ~200s and 9 to 19 tool calls of
                    # genuine research, thrown away. Worse, the checkpoint accumulates progress
                    # ONLY from ``run.output``, so an empty output meant leg N+1 inherited
                    # nothing and reran the same searches; the task could never advance.
                    #
                    # Two guards. Cancellation before any step has run has nothing to salvage,
                    # so it must not spend a model call. And a summary that fails must not turn
                    # a salvageable cancellation into an error, so on failure ``output`` stays
                    # None and the run terminates exactly as it did before this change.
                    if steps:
                        output = await self._safe_best_effort_summary(
                            context, step=len(steps) - 1, on_step_usage=on_step_usage
                        )
                    await self._emit(on_event, RunEvent.cancelled(step_num))
                    break

                tier = self._tier_for_step(step_num, steps[-1].type if steps else None)
                backend = self._tiers.get(tier)
                # part3 F12: say which tier this step runs on, before it runs. The run
                # viewer reduces `tier` onto the run header, and it had nothing to reduce
                # from a run: the tier was resolved here, spent on the model call, and
                # recorded only on the finished step, so the badge a watched run showed
                # was blank for the whole run while a reopened one could read it off
                # ``Step.tier_used``. A CHANGE is worth a frame because it is news, the
                # one moment the header would otherwise be wrong; a repeat is not, so a
                # twenty step run on one tier sends one frame rather than twenty
                # restatements of a badge that already says the right thing. Collapsing
                # the repeats is what makes the live sequence equal the sequence a
                # reopened run derives from ``tier_used``.
                if tier != announced_tier:
                    await self._emit(on_event, RunEvent.tier(tier, step=step_num))
                    announced_tier = tier

                await self._emit(on_event, RunEvent.thinking(step_num))
                context_before_step = len(context)
                step_started = time.perf_counter()
                response, came_back_empty = await self._step_call(
                    backend, context, step_num, has_run=bool(steps)
                )
                latency_ms = (time.perf_counter() - step_started) * 1000.0
                tokens = response.usage.total_tokens
                # Spec M3 (T4a): surface this step's real model-call usage for
                # incremental billing. The caller meters + may flip ``cancel_token``;
                # the next iteration's boundary check (top of the loop) then stops the
                # run cleanly, the in-flight step below completes first.
                # R9-296: the model that SERVED the step, from the response's own
                # trace; a chain's ``provider_name`` / ``model_name`` are its primary.
                await _report(on_step_usage, _usage_of(step_num, backend, response))

                if response.tool_calls:
                    step, last_bad_tool, context = await self._handle_tool_calls(
                        step_num,
                        response,
                        backend,
                        context,
                        tier,
                        tokens,
                        latency_ms,
                        last_bad_tool,
                        on_event,
                        steps=steps,
                        on_step_usage=on_step_usage,
                    )
                    steps.append(step)
                elif self._is_ask_user(response):
                    step, context, parked = await self._handle_ask_user(
                        step_num,
                        response,
                        context,
                        tier,
                        tokens,
                        latency_ms,
                        user_respond,
                        on_event,
                    )
                    steps.append(step)
                    if parked:
                        # Spec W1 (D-W1-34): stop cleanly ON the question. The step carries it,
                        # unanswered, and NO output is set: a question is not a deliverable, and
                        # writing one into ``output`` is how the raw marker used to reach the
                        # user's own conclusions.
                        status = RunStatus.AWAITING_USER
                        break
                elif self._is_final(response):
                    output = self._clean_output(response.content)
                    steps.append(
                        Step(
                            type=StepType.FINAL,
                            content=output,
                            tier_used=tier,
                            tokens=tokens,
                            latency_ms=latency_ms,
                        )
                    )
                    status = RunStatus.COMPLETED
                    await self._emit(on_event, RunEvent.completed(step_num, output))
                    break
                else:
                    # Reasoning step: append the assistant text, then a user-role
                    # continuation nudge so the context ends user-role before the
                    # next chat() (Bug fix, no assistant-prefill 400) and the loop
                    # actually progresses toward a tool call or [FINAL].
                    # R9-336: an empty step shows the model a placeholder, never an empty
                    # assistant message (Anthropic answers that with a 400). The Step and
                    # the event below keep the real, empty content.
                    shown = response.content if response.content.strip() else None
                    context = [
                        *context,
                        self._assistant(shown or _EMPTY_STEP_PLACEHOLDER),
                        self._user(_REASONING_CONTINUE_NUDGE),
                    ]
                    steps.append(
                        Step(
                            type=StepType.REASONING,
                            content=response.content,
                            tier_used=tier,
                            tokens=tokens,
                            latency_ms=latency_ms,
                        )
                    )
                    await self._emit(on_event, RunEvent.reasoning(step_num, response.content))

                step_message_counts.append(max(0, len(context) - context_before_step))
                # R9-336: a model that has stopped answering is not nudged to the cap.
                empty_streak = empty_streak + 1 if came_back_empty else 0
                if empty_streak >= _MAX_CONSECUTIVE_EMPTY_STEPS:
                    _logger.warning(
                        "agentic run stopped after {n} empty steps in a row at step {step}; "
                        "ending on the best-effort summary",
                        n=empty_streak,
                        step=step_num,
                    )
                    stalled = True
                    break
                # R9-299: once the token is set the run is ending, and the next boundary
                # salvages it. A compaction started now would only feed that salvage, a
                # paid call for nothing, so it is not started.
                cancelling = cancel_token is not None and cancel_token.is_cancelled
                # R9-335: one budget per step, for the compactor and for the pruner whose
                # default ceiling follows it, so the two can never disagree.
                budget = self._compaction_budget(backend)
                compacted, summary_failed = (
                    (context, False)
                    if cancelling
                    else await self._maybe_compact(
                        context, budget, step=step_num, on_step_usage=on_step_usage
                    )
                )
                if compacted is not context:
                    # The compactor rewrote history into a summary, so the counts no longer
                    # describe this context. What survived IS the recent tail, so treat it as
                    # one step: nothing of it is prunable until the run moves on.
                    context = compacted
                    self._release_dropped_skill_texts(context)
                    step_message_counts = [max(0, len(context) - 1)]
                context, prune_note = await self._maybe_prune(
                    context,
                    step_num,
                    on_event,
                    protect_from=_protected_boundary(context, step_message_counts),
                    budget=budget,
                    # R9-335 review: a failed compaction summary skips this step's
                    # compaction, so the pruner trims at the compaction trigger instead
                    # of the budget and the context still shrinks.
                    at_most=self._compactor.trigger(budget) if summary_failed else None,
                )
                if prune_note is not None and steps:
                    # R9-157: the trim belongs to the step that just ran. This iteration
                    # appended exactly one step, so that is ``steps[-1]``. The step is frozen
                    # by then (it has to be: the loop hands out finished steps), so the note
                    # lands by replacing it rather than by mutating it.
                    steps[-1] = _with_note(steps[-1], prune_note)
            else:
                status = RunStatus.MAX_STEPS_REACHED
                output = await self._end_on_summary(context, steps, on_step_usage)
                await self._emit(on_event, RunEvent.max_steps(self._max_steps, output))
            if stalled:
                # R9-336: the model stopped answering. The run ends as at the step cap:
                # MAX_STEPS_REACHED keeps a best-effort output and is never read as a
                # success (COMPLETED) or as a failure a task leg would retry, rerunning
                # its tool calls (ERROR).
                status = RunStatus.MAX_STEPS_REACHED
                output = await self._end_on_summary(context, steps, on_step_usage)
                await self._emit(on_event, RunEvent.max_steps(len(steps), output))
        except GatedActionProposedError as gate:
            # The A3 approval gate is a control signal, not a failure. The proposal is
            # already recorded durably and the leg parks the task on it, so it is raised
            # again, not recorded as an error. What the run finished goes with it (R9-419):
            # the leg keeps that work for the step after the answer.
            raise RunGatedError(
                gate,
                Run(
                    persona_id=persona_id,
                    task=task,
                    status=RunStatus.CANCELLED,
                    steps=steps,
                    started_at=started_at,
                    finished_at=datetime.now(UTC),
                ),
            ) from gate
        except Exception as exc:  # noqa: BLE001, every terminal outcome is a status (D-06-2)
            # An unrecoverable failure is a terminal outcome like any other, so it ends
            # the same way: a status, a described run, and a step that says WHERE it
            # stopped. Before this, the exception left the loop and the record kept only
            # a run-level message, so a reopened run could not point at the step that
            # broke. What reaches here, in practice:
            #
            #   - the step's model call, a provider 5xx / rate limit / timeout, or
            #     ``AllModelsFailedError`` when every model in the tier is exhausted;
            #   - the tier lookup, when a configured tier resolves to nothing
            #     (``TierNotConfiguredError``);
            #   - the two off-step model calls: the compaction summary and the
            #     best-effort summary at the step cap;
            #   - a tool dispatch whose failure is NOT a result, ``@tool`` bodies never
            #     raise (spec 03 converts them to ``is_error`` results the model recovers
            #     from), so this is a toolbox that raises something the dispatcher does
            #     not already translate;
            #   - the caller's own awaited callbacks: ``user_respond`` and the per-step
            #     billing meter, which cuts a run off when the owner runs out;
            #   - building the step's context: the typed-store reads and skill injection.
            #
            # ``BaseException`` (a cancelled asyncio task, KeyboardInterrupt) is NOT
            # caught: that is the process going away, not a run failing.
            status = RunStatus.ERROR
            error = str(exc)
            error_class = type(exc).__name__
            _logger.error(
                "agentic run failed at step {step} ({cls}): {err}",
                step=len(steps),
                cls=error_class,
                err=error,
            )
            steps.append(Step(type=StepType.ERROR, content=error))
            await self._emit(
                on_event, RunEvent.error(len(steps) - 1, error, error_class=error_class)
            )

        if steps:
            # part3 F10: the recall happened before step 0 existed, and it is run level, so
            # the terminal write (steps, not events) had nothing to carry it and a reopened
            # run could never say which memory the persona read. It belongs to the first
            # step, which is the step that consumed the context it fed. A run that produced
            # no step at all consumed nothing, so there is nothing to claim.
            #
            # A run that broke has a step here too, its ERROR step (R9-180), and it gets the
            # note for the same reason: the persona did read that memory before it died, and
            # a failed run is exactly when someone wants to know what it was working from.
            steps[0] = _with_notes(steps[0], recall_notes)

        run = Run(
            persona_id=persona_id,
            task=task,
            status=status,
            steps=steps,
            output=output,
            error=error,
            error_class=error_class,
            started_at=started_at,
            finished_at=datetime.now(UTC),
        )
        run_id = run.id
        _logger.info("agentic run finished run_id={rid} status={st}", rid=run_id, st=str(status))
        if status is not RunStatus.ERROR:
            # A run that broke has no outcome to remember, and the environment that broke
            # it is the last place to add a write. The failure is recorded on the run.
            await finish_in_thread(partial(self._write_episodic_summary, persona_id, run))
        await self._emit(on_event, RunEvent.finished(run))
        return run

    # ----- step handlers ---------------------------------------------------

    async def _handle_tool_calls(
        self,
        step_num: int,
        response: ChatResponse,
        backend: ChatBackend,
        context: list[ConversationMessage],
        tier: str,
        tokens: int,
        latency_ms: float,
        last_bad_tool: str | None,
        on_event: Callable[[RunEvent], Awaitable[None]] | None,
        *,
        steps: list[Step],
        on_step_usage: Callable[[StepUsage], Awaitable[None]] | None = None,
    ) -> tuple[Step, str | None, list[ConversationMessage]]:
        """Dispatch every tool call this step requested; feed results back (§5.1/§5.2).

        No inner cap (D-06-7): all calls dispatch, then the loop advances. A
        not-allowed / not-registered tool yields ``ToolResult(is_error=True, ...)``
        (D-03-3) the model recovers from; the same bad name twice in a row adds a
        stronger instruction (§5.2).

        R9-317: a tool that calls a model (``text_summarize``) records the call in the
        side-call scope around its dispatch, and each recorded call is reported to the
        run's meter as a ``tool`` usage of this step.

        R9-419: when a call stops for an approval, the calls of this step that had answered
        are added to ``steps`` (the run's working list) before the signal goes on.
        """
        await self._emit(
            on_event,
            RunEvent.tool_calling(
                step_num, list(response.tool_calls), kind_of=self._toolbox.kind_for
            ),
        )
        new_context = list(context)
        if backend.supports_native_tools:
            # Native providers require the assistant's tool_calls to precede the
            # tool results (spec 11 soak finding); carry any narration as content.
            new_context.append(
                self._assistant_with_tool_calls(response.content, list(response.tool_calls))
            )
        elif response.content:
            new_context.append(self._assistant(response.content))

        results: list[ToolResult] = []
        notes: list[StepNote] = []
        bad_tool_this_step: str | None = None
        for call in response.tool_calls:
            # Reported in ``finally``: a toolbox that raises after its model call answered
            # must not lose that call, which the provider has already billed.
            try:
                with side_call_scope() as side_calls:
                    result, note = await self._dispatch(call, step_num=step_num, on_event=on_event)
            except GatedActionProposedError:
                steps.append(
                    Step(
                        type=StepType.TOOL_CALL,
                        tool_calls=list(response.tool_calls[: len(results)]),
                        results=results,
                        notes=notes,
                        tier_used=tier,
                        tokens=tokens,
                        latency_ms=latency_ms,
                    )
                )
                raise
            finally:
                for priced in side_calls.rounds:
                    await _report(on_step_usage, _tool_usage(step_num, priced))
            results.append(result)
            if note is not None:
                # R9-157: the same disclosure the live stream gets, recorded on the step.
                notes.append(note)
            if result.is_error and self._is_unknown_tool(call):
                bad_tool_this_step = call.name
            new_context.append(
                format_tool_result(
                    call,
                    result,
                    provider_name=backend.provider_name,
                    # R9-068: same flag that gated the assistant tool_calls
                    # append above, so the pair cannot disagree.
                    native=backend.supports_native_tools,
                )
            )
            await self._emit(
                on_event,
                RunEvent.tool_result(
                    step_num, call.name, result, kind=self._toolbox.kind_for(call.name)
                ),
            )

        # Inject any activated skills AFTER all tool results, so the tool-result
        # messages stay contiguous (backends expect them grouped) rather than a
        # skill-injection system message landing between two tool results.
        for call, result in zip(response.tool_calls, results, strict=True):
            await self._maybe_inject_skill(call, result, new_context)

        # Hallucinated-twice escalation (§5.2).
        if bad_tool_this_step is not None and bad_tool_this_step == last_bad_tool:
            new_context.append(self._system(_HALLUCINATION_NUDGE))

        step = Step(
            type=StepType.TOOL_CALL,
            tool_calls=list(response.tool_calls),
            results=results,
            notes=notes,
            tier_used=tier,
            tokens=tokens,
            latency_ms=latency_ms,
        )
        return step, bad_tool_this_step, new_context

    async def _handle_ask_user(
        self,
        step_num: int,
        response: ChatResponse,
        context: list[ConversationMessage],
        tier: str,
        tokens: int,
        latency_ms: float,
        user_respond: Callable[[str], Awaitable[str]] | None,
        on_event: Callable[[RunEvent], Awaitable[None]] | None,
    ) -> tuple[Step, list[ConversationMessage], bool]:
        """Ask the user a question and fold their answer back into context (§4.2).

        Spec 21 T07: the question carries 3+1 options (D-21-9), and is bounded by
        the autonomy-scaled per-run cap (D-21-5) + per-run dedup (D-21-6). When
        the cap is exhausted or the question repeats, the loop does NOT pause —
        it proceeds with best judgment (the D-21-18 stated-assumption analogue) —
        but still records an ``ASK_USER`` step (a question consumes a step,
        D-21-15). The model-initiated ``[ASK_USER]`` marker path is preserved.

        Returns:
            The step, the next context, and whether the loop should PARK on this question
            (Spec W1, D-W1-34). Parking needs ``park_on_question`` AND no ``user_respond``
            AND a question that was not suppressed: a capped or repeated question keeps its
            ruled behaviour (proceed with best judgment), so a persona cannot strand its own
            task by asking the same thing forever.
        """
        question = self._strip_marker(response.content, _ASK_USER_MARKER)
        suppressed = self._questions_asked >= self._question_cap or self._question_registry.seen(
            question
        )
        if suppressed:
            _logger.info(
                "agentic proactive question suppressed asked={n} cap={cap}",
                n=self._questions_asked,
                cap=self._question_cap,
            )
            new_context = [
                *context,
                self._assistant(response.content),
                self._user(_NO_CALLBACK_REPLY),
            ]
            return (
                Step(
                    type=StepType.ASK_USER,
                    question=question,
                    user_answer=None,
                    tier_used=tier,
                    tokens=tokens,
                    latency_ms=latency_ms,
                ),
                new_context,
                False,  # capped or repeated: the ruled behaviour is to carry on
            )

        pq = await self._question_author.default(
            question, language=self._persona.identity.language_default
        )
        await self._emit(
            on_event,
            RunEvent.asking_user(
                step_num, question, options=pq.options, allow_free_form=pq.allow_free_form
            ),
        )
        self._questions_asked += 1
        self._question_registry.record(question)
        new_context = [*context, self._assistant(response.content)]
        answer: str | None = None
        parked = False
        if user_respond is not None:
            answer = await user_respond(question)
            new_context = [*self._with_care(new_context, answer), self._user(answer)]
            await self._emit(on_event, RunEvent.user_responded(step_num))
            self._question_registry.record(question, answer)
        elif self._park_on_question:
            # Spec W1 (D-W1-34): the user is reachable, just not right now. Stop here and
            # let the caller park on the question rather than answering it on their behalf.
            parked = True
        else:
            new_context.append(self._user(_NO_CALLBACK_REPLY))
        step = Step(
            type=StepType.ASK_USER,
            question=question,
            user_answer=answer,
            tier_used=tier,
            tokens=tokens,
            latency_ms=latency_ms,
        )
        return step, new_context, parked

    def _with_care(
        self, context: list[ConversationMessage], answer: str
    ) -> list[ConversationMessage]:
        """``context``, its floor with the care directive when ``answer`` shows distress.

        The floor is the one message a compaction never touches, so the directive stays for the
        rest of the run. A clear crisis gets it too: the run is under way and has no fixed reply.
        The encoder alone does not add it: a plain "no" would then colour every step that follows.
        """
        if self._care_directive is not None:
            return context
        verdict = classify_user_message(
            answer,
            locale=self._persona.identity.language_default,
            encoder=self._crisis_encoder,
        )
        directive = verdict.soft_directive
        if directive is None or not verdict.in_distress:
            return context
        self._care_directive = directive
        floor, *rest = context
        return [floor.model_copy(update={"content": f"{floor.content}\n\n{directive}"}), *rest]

    # ----- classification (§4.2; markers primary, heuristic fallback) ------

    def _is_final(self, response: ChatResponse) -> bool:
        return _FINAL_MARKER in response.content

    def _is_ask_user(self, response: ChatResponse) -> bool:
        if _ASK_USER_MARKER in response.content:
            return True
        if self._is_final(response):  # R9-421: marked final is final, question mark or not
            return False
        # Heuristic fallback (D-06-5 / steer #5): a short, tool-call-free response
        # ending in a question. No classifier.
        text = response.content.strip()
        return bool(text) and "?" in text and len(text) <= _ASK_USER_HEURISTIC_MAX_CHARS

    @staticmethod
    def _strip_marker(content: str, marker: str) -> str:
        return content.replace(marker, "").strip()

    @staticmethod
    def _clean_output(text: str) -> str:
        """Strip EVERY control marker from text a person will read (Spec W1, D-W1-34).

        The markers steer the loop; they are not prose. A run that asked a question the cap
        suppressed, or that summarised a context containing one, used to carry the raw
        ``[ASK_USER]`` into its output, from there into the checkpoint's conclusions, and
        from there onto the review page and the task report, where it read as gibberish.
        Stripped once, at the two places an output is set.
        """
        for marker in (_FINAL_MARKER, _ASK_USER_MARKER):
            text = text.replace(marker, "")
        return text.strip()

    # ----- tier policy (D-06-6) --------------------------------------------

    def _tier_for_step(self, step_num: int, last_action: StepType | None) -> str:
        """The tier for this step — the agentic_step policy surface (P9-D-1).

        Spec P9 supersedes the D-06-6 step-grading (first/planning → frontier,
        tool-continuation → mid): every agentic step produces USER-READ run
        output, so all steps route through ``tier_for("agentic_step")``
        (frontier — the Phase 1 gate ruling). ``force_frontier_tier`` (the
        spec §11 marker-mitigation) is retained and now coincides with the
        policy default. ``step_num``/``last_action`` stay in the signature so
        a future non-user-read step class can re-grade without a caller change.
        """
        if self._force_frontier:
            return "frontier"
        del step_num, last_action  # P9: every step is user-read — one surface
        return tier_for("agentic_step")

    # ----- compaction bridge (D-06-4; the loop owns the async pre-compute) --

    async def _maybe_compact(
        self,
        context: list[ConversationMessage],
        budget: int,
        *,
        step: int,
        on_step_usage: Callable[[StepUsage], Awaitable[None]] | None,
    ) -> tuple[list[ConversationMessage], bool]:
        """Compact the step history if it crosses the tier budget (§6, D-06-4).

        The loop predicts compaction, pre-computes the small-tier summary on the
        middle slice (the one ``await``), and hands the compactor the resolved
        string. Never ``asyncio.run()`` in a sync callable. The summary is a paid
        call, so its usage goes to the run's meter like a step's (R9-299).
        ``budget`` is this step's :meth:`_compaction_budget`.

        After :data:`_MAX_CONSECUTIVE_SUMMARY_FAILURES` consecutive failed summaries
        the run stops attempting compaction (logged once, step and count only), so a
        summariser that keeps failing is not paid for and waited on every step; a
        successful summary resets the count.

        Returns:
            The context to carry forward, and whether this step's compaction was
            skipped because its summary failed or compaction is stopped for the run
            (R9-335 review): the context is then returned unchanged and the caller
            prunes at the compaction trigger instead.
        """
        if self._summary_failures >= _MAX_CONSECUTIVE_SUMMARY_FAILURES:
            return context, True
        if not self._compactor.should_compact(context, budget):
            return context, False
        middle = self._compactor.middle_to_summarise(context)
        if not middle:
            return context, False
        summary = await self._summarise(middle, step=step, on_step_usage=on_step_usage)
        if summary is None:
            self._summary_failures += 1
            if self._summary_failures >= _MAX_CONSECUTIVE_SUMMARY_FAILURES:
                _logger.warning(
                    "agentic compaction stopped for the rest of this run; the pruner "
                    "trims at the compaction trigger instead consecutive_failures={count} "
                    "step={step}",
                    count=self._summary_failures,
                    step=step,
                )
            return context, True
        self._summary_failures = 0
        return self._compactor.compact_if_needed(context, budget, summary=summary), False

    def _compaction_budget(self, backend: ChatBackend) -> int:
        """The budget to compact against (R9-314, R9-335).

        Half the smallest window by default (compaction at 40% of it), or the owner's
        override bounded by the usable window; see :mod:`.context_window`.

        A compaction summarises the middle of the context on the background tier, so
        that tier's window bounds the budget as much as the step tier's does. Reading
        that tier is best-effort here: whatever it raises is logged once and counts as
        an unknown window (the conservative bound), never as a failed run.
        """
        summariser: ChatBackend | None
        try:
            summariser = self._tiers.get(tier_for("background"))
        except Exception as exc:  # noqa: BLE001 - sizing a budget must never fail a run
            warn_summariser_unavailable(exc)
            summariser = None
        return compaction_budget(
            backend,
            summariser,
            source=self._metadata_source,
            cost_budget=self._compaction_budget_tokens,
        )

    async def _maybe_prune(
        self,
        context: list[ConversationMessage],
        step_num: int,
        on_event: Callable[[RunEvent], Awaitable[None]] | None,
        *,
        protect_from: int,
        budget: int,
        at_most: int | None = None,
    ) -> tuple[list[ConversationMessage], ContextPrunedNote | None]:
        """Trim old tool results once the step's context gets expensive (Spec W1, D-W1-13).

        Separate from :meth:`_maybe_compact` on purpose: that one summarises history,
        this one keys off cost and only shortens tool output. ``budget`` is the same
        compaction budget; a default pruner's ceiling follows it (R9-335), so it is a
        backstop for what compaction left above the budget, never a trim before
        compaction would fire. ``at_most`` caps the ceiling for this step only: the
        compaction trigger, when this step's compaction summary failed. A pruner given a
        fixed ceiling ignores the budget, and one below the trigger is logged once.

        ``protect_from`` is where the last two steps begin (D-W1-41): a result is never
        trimmed before the model has been sent it whole at least once.

        Returns:
            The context to carry forward, and the note the step records when something was
            actually cut (``None`` otherwise): the durable half of the disclosure that
            the ``context_pruned`` event makes live (R9-157).
        """
        self._pruner.warn_if_preempting(self._compactor.trigger(budget))
        if not self._pruner.should_prune(context, budget=budget, at_most=at_most):
            return context, None
        before = self._pruner.size(context)
        pruned = self._pruner.prune(
            context, protect_from=protect_from, budget=budget, at_most=at_most
        )
        after = self._pruner.size(pruned)
        if after == before:
            return context, None  # nothing was long enough to be worth cutting
        await self._emit(
            on_event,
            RunEvent.context_pruned(step_num, before_tokens=before, after_tokens=after),
        )
        return pruned, ContextPrunedNote(before_tokens=before, after_tokens=after)

    async def _summarise(
        self,
        messages: list[ConversationMessage],
        *,
        step: int,
        on_step_usage: Callable[[StepUsage], Awaitable[None]] | None,
    ) -> str | None:
        """Summarise an excerpt on the background tier (the one async summary call).

        Spec P9: internal compaction — unread — the background surface (small).
        R9-299: the call is reported to the run's meter as a ``compaction`` usage, so
        the owner is charged for it as for a step (D-M3-1).

        R9-335 review: with the budget at half the window this one call can carry
        hundreds of thousands of tokens, so it can fail where small summaries did not.
        A failure costs the step its compaction, never the run: ``None`` is returned
        and the failure logged by error class only (no model ids, no content). A call
        that raised returned no usage, so there is nothing to meter; a paid but empty
        summary is metered, then treated as failed. The meter itself stays outside the
        guard, so a meter that stops the run (credits exhausted) still stops it.
        """
        rendered = "\n".join(f"{m.role}: {m.content}" for m in messages)
        prompt = [self._system(_SUMMARISE_INSTRUCTION), self._user(rendered)]
        try:
            backend = self._tiers.get(tier_for("background"))
            response = await backend.chat(prompt)
        except Exception as exc:  # noqa: BLE001 - a failed summary must not end the run
            _logger.warning(
                "agentic compaction summary failed; skipping compaction this step "
                "step={step} error={error}",
                step=step,
                error=type(exc).__name__,
            )
            return None
        await _report(on_step_usage, _usage_of(step, backend, response, call="compaction"))
        summary = response.content.strip()
        if not summary:
            _logger.warning(
                "agentic compaction summary failed; skipping compaction this step "
                "step={step} error=empty_summary",
                step=step,
            )
            return None
        return summary

    async def _end_on_summary(
        self,
        context: list[ConversationMessage],
        steps: list[Step],
        on_step_usage: Callable[[StepUsage], Awaitable[None]] | None,
    ) -> str:
        """The best-effort summary a run ends on without a final answer, cleaned."""
        return self._clean_output(
            await self._best_effort_summary(
                context, step=len(steps) - 1, on_step_usage=on_step_usage
            )
        )

    async def _step_call(
        self,
        backend: ChatBackend,
        context: list[ConversationMessage],
        step_num: int,
        *,
        has_run: bool,
    ) -> tuple[ChatResponse, bool]:
        """One step's model call; once the run is under way, nothing back is an empty step.

        A model chain raises :class:`EmptyCompletionError` when its model returns nothing
        (after its retries), where a bare backend returned an empty response. Since a lone
        tier backend is a chain of one (R9-336), that raise would end a run that has done
        work as ERROR, and a task leg would retry it and rerun its tool calls. So once a
        step has run, the empty answer is given back as the empty response a bare backend
        returned: the loop takes it as a reasoning step and nudges the model on, bounded
        by ``max_steps``, as it always did. A first step with nothing done still raises.

        Returns:
            The step's response, and whether it is such a stand-in for nothing (the run
            counts those to stop a model that has stopped answering).
        """
        try:
            return await backend.chat(context, tools=self._toolbox.get_specs()), False
        except EmptyCompletionError as exc:
            if not has_run:
                raise
            _logger.warning(
                "agentic step {step} came back empty; continuing as a reasoning step",
                step=step_num,
            )
            empty = ChatResponse(
                content="",
                tool_calls=[],
                usage=TokenUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0),
                model=exc.context.get("model", backend.model_name),
                provider=exc.context.get("provider", backend.provider_name),
                latency_ms=0.0,
            )
            return empty, True

    async def _safe_best_effort_summary(
        self,
        context: list[ConversationMessage],
        *,
        step: int,
        on_step_usage: Callable[[StepUsage], Awaitable[None]] | None,
    ) -> str | None:
        """:meth:`_best_effort_summary`, but a failure yields ``None`` instead of raising.

        Used on the cancellation path (R9-109), where the run is already ending and the
        summary is pure upside: salvaging ~200s of tool work is worth one extra model
        call, but a failed salvage must never convert a cancellation into an error, and
        cancellation is exactly when the environment is least healthy (a tripped
        wall-clock box, a draining worker). Max-steps keeps the unguarded call, because
        there the summary IS the deliverable and a failure should surface.

        R9-299: the call is metered like a step. A meter that raises here is logged and
        the salvage is kept: the model has already been paid for the summary, and
        dropping it would cost the owner the work as well as the call.
        """
        try:
            backend, response = await self._best_effort_summary_call(context)
        except Exception as exc:  # noqa: BLE001 - salvage is strictly optional
            _logger.info(
                "cancellation summary failed; ending without one ({error})", error=str(exc)
            )
            return None
        await self._report_summary(step, backend, response, on_step_usage)
        return response.content.strip()

    async def _best_effort_summary(
        self,
        context: list[ConversationMessage],
        *,
        step: int,
        on_step_usage: Callable[[StepUsage], Awaitable[None]] | None,
    ) -> str:
        """Best-effort summary at max-steps, generated on the frontier tier (§4.1).

        R9-299: reported to the run's meter as a ``summary`` usage. The model call itself
        is unguarded (a failure surfaces, as before), but a meter that raises is logged
        and the summary is kept, as on the cancellation path: it is the run's
        deliverable and the model has already been paid for it.

        R9-336: a summary that comes back empty is not a failure. A bare backend returned
        it as an empty summary and the run ended MAX_STEPS_REACHED; a model chain (which
        a lone tier backend now is) raises :class:`EmptyCompletionError` instead, and the
        run keeps ending MAX_STEPS_REACHED, with no summary.
        """
        try:
            backend, response = await self._best_effort_summary_call(context)
        except EmptyCompletionError:
            _logger.warning("best-effort summary came back empty; ending without one")
            return ""
        await self._report_summary(step, backend, response, on_step_usage)
        return response.content.strip()

    @staticmethod
    async def _report_summary(
        step: int,
        backend: ChatBackend,
        response: ChatResponse,
        on_step_usage: Callable[[StepUsage], Awaitable[None]] | None,
    ) -> None:
        """Meter a best-effort summary; a meter that raises never costs the summary."""
        try:
            await _report(on_step_usage, _usage_of(step, backend, response, call="summary"))
        except Exception as exc:  # noqa: BLE001 - the summary outlives its meter
            _logger.warning(
                "best-effort summary could not be metered; keeping it ({error})",
                error=str(exc),
            )

    async def _best_effort_summary_call(
        self, context: list[ConversationMessage]
    ) -> tuple[ChatBackend, ChatResponse]:
        """The best-effort summary's model call, and the backend it went to."""
        try:
            backend = self._tiers.get("frontier")
        except TierNotConfiguredError:
            backend = self._tiers.get("mid")
        rendered = "\n".join(f"{m.role}: {m.content}" for m in context)
        instruction = (
            "The task did not complete within the step budget. Summarise what was "
            "accomplished and what remains, as a best-effort partial result."
        )
        if self._care_directive is not None:
            instruction = f"{instruction}\n\n{self._care_directive}"
        prompt = [self._system(instruction), self._user(rendered)]
        return backend, await backend.chat(prompt)

    # ----- use_skill intercept (D-04-10 / D-06-9) --------------------------

    def _emit_skill_audit(
        self,
        spec: SkillSpec,
        action: AuditAction,
        consent_state: str,
        section: SkillSection | None = None,
    ) -> None:
        """Emit exactly one skill AuditEvent (S1-D-7); ``None`` sink ⇒ no-op, inert."""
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
        except Exception:  # noqa: BLE001 — audit must never break the run
            _logger.warning("skill audit emit failed skill={s}", s=spec.name)

    def _consent_ok(self, spec: SkillSpec) -> bool:
        """Whether ``spec`` may be injected under the enable-time consent gate (S1-D-6)."""
        if not spec.trust.requires_consent:
            return True
        content_hash = spec.provenance.content_hash if spec.provenance else ""
        return self._skill_consent.is_enabled(
            self._persona.persona_id or "", spec.name, content_hash or ""
        )

    async def _maybe_inject_skill(
        self,
        call: ToolCall,
        result: ToolResult,
        context: list[ConversationMessage],
    ) -> None:
        """If a ``use_skill`` call succeeded, inject the skill content into context.

        Spec 24 (D-24-4): activations are subject to the per-run composition
        chain — depth cap, cycle detection, shared budget. Cycle/depth refusals
        and budget skips append an informative system message instead (the run
        proceeds); the first skill goes through the per-skill injector, a
        composed skill (already shown to fit) is appended verbatim.

        Spec S1 (S1-D-6/D-7): the enable-time consent gate runs FIRST — an
        above-threshold skill without granted consent is refused (audited
        ``SKILL_REFUSED``, the run proceeds) and never touches the budget. A
        successful injection is audited ``SKILL_INJECTED``.
        """
        if call.name != "use_skill" or result.data is None or "skill_name" not in result.data:
            return
        name = str(result.data["skill_name"])
        spec = self._skills_by_name.get(name)
        if spec is None:
            return
        section = result.data.get("section")
        # S4: a section belongs to an active skill, so reading one from a skill that is not
        # active yet activates it first.
        if section is None or name not in self._composition.chain:
            await self._inject_skill(spec, context)
        if section is not None and name in self._composition.chain:
            self._inject_section(spec, str(section), context)

    async def _inject_skill(self, spec: SkillSpec, context: list[ConversationMessage]) -> None:
        """Append the skill's front page, or the reason it was not activated."""
        name = spec.name
        if not self._consent_ok(spec):
            self._emit_skill_audit(spec, AuditAction.SKILL_REFUSED, "refused_no_consent")
            _logger.info("skill activation refused: no consent skill={s}", s=name)
            context.append(
                self._system(
                    f"Skill '{name}' was not activated: it is an untrusted skill that has "
                    "not been approved for this persona."
                )
            )
            return
        try:
            admission = self._composition.admit(name, content_tokens=spec.content_token_count)
        except (SkillCycleError, SkillCompositionDepthError) as exc:
            _logger.info("skill composition refused reason={r}", r=type(exc).__name__)
            context.append(self._system(f"Skill '{name}' was not activated: {exc}."))
            return
        if admission is AdmissionResult.SKIPPED_BUDGET:
            context.append(
                self._system(
                    f"Skill '{name}' was not activated: the skill budget is exhausted. "
                    "Continue with the instructions already loaded."
                )
            )
            return
        content = (
            await self._injector.inject(spec) if self._composition.depth == 1 else spec.content
        )
        tokens = count_tokens(content)
        self._composition.record_injected(tokens)
        self.deferred_input_files.extend(collect_skill_supplements(spec))
        # Spec S1 (S1-D-2, the headline hole-closer): the agentic loop appends
        # activated-skill content as a SYSTEM-role message — which would hand raw
        # skill content system authority ABOVE the subordination. We append it
        # SELF-FRAMED instead: the authority preamble + the nonce-delimited
        # envelope ride inline (there is no single governing preamble for an
        # appended message), so the skill content is explicitly demoted to
        # advisory-subordinate even while it rides a system message. Without this
        # the guard is silently bypassed on the agentic path.
        guarded = self_framed(content, trust=spec.trust, nonce=self._nonce_source())
        self._emit_skill_audit(
            spec, AuditAction.SKILL_INJECTED, injection_consent_state(spec.trust)
        )
        message = f"Activated skill '{name}'.\n\n{guarded}"
        context.append(self._system(message))
        self._loaded_skill_texts.append(LoadedSkillText(message, name, tokens, is_section=False))

    def _inject_section(
        self, spec: SkillSpec, name: str, context: list[ConversationMessage]
    ) -> None:
        """Append one section of an active skill under the same gate, guard and audit (Spec S4)."""
        section = find_section(spec, name)
        if not self._consent_ok(spec):
            self._emit_skill_audit(spec, AuditAction.SKILL_REFUSED, "refused_no_consent", section)
            context.append(
                self._system(
                    f"Section '{name}' was not loaded: skill '{spec.name}' has not been "
                    "approved for this persona."
                )
            )
            return
        read = read_skill_section(
            spec,
            name,
            injector=self._injector,
            state=self._composition,
            is_loaded=lambda text: any(text in str(m.content) for m in context),
        )
        if read.refusal is not None:
            self._emit_skill_audit(spec, AuditAction.SKILL_REFUSED, read.refusal, section)
        if read.content is None:
            context.append(self._system(read.message or ""))
            return
        # Self-framed for the same reason as the front page above (S1-D-2).
        guarded = self_framed(read.content, trust=spec.trust, nonce=self._nonce_source())
        self._emit_skill_audit(
            spec, AuditAction.SKILL_INJECTED, injection_consent_state(spec.trust), section
        )
        context.append(self._system(guarded))
        self._loaded_skill_texts.append(
            LoadedSkillText(guarded, spec.name, read.tokens, is_section=True)
        )

    def _release_dropped_skill_texts(self, context: list[ConversationMessage]) -> None:
        """Give back the budget of skill text that a compaction took out of ``context``.

        The summary keeps none of it word for word, so the model may load it again (Spec S4).
        """
        present = {m.content for m in context if isinstance(m.content, str)}
        for text in self._loaded_skill_texts:
            if text.message in present:
                continue
            if text.is_section:
                self._composition.release_section(tokens=text.tokens)
            else:
                self._composition.release(text.skill, tokens=text.tokens)
        self._loaded_skill_texts = [t for t in self._loaded_skill_texts if t.message in present]

    # ----- dispatch + error recovery (§5.1/§5.2) ---------------------------

    async def _dispatch(
        self,
        call: ToolCall,
        *,
        step_num: int = -1,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
    ) -> tuple[ToolResult, CallSkippedNote | None]:
        """The one door a tool call goes through: the guards, then the tool itself.

        Three things can answer a call without running it. A call the provider truncated
        mid-JSON gets actionable guidance (dispatching it with empty args yields a cryptic
        "Field required" and an identical-retry loop). A repeat of a call that already
        failed, and an allowlisted read that already succeeded, are answered from the
        run's ledger (Spec W1, D-W1-11). Everything else reaches :meth:`_dispatch_now`.

        Returns:
            The result the model receives, and the note the step records when a guard
            answered the call instead of dispatching it (``None`` otherwise). The note
            rides the step into the durable record, so a run opened after the fact
            discloses the skip exactly as a run watched live does (R9-157).
        """
        from persona.schema.tools import truncated_tool_call_message

        if call.truncated:
            return (
                ToolResult(
                    tool_name=call.name,
                    call_id=call.call_id,
                    is_error=True,
                    content=truncated_tool_call_message(call.name),
                ),
                None,
            )

        # Spec W1 (D-W1-11): the ledger answers before anything is dispatched. A repeat of
        # a call that already failed gets the original error plus the instruction to change
        # something; an allowlisted read that already succeeded gets its stored result. Both
        # cost nothing, and the trace says so.
        hit = self._ledger.check(call)
        if hit is not None:
            await self._emit(
                on_event, RunEvent.call_skipped(step_num, tool=call.name, guard=hit.kind)
            )
            return hit.result, CallSkippedNote(tool=call.name, guard=hit.kind)

        result = await self._dispatch_now(call, step_num=step_num, on_event=on_event)
        self._ledger.remember(call, result)
        return result, None

    async def _dispatch_now(
        self,
        call: ToolCall,
        *,
        step_num: int,
        on_event: Callable[[RunEvent], Awaitable[None]] | None,
    ) -> ToolResult:
        """Run the tool, converting structural failures to is_error results.

        A not-allowed / not-registered tool raises (spec 03); we convert to
        ``ToolResult(is_error=True, content=...)`` so the model can recover
        (D-03-3 — ``tool_name`` is required on the synthesised result). A tool
        that runs but fails already returns ``is_error=True`` and is returned
        unchanged.

        P2: dispatch routes through :func:`dispatch_with_activity` so each call emits a
        paired ``activity_start``/``activity_end`` at ``step_num`` when ``on_event`` is
        present (the live "using <X>…" state + trail). The existing ``tool_result`` keeps
        emitting additively during the migration (P2-D-3 keep-both).
        """
        from persona.errors import ToolExecutionError, ToolNotAllowedError

        # Lazy import: persona_runtime.activity imports persona_runtime.agentic.events,
        # which pulls persona_runtime.agentic.__init__ → this module; a top-level import
        # would be a partially-initialised cycle. Imported here (like the errors above).
        from persona_runtime.activity import dispatch_with_activity

        try:
            return await dispatch_with_activity(
                self._toolbox, call, on_event=on_event, step=step_num
            )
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

    def _is_unknown_tool(self, call: ToolCall) -> bool:
        return not self._toolbox.is_allowed(call.name)

    # ----- episodic write-back (D-06-8; the approved skill-candidate tag) --

    def _write_episodic_summary(self, persona_id: str, run: Run) -> None:
        """Write one combined episodic chunk tagging the run as a skill candidate.

        D-06-8: the metadata lets a future spec 13 find agentic-run entries
        without a retroactive migration. ``PersonaChunk.metadata`` is
        ``dict[str, str]`` — ``tools_used`` is a comma-joined sorted set, ``steps``
        is stringified.
        """
        store = self._stores["episodic"]
        # Minted uuidv7 id (K8-D-6) — the former store-count index was an
        # O(N) read per write and raced under concurrent writers.
        chunk_id = mint_chunk_id(persona_id, "episodic")
        now = datetime.now(UTC)
        tools_used = sorted({call.name for step in run.steps for call in step.tool_calls})
        store.write(
            persona_id,
            [
                PersonaChunk(
                    id=chunk_id,
                    text=f"TASK: {run.task}\n\nOUTCOME: {run.output or '(no output)'}",
                    metadata={
                        "source": "agentic_run",
                        "run_id": run.id,
                        "task": run.task,
                        "tools_used": ",".join(tools_used),
                        "steps": str(len(run.steps)),
                        "status": str(run.status),
                    },
                    created_at=now,
                    provenance=ChunkProvenance(
                        source=WriteSource.SYSTEM,
                        logical_id=chunk_id,
                        version=1,
                        written_at=now,
                        written_by="agentic.run",
                    ),
                ),
            ],
            source=WriteSource.SYSTEM,
            written_by="agentic.run",
        )

    # ----- context construction --------------------------------------------

    async def _build_initial_context(
        self,
        persona_id: str,
        task: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
    ) -> tuple[list[ConversationMessage], list[MemoryRecallNote]]:
        """Build the floor: ONE system message (persona block + agentic framing) + task.

        The persona prompt is assembled by the reused ``PromptBuilder`` (D-06-9);
        the agentic instructions are appended into the same floor system message
        so ``context[0]`` is the compactor's whole invariant (D-06-5). The task is
        the trailing user message.

        P2 (memory_recall bridge): runs now emit a ``memory_recall`` event per typed
        store consulted for the initial context — parity with the chat loop
        (``loop.py``), which was the only surface emitting it (Spec 35 D-35-4). Emitted
        at ``step=-1`` (run-level, mirroring the chat turn) since the recall feeds the
        run's whole initial context, before the first step.

        Returns:
            The floor context, and the same recall as :class:`MemoryRecallNote` values for
            the caller to record on the run's first step (part3 F10). The live event is
            what a watched run renders; the note is what a reopened one reads, and the two
            are built from one walk over the stores so they cannot disagree.
        """
        retrieved = self._retrieve(persona_id, task)
        recall_notes = [
            MemoryRecallNote(store=store, count=len(getattr(retrieved, store)))
            for store in _RECALL_ORDER
        ]
        if on_event is not None:
            for note in recall_notes:
                await on_event(RunEvent.memory_recall(-1, note.store, note.count))
        skill_index = render_skill_index(self._scanned_skills)
        built = self._builder.build(
            self._persona,
            retrieved,
            [],
            skill_index,
            task,
            max_tokens=_DEFAULT_MAX_TOKENS,
            safety_directive=self._care_directive,
        )
        # built == [system, task_user]; merge the agentic instructions into the
        # system message so the floor is a single context[0].
        system = built[0]
        floor = ConversationMessage(
            role="system",
            content=f"{system.content}\n\n{_AGENTIC_INSTRUCTIONS}\n\nTASK: {task}",
            created_at=datetime.now(UTC),
        )
        return [floor], recall_notes

    def _retrieve(self, persona_id: str, task: str) -> RetrievedContext:
        identity = self._stores["identity"].get_all(persona_id)
        self_facts = self._stores["self_facts"].query(persona_id, task, _RETRIEVE_TOP_K)
        worldview = self._stores["worldview"].query(persona_id, task, _RETRIEVE_TOP_K)
        episodic = self._stores["episodic"].query(persona_id, task, _RETRIEVE_TOP_K)
        return RetrievedContext(
            identity=identity,
            self_facts=self_facts,
            worldview=worldview,
            episodic=episodic,
        )

    # ----- small helpers ----------------------------------------------------

    @staticmethod
    def _system(text: str) -> ConversationMessage:
        return ConversationMessage(role="system", content=text, created_at=datetime.now(UTC))

    @staticmethod
    def _user(text: str) -> ConversationMessage:
        return ConversationMessage(role="user", content=text, created_at=datetime.now(UTC))

    @staticmethod
    def _assistant(text: str) -> ConversationMessage:
        return ConversationMessage(role="assistant", content=text, created_at=datetime.now(UTC))

    @staticmethod
    def _assistant_with_tool_calls(text: str, calls: list[ToolCall]) -> ConversationMessage:
        """The assistant message that issued tool_calls — required to precede the
        tool results for native providers (spec 11 soak finding)."""
        return ConversationMessage(
            role="assistant", content=text, created_at=datetime.now(UTC), tool_calls=calls
        )

    async def _emit(
        self,
        on_event: Callable[[RunEvent], Awaitable[None]] | None,
        event: RunEvent,
    ) -> None:
        if on_event is not None:
            await on_event(event)

    def _require_persona_id(self) -> str:
        pid = self._persona.persona_id
        if pid is None:
            msg = "persona_id is required for the agentic loop"
            raise ValueError(msg)
        return pid
