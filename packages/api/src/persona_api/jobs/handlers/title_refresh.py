"""The ``title_refresh`` job handler — dynamic self-improving chat titles (R9-020).

This durable A0 tenant is the one thing that names a conversation (R9-317 removed
the web route's unbilled instant first-turn title): it re-reads the transcript at
message-count thresholds, the first of which is the first completed exchange (the
producer half lives in ``persona_api.services.title_trigger``), and regenerates a
≤5-word title over the WHOLE conversation (the messages still in force) on the
TITLE tier (P9 surface ``title``, mid by default, ``PERSONA_API_TITLE_TIER``
overridable; the backend is resolved ONCE at worker composition and closed over,
the ``worker_root`` synthesis pattern).

On a BAD generation (the strict sanitizer, :func:`sanitize_title_candidate`,
rejects it), the job KEEPS an existing title untouched (a no-op + one WARNING): a
refresh never regresses a good title to a first-6-words fallback. A conversation
with NO title yet gets that fallback instead (:func:`first_words_title`), so the
first exchange's one job never leaves it unnamed.

Background work paused for the month (R9-094) means no model call and no charge: a titled
conversation keeps its title, an untitled one gets the same first words. Left unnamed, the
untitled sweep would queue it again.

Every successful title write publishes ``sidebar.changed``
(reason=``conversation.title_updated``) post-commit, so open tabs pick the new
title up live over the R9-012 me-events channel.

Idempotency: the enqueue key is ``title:{conversation_id}:{threshold}`` (A0's
``ON CONFLICT`` dedup — one refresh per conversation per threshold); the handler
itself is convergent (temperature-0 regeneration + same-title short-circuit), the
second line behind the key. An edit re-title of the first message (R9-317) is keyed
``title:{conversation_id}:edit:{edited_message_id}``, one per edit.

R9-028: the payload/type/idempotency-key contract moved to
``persona.jobs.title`` (the ``persona.jobs.synthesis`` V13 D-4-amended
precedent) so persona-voice's call session-end writer
(``persona_voice.session.title_enqueue``, API-free — a peer raw-INSERT) shares
the SAME definition instead of drifting from it. Re-exported here unchanged so
every existing import site (``title_trigger``, tests) is untouched.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

from persona.jobs import MEDIUM_LEASE, JobTypeSpec, RetryPolicy
from persona.jobs.title import (
    TITLE_REFRESH_JOB_TYPE,
    TitleRefreshJobPayload,
    title_refresh_idempotency_key,
)
from persona.logging import get_logger
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update

from persona_api.db.models import conversations, messages
from persona_api.services.background_billing import bill_background_llm
from persona_api.services.background_limit import MayStart, always_open
from persona_api.services.llm_usage_collector import collect_llm_usage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from persona.backends import ChatBackend
    from persona.jobs import JobContext, JobRegistry
    from persona_runtime.cost import CostSource
    from sqlalchemy import Connection, Engine

    from persona_api.editions.credits_policy import CreditsPolicy
    from persona_api.jobs.queue import JobQueue, JobRecord
    from persona_api.realtime.channel import UserEventChannel

__all__ = [
    "TITLE_REFRESH_JOB_TYPE",
    "PgTitleRepository",
    "TitleRefreshData",
    "TitleRefreshHandler",
    "TitleRefreshJobPayload",
    "TitleRepository",
    "build_title_refresh_generator",
    "enqueue_title_refresh",
    "first_words_title",
    "register_title_refresh_handler",
    "title_refresh_idempotency_key",
]

_logger = get_logger("jobs.title_refresh")

# Roles whose text forms the titling transcript (the synthesis `_TRANSCRIPT_ROLES`
# discipline — system nudges / tool frames never steer the title).
_TRANSCRIPT_ROLES = ("user", "assistant")

# The excerpt window (R9-020 fix design): the OPENING anchors what the chat set
# out to be, the tail is what it became — first 4 + last 12 messages, each
# truncated so one pasted wall of text cannot blow the prompt budget.
_EXCERPT_HEAD_MESSAGES = 4
_EXCERPT_TAIL_MESSAGES = 12
_EXCERPT_MESSAGE_CHARS = 500

# The untitled fallback (PR #73 review M1): the first words of the user's first message.
_FALLBACK_TITLE_WORDS = 6
_FALLBACK_TITLE_CHARS = 120


class TitleRefreshData(BaseModel):
    """What the repository reads for one refresh (current title + transcript)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    transcript: tuple[tuple[str, str], ...]


@runtime_checkable
class TitleRepository(Protocol):
    """The DB port the handler uses (owner-scoped via the job's connection)."""

    def read(self, conn: Connection, *, conversation_id: str) -> TitleRefreshData | None:
        """Read the current title + transcript, or ``None`` if the conversation is gone."""
        ...

    def write_title(self, conn: Connection, *, conversation_id: str, title: str) -> bool:
        """Persist the refreshed title; ``False`` if the conversation vanished."""
        ...


class PgTitleRepository:
    """Postgres-backed :class:`TitleRepository` (owner-scoped via the job conn)."""

    def read(self, conn: Connection, *, conversation_id: str) -> TitleRefreshData | None:
        row = conn.execute(
            select(conversations.c.title).where(conversations.c.id == conversation_id)
        ).one_or_none()
        if row is None:
            return None
        # Only the messages still in force: an edit or a regenerate supersedes rows
        # without deleting them (R9-025), and a title must describe what the user now
        # sees, not the wording they replaced (R9-317).
        rows = conn.execute(
            select(messages.c.role, messages.c.content)
            .where(
                messages.c.conversation_id == conversation_id,
                messages.c.superseded_at.is_(None),
            )
            .order_by(messages.c.created_at, messages.c.id)
        ).all()
        transcript = tuple(
            (r.role, r.content) for r in rows if r.role in _TRANSCRIPT_ROLES and r.content
        )
        return TitleRefreshData(title=row.title or "", transcript=transcript)

    def write_title(self, conn: Connection, *, conversation_id: str, title: str) -> bool:
        result = conn.execute(
            update(conversations).where(conversations.c.id == conversation_id).values(title=title)
        )
        return bool(result.rowcount)


def transcript_excerpt(transcript: Sequence[tuple[str, str]]) -> str:
    """Format the titling excerpt: first 4 + last 12 messages, ≤500 chars each."""
    if len(transcript) <= _EXCERPT_HEAD_MESSAGES + _EXCERPT_TAIL_MESSAGES:
        rows = list(transcript)
    else:
        rows = [
            *transcript[:_EXCERPT_HEAD_MESSAGES],
            ("system", "[… earlier messages omitted …]"),
            *transcript[-_EXCERPT_TAIL_MESSAGES:],
        ]
    lines: list[str] = []
    for role, content in rows:
        text = " ".join(content.split())
        if len(text) > _EXCERPT_MESSAGE_CHARS:
            text = text[:_EXCERPT_MESSAGE_CHARS] + "…"
        lines.append(f"{role}: {text}")
    return "\n".join(lines)


def first_words_title(transcript: Sequence[tuple[str, str]]) -> str | None:
    """The first words of the first user message, as a fallback title, or ``None``.

    Used only for a conversation with no title yet whose generation was unusable, so
    a single-exchange conversation is not left untitled. ``None`` when the user has
    said nothing (an originated conversation with only the persona's message).
    """
    first_user = next((content for role, content in transcript if role == "user"), "")
    # The user's own words, not a model's: no instruction-echo filter, which would
    # reject an ordinary opener such as "we need to plan...". Trim and cap only.
    title = " ".join(first_user.split()[:_FALLBACK_TITLE_WORDS])
    title = title.strip("\"'“”‘’`").rstrip(".!?,;:").strip()[:_FALLBACK_TITLE_CHARS]
    return title or None


def build_title_refresh_generator(backend: ChatBackend) -> Callable[[str], Awaitable[str]]:
    """Close the composed title-tier backend over a transcript→raw-title call.

    The backend is resolved ONCE at worker composition (``worker_root``), the
    exact synthesis pattern — never per job. The prompt asks for a whole-
    conversation title; the STRICT sanitizer downstream rejects an instruction
    echo, so a weak model degrades to keep-existing, never to a stored prompt.
    """

    async def generate(excerpt: str) -> str:
        from datetime import UTC, datetime  # noqa: PLC0415

        from persona.schema.conversation import ConversationMessage  # noqa: PLC0415

        now = datetime.now(UTC)
        prompt = [
            ConversationMessage(
                role="system",
                content=(
                    "You are shown a conversation transcript. Summarise the WHOLE "
                    "conversation as a title of at most 5 words. Output ONLY the "
                    "title — no quotes, no punctuation, no prose."
                ),
                created_at=now,
            ),
            ConversationMessage(role="user", content=excerpt, created_at=now),
        ]
        response = await backend.chat(prompt, temperature=0.0, max_tokens=24)
        return response.content or ""

    return generate


class TitleRefreshHandler:
    """Re-title one conversation from its transcript; keep-existing on a bad gen."""

    def __init__(
        self,
        *,
        generator: Callable[[str], Awaitable[str]],
        repository: TitleRepository,
        event_channel: UserEventChannel | None = None,
        credits_policy: CreditsPolicy | None = None,
        rls_engine: Engine | None = None,
        cost_source: CostSource | None = None,
        floor: int = 1,
        may_start: MayStart = always_open,
    ) -> None:
        self._generate = generator
        self._repo = repository
        self._event_channel = event_channel
        #: Spec M3 (T5): a title refresh is a real model call the owner benefits from with
        #: nobody in the loop, which is exactly the background-LLM shape. It was billed to
        #: nobody: it never reached ``bill_background_llm``, and its backend was composed
        #: with ``metered=False``, so the call recorded no usage to bill from either.
        #: ``None`` (an unmetered install) leaves the refresh byte-identical to before.
        self._credits_policy = credits_policy
        self._rls_engine = rls_engine
        self._cost_source = cost_source
        self._floor = floor
        #: R9-094: whether background work may start for the owner now.
        self._may_start = may_start

    async def handle(self, payload: TitleRefreshJobPayload, context: JobContext) -> None:
        # R9-020 keep-existing contract: import the STRICT sanitizer half — a
        # rejected generation must NOT fall back to first-words on refresh.
        from persona_api.services.chat_service import sanitize_title_candidate  # noqa: PLC0415

        with context.connection() as conn:
            data = self._repo.read(conn, conversation_id=payload.conversation_id)
        if data is None or not data.transcript:
            return  # conversation deleted (or empty) between enqueue and run — nothing to do.

        if not self._may_start(context.owner_id):
            words = None if data.title else first_words_title(data.transcript)
            if words is not None:
                self._write(context, payload.conversation_id, words)
            return

        # The model call runs OUTSIDE any DB transaction (never hold a conn
        # across an LLM await); the write below re-checks existence.
        with collect_llm_usage() as usage:
            raw = await self._generate(transcript_excerpt(data.transcript))
        # Bill before the sanitize/keep-existing branch below: the model call HAPPENED and
        # cost real money whether or not its output was usable, and a rejected generation is
        # exactly when we would otherwise silently absorb the cost.
        totals = usage.totals()
        bill_background_llm(
            credits_policy=self._credits_policy,
            rls_engine=self._rls_engine,
            owner_id=context.owner_id,
            provider=totals.provider,
            model=totals.model,
            prompt_tokens=totals.prompt_tokens,
            completion_tokens=totals.completion_tokens,
            cost_usd=totals.cost_usd,
            failed_tries=totals.failed_tries,
            surface="title_refresh",
            billing_key=title_refresh_idempotency_key(payload),
            cost_source=self._cost_source,
            floor=self._floor,
        )
        candidate = sanitize_title_candidate(raw)
        if candidate is None and not data.title:
            # PR #73 review M1: an UNTITLED conversation is named from the user's own
            # first words rather than left unnamed until a later threshold. A titled
            # one keeps its title below: a refresh never regresses a good title.
            candidate = first_words_title(data.transcript)
        if candidate is None:
            _logger.warning(
                "title refresh kept the existing title — generation unusable "
                "(echo/empty); the sanitizer would only have offered first-words",
                conversation_id=payload.conversation_id,
                threshold=payload.threshold,
            )
            return
        if candidate == data.title:
            return  # already describes the conversation — no write, no ping.

        if not self._write(context, payload.conversation_id, candidate):
            return  # deleted mid-generation: graceful no-op.

        context.meter(
            amount_micros=0,
            kind="model",
            detail={
                "surface": "title_refresh",
                "conversation_id": payload.conversation_id,
                "threshold": str(payload.threshold),
            },
        )

    def _write(self, context: JobContext, conversation_id: str, title: str) -> bool:
        """Store the title and tell the open tabs; ``False`` when the conversation is gone."""
        with context.connection() as conn:
            written = self._repo.write_title(conn, conversation_id=conversation_id, title=title)
        if not written:
            return False
        # Post-commit liveness ping (R9-012 channel): open tabs refetch the
        # sidebar and see the improved title without a reload. Best-effort.
        from persona_api.services.notifications_service import (  # noqa: PLC0415
            publish_sidebar_changed,
        )

        publish_sidebar_changed(
            self._event_channel,
            owner_id=context.owner_id,
            reason="conversation.title_updated",
        )
        return True


def register_title_refresh_handler(
    registry: JobRegistry,
    *,
    generator: Callable[[str], Awaitable[str]],
    repository: TitleRepository | None = None,
    event_channel: UserEventChannel | None = None,
    credits_policy: CreditsPolicy | None = None,
    rls_engine: Engine | None = None,
    cost_source: CostSource | None = None,
    floor: int = 1,
    may_start: MayStart = always_open,
) -> None:
    """Register the title-refresh tenant (R9-020; the episodic-registration shape)."""
    registry.register(
        JobTypeSpec(
            type=TITLE_REFRESH_JOB_TYPE,
            payload_model=TitleRefreshJobPayload,
            handler=TitleRefreshHandler(
                generator=generator,
                repository=repository if repository is not None else PgTitleRepository(),
                event_channel=event_channel,
                credits_policy=credits_policy,
                rls_engine=rls_engine,
                cost_source=cost_source,
                floor=floor,
                may_start=may_start,
            ),
            idempotency_key=title_refresh_idempotency_key,
            retry=RetryPolicy(max_attempts=2),
            lease=MEDIUM_LEASE,
        )
    )


def enqueue_title_refresh(
    queue: JobQueue,
    *,
    owner_id: str,
    conversation_id: str,
    threshold: int,
    edited_message_id: str | None = None,
    backfill: bool = False,
) -> JobRecord | None:
    """Enqueue one threshold-keyed refresh; a duplicate is A0's ``ON CONFLICT`` no-op.

    ``edited_message_id`` marks the re-title of an edited first message (R9-317) and
    keys the job on that message instead of the threshold. ``backfill`` marks the
    untitled sweep's job, keyed in its own namespace. The payload omits both when
    unset, so a threshold job's stored payload is byte-identical to before.

    Returns the inserted record, or ``None`` when the key already exists (the
    dedup outcome — observable, so tests prove it rather than assume it).
    """
    payload = TitleRefreshJobPayload(
        conversation_id=conversation_id,
        threshold=threshold,
        edited_message_id=edited_message_id,
        backfill=backfill,
    )
    return queue.enqueue(
        type=TITLE_REFRESH_JOB_TYPE,
        owner_id=owner_id,
        payload=payload.model_dump(exclude_defaults=True),
        idempotency_key=title_refresh_idempotency_key(payload),
    )
