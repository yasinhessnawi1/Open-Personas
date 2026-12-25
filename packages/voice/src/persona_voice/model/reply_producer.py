"""The persona-conditioned voice ModelReplyProducer (spec V5 T4 + T7).

This fills V4's ``ModelReplyProducer`` seam (``async __call__(final_transcript)
-> AsyncIterator[str]``) with the real generation: the model V4 invokes per turn
is Persona's tier-routed, persona-conditioned, streaming model — the same
conditioning as the text persona (criteria 1+2; the §8 persona-bypass line), not
a thin voice prompt.

One turn:

1. build the full persona-conditioned prompt via :class:`VoicePromptAssembler`
   (shared ``PromptBuilder`` + retrieval — D-V5-6, no bypass);
2. choose the tier (rule-based, instant — Spec 05) and, within it, the best model
   meeting the voice first-token-latency gate via :class:`VoiceRoutingPolicy`
   (D-V5-2); reorder the tier backend so the chosen model is primary (the Spec 23
   ``reorder_primary`` seam, mirroring the text loop);
3. stream the reply token-by-token from ``ChatBackend.chat_stream`` straight into
   V3 — only ``chunk.delta`` (spoken text) is yielded; ``chunk.reasoning`` is
   never forwarded (the practical "force non-reasoning" for voice, D-V5-2);
4. tools (T7, D-V5-4/5, the conservative-conversational v1): the voice-viable +
   deferred subset is offered to the model. A **voice-viable** tool call is
   narrated with a first-class preamble ("let me look that up"), run under a hard
   latency bound, and its result fed back for one re-prompt (one tool round — the
   conservative v1, not the text loop's multi-round sub-loop). A **deferred**
   (heavy) tool call is acknowledged in voice and emitted as a
   :class:`DeferredArtifact` intent to be produced off the live path (F5);
5. first-token latency is stamped once per turn, at the first spoken delta, into
   the shared :class:`~persona_runtime.routing.FirstTokenLatencyTracker` (the
   D-V5-2 routing refinement + the same number Spec 18 records). That tracker is
   this measurement's consumer. The VoiceLog ``llm_first_token_at`` anchor is NOT
   stamped here (R9-189): it is stamped at the streaming loop's token tee, the one
   boundary every turn path crosses (the R1-hard safety bypass and a gate-owned
   origination turn below never reach this generation stream, and neither do the
   narrated tool lines), so the record has one writer and no blank turns.

Cancellation (R-V5-4, verified in T5): the generator is a plain ``async for`` over
``chat_stream``; when V4 cancels the consuming task on barge-in the
``CancelledError`` propagates into ``chat_stream`` whose ``async with`` provider
stream closes cleanly — no fire-and-forget escapes this scope.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from persona.logging import get_logger
from persona.schema.conversation import ConversationMessage
from persona.schema.tools import ToolCall
from persona.tools import format_tool_result
from persona_runtime.activity import dispatch_with_activity
from persona_runtime.agentic.events import RunEvent
from persona_runtime.emotional import ConvertMode, FeelingTagConverter
from persona_runtime.graph_voice import (
    drop_graph_retrieval,
    start_graph_retrieval,
    take_graph_if_ready,
)
from persona_runtime.graph_window import set_recent_window_from_messages
from persona_runtime.routing import RoutingContext, classifiers
from persona_runtime.routing.model_selection import (
    first_token_sample_model,
    reorder_primary,
    served_identity,
)
from persona_runtime.safety_intercept import InterceptAction, classify_user_message
from persona_runtime.schedule_claim import (
    SCHEDULE_CLAIM_LEXICON_VERSION,
    detect_schedule_claim,
    render_schedule_correction,
)

from persona_voice.model.expressivity import VoiceExpressivity, resolve_expressivity
from persona_voice.model.history import VoiceHistoryCompactor
from persona_voice.model.origination_gate import DelegatedTurnIntent, VoiceOriginationDecision
from persona_voice.model.prompt_assembler import VoicePromptAssembler
from persona_voice.model.routing import VoiceRoutingPolicy
from persona_voice.model.tools import (
    DEFAULT_VOICE_TOOL_TIMEOUT_S,
    DeferredArtifact,
    VoiceToolDisposition,
    VoiceToolNarrator,
    VoiceToolPolicy,
    run_tool_with_latency_bound,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable

    from persona.backends import ChatBackend
    from persona.backends.types import BackendAttempt, ServedCall, StreamChunk, ToolSpec

    from persona_voice.billing import VoiceTurnBillingMeter
    from persona_voice.loop.streaming import Transcript
    from persona_voice.model.memory import VoiceTurnRecorder
    from persona_voice.model.turn_context import VoiceTurnContext

__all__ = ["VoiceModelReplyProducer"]

_logger = get_logger("voice.reply_producer")

_DEFAULT_MAX_TOKENS = 4096
#: R9-128: the origination gate awaits its model judge ON the live path. A slow
#: small-tier model made a caller wait 14.7s for first audio on a cue-matching turn.
#: Past this budget the ask is handled as ordinary conversation.
GATE_BUDGET_S: float = 4.0


def _failed_tries(served: ServedCall | None) -> tuple[BackendAttempt, ...]:
    """A call's failed tries that reported tokens: the meter charges them (D-ORCH-11-18-s)."""
    if served is None:
        return ()
    return served.charged_failed_tries()


def _is_reply_payload(chunk: StreamChunk) -> bool:
    """Whether ``chunk`` carries part of an actual reply (R9-214).

    The same rule the multi-model chain commits to a backend on (R9-033): a
    non-whitespace text delta or a tool-call delta. Usage-only finals, reasoning and
    whitespace are not a reply, so they never mark a model as having answered.
    """
    return bool(chunk.delta.strip()) or chunk.tool_call_delta is not None


@dataclass(frozen=True, slots=True)
class _Speech:
    """One piece of text this producer hands to speech, and who wrote it (R9-343).

    ``scripted`` is ``False`` for the model's own words and ``True`` for a line the
    producer writes itself: the safety completion, the origination gate's lines, the
    schedule-claim correction and the narrated tool lines. Both are required, so a new
    line cannot be yielded without saying which it is, and every piece reaches speech
    through :meth:`VoiceModelReplyProducer._metered`, the one place characters are noted.
    """

    text: str
    scripted: bool


@dataclass
class _RoundTiming:
    """Per-turn first-token bookkeeping.

    ``t_start`` is re-read at the start of every round (a tool round and its
    re-prompt are measured separately); ``notified`` is turn-scoped, so the
    latency tracker gets exactly one sample per turn, from the first round that
    actually speaks.
    """

    t_start: float
    notified: bool = False
    #: The turn this round belongs to, which records the model that served it.
    turn: _TurnServed | None = None


@dataclass
class _TurnServed:
    """The ``(provider, model)`` that answered ONE turn (R9-223, the voice log race).

    Created per turn in ``__call__`` and carried by the turn's own stream, so a cut
    turn whose ``finally`` runs after the next turn has started still reads its own
    model, not the next turn's ``None``.
    """

    served: tuple[str, str] | None = None


class _TurnStream:
    """One turn's spoken-token stream, carrying the model that served that turn.

    Satisfies the streaming loop's ``ServedModelReporter`` seam on the stream itself,
    so the ``voice turn ended`` line reads the turn it closes (R9-223).
    """

    def __init__(self, turn: _TurnServed, tokens: AsyncGenerator[str, None]) -> None:
        self._turn = turn
        self._tokens = tokens

    def __aiter__(self) -> _TurnStream:
        return self

    async def __anext__(self) -> str:
        return await self._tokens.__anext__()

    async def aclose(self) -> None:
        """Close the underlying generator (its ``finally`` runs now, not at GC)."""
        await self._tokens.aclose()

    def served_model(self) -> tuple[str, str] | None:
        """This turn's served pair; ``None`` when no model spoke. Never raises."""
        return self._turn.served


class VoiceModelReplyProducer:
    """Persona-conditioned, tier-routed, streaming, cancellable voice generation.

    Constructed once per voice session over a :class:`VoiceTurnContext`. Satisfies
    V4's ``ModelReplyProducer`` Protocol; V4 invokes it per turn and cancels it on
    barge-in.

    Args:
        context: The session-bound runtime collaborators.
        routing_policy: The voice first-token-latency routing policy (D-V5-2); a
            default :class:`VoiceRoutingPolicy` is built if omitted.
        tool_policy: The voice-tools scope policy (D-V5-4); default built if omitted.
        narrator: The preamble-as-contract narrator (D-V5-5); default if omitted.
        tool_timeout_s: Hard wall-clock bound for a live voice tool (D-V5-4).
        deferred_artifact_listener: Optional callback notified when a deferred
            (heavy) tool is acknowledged in voice — the off-path F5 intent
            (D-V5-4-f5-artifact-shape). MUST NOT raise.
        async_artifact_listener: Optional fire-and-forget hook (V10 T3,
            V10-D-X-async-lane) — the off-turn production lane's ``submit``. When
            present, an ``ASYNC_ARTIFACT`` call (e.g. ``generate_image``) is
            acknowledged inline and handed to the lane (render-when-ready +
            floor-gated narration); when absent the call falls back to the
            deferred acknowledgement so it is never stranded. MUST NOT raise.
        on_event: Optional async sink for granular activity events (V10 T1,
            V10-D-X-producer-sink). When present, a live voice tool dispatches
            through P2's shared :func:`dispatch_with_activity` seam, so each call
            emits a paired ``activity_start``/``activity_end`` :class:`RunEvent`
            in the SAME vocabulary chat/runs use — the voice transport (the
            LiveKit data channel) carries it instead of SSE, but the events are
            identical (no parallel voice event format — the one thing P2 forbids).
            ``None`` (the default) keeps the bare ``toolbox.dispatch`` path,
            byte-identical to V5 — no instrumentation cost, no talk-only
            regression (acceptance #6).
        bill_scripted_speech: Whether the lines the producer writes itself are charged
            with their turn (R9-343): ``True`` on a paid plan, ``False`` (the default)
            on a free plan. The model's own words are charged either way.
        clock: UTC-now provider (injected for deterministic tests).
    """

    def __init__(
        self,
        context: VoiceTurnContext,
        *,
        routing_policy: VoiceRoutingPolicy | None = None,
        tool_policy: VoiceToolPolicy | None = None,
        narrator: VoiceToolNarrator | None = None,
        tool_timeout_s: float = DEFAULT_VOICE_TOOL_TIMEOUT_S,
        deferred_artifact_listener: Callable[[DeferredArtifact], None] | None = None,
        async_artifact_listener: Callable[[ToolCall], None] | None = None,
        expressivity_listener: Callable[[VoiceExpressivity | None], None] | None = None,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        turn_recorder: VoiceTurnRecorder | None = None,
        delegation_listener: Callable[[DelegatedTurnIntent], None] | None = None,
        turn_meter: VoiceTurnBillingMeter | None = None,
        bill_scripted_speech: bool = False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._ctx = context
        self._assembler = VoicePromptAssembler(context)
        self._routing = routing_policy or VoiceRoutingPolicy()
        self._history = VoiceHistoryCompactor(context.history_manager)
        self._tool_policy = tool_policy or VoiceToolPolicy()
        self._narrator = narrator or VoiceToolNarrator()
        self._tool_timeout_s = tool_timeout_s
        self._deferred_listener = deferred_artifact_listener
        # V10 T3 (V10-D-X-async-lane): the off-turn production lane's submit hook.
        # When present, an ASYNC_ARTIFACT call (e.g. generate_image) is handed to
        # the lane (render-when-ready + floor-gated narration) instead of being
        # acknowledged-and-deferred; when absent it falls back to the deferred
        # acknowledgement (never strands). Fire-and-forget, like the deferred one.
        self._async_artifact_listener = async_artifact_listener
        # V12 T3 (V12-D-2/D-4): the per-utterance expressivity hook. When present, the
        # persona's first declared feeling-tag (captured off the STRIP converter, still
        # stripped from the spoken audio) is resolved to a VoiceExpressivity and handed
        # to the TTS side, which drives Cartesia's generation_config (V12-D-1). Absent ⇒
        # today's flat read. Fire-and-forget + guarded (V12-D-5): it must never break the
        # spoken stream, so a raising listener degrades to flat, never to a broken turn.
        self._expressivity_listener = expressivity_listener
        # V10 T1 (V10-D-X-producer-sink): the activity-event sink. When present,
        # tool dispatch routes through P2's ``dispatch_with_activity`` seam.
        self._on_event = on_event
        # The unified-memory recorder (T8). The producer notes this turn's user
        # transcript so the recorder can correlate it with the heard reply on
        # commit (D-V5-X-memory-write-on-commit); the actual write happens on V4's
        # on_reply_committed, never here (no speculative mid-stream write).
        self._turn_recorder = turn_recorder
        # A9 (A9-D-5/D-7): the delegation sink. When the origination gate confirms a spoken
        # task/schedule ask, the confirmed VERBATIM ask is handed here to be delegated to the
        # chat pipeline (the durable ``delegated_turn`` job — T4). ``None`` ⇒ the gate still runs
        # (echo/confirm for the ear) but nothing is delegated (T3 placement; T4 wires it live).
        self._delegation_listener = delegation_listener
        # Spec M3 (T6b-1): the per-turn owner-billing meter. When present, the
        # producer feeds it this turn's real metered quantities as they occur —
        # characters sent to TTS (each spoken chunk) + the model round's token
        # usage (the final stream chunk) — for the off-loop deduct the turn
        # recorder fires on commit. ``None`` ⇒ unmetered voice (byte-identical to
        # pre-M3): the feed calls are simply skipped.
        self._turn_meter = turn_meter
        # R9-343 (D-OWNER-12-08-b): whether the characters of the lines this producer
        # writes itself are charged. ``True`` on a paid plan; ``False`` on a free plan,
        # which pays exactly what it paid before. The model's own words are noted either
        # way, as they always were. ``False`` by default, so a meter wired without a plan
        # decision never charges a free caller for them.
        self._bill_scripted_speech = bill_scripted_speech
        self._clock = clock or (lambda: datetime.now(UTC))
        # Rotates the preamble across turns so the filler is not robotic (D-V5-5).
        self._preamble_index = 0
        # R9-214: the (provider, model) that answered the CURRENT turn, read by the
        # streaming loop for its turn-ended line. Mutable by design: cleared when a turn
        # starts and set when a model round commits, so ``None`` means no model spoke.
        self._served_model: tuple[str, str] | None = None

    def served_model(self) -> tuple[str, str] | None:
        """Return the ``(provider, model)`` that answered the current turn, if any.

        Satisfies the streaming loop's ``ServedModelReporter`` seam (R9-214). The pair
        is resolved from the tier's fallback chain, so a turn a fallback answered names
        the fallback, not the primary. ``None`` when no model round produced a reply
        this turn: the safety bypass, an origination takeover, or a stall or failure
        before the first reply chunk. On a tool turn it names the last round that spoke,
        the same last-round attribution the text loop's TurnLog uses.
        """
        return self._served_model

    def set_turn_meter(
        self, meter: VoiceTurnBillingMeter, *, bill_scripted_speech: bool = False
    ) -> None:
        """Late-bind the per-turn billing meter (Spec M3, T6b-1).

        The composition root builds the meter after the STT/TTS backends exist
        (their served provider identities feed the pricing), but the producer is
        constructed earlier — so the runner injects it here, before ``run()`` fires
        the first turn (the same late-binding posture as the broadcaster/lane holders).

        ``bill_scripted_speech`` (R9-343): whether the lines this producer writes itself
        are charged with their turn. The runner passes ``True`` on a paid plan only.
        """
        self._turn_meter = meter
        self._bill_scripted_speech = bill_scripted_speech

    async def __call__(self, final_transcript: Transcript) -> AsyncIterator[str]:
        """Return the token stream for one completed user turn (V4 awaits this)."""
        # Cleared here, not in the generator body, which only runs once the stream is
        # first pulled: a turn that stalls before that must not report the last turn's model.
        self._served_model = None
        # R9-223: the turn's own record of who served it, carried by its own stream.
        turn = _TurnServed()
        return _TurnStream(turn, self._metered(self._generate(final_transcript, turn)))

    async def _metered(self, speech: AsyncGenerator[_Speech, None]) -> AsyncGenerator[str, None]:
        """The one path from this producer to speech: note each piece, then hand it on (R9-343).

        Every piece is noted before it is yielded, so a piece a barge-in cuts off after
        it was handed to speech is still counted, as the model's text always was. Closing
        this stream closes the turn's generator, so its ``finally`` runs now.
        """
        try:
            async for piece in speech:
                self._note_speech(piece)
                yield piece.text
        finally:
            await speech.aclose()

    def _note_speech(self, piece: _Speech) -> None:
        """Note the characters of one piece handed to speech (Spec M3, T6b-1; R9-343).

        The model's words are noted on every plan, as before. A scripted line is noted
        only when this call's plan pays for it: a free plan is never charged for one.
        """
        meter = self._turn_meter
        if meter is None or not piece.text:
            return
        if piece.scripted and not self._bill_scripted_speech:
            return
        meter.note_tts_chars(len(piece.text))

    async def _generate(
        self, final_transcript: Transcript, turn: _TurnServed | None = None
    ) -> AsyncGenerator[_Speech, None]:
        """Stream the persona-conditioned reply token-by-token (spoken text only)."""
        ctx = self._ctx
        user_message = final_transcript.text

        # R1-hard out-of-band bypass (Spec V11, V11-D-5) — the same gate as the chat
        # and agentic loops. An acute, explicit W1 transcript takes the persona (and
        # the lock that suppresses crisis-noticing) out of the loop entirely: speak
        # the deterministic SHORT spoken safe-completion variant (Group-B note 2),
        # never the chat resource block, and never call the model. Classified before
        # any routing/retrieval so the bypass skips all of it. The user turn is noted
        # for the unified-memory write; V4's commit path records what was spoken. One
        # acute path: bypass (never inject-and-generate). The composed classify (V11
        # lexical ∪ the R6 encoder) is CPU-bound when the encoder is wired, so it runs on
        # a worker thread — the voice event loop must never block on the forward pass (the
        # voice-event-loop-starvation rule; R6-D-2). Fail-soft→R0 lives inside classify
        # (encoder error / not-yet-warm / timeout ⇒ lexical), so this always returns.
        safety_verdict = await asyncio.to_thread(
            classify_user_message,
            user_message,
            locale=ctx.persona.identity.language_default,
            encoder=ctx.crisis_encoder,
        )
        if safety_verdict.action is InterceptAction.HARD and safety_verdict.completion is not None:
            if self._turn_recorder is not None:
                self._turn_recorder.note_user_message(
                    user_message, synthetic=final_transcript.synthetic
                )
            if ctx.origination_gate is not None and not final_transcript.synthetic:
                ctx.origination_gate.hold_in_distress()
            yield _Speech(safety_verdict.completion.voice_text, scripted=True)
            return
        # The words say it, or only the encoder is worried (then the gate still hears a plain
        # "yes" or "stop", but asks nothing it is not sure of). Neither gets an offer.
        in_distress = safety_verdict.in_distress
        worried = safety_verdict.action is not InterceptAction.NONE

        # A9 (A9-D-1/D-5/D-7): the voice task-origination gate — placed HERE, strictly AFTER the
        # R1-hard safety bypass (a crisis turn returned above; origination is never consulted —
        # criterion 3) and BEFORE routing/retrieval/generation. The gate's cheap
        # ``detect_standing_cue`` regex gates the model judge, so a no-cue turn (the overwhelming
        # case) pays only microseconds and falls through unchanged — nothing model-judged runs on
        # the loop for it (criterion 2). When the gate OWNS the turn it speaks the echo/confirm for
        # the ear and, on a clean confirm, DELEGATES the verbatim ask to the chat pipeline (voice
        # never executes with the mid model — the create runs off this loop, frontier tier, one
        # audited path). Graph stays OFF (the gate never reads it). ``None`` gate ⇒ byte-identical.
        gate = ctx.origination_gate
        if gate is not None and final_transcript.synthetic:
            # R9-317 review: a synthetic turn (a hand-back or artifact narration, the greeting
            # nudge) is the persona's own words, not the caller's. Its text can fire the
            # standing cue ("Done: I moved your daily check-in to 9"), so consulting the gate
            # would spend a paid call and echo the narration back as a new task. It skips the
            # gate and only lapses a pending proposal, then generates as an ordinary turn.
            gate.note_synthetic_turn()
        elif gate is not None and in_distress:
            # A person in distress is answered by the model, with the care directive below. Never
            # by a scheduling question, also not by the one the gate asks when its judge fails.
            gate.hold_in_distress()
        elif gate is not None:
            # Fail-soft (T10): a gate failure (a keyless/over-budget judge that escapes the
            # recognizer's own ask-once degrade, or any bug) must degrade to TODAY's clean call —
            # ordinary generation — never a broken or stalled turn. The gate is additive; it can
            # only ever add a spoken echo, never break the conversation.
            try:
                async with asyncio.timeout(GATE_BUDGET_S):
                    decision: VoiceOriginationDecision | None = await (
                        gate.on_user_turn(user_message, only_if_sure=True)
                        if worried
                        else gate.on_user_turn(user_message)
                    )
            except TimeoutError:
                # R9-128: the schedule-claim correction below still stops a false
                # "I scheduled it" on the ordinary path this falls through to.
                _logger.warning(
                    "voice origination gate exceeded its {s:.1f}s budget; ordinary turn",
                    s=GATE_BUDGET_S,
                )
                decision = None
            except Exception:  # noqa: BLE001 — a gate failure degrades to today's clean call
                _logger.warning("voice origination gate failed; falling through to ordinary turn")
                decision = None
            if decision is not None and decision.owns_turn:
                if self._turn_recorder is not None:
                    self._turn_recorder.note_user_message(
                        user_message, synthetic=final_transcript.synthetic
                    )
                if decision.verbatim_ask is not None and self._delegation_listener is not None:
                    # Delegate the VERBATIM ask (never the mid-model draft) for the frontier to
                    # re-parse + execute. Set on an origination CONFIRM (the spoken echo + "yes" was
                    # the confirmation — A9-D-7) OR a spoken STEERING ask (pause/resume/cancel/
                    # reschedule — T7, the same crossing).
                    self._delegation_listener(
                        DelegatedTurnIntent(
                            conversation_id=ctx.conversation.conversation_id,
                            verbatim_ask=decision.verbatim_ask,
                            persona_id=ctx.persona_id,
                        )
                    )
                assert decision.spoken is not None  # owns_turn ⇒ spoken is not None
                yield _Speech(decision.spoken, scripted=True)
                return
            # ORDINARY → the gate did not own the turn; proceed to normal generation unchanged.

        # K4 (K4-D-2): publish this turn's recent-conversation window BEFORE the graph
        # query is kicked off, so the gate reads the conversation (not the bare query) and
        # never evades a topic the caller just raised mid-call — the worst failure on a
        # live call. ``start_graph_retrieval`` copies this contextvar into the worker
        # thread at kick-off, the same propagation the owner scope already relies on.
        set_recent_window_from_messages(ctx.conversation.messages)
        # K3 (D-K3-6): kick the owner-scoped graph query off NOW, so it runs
        # CONCURRENTLY with the routing/selection pre-model work below (it is in
        # its worker thread before this line returns, R9-319). It is
        # taken just before assembly and only if already ready — never awaited on
        # the critical path, so it adds zero serial wall-clock to TTFT. ``None``
        # graph_retrieval ⇒ the turn runs graph-off (additive).
        graph_task = (
            start_graph_retrieval(ctx.graph_retrieval, user_message)
            if ctx.graph_retrieval is not None
            else None
        )
        try:
            # Note this turn's user transcript for the unified-memory write that the
            # recorder performs on commit (T8 correlation key, D-V5-X). ``synthetic``
            # rides along (R9-001): an internally-originated prompt (greeting nudge /
            # narration) must not persist as user speech at the commit boundary.
            if self._turn_recorder is not None:
                self._turn_recorder.note_user_message(
                    user_message, synthetic=final_transcript.synthetic
                )

            routing_context = self._routing_context(user_message)
            tier = self._choose_tier(routing_context)
            selection = self._routing.select_model(ctx, tier=tier, routing_context=routing_context)
            backend = ctx.tier_registry.get(tier)
            if ctx.intelligent_router is not None and ctx.persona.routing.intelligent.enabled:
                # Make the gated model primary (no-op when it already is; Spec 23 seam).
                backend = reorder_primary(backend, selection.model)

            max_tokens = self._max_tokens(backend)
            # The fast, never-blocking history view (D-V5-3); the slow compaction runs
            # off the critical path in a background inter-turn task (T8).
            history = self._history.live_history(ctx.conversation)
            # Persona-store retrieval runs the bge-small embedder's synchronous,
            # CPU-bound ``.encode()`` (one recall per variable store, per turn). It MUST
            # run OFF the event loop or it starves the loop: while inference blocks, the
            # loop cannot service LiveKit heartbeats or the Deepgram/Cartesia WebSocket
            # handshakes, which is the live voice incident's root cause (three outbound
            # connections timing out simultaneously). Both the graph-on and graph-off
            # paths offload this read via ``asyncio.to_thread`` (the codebase's canonical
            # CPU-offload primitive, D-02-17). The graph query is not on this pool: it
            # runs on its own (R9-323), carrying the context copy start_graph_retrieval
            # makes at kick-off, so it never queues ahead of this read.
            context = await asyncio.to_thread(
                self._assembler.retrieve, user_message, history_turns=len(history)
            )
            # K3-D-6 — GENUINE overlap: the off-thread retrieval above gave the
            # concurrently-running graph query a window to finish in. We take the
            # graph only if it is ready by now; otherwise the turn proceeds
            # graph-off (additive). Zero NEW serial work on the TTFT path.
            graph = take_graph_if_ready(graph_task) if graph_task is not None else None
        finally:
            # R9-324: a turn that ends before the take (a barge-in cancels it at the
            # await above, or an error) gives its query up, so a query still queued
            # never takes a graph worker for a turn that is gone. A no-op once taken.
            if graph_task is not None:
                drop_graph_retrieval(graph_task)
        # The R1-soft override directive for this turn (from the single classify
        # above). HARD already returned via the bypass, so only SOFT carries a
        # directive here and NONE is ``None``: byte-identical, R0 floor intact.
        safety_directive = safety_verdict.soft_directive
        if graph is not None:
            prompt = self._assembler.build(
                user_message,
                history=history,
                max_tokens=max_tokens,
                graph=graph,
                context=context,
                safety_directive=safety_directive,
            )
        else:
            prompt = self._assembler.build(
                user_message,
                history=history,
                max_tokens=max_tokens,
                context=context,
                safety_directive=safety_directive,
            )

        timing = _RoundTiming(t_start=time.perf_counter(), turn=turn)
        tools = self._offered_specs(backend)

        # A9 (T8, A9-D-6): accumulate the complete spoken reply so the confabulation guard can run
        # on it once at end-of-stream. Reaching THIS (ordinary generation) path proves the turn did
        # NOT delegate — the gate-owned echo/confirm/delegate turns all early-returned above — so a
        # new-schedule success CLAIM here is a hallucination (voice never creates a schedule).
        spoken_out: list[str] = []

        # First round: stream the reply (and any tool call the model decides on).
        round_text: list[str] = []
        calls: list[ToolCall] = []
        async for piece in self._stream(
            backend, prompt, tools, max_tokens, timing, round_text, calls
        ):
            spoken_out.append(piece.text)
            yield piece

        if calls:
            # Conservative v1: at most one tool, one re-prompt round (D-V5-4).
            async for piece in self._handle_tool_call(
                backend, prompt, max_tokens, timing, round_text, calls[0]
            ):
                spoken_out.append(piece.text)
                yield piece

        # T8: the confabulation guard (A10's detector, reused verbatim) on the COMPLETE reply. On a
        # claimed-but-not-created hit, the honest correction is spoken as the stream tail — so it is
        # HEARD, and the unified-memory recorder folds it into episodic on commit (the graph can
        # never mint a confabulated "I scheduled it" fact from a non-delegated voice turn).
        correction = self._schedule_claim_correction("".join(spoken_out), offer=not worried)
        if correction is not None:
            yield _Speech(correction, scripted=True)

    def _schedule_claim_correction(self, reply_text: str, *, offer: bool) -> str | None:
        """The honest correction if this non-delegated reply falsely claims a schedule (A9-D-6).

        Reuses A10's ``detect_schedule_claim`` / ``render_schedule_correction`` verbatim (one
        detector, one lexicon — anti-fork). ``None`` when the reply makes no new-schedule claim.
        """
        signal = detect_schedule_claim(reply_text)
        if signal is None:
            return None
        _logger.info(
            "voice schedule-claim correction appended (claimed without a delegation) "
            "matched={matched} lexicon={version}",
            matched=signal.matched,
            version=SCHEDULE_CLAIM_LEXICON_VERSION,
        )
        return f"\n\n{render_schedule_correction(offer=offer)}"

    async def _handle_tool_call(
        self,
        backend: ChatBackend,
        base_prompt: list[ConversationMessage],
        max_tokens: int,
        timing: _RoundTiming,
        round_text: list[str],
        call: ToolCall,
    ) -> AsyncIterator[_Speech]:
        """Run the conservative single voice tool round (D-V5-4/5 / V10-D-3)."""
        disposition = self._tool_policy.classify(call.name)
        if disposition is VoiceToolDisposition.ASYNC_ARTIFACT:
            if self._async_artifact_listener is not None:
                # V10-D-3: a slow visual artifact — acknowledge inline ("…on
                # screen…"), hand production to the off-turn lane, and return to
                # the fast path NOW. The render (its data-channel frame) and the
                # spoken "it's on screen" confirmation happen render-when-ready,
                # decoupled from this turn's audio timing — never inline, never
                # dead air, barge-in still works.
                yield _Speech(self._narrator.async_artifact_line, scripted=True)
                self._async_artifact_listener(call)
                return
            # No lane wired (e.g. the runner has not connected it) — fall back to
            # the deferred acknowledgement so the call is never stranded.
            disposition = VoiceToolDisposition.DEFERRED
        if disposition is VoiceToolDisposition.DEFERRED:
            # Heavy capability — acknowledge in voice, produce off-path (F5).
            ack = self._narrator.deferral_line
            yield _Speech(ack, scripted=True)
            if self._deferred_listener is not None:
                self._deferred_listener(
                    DeferredArtifact(
                        tool_name=call.name, arguments=call.args, spoken_acknowledgement=ack
                    )
                )
            return
        if disposition is not VoiceToolDisposition.VOICE_VIABLE or self._ctx.toolbox is None:
            return  # text-only (not offered) / no toolbox — nothing to run

        # Voice-viable: narrate the preamble (contract), run bounded, re-prompt once.
        yield _Speech(self._narrator.preamble(index=self._preamble_index), scripted=True)
        self._preamble_index += 1
        # V10 T1 (V10-D-X-producer-sink): dispatch through P2's shared seam so the
        # call emits a paired activity_start/activity_end over ``on_event`` (the
        # unified vocabulary). With ``on_event=None`` this is the bare
        # ``toolbox.dispatch`` — byte-identical to V5. Still under the V5 hard
        # latency bound (the seam returns the same ``Awaitable[ToolResult]``).
        outcome = await run_tool_with_latency_bound(
            dispatch_with_activity(self._ctx.toolbox, call, on_event=self._on_event, step=-1),
            timeout_s=self._tool_timeout_s,
        )
        if outcome.timed_out or outcome.result is None:
            yield _Speech(self._narrator.overflow_line, scripted=True)  # never strand (D-V5-4)
            return

        # V10 (T4): emit the artifact-bearing tool_result frame so an inline tool
        # that produces an artifact (e.g. render_diagram) renders in the
        # FileRendererPanel — the inline analog of the async lane's render frame
        # (P2-D-3 keep-both: the activity_* badge already fired during dispatch).
        if self._on_event is not None:
            await self._on_event(
                RunEvent.tool_result(
                    -1, call.name, outcome.result, kind=self._ctx.toolbox.kind_for(call.name)
                )
            )

        followup = self._followup_prompt(backend, base_prompt, round_text, call, outcome.result)
        async for piece in self._stream(backend, followup, None, max_tokens, timing, [], []):
            yield piece

    def _record_first_token(
        self, backend: ChatBackend, timing: _RoundTiming, served: ServedCall | None
    ) -> None:
        """Record this turn's first-token latency unless a failed try preceded it.

        Called at the round's first text delta with that chunk's ``served`` trace. A
        turn a fallback answered measured the failed models too (R9-226), and one the
        primary answered on a retry measured the failed try and the retry wait
        (R9-229), so neither records anything (:func:`first_token_sample_model`).
        """
        tracker = self._ctx.latency_tracker
        if tracker is None:
            return
        elapsed_ms = (time.perf_counter() - timing.t_start) * 1000.0
        sample_model = first_token_sample_model(backend, served)
        if sample_model is not None:
            tracker.record(sample_model, elapsed_ms)

    async def _stream(
        self,
        backend: ChatBackend,
        prompt: list[ConversationMessage],
        tools: list[ToolSpec] | None,
        max_tokens: int,
        timing: _RoundTiming,
        text_out: list[str],
        calls_out: list[ToolCall],
    ) -> AsyncIterator[_Speech]:
        """Stream one model round: yield spoken deltas, collect tool calls + timing.

        Spoken text only: ``chunk.reasoning`` is never forwarded to TTS. The deltas
        are the model's own words; their characters are noted where every spoken piece
        is, in :meth:`_metered` (R9-343), never here, so none is counted twice. First
        token latency is measured from this round's start (``timing.t_start`` reset
        here) and recorded into the routing tracker once per turn, at the first
        round that speaks. The VoiceLog ``llm_first_token_at`` anchor is the
        streaming loop's to stamp, not this one's (R9-189).
        """
        timing.t_start = time.perf_counter()
        names: dict[str, str] = {}
        args_json: dict[str, str] = {}
        order: list[str] = []
        # N5-A8 (N5-D-1/D-7): the voice tag-STRIP safety floor. A raw ``{{#…}}`` must
        # never reach TTS (a spoken tag is the audio leak), including split across chunks.
        # ``text_out`` keeps the RAW delta (the tool-followup prompt's context); only the
        # TTS-bound yield is stripped. V12 (V12-D-2) turns tag EMISSION on in voice and
        # OBSERVES the tag via ``on_feeling`` to drive expressivity — a pure notification
        # that does not touch the strip (the tag is still removed from the audio); the
        # criterion-3 floor is preserved by reuse of the exact converter.
        strip_converter = FeelingTagConverter(ConvertMode.STRIP, on_feeling=self._capture_stance())
        # This round's served (provider, model). Billing reads this local, never
        # ``self._served_model``: that field belongs to the turn log and the next turn's
        # ``__call__`` resets it, so the charge depends only on this round's own read.
        served: tuple[str, str] | None = None
        async for chunk in backend.chat_stream(
            prompt, tools=tools, temperature=0.0, max_tokens=max_tokens
        ):
            if served is None and _is_reply_payload(chunk):
                # R9-214: recorded at the first payload chunk, so a turn a barge-in later
                # cuts short still names the backend that was speaking. R9-223: read from
                # the chunk's own trace, never from the chain every call on the tier shares.
                # R9-221: the meter below is fed this same pair (D-M2-2).
                served = served_identity(backend, chunk.served)
                self._served_model = served
                if timing.turn is not None:
                    timing.turn.served = served
            if chunk.delta:
                if not timing.notified:
                    timing.notified = True
                    self._record_first_token(backend, timing, chunk.served)
                text_out.append(chunk.delta)
                spoken = strip_converter.feed(chunk.delta)
                if spoken:
                    # Post-STRIP, exactly the audio-bound text: what the meter counts.
                    yield _Speech(spoken, scripted=False)
            # Spec M3 (T6b-1): the final chunk carries usage (StreamChunk.usage);
            # capture this round's real token usage for the served LLM's meter,
            # one entry per round (a tool round + re-prompt), each priced on its own.
            if chunk.usage is not None and self._turn_meter is not None:
                # Every chunk a chain yields carries the call's own trace (R9-223), the
                # held-back usage chunk it releases before the committing one included, so
                # the pair comes from this chunk. A bare backend is its own identity.
                provider, model = served_identity(backend, chunk.served)
                self._turn_meter.note_llm_usage(
                    prompt_tokens=chunk.usage.prompt_tokens,
                    completion_tokens=chunk.usage.completion_tokens,
                    cost_usd=chunk.usage.cost_usd,
                    provider=provider,
                    model=model,
                    failed_tries=_failed_tries(chunk.served),
                )
            tcd = chunk.tool_call_delta
            if tcd is not None:
                if tcd.call_id not in names:
                    order.append(tcd.call_id)
                    names[tcd.call_id] = ""
                    args_json[tcd.call_id] = ""
                names[tcd.call_id] += tcd.name_delta
                args_json[tcd.call_id] += tcd.arguments_delta
        spoken_tail = strip_converter.flush()
        if spoken_tail:
            yield _Speech(spoken_tail, scripted=False)
        calls_out.extend(self._build_call(cid, names[cid], args_json[cid]) for cid in order)

    def _capture_stance(self) -> Callable[[str], None] | None:
        """The converter's ``on_feeling`` callback: publish the utterance's stance (V12-D-2).

        Returns ``None`` when no expressivity listener is wired (⇒ pure STRIP, byte-identical
        to N5). Otherwise returns a callback that, on the **first** recognised feeling-tag of
        this round (lead-with-the-tag), resolves it to a :class:`VoiceExpressivity` and hands
        it to the listener. Fires once per round; the TTS side reads the pending value once at
        the first send (per-context consistency), so the effective config is the first tag
        seen before the first spoken chunk.

        **Fail-safe (V12-D-5):** this runs inside the streaming converter, so it MUST NOT
        raise — any error resolving/publishing is swallowed (logged), leaving the spoken
        stream untouched and the delivery flat. Expressivity can only ever add, never break.
        """
        listener = self._expressivity_listener
        if listener is None:
            return None
        published = False

        def _on_feeling(name: str) -> None:
            nonlocal published
            if published:
                return
            published = True
            try:
                listener(resolve_expressivity([name]))
            except Exception:  # noqa: BLE001 — never let expressivity break the spoken stream
                _logger.warning("voice expressivity publish failed; delivery stays flat")

        return _on_feeling

    def _followup_prompt(
        self,
        backend: ChatBackend,
        base_prompt: list[ConversationMessage],
        round_text: list[str],
        call: ToolCall,
        result: object,
    ) -> list[ConversationMessage]:
        """Build the re-prompt carrying the tool result (one round; mirrors the loop)."""
        from persona.schema.tools import ToolResult

        assert isinstance(result, ToolResult)
        messages = list(base_prompt)
        if backend.supports_native_tools:
            # Native providers require the assistant tool_calls message before the
            # tool result (Spec 11 soak finding).
            messages.append(
                ConversationMessage(
                    role="assistant",
                    content="".join(round_text),
                    created_at=datetime.now(UTC),
                    tool_calls=[call],
                )
            )
        messages.append(
            format_tool_result(
                call,
                result,
                provider_name=backend.provider_name,
                # R9-068: same flag that gated the assistant tool_calls append
                # above, so the pair cannot disagree.
                native=backend.supports_native_tools,
            )
        )
        return messages

    def _offered_specs(self, backend: ChatBackend) -> list[ToolSpec] | None:  # noqa: ARG002 — backend reserved for future per-provider gating
        """The voice-offered tool specs (viable + deferred), or ``None`` if none."""
        if self._ctx.toolbox is None:
            return None
        specs = self._tool_policy.offered_specs(self._ctx.toolbox.get_specs())
        return specs or None

    def _routing_context(self, user_message: str) -> RoutingContext:
        """Build this turn's routing context (voice: never an image turn).

        Reuses the public routing classifiers (D-V5-6 — routing mechanics compose
        the shared parts; this is not conditioning, so it is not the shared
        retrieval/prompt path). Mirrors the text loop's context shape.
        """
        conversation = self._ctx.conversation
        is_first = conversation.turn_count == 0
        return RoutingContext(
            requires_vision=False,
            estimated_input_tokens=len(user_message) // 4,
            requires_strong_tools=False,
            is_first_turn=is_first,
            is_identity_sensitive=classifiers.is_persona_critical(user_message, self._ctx.persona),
            is_boilerplate=classifiers.is_boilerplate(user_message),
            conversation_phase="opening" if is_first else "middle",
            # Spec P9 (P9-D-3): the VOICE profile — the policy resolves the named
            # LATENCY tier. The reason is the turn-taking budget (800 ms P50 /
            # 1.5 s P95 end-to-end, R-V1-3), NOT cost: measured 2026-07-04
            # (P9-R-2), no configured frontier model's first token fits the
            # budget's model hop (GLM 5.2 median TTFT 6 565 ms, sonnet-4-6
            # 857 ms, vs the mid primary's 57 ms). A future fast-enough frontier
            # swaps in via PERSONA_MID_MODELS (ops) — no code change here.
            profile="voice",
        )

    def _choose_tier(self, routing_context: RoutingContext) -> str:
        """Pick the tier — persona pin wins (a deliberate override, P9-D-7),
        else the policy router: the voice profile resolves the latency tier
        (P9-D-3 — see the ``profile="voice"`` note in :meth:`_routing_context`)."""
        override = self._ctx.persona.routing.tier_for_generation
        if override != "auto":
            return override
        return self._ctx.router.route(routing_context).tier

    @staticmethod
    def _build_call(call_id: str, name: str, raw_args: str) -> ToolCall:
        """Reconstruct a ToolCall from streamed deltas (fail-safe args parse)."""
        try:
            args = json.loads(raw_args) if raw_args else {}
        except json.JSONDecodeError:
            args = {}  # the @tool decorator validates downstream
        if not isinstance(args, dict):
            args = {}
        return ToolCall(name=name, args=args, call_id=call_id)

    @staticmethod
    def _max_tokens(backend: object) -> int:
        """Best-effort prompt-window budget (mirrors the text loop's helper)."""
        value = getattr(backend, "max_tokens", None)
        return value if isinstance(value, int) and value > 0 else _DEFAULT_MAX_TOKENS
