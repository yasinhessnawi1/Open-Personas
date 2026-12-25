"""`MessagesTurnSink` — the ``messages``-backed chat-turn persistence (spec P1, T2).

The concrete :class:`~persona_api.background.chat_turn_worker.ChatTurnSink`: it
implements the persist-at-start + checkpoint + finalize-terminal model
(D-P1-checkpoint) that replaces the v1 persist-after-final discipline, so a chat
turn is **resumable** — the DB always reflects the latest progress.

- :meth:`open_turn` — at turn START (called by the route, before the detached
  task launches): persist the user message + an in-progress assistant row
  (``streaming_status='running'``). Returns the assistant message id (the
  checkpoint/finalize target). A reload mid-turn refetches both rows.
- :meth:`checkpoint` — UPDATE the in-progress assistant row's accumulating
  ``content`` + ``stream_events`` (called on a throttled cadence by the worker —
  D-P1-cadence).
- :meth:`finalize` — the terminal write. ``complete`` finalizes the assistant
  content + the conversation compaction state (the credits deduct rides this
  path — wired in T2b, D-P1-billing-contract); ``cancelled`` / ``error`` /
  ``interrupted`` mark the partial terminal without touching conversation state.
- :meth:`heal_orphaned_running` — the R9-022 lazy self-heal: called by
  ``chat_service.start_chat_turn`` once it has confirmed the in-process
  ``ChatTurnRegistry`` has no active turn for a conversation, so any surviving
  ``running`` row is provably an orphan (its owning process died mid-turn — a
  crash/restart, or an out-of-band task cancellation that skipped
  ``finalize``). Marks it ``interrupted`` so the next ``open_turn`` INSERT
  never trips the one-active-turn partial unique index on a dead row.

All writes are RLS-scoped via the ``current_user_id`` contextvar the caller
binds (the route for ``open_turn`` / ``heal_orphaned_running``; the worker for
``checkpoint`` / ``finalize``). ``streaming_status`` / ``stream_events`` are DB
columns only — never ``ConversationMessage`` fields (the C0 lesson; the
byte-for-byte corpus is the canary).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import and_, insert, null, or_, select, update

from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import messages as messages_t
from persona_api.errors import TurnTargetInvalidError
from persona_api.services.message_metadata import channel_payload_for_metadata

if TYPE_CHECKING:
    from persona.schema.conversation import Conversation
    from sqlalchemy import Connection, Engine

    from persona_api.schemas import ChannelContext, ImageRef

__all__ = ["MessagesTurnSink", "settle_replacement"]


#: On the reply of a rerun that gave the old messages back: their ids. Like
#: ``edited_from``, it lives in the ``channel`` JSON, where readers skip unknown keys.
_GAVE_BACK = "gave_back"


def _left_something(content: str, events: list[dict[str, object]] | None) -> bool:
    """Whether a turn left text, or used a tool (R9-429).

    A tool may have made a picture or sent a mail. A call without its result counts too:
    the turn was cut off there, and nobody knows whether the tool did its work.
    """
    return bool(content.strip()) or any(
        event.get("type") in {"tool_calling", "tool_result"} for event in events or []
    )


def settle_replacement(conn: Connection, *, message_id: str) -> None:
    """Decide which messages stand after a turn ended: its own, or those it replaced (R9-429).

    A Retry or an Edit hides the old rows as it opens, before the model is asked. If the
    turn then ends with nothing to show, the old rows are shown again, and its reply is
    hidden with the edited message it was for. A turn that completed, or left any text or
    tool work, stands: hiding that would make the next Retry do it a second time.

    The other way round too. A process that does not run a turn can take it for dead (the
    api and the connectors each know only their own turns) and give the old rows back. When
    the turn then ends with an answer, that answer takes their place after all, unless
    something else has by then.

    Does nothing for a turn that replaced nothing, or one that was itself replaced since.

    ``open_turn`` stamps all of its rows with one time, and that names them here: the old
    rows by ``superseded_at``, the edited message by ``created_at``, the reply one
    microsecond later.

    Args:
        conn: The transaction that ends the turn, so nobody sees half of this.
        message_id: The reply of the turn, with its last status, text and events saved.
    """
    reply = conn.execute(select(messages_t).where(messages_t.c.id == message_id)).first()
    if reply is None:
        return
    stands = reply.streaming_status == "complete" or _left_something(
        reply.content, reply.stream_events
    )
    opened_at = reply.created_at - timedelta(microseconds=1)
    here = messages_t.c.conversation_id == reply.conversation_id
    edited = and_(messages_t.c.role == "user", messages_t.c.created_at == opened_at)
    own = and_(here, or_(messages_t.c.id == message_id, edited))
    this = messages_t.c.id == message_id

    if reply.superseded_at is None and not stands:
        back = conn.execute(
            update(messages_t)
            .where(here, messages_t.c.superseded_at == opened_at)
            .values(superseded_at=None)
            .returning(messages_t.c.id)
        ).all()
        if back:
            conn.execute(update(messages_t).where(own).values(superseded_at=datetime.now(UTC)))
            ids = [str(row.id) for row in back]
            conn.execute(update(messages_t).where(this).values(channel={_GAVE_BACK: ids}))
    elif reply.superseded_at is not None and stands:
        ids = (reply.channel or {}).get(_GAVE_BACK, [])
        old = and_(messages_t.c.id.in_(ids), messages_t.c.superseded_at.is_(None))
        if ids and len(conn.execute(select(messages_t.c.id).where(old)).all()) == len(ids):
            conn.execute(update(messages_t).where(old).values(superseded_at=opened_at))
            conn.execute(update(messages_t).where(own).values(superseded_at=None))
            conn.execute(update(messages_t).where(this).values(channel=null()))


class MessagesTurnSink:
    """Persist a detached chat turn into the ``messages`` table (one RLS-scoped engine)."""

    def __init__(self, rls_engine: Engine) -> None:
        self._engine = rls_engine

    def open_turn(
        self,
        *,
        conversation_id: str,
        user_message: str,
        channel: ChannelContext | None,
        images: list[ImageRef] | None,
        persist_user_message: bool = True,
        edited_from: str | None = None,
        replaces: tuple[str, ...] = (),
        reply: str | None = None,
        held: dict[str, str] | None = None,
    ) -> str:
        """Persist the user message + an in-progress assistant row at turn START.

        Returns the assistant message id (the checkpoint/finalize target). The
        user row carries the ``channel`` passthrough (D-08-3) + the inbound
        ``images`` refs (D-13-X-now option c); the assistant row starts empty and
        ``running``. ``created_at`` gets a per-row microsecond offset so the
        user→assistant order is deterministic (the LIST preview window orders by
        ``created_at`` desc; a transaction's ``now()`` is otherwise constant).
        Bumps ``conversations.updated_at`` so the conversation surfaces as active
        the moment the turn starts.

        R9-025 leg C:

        - ``persist_user_message=False`` (regenerate) skips the user-row INSERT
          entirely: the preceding user message already exists, and ``replaces``
          names its old reply. Only the new in-progress assistant row is written, so
          the conversation never gets a duplicate user turn. ``user_message`` /
          ``channel`` / ``images`` are ignored in this mode.
        - ``edited_from`` (edit-and-rerun) stamps the NEW user row's ``channel``
          with ``{"edited_from": <old_message_id>}`` instead of the caller's
          ``channel`` (which is always ``None`` on this path — v1 edit is
          text-only) — a durable, queryable marker distinguishing an edited turn
          from an ordinary send. Harmless to every existing ``channel`` reader:
          :func:`persona_api.services.message_metadata.metadata_from_channel`
          only ever looks for its OWN ``runtime_metadata`` namespace and ignores
          unknown keys (fail-soft), and the A9 delegation/connector-passthrough
          readers key off their own top-level names the same way.
        - ``replaces`` names the messages this turn takes the place of. They get
          ``superseded_at`` (migration 047): never deleted or changed, but left out by
          every reader that filters ``superseded_at IS NULL`` (the model prompt, the web
          listing, the list preview). R9-429: this happens in the transaction that opens
          the turn, so the old answer is hidden only when a new one is on its way. A turn
          that ends with nothing to show gives it back (:func:`settle_replacement`).

        ``reply`` is the whole answer when no turn will run: the help text for a person in
        crisis (R9-403). The assistant row is then ``complete`` from the start, so it never
        takes the one-active-turn slot and a turn still streaming does not stand in its way.
        ``held`` is a decision that goes on waiting behind that answer.

        Raises ``IntegrityError`` if a turn is already streaming for this
        conversation (the partial unique index, D-P1-one-active-turn), and
        :class:`~persona_api.errors.TurnTargetInvalidError` (422) if a concurrent
        regenerate or edit has already replaced one of ``replaces``.
        """
        assistant_id = f"msg_{uuid.uuid4().hex}"
        channel_json = channel.model_dump() if channel is not None else None
        if edited_from is not None:
            channel_json = {"edited_from": edited_from}
        images_json: list[dict[str, str]] | None = (
            [{"workspace_path": img.workspace_path, "media_type": img.media_type} for img in images]
            if images
            else None
        )
        now = datetime.now(UTC)
        with self._engine.begin() as conn:
            if replaces:
                hidden = conn.execute(
                    update(messages_t)
                    .where(messages_t.c.id.in_(replaces), messages_t.c.superseded_at.is_(None))
                    .values(superseded_at=now)
                    .returning(messages_t.c.id)
                ).all()
                if len(hidden) != len(replaces):
                    # Raising undoes the whole turn, so nothing is left half replaced.
                    raise TurnTargetInvalidError(
                        "message was already superseded by a concurrent request",
                        context={
                            "conversation_id": conversation_id,
                            "message_id": replaces[0],
                            "reason": "already_superseded",
                        },
                    )
            if persist_user_message:
                conn.execute(
                    insert(messages_t).values(
                        id=f"msg_{uuid.uuid4().hex}",
                        conversation_id=conversation_id,
                        role="user",
                        content=user_message,
                        created_at=now,
                        channel=channel_json,
                        images=images_json,
                    )
                )
            conn.execute(
                insert(messages_t).values(
                    id=assistant_id,
                    conversation_id=conversation_id,
                    role="assistant",
                    content=reply or "",
                    created_at=now + timedelta(microseconds=1),
                    streaming_status="running" if reply is None else "complete",
                    stream_events=[{"kind": "text", "delta": reply}] if reply else [],
                    **({"channel": channel_payload_for_metadata(held)} if held else {}),
                )
            )
            conn.execute(
                update(conversations_t)
                .where(conversations_t.c.id == conversation_id)
                .values(updated_at=now)
            )
        return assistant_id

    def heal_orphaned_running(self, *, conversation_id: str) -> str | None:
        """Self-heal an orphaned ``running`` row with no live in-process turn (R9-022).

        The partial unique index (``uq_messages_one_streaming_per_conversation``
        — D-P1-one-active-turn) allows at most one ``running`` assistant row per
        conversation. A caller that has already confirmed the
        ``ChatTurnRegistry`` (the in-process liveness authority) has NO active
        turn for ``conversation_id`` knows any surviving ``running`` row is
        provably orphaned — its owning process died (a crash / restart
        mid-turn, or an out-of-band task cancellation that skipped
        ``finalize``; see ``chat_turn_worker``'s shutdown-cancel path) without
        ever writing a terminal state. The startup sweep
        (``background/restart_sweep.py``, D-P1-restart-sweep) reconciles the
        same class of row on the NEXT process boot; this is the lazy,
        between-restarts counterpart — applied the moment the conversation is
        next used, rather than only after an operator restarts the process.

        UPDATEs the row to ``'interrupted'`` — the vocabulary's exact terminal
        value for a non-clean end — WITHOUT touching its checkpointed
        ``content`` / ``stream_events``: this mirrors what
        ``finalize(status="interrupted", ...)`` would have written had the
        worker reached its terminal write, using whatever the last checkpoint
        left behind (there is no in-memory buffer left to finalize with — the
        process that held it is gone). An orphan with nothing to show gives back what
        it replaced, as in ``finalize`` (:func:`settle_replacement`).

        A no-op (returns ``None``) when there is no ``running`` row for this
        conversation — the overwhelmingly common case, since a healthy
        conversation never carries one between turns.

        Callers MUST call this only after confirming the registry has no
        active turn for ``conversation_id`` — the sink holds no reference to
        the registry, so it cannot check this itself (see
        ``chat_service.start_chat_turn``'s registry-check → heal → insert
        ordering).

        Returns:
            The healed assistant message id, or ``None`` if nothing needed
            healing.
        """
        with self._engine.begin() as conn:
            result = conn.execute(
                update(messages_t)
                .where(
                    messages_t.c.conversation_id == conversation_id,
                    messages_t.c.streaming_status == "running",
                )
                .values(streaming_status="interrupted")
                .returning(messages_t.c.id)
            )
            row = result.first()
            if row is not None:
                settle_replacement(conn, message_id=row.id)
        return str(row.id) if row is not None else None

    def append_user_message(self, *, conversation_id: str, content: str) -> None:
        """Persist a single user message — no assistant row (Spec A6 chat-twin approval reply).

        The chat twin routes a decision reply to the resolver rather than a model turn, so there is
        no streaming assistant row to open — but the user's reply must still appear in the
        transcript. Bumps ``conversations.updated_at`` so the conversation surfaces as active.
        """
        now = datetime.now(UTC)
        with self._engine.begin() as conn:
            conn.execute(
                insert(messages_t).values(
                    id=f"msg_{uuid.uuid4().hex}",
                    conversation_id=conversation_id,
                    role="user",
                    content=content,
                    created_at=now,
                )
            )
            conn.execute(
                update(conversations_t)
                .where(conversations_t.c.id == conversation_id)
                .values(updated_at=now)
            )

    def checkpoint(
        self,
        *,
        conversation_id: str,  # noqa: ARG002 — part of the ChatTurnSink contract
        assistant_message_id: str,
        content: str,
        events: list[dict[str, object]],
    ) -> None:
        """Persist the in-progress partial (throttled cadence is the worker's call)."""
        with self._engine.begin() as conn:
            conn.execute(
                update(messages_t)
                .where(messages_t.c.id == assistant_message_id)
                .values(content=content, stream_events=events)
            )

    def finalize(
        self,
        *,
        conversation_id: str,
        assistant_message_id: str,
        conversation: Conversation,
        status: str,
        content: str,
        events: list[dict[str, object]],
        tier: str | None = None,
        held: dict[str, str] | None = None,
    ) -> None:
        """Terminal write. ``status`` ∈ {complete, cancelled, error, interrupted}.

        ``complete`` finalizes the assistant content + ``tier_used`` + the
        conversation compaction state (the loop mutated ``conversation`` in
        place). The non-complete states keep the partial ``content`` + mark the
        row terminal but do NOT touch conversation state (the turn did not finish
        cleanly). One exception (TC0): a ``cancelled`` turn saves its compaction state. That
        only moves once a summary is finished, and a stopped turn is charged for it, so the
        next turn must not make it again. A turn with nothing to show gives back the messages
        it replaced (:func:`settle_replacement`). No billing here: the deduct rides this path
        in T2b
        (D-P1-billing-contract).

        A ``complete`` finalize also persists the final assistant message's runtime
        ``metadata`` (the loop-appended pending-rail state: ``contract_proposal`` /
        ``cancel_proposal`` / ``reschedule_proposal`` / ``proactive_question``) into the
        ``channel`` JSON under ``runtime_metadata`` — the A9-aligned message-attached JSON
        mechanism — so the next turn's conversation reload still sees the pending rail (the
        R4 rail-escape fix). Metadata-free turns leave ``channel`` NULL, byte-identical.
        ``held`` is the same for a turn that did not complete: the decision that waited while a
        person in distress wrote, which must not be lost with the answer.
        """
        values: dict[str, object] = {
            "content": content,
            "streaming_status": status,
            "stream_events": events,
            "tier_used": tier,
        }
        channel_payload = None
        if status == "complete":
            final = conversation.messages[-1] if conversation.messages else None
            if final is not None and final.role == "assistant":
                channel_payload = channel_payload_for_metadata(final.metadata)
        with self._engine.begin() as conn:
            reply = update(messages_t).where(messages_t.c.id == assistant_message_id)
            conn.execute(reply.values(**values))
            settle_replacement(conn, message_id=assistant_message_id)
            if channel_payload is not None:
                conn.execute(reply.values(channel=channel_payload))
            elif status != "complete" and held:
                # A hidden reply keeps the note ``settle_replacement`` left on it.
                shown = messages_t.c.superseded_at.is_(None)
                conn.execute(reply.where(shown).values(channel=channel_payload_for_metadata(held)))
            if status == "complete":
                conn.execute(
                    update(conversations_t)
                    .where(conversations_t.c.id == conversation_id)
                    .values(
                        compacted_summary=conversation.compacted_summary,
                        compacted_up_to=conversation.compacted_up_to,
                        updated_at=datetime.now(UTC),
                    )
                )
            elif status == "cancelled":
                conn.execute(
                    update(conversations_t)
                    .where(conversations_t.c.id == conversation_id)
                    .values(
                        compacted_summary=conversation.compacted_summary,
                        compacted_up_to=conversation.compacted_up_to,
                    )
                )
