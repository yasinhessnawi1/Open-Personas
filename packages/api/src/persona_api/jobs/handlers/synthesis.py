"""The synthesis job handler — A0's second durable tenant (Spec K2, T8b).

Runs the off-critical-path reflection pass as a durable, idempotent A0 job: window
the interaction (K2-D-5) → run the runtime ``Synthesizer`` → meter the model spend
(Spec-08 visibility) → advance the ``synthesis_markers`` high-water-mark in the same
owner-scoped transaction.

**Idempotency — the high-water-mark marker (declared at registration).** The
``synthesised_up_to`` column is the durable marker: synthesis processes only the
tail past it and advances it monotonically. A re-delivery (retry / lease-expiry
reclaim) re-reads the marker, finds nothing new, and no-ops — the second line
behind A0's ``ON CONFLICT (owner_id, idempotency_key)`` dedup (the key carries the
enqueue-time message count, so a continued conversation re-keys to a new job).

The concrete ``Synthesizer`` (extractor on the small/mid tier, entity registry,
graph store) is composed at the worker root (T8c); this handler depends only on the
``SynthesisRunner`` + ``SynthesisRepository`` ports, so it is unit-testable with fakes.

**An unreadable reply is not an empty one (R9-254).** When the extractor's output could
not be parsed or was cut off, the runner raises ``ExtractionOutputError`` before writing
anything. The handler then leaves the marker where it was and re-raises, so A0's executor
re-queues the job with backoff under :data:`SYNTHESIS_RETRY`. On the run that policy would
dead-letter, the handler gives up on the window instead: it advances the marker and logs one
WARNING (ids, window bounds and attempt, no text), so one poisoned window cannot hold a
conversation's synthesis for ever.

**One charge per window: the run that closes it (R9-254).** A run that leaves its window
for retry is not billed. The run that closes the window is: a readable run, or the give-up
run. A later turn's job has its own billing key (the message count is in it), and while a
window is unread that job reads it again and bills its own run in full; billing the failed
run too would charge the window twice. A provider error bills nothing either, so the two
kinds of failed run are treated alike. An unbilled run still counts on the free-model
daily meter, because it was a real request. A run that finds its conversation deleted
after the model call is billed like any other closing run, without advancing the marker.

**At the limit for background work the chat waits, and is read later in pieces (R9-094).** The
job then queues ONE held job for the conversation and ends; while that one waits, the jobs of
later turns end at once, because it reads whatever is there when it runs. A held job never asks
the limit again. It reads at most :data:`HELD_PIECE` messages, so that a month of chat does not
go through one call that keeps eight facts, and queues the next piece itself. Every piece has a
key of its own, and so a charge of its own. In an outage of the provider a held job waits and does
not use up its tries (``jobs/held.py``). A piece the model refuses is closed like an unreadable
one, or it would stand in front of the rest for ever. If a job dies all the same, the next turn
queues another.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from persona.backends.multi_model import ProviderFailure, provider_failure
from persona.errors import JobPostponedError
from persona.extraction import InteractionKind
from persona.jobs import (
    MEDIUM_LEASE,
    SYNTHESIS_JOB_TYPE,
    JobState,
    JobTypeSpec,
    RetryPolicy,
    SynthesisJobPayload,
    synthesis_idempotency_key,
)
from persona.jobs.synthesis import CHANNEL_CHAT
from persona.logging import get_logger
from persona_runtime.extraction.errors import ExtractionOutputError
from persona_runtime.extraction.windowing import build_window
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from persona_api.db.models import conversations, messages, synthesis_markers
from persona_api.jobs.held import PROVIDER_ERRORS, wait_for_the_provider
from persona_api.jobs.queue import HELD_PRIORITY
from persona_api.services.background_billing import (
    bill_background_llm,
    meter_background_free_model,
)
from persona_api.services.background_limit import release_if_lifted
from persona_api.services.conversation_memory_forget import hold_owners
from persona_api.services.llm_usage_collector import UsageTotals, collect_llm_usage

if TYPE_CHECKING:
    from collections.abc import Callable

    from persona.extraction import ExtractionInput
    from persona.graph.protocol import MergeOutcome
    from persona.jobs import JobContext, JobRegistry
    from persona_runtime.cost import CostSource
    from persona_runtime.extraction.windowing import Window
    from sqlalchemy import Connection, Engine

    from persona_api.editions.credits_policy import CreditsPolicy
    from persona_api.jobs.queue import JobQueue
    from persona_api.services.background_limit import HeldUntil

# ``SYNTHESIS_JOB_TYPE`` / ``SynthesisJobPayload`` / ``synthesis_idempotency_key`` are
# re-exported from ``persona.jobs`` (V13 D-4-amended: the ONE canonical synthesis
# contract lives in core so the api + voice writers cannot drift). Kept in ``__all__``
# so existing ``from persona_api.jobs.handlers.synthesis import ...`` imports still work.
__all__ = [
    "HELD_PIECE",
    "SYNTHESIS_JOB_TYPE",
    "SYNTHESIS_RETRY",
    "InteractionData",
    "PgSynthesisRepository",
    "SynthesisHandler",
    "SynthesisJobPayload",
    "SynthesisRepository",
    "SynthesisRunner",
    "enqueue_synthesis",
    "register_synthesis_handler",
    "synthesis_idempotency_key",
]

_logger = get_logger("jobs.synthesis")

# Roles whose text forms the synthesis transcript (the grounding source).
_TRANSCRIPT_ROLES = ("user", "assistant")

#: The synthesis job's retry policy. The executor re-queues a raising run with backoff and
#: dead-letters on ``is_exhausted(attempt)``; the handler reads the same policy to give up
#: on an unreadable window on that last run rather than raise (R9-254).
SYNTHESIS_RETRY = RetryPolicy(max_attempts=3)

#: How many messages one held job reads. Only held jobs: reading every long chat in pieces
#: would raise what people pay for it.
HELD_PIECE: Final = 20

#: How soon a turn's job looks again while a worker is reading an earlier piece of its chat.
_BEHIND_A_PIECE: Final = timedelta(minutes=1)


def _held_key(interaction_id: str, read_up_to: int | None = None) -> str:
    """The key of the held job that reads on from ``read_up_to``; without it, their prefix."""
    prefix = f"synthesis:held:{interaction_id}:"
    return prefix if read_up_to is None else f"{prefix}{read_up_to}"


class InteractionData(BaseModel):
    """What the repository reads for one interaction (marker + transcript + summary)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    synthesised_up_to: int
    messages: tuple[tuple[str, str], ...]
    compacted_summary: str


@runtime_checkable
class SynthesisRepository(Protocol):
    """The DB port the handler uses (owner-scoped via the job's connection)."""

    def read(
        self, conn: Connection, *, owner_id: str, payload: SynthesisJobPayload
    ) -> InteractionData | None:
        """Read the marker + transcript + summary, or ``None`` if the interaction is gone."""
        ...

    def exists(self, conn: Connection, *, owner_id: str, payload: SynthesisJobPayload) -> bool:
        """Whether the interaction is still there: one row, not the transcript (R9-284).

        Asked right before :meth:`advance`. When it is there it is held for the rest of the
        transaction, so a delete waits for the marker and then removes it (R9-352).
        """
        ...

    def advance(
        self,
        conn: Connection,
        *,
        owner_id: str,
        payload: SynthesisJobPayload,
        high_water_mark: int,
    ) -> None:
        """Advance the synthesis marker (monotonic compare-and-set)."""
        ...


@runtime_checkable
class SynthesisRunner(Protocol):
    """The runtime synthesis assembly (``persona_runtime.extraction.Synthesizer``)."""

    async def synthesise(
        self, owner_id: str, interaction: ExtractionInput
    ) -> list[MergeOutcome]: ...


class SynthesisHandler:
    """Idempotent synthesis: window → synthesise → meter → advance the marker.

    When the synthesis produced knowledge (the graph was dirtied), it enqueues a
    coalesced ``graph_consolidation`` run at its tail (K7-D-5) — the channel-agnostic
    turn-end/run-end/voice-end trigger carries consolidation for free. The hook is
    optional + off the critical path; ``None`` disables it (the consolidation-off
    config path), keeping synthesis independently testable.
    """

    def __init__(
        self,
        *,
        runner: SynthesisRunner,
        repository: SynthesisRepository,
        enqueue_consolidation: Callable[[str], None] | None = None,
        credits_policy: CreditsPolicy | None = None,
        rls_engine: Engine | None = None,
        cost_source: CostSource | None = None,
        floor: int = 1,
        retry: RetryPolicy = SYNTHESIS_RETRY,
        queue: JobQueue | None = None,
        held_until: HeldUntil | None = None,
    ) -> None:
        """``held_until`` is the limit for background work (``None``: there is none).

        Work that waits goes to ``queue``; without one a held job reads everything at once.
        """
        self._queue = queue
        self._held_until = held_until
        self._runner = runner
        self._retry = retry
        self._repo = repository
        self._enqueue_consolidation = enqueue_consolidation
        #: Spec M3 (T5): the K2 extractor is a real model call made on the owner's behalf
        #: with nobody in the loop, which is the background-LLM shape. It was billed to
        #: nobody. The meter below called itself "attribution-not-deduct... a refinement
        #: once the extractor surfaces per-call usage"; the usage collector is how it
        #: surfaces, so this is that refinement. ``None`` leaves an unmetered install
        #: byte-identical.
        self._credits_policy = credits_policy
        self._rls_engine = rls_engine
        self._cost_source = cost_source
        self._floor = floor

    async def handle(self, payload: SynthesisJobPayload, context: JobContext) -> None:
        #: What the extractor's model call cost, captured inside and billed AFTER the DB
        #: connection is released: the deduct is its own short transaction on another
        #: engine, and this handler already holds a connection across the model await
        #: (which ``title_refresh`` deliberately does not). Adding a second connection
        #: inside that window would widen a pool problem rather than pay a cost.
        billable: UsageTotals | None = None
        unreadable: ExtractionOutputError | None = None
        retry_later = False
        held = self._queue is not None and context.priority == HELD_PRIORITY
        if not held and self._leave_for_later(payload, context):
            return
        with context.connection() as conn:
            data = self._repo.read(conn, owner_id=context.owner_id, payload=payload)
            if data is None:
                return  # interaction deleted between enqueue and run — nothing to do.
            window = build_window(
                messages=data.messages,
                compacted_summary=data.compacted_summary,
                synthesised_up_to=data.synthesised_up_to,
                interaction_kind=InteractionKind(payload.interaction_kind),
                interaction_id=payload.interaction_id,
                persona_id=payload.persona_id,
                channel=payload.channel,
                max_messages=HELD_PIECE if held else None,
            )
            if window is None:
                return  # nothing new past the marker — the idempotency no-op.

            with collect_llm_usage() as usage:
                try:
                    outcomes = await self._runner.synthesise(context.owner_id, window.input)
                except ExtractionOutputError as exc:
                    # R9-254: nothing was written; the window stays unread unless this
                    # is the last run (see the module docstring).
                    unreadable, outcomes = exc, []
                    retry_later = self._retry_later(
                        exc.failure.value,
                        payload=payload,
                        context=context,
                        window=window,
                        read_from=data.synthesised_up_to,
                    )
                except PROVIDER_ERRORS as exc:
                    if not held:
                        raise
                    error, failure = type(exc).__name__, provider_failure(exc)
                    wait = wait_for_the_provider(SYNTHESIS_JOB_TYPE, context, failure, error=error)
                    if wait is not None:
                        raise wait from exc
                    # An unclear failure had its many tries by now, a refusal has the type's few.
                    if self._retry_later(
                        error,
                        payload=payload,
                        context=context,
                        window=window,
                        read_from=data.synthesised_up_to,
                        is_last=failure is ProviderFailure.UNKNOWN,
                    ):
                        raise
                    outcomes = []
            billable = usage.totals()

            # Spec-08 cost visibility. amount_micros is attribution-not-deduct here
            # (like avatar's credits_charged=0); precise token-cost metering is a
            # refinement once the extractor surfaces per-call usage.
            context.meter(
                amount_micros=0,
                kind="model",
                detail={
                    "surface": "synthesis",
                    "interaction_id": payload.interaction_id,
                    "candidates": str(len(outcomes)),
                    **({"extraction": unreadable.failure.value} if unreadable else {}),
                    **({"billed": "no, left for retry"} if retry_later else {}),
                },
            )
            # R9-284 review H2: the conversation (or its persona) can be erased while the
            # model call is awaited. The synthesizer checks the persona before each merge;
            # this is the handler's own look, before it writes the marker. A window to be
            # retried (R9-254) is not marked at all. The look holds the conversation until
            # this block commits, so nothing but the marker may come after it (R9-352).
            if retry_later:
                pass  # left unread: the raise below hands it to the executor's retry
            elif not self._repo.exists(conn, owner_id=context.owner_id, payload=payload):
                _logger.info(
                    "synthesis interaction deleted during the model call",
                    interaction_id=payload.interaction_id,
                )
            else:
                self._repo.advance(
                    conn,
                    owner_id=context.owner_id,
                    payload=payload,
                    high_water_mark=window.high_water_mark,
                )

        # Spec M3 (T5): owner-bill the extractor's real cost, keyed on the job's own
        # idempotency key so a re-delivered synthesis re-runs the extractor and hits the
        # same ON CONFLICT gate instead of charging twice. Outside the connection block
        # (see ``billable`` above); fail-soft inside the helper. A run that leaves its
        # window for retry is not billed (R9-254): the run that closes the window is.
        # An unbilled run was still a real request: it counts on the free-model daily
        # meter exactly as a billed run does (inside ``bill_background_llm``).
        if billable is not None and retry_later and self._credits_policy is not None:
            meter_background_free_model(
                rls_engine=self._rls_engine,
                provider=billable.provider,
                model=billable.model,
                prompt_tokens=billable.prompt_tokens,
                completion_tokens=billable.completion_tokens,
                cost_usd=billable.cost_usd,
                failed_tries=billable.failed_tries,
            )
        if billable is not None and not retry_later:
            bill_background_llm(
                credits_policy=self._credits_policy,
                rls_engine=self._rls_engine,
                owner_id=context.owner_id,
                provider=billable.provider,
                model=billable.model,
                prompt_tokens=billable.prompt_tokens,
                completion_tokens=billable.completion_tokens,
                cost_usd=billable.cost_usd,
                failed_tries=billable.failed_tries,
                surface="synthesis",
                billing_key=context.idempotency_key,
                cost_source=self._cost_source,
                floor=self._floor,
            )

        # R9-254: an unreadable window is retried by the executor, unbilled (see above).
        if unreadable is not None and retry_later:
            raise unreadable

        # R9-094: the rest of a chat that waited. After the charge: if this fails, the retry
        # reads on from the marker, and the next piece is read without one.
        if held and window.high_water_mark < len(data.messages):
            self._hold(payload, context, read_up_to=window.high_water_mark, until=datetime.now(UTC))

        # Synthesis-tail consolidation trigger (K7-D-5): only when knowledge was
        # written (the graph got dirty). Outside the job transaction — a best-effort
        # enqueue must never fail or roll back the completed synthesis.
        if self._enqueue_consolidation is not None and outcomes:
            try:
                self._enqueue_consolidation(context.owner_id)
            except Exception:  # noqa: BLE001 — the enqueue is best-effort, off the critical path
                _logger.warning("consolidation enqueue failed", owner_id=context.owner_id)

    def _leave_for_later(self, payload: SynthesisJobPayload, context: JobContext) -> bool:
        """Whether a held job reads this turn instead: one that waits already, or a new one.

        Raises:
            JobPostponedError: A worker is reading an earlier piece of this chat. It may have
                looked before this turn was there, so this job looks again when it is done.
        """
        if self._queue is None or self._held_until is None:
            return False
        waiting = self._queue.latest(
            owner_id=context.owner_id,
            job_type=SYNTHESIS_JOB_TYPE,
            idempotency_key_prefix=_held_key(payload.interaction_id),
            or_archived=True,
        )
        if waiting is not None and waiting.state is JobState.QUEUED:
            return True
        if waiting is not None and waiting.state in (JobState.CLAIMED, JobState.RUNNING):
            raise JobPostponedError(
                "an earlier part of this chat is being read",
                until=datetime.now(UTC) + _BEHIND_A_PIECE,
                context={"interaction_id": payload.interaction_id},
            )
        until = self._held_until(context.owner_id, payload.interaction_id)
        if until is None:
            if waiting is None or waiting.state is not JobState.DEAD:
                return False
            # What a held job died over is still unread, and too much for this turn's one call.
            until = datetime.now(UTC)
        with context.connection() as conn:
            data = self._repo.read(conn, owner_id=context.owner_id, payload=payload)
        if data is not None and data.synthesised_up_to < len(data.messages):
            self._hold(payload, context, read_up_to=data.synthesised_up_to, until=until)
            # Lifted while this job was looking? Then no release comes for the one just held.
            release_if_lifted(
                self._queue,
                context.owner_id,
                held_until=self._held_until,
                work_id=payload.interaction_id,
            )
        return True

    def _hold(
        self, payload: SynthesisJobPayload, context: JobContext, *, read_up_to: int, until: datetime
    ) -> None:
        """Queue the held job that reads on from ``read_up_to``, with today's payload."""
        if self._queue is None:  # pragma: no cover - both callers have one
            return
        self._queue.hold(
            type=SYNTHESIS_JOB_TYPE,
            owner_id=context.owner_id,
            payload=payload.model_dump(),
            idempotency_key=_held_key(payload.interaction_id, read_up_to),
            until=until,
        )

    def _retry_later(
        self,
        failure: str,
        *,
        payload: SynthesisJobPayload,
        context: JobContext,
        window: Window,
        read_from: int,
        is_last: bool = False,
    ) -> bool:
        """Whether an unreadable window is left for a later run; on the last run, say so.

        ``False`` on the run :data:`SYNTHESIS_RETRY` would dead-letter: the caller then
        advances the marker past the window, after one WARNING that carries ids, bounds
        and counts only, never the transcript or the model's reply.
        """
        if not is_last and not self._retry.is_exhausted(context.attempt):
            return True
        _logger.warning(
            "synthesis gave up on a window whose extraction could not be read",
            interaction_id=payload.interaction_id,
            window_from=read_from,
            window_to=window.high_water_mark,
            attempt=context.attempt,
            failure=failure,
        )
        return False


class PgSynthesisRepository:
    """Postgres-backed :class:`SynthesisRepository` (owner-scoped via the job conn).

    v1 supports ``interaction_kind == "conversation"`` (web + voice persist there);
    agentic-run / standalone-voice sources are a documented seam (return ``None``).
    The real SQL is exercised at the T8d integration leg.
    """

    def read(
        self, conn: Connection, *, owner_id: str, payload: SynthesisJobPayload
    ) -> InteractionData | None:
        if payload.interaction_kind != InteractionKind.CONVERSATION.value:
            _logger.debug("synthesis source not yet wired", kind=payload.interaction_kind)
            return None
        convo = conn.execute(
            select(conversations.c.compacted_summary).where(
                conversations.c.id == payload.interaction_id
            )
        ).one_or_none()
        if convo is None:
            return None
        rows = conn.execute(
            select(messages.c.role, messages.c.content)
            .where(messages.c.conversation_id == payload.interaction_id)
            .order_by(messages.c.created_at, messages.c.id)
        ).all()
        transcript = tuple((row.role, row.content) for row in rows if row.role in _TRANSCRIPT_ROLES)
        marker = conn.execute(
            select(synthesis_markers.c.synthesised_up_to).where(
                synthesis_markers.c.owner_id == owner_id,
                synthesis_markers.c.interaction_kind == payload.interaction_kind,
                synthesis_markers.c.interaction_id == payload.interaction_id,
            )
        ).scalar_one_or_none()
        return InteractionData(
            synthesised_up_to=marker or 0,
            messages=transcript,
            compacted_summary=convo.compacted_summary or "",
        )

    def exists(
        self,
        conn: Connection,
        *,
        owner_id: str,
        payload: SynthesisJobPayload,
    ) -> bool:
        """See the port. Holds the owner, the persona and the conversation, in that order.

        R9-352: without the conversation's lock, a delete landing between this look and the
        commit left a marker that nothing reached before the account was erased. The other two
        come first because the erasures lock in that order, and a persona erasure deletes the
        markers before its cascade reaches the conversations: holding only the conversation,
        this job and that erasure could each wait for the other. ``FOR KEY SHARE`` stops a
        delete and nothing else: a turn, a rename and another job go on.
        """
        if payload.interaction_kind != InteractionKind.CONVERSATION.value:
            return False
        hold_owners(conn, owner_id=owner_id, conversation_id=payload.interaction_id)
        found = conn.execute(
            select(conversations.c.id)
            .where(conversations.c.id == payload.interaction_id)
            .with_for_update(read=True, key_share=True)
        ).first()
        return found is not None

    def advance(
        self,
        conn: Connection,
        *,
        owner_id: str,
        payload: SynthesisJobPayload,
        high_water_mark: int,
    ) -> None:
        # Monotonic compare-and-set: insert-or-advance, never regress (a concurrent
        # re-delivery that already advanced past this mark is left untouched).
        stmt = (
            pg_insert(synthesis_markers)
            .values(
                owner_id=owner_id,
                interaction_kind=payload.interaction_kind,
                interaction_id=payload.interaction_id,
                synthesised_up_to=high_water_mark,
            )
            .on_conflict_do_update(
                constraint="uq_synthesis_markers_owner_kind_interaction",
                set_={"synthesised_up_to": high_water_mark},
                where=synthesis_markers.c.synthesised_up_to < high_water_mark,
            )
        )
        conn.execute(stmt)


def register_synthesis_handler(
    registry: JobRegistry,
    *,
    runner: SynthesisRunner,
    repository: SynthesisRepository,
    enqueue_consolidation: Callable[[str], None] | None = None,
    credits_policy: CreditsPolicy | None = None,
    rls_engine: Engine | None = None,
    cost_source: CostSource | None = None,
    floor: int = 1,
    queue: JobQueue | None = None,
    held_until: HeldUntil | None = None,
) -> None:
    """Register the synthesis handler (A0's second tenant) with its declared idempotency.

    ``enqueue_consolidation`` (K7-D-5) is the synthesis-tail trigger the worker root
    wires when consolidation is enabled; ``None`` leaves synthesis unchanged.
    """
    registry.register(
        JobTypeSpec(
            type=SYNTHESIS_JOB_TYPE,
            payload_model=SynthesisJobPayload,
            handler=SynthesisHandler(
                runner=runner,
                repository=repository,
                enqueue_consolidation=enqueue_consolidation,
                credits_policy=credits_policy,
                rls_engine=rls_engine,
                cost_source=cost_source,
                floor=floor,
                queue=queue,
                held_until=held_until,
            ),
            idempotency_key=synthesis_idempotency_key,
            retry=SYNTHESIS_RETRY,
            lease=MEDIUM_LEASE,
        )
    )


def enqueue_synthesis(
    queue: JobQueue,
    *,
    owner_id: str,
    interaction_kind: str,
    interaction_id: str,
    persona_id: str,
    message_count: int,
    channel: str = CHANNEL_CHAT,
) -> None:
    """Enqueue a synthesis job at an interaction boundary (turn-end / run-end / voice-end).

    Keyed by the message count so a continued conversation re-keys to a new job; an
    identical re-enqueue is A0's ``ON CONFLICT`` no-op. Off the critical path. This is
    the api-side writer (over ``JobQueue`` — the canonical A0 semantics); the voice
    process has a twin raw-INSERT writer building the SAME core payload (V13 D-4-amended).
    """
    payload = SynthesisJobPayload(
        interaction_kind=interaction_kind,
        interaction_id=interaction_id,
        persona_id=persona_id,
        high_water_mark=message_count,
        channel=channel,
    )
    queue.enqueue(
        type=SYNTHESIS_JOB_TYPE,
        owner_id=owner_id,
        payload=payload.model_dump(),
        idempotency_key=synthesis_idempotency_key(payload),
    )
