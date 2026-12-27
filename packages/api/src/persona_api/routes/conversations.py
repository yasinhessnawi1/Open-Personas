"""Conversation lifecycle + SSE chat routes (spec 08, T08, §5.2, KEYSTONE 1).

The message endpoint streams ``ConversationLoop.turn`` over SSE. Every route is
RLS-scoped via ``get_current_user``. The per-request loop builder comes from
``app.state.build_conversation_loop`` (the runtime factory, T10).
"""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import datetime  # noqa: TC003 (used in cast() at runtime)
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from persona.graph.errors import GraphNodeBusyError
from persona.logging import get_logger
from persona.stores.episodic import EpisodicStore

from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.errors import MemoryNodeChangedError, TurnNotActiveError
from persona_api.jobs.handlers.conversation_memory_forget import (
    conversation_memory_forget_queue_available,
)
from persona_api.jobs.handlers.file_extract import (
    FILE_EXTRACT_JOB_TYPE,
    enqueue_file_extract,
    file_extract_queue_ready,
)
from persona_api.middleware.rate_limit import enforce_rate_limit, rate_limit
from persona_api.routes._params import PersonaIdPath
from persona_api.routes._runtime_guard import require_runtime_wired
from persona_api.schemas import (
    ActiveTurnResponse,
    ConversationDetail,
    ConversationForgetPreview,
    ConversationSummary,
    CreateConversationRequest,
    EditMessageRequest,
    MessageView,
    PostMessageRequest,
    TurnIntoFileRequest,
    TurnIntoFileResponse,
)
from persona_api.services import (
    audit_service,
    chat_service,
    conversation_memory_forget,
    document_service,
    forget_conversation_graph,
    memory_service,
    notifications_service,
    worker_gate,
)
from persona_api.services.approval_reply import answer_approval
from persona_api.services.message_metadata import channel_for_client
from persona_api.services.origination_adapters import approvals_page_url

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona_api.background.chat_turn_worker import ChatTurnHandle
    from persona_api.services.approval_reply import AnsweredApproval

_log = get_logger("api.conversations")

_log = get_logger("api.conversations")

router = APIRouter(prefix="/v1", tags=["conversations"])

#: On every chat stream: the id of the message the turn writes, for ``active-turn/cancel``.
TURN_MESSAGE_ID_HEADER = "X-Turn-Message-Id"


@router.post(
    "/personas/{persona_id}/conversations",
    status_code=status.HTTP_201_CREATED,
    response_model=ConversationSummary,
)
async def create_conversation(
    persona_id: PersonaIdPath,
    body: CreateConversationRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ConversationSummary:
    """Start a new conversation against a persona."""
    conv_id = chat_service.create_conversation(
        rls_engine=request.app.state.rls_engine,
        owner_id=user.id,
        persona_id=persona_id,
        title=body.title,
        origin=body.origin,
    )
    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="conversation.create",
        target=conv_id,
    )
    # R9-012: post-commit sidebar liveness ping — the owner's OTHER tabs/devices
    # soft-refresh their sidebar (data-only; best-effort, never fails the create).
    notifications_service.publish_sidebar_changed(
        getattr(request.app.state, "event_channel", None),
        owner_id=user.id,
        reason="conversation.created",
    )
    row = chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conv_id
    )
    return _summary(row)


@router.get("/conversations", response_model=list[ConversationSummary])
async def list_conversations(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),  # noqa: ARG001 — RLS via contextvar
    limit: int = 50,
    offset: int = 0,
) -> list[ConversationSummary]:
    """List the caller's conversations (paginated; RLS-scoped)."""
    rows = chat_service.list_conversations(
        rls_engine=request.app.state.rls_engine, limit=min(limit, 200), offset=offset
    )
    return [_summary(r) for r in rows]


def _message_view(m: dict[str, Any]) -> MessageView:
    """Project one saved ``messages`` row onto the conversation GET's message shape."""
    status_value = m.get("streaming_status")
    return MessageView(
        id=str(m["id"]),
        role=str(m["role"]),
        content=str(m["content"]),
        created_at=m["created_at"],
        channel=channel_for_client(m.get("channel")),
        # Spec 35 D-35-2: persisted routing tier for the per-message chip.
        tier_used=cast("str | None", m.get("tier_used")),
        # Spec P3 (P3-D-2): project the persisted ordered rich event log
        # (P1's ``stream_events`` column) so the frontend reconstructs the
        # interleaved view. Reuses the existing reattach-surface coercion;
        # an empty/NULL column collapses to ``None`` → text-only render
        # (byte-exact back-compat, criterion 5).
        events=_coerce_stream_events(m.get("stream_events")) or None,
        # Spec C0: the persona spoke first here; the badge survives a reload.
        originated=bool(m.get("originated", False)),
        # R9-333: how a streamed turn ended, so a client that lost the stream can
        # tell a reply that finished cleanly from one that failed.
        streaming_status=str(status_value) if status_value is not None else None,
    )


@router.get("/conversations/{conversation_id}", response_model=ConversationDetail)
async def get_conversation(
    conversation_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),  # noqa: ARG001 — RLS via contextvar
) -> ConversationDetail:
    """Get a conversation's full message history (404 if not the caller's)."""
    row = chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    messages = cast("list[dict[str, Any]]", row["messages"])
    return ConversationDetail(
        id=str(row["id"]),
        persona_id=str(row["persona_id"]),
        title=str(row["title"]),
        origin=cast("Any", row["origin"]),
        messages=[_message_view(m) for m in messages],
        created_at=cast("datetime", row["created_at"]),
        updated_at=cast("datetime", row["updated_at"]),
    )


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    forget_memory: bool = Query(
        default=False,
        description=(
            "Also forget the episodic memory this conversation produced (Spec K11, "
            "D-K11-9): exact match on chunks stamped with this conversation's id, "
            "content-match fallback for legacy (pre-stamp) chunks. Also takes the "
            "facts learned from it out of Memory (R9-304): a fact only this "
            "conversation supports is removed, one another source also supports loses "
            "this conversation as a source but keeps its wording, which may still include "
            "words from this conversation (R9-311); GET .../forget-preview counts them. 409 "
            "while Memory is being reorganised: the conversation, its messages and its "
            "memory stay, though its attached documents may already be removed; try "
            "again to finish. A failed episodic forget is never left behind (R9-311): "
            "where a background worker runs, it is recorded with the delete and retried "
            "until done; elsewhere it runs first, and a failure keeps the conversation "
            "for a retry (with the documents, its episodic memory may then be gone "
            "already). "
            "Off by default: a plain delete leaves the persona's memory intact."
        ),
    ),
) -> None:
    """Delete a conversation, its messages, its documents and the files made from its messages.

    Images stay, uploaded or made, and so do other files the persona made (R9-399). They
    are stored with the persona, not with the conversation, and are in its Files until
    they are deleted there (``DELETE /v1/personas/{persona_id}/artifacts/{ref}``). The
    delete dialog says so.

    Cascade reach (T19 per D-14-X-cascade-coordination):

    1. DB rows (existing): the ``conversations`` row + its ``messages`` /
       ``turn_logs`` via FK cascade.
    2. **Document workspace + DocumentStore chunks** (T19): every doc
       attached to the conversation, and every file made from a message
       ("Turn into file" saves it beside them), via
       :func:`document_service.remove_all_for_conversation` — the
       cascade-helper T13 introduced specifically for this reuse.
    3. **Episodic memory** (Spec K11, T3, D-K11-9), opt-in via
       ``forget_memory=true``: see :func:`chat_service.delete_conversation`'s
       docstring for the exact ∪ content-match cascade. A no-op when the
       memory backend isn't composed (community/no-DB edition) — the
       conversation delete itself is unaffected either way. Durable (R9-311,
       :mod:`persona_api.services.conversation_memory_forget`): with a worker here
       that runs the forget job, the forget is recorded in the row delete's
       transaction and retried until done; without one it runs before the row, so
       a failure leaves the conversation for a retry.
    4. **Knowledge-graph facts** (R9-304), with ``forget_memory=true``: in the
       row delete's own transaction, before the delete: see
       :mod:`persona_api.services.forget_conversation_graph`. Atomic with the
       row: a failure (or a 409 while a consolidation holds the graph) leaves
       the conversation, its messages and its memory in place, and the delete
       can be retried. The documents (step 2) run first and are not rolled back.

    A turn still streaming in this conversation is cancelled first (R9-316), the way
    persona erasure cancels its live work: it ends ``cancelled``, stops calling the
    model, and is not charged. Without this it ran on, failed
    at its write-back once the row was gone, and ended as an error.

    404 if not the caller's conversation (RLS-scoped).
    """
    # Pre-fetch persona_id BEFORE the DB delete — chat_service.delete_conversation
    # tears down the row, so we'd lose this lookup if we deferred it.
    # get_conversation also does the RLS ownership check (404 if cross-tenant).
    conv = chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    persona_id = str(conv["persona_id"])

    # R9-316: after the ownership check (so a foreign id cancels nothing) and before anything
    # is removed. Best effort and this process only, as ``_cancel_live_work`` is for a persona.
    turns = getattr(request.app.state, "chat_turn_registry", None)
    if turns is not None:
        turns.request_cancel(conversation_id)

    # K11-T3: wire the forget cascade's collaborators only when actually asked for
    # AND the memory backend is composed — a keyless/community boot without a
    # memory backend leaves the cascade a no-op (delete_conversation's own guard),
    # this just avoids building an EpisodicStore/partial for nothing.
    memory_backend = getattr(request.app.state, "memory_backend", None)
    audit_logger = getattr(request.app.state, "audit_logger", None)
    episodic_store = None
    match_texts = None
    if forget_memory and memory_backend is not None and audit_logger is not None:
        episodic_store = EpisodicStore(backend=memory_backend, audit_logger=audit_logger)
        match_texts = functools.partial(
            memory_service.match_episodic_by_text, memory_backend, audit_logger
        )

    # T19: document workspace + DocumentStore chunks (R5-D-4: via the storage backend so
    # uploads on S3 go too). BEFORE the row (R9-284): on hosted, document chunks are visible to
    # persona_app only through their conversation, so after the row delete this removed
    # nothing; and a store failure there answered 500 for a conversation already gone. Now a
    # failure leaves the conversation in place and the delete can be retried.
    # The documents waiting for the index leave its backlog too.
    file_storage = getattr(request.app.state, "file_storage", None)
    # Spec FV0 T9b (the owner's option A): every document's file in the conversation,
    # uploaded or made for it, goes BEFORE the row, with the bytes no other file
    # references. ``files_document_ref_check`` refuses the row delete otherwise. A produced
    # file without a doc ref keeps D-FV0-04: the row delete only clears its home. Also
    # before the documents' objects (Spec FV0 T11): an edit landing meanwhile then finds
    # its file gone after writing and removes what it wrote (the resurrection guard).
    build_document_store = getattr(request.app.state, "build_document_store", None)
    remove_documents = None
    if file_storage is not None and build_document_store is not None:
        remove_documents = functools.partial(
            document_service.remove_all_for_conversation,
            file_storage=file_storage,
            owner_id=user.id,
            persona_id=persona_id,
            conversation_id=conversation_id,
            document_store=build_document_store(),
            workspace_root=getattr(request.app.state, "workspace_root", None),
            rls_engine=getattr(request.app.state, "rls_engine", None),
        )
        # In a thread, so other requests go on: it deletes files and stored text.
        await asyncio.to_thread(remove_documents)
    index_scheduler = getattr(request.app.state, "document_index_scheduler", None)
    if index_scheduler is not None:
        try:
            await index_scheduler.forget_conversation(
                owner_id=user.id, conversation_id=conversation_id
            )
        except Exception:  # noqa: BLE001 - a waiting document of a deleted conversation is skipped
            _log.warning("could not drop the index backlog of {}", conversation_id)

    # R9-311: how the episodic forget is kept from being stranded by a failure. Durable when a
    # worker here runs the forget job; otherwise the forget runs before the row delete.
    memory_plan = (
        conversation_memory_forget.plan(
            owner_id=user.id,
            conversation_id=conversation_id,
            durable=conversation_memory_forget_queue_available(
                job_queue=getattr(request.app.state, "job_queue", None),
                in_process_worker=getattr(request.app.state, "in_process_worker", None),
            ),
        )
        if episodic_store is not None
        else None
    )

    # R9-304: forgetting the memory also takes the facts learned here out of the graph, in the
    # row delete's own transaction (see forget_conversation_graph). A no-op off Postgres.
    graph_forget = (
        functools.partial(
            forget_conversation_graph.forget_conversation_graph,
            owner_id=user.id,
            conversation_id=conversation_id,
        )
        if forget_memory
        else None
    )

    # DB delete (existing cascade to messages + turn_logs) + the K11-T3 episodic cascade. Off the
    # event loop: the graph step may wait for a running consolidation (R9-287's bound, 15 s).
    try:
        graph_counts = await asyncio.to_thread(
            chat_service.delete_conversation,
            rls_engine=request.app.state.rls_engine,
            conversation_id=conversation_id,
            forget_memory=forget_memory,
            persona_id=persona_id,
            episodic_store=episodic_store,
            match_texts=match_texts,
            match_floor=memory_service.ForgetSettings().similarity_floor,
            graph_forget=graph_forget,
            memory_plan=memory_plan,
        )
    except GraphNodeBusyError as exc:
        # The row and the graph are one transaction, so both stay (the documents above may be
        # gone already); a retry finishes the delete.
        raise MemoryNodeChangedError(
            "this conversation's memory is being reorganised, try again",
            context={"conversation_id": conversation_id},
        ) from exc

    # An upload that ended between the two steps above has stored its document again. One that
    # ends from here on finds the row gone and removes its own (routes/uploads.py). The delete
    # has happened, so a failure is logged and does not answer 500.
    if remove_documents is not None:
        try:
            await asyncio.to_thread(remove_documents)
        except Exception as exc:  # noqa: BLE001 - logged; the row cannot come back
            _log.warning(
                "documents of a deleted conversation may be left; conversation={cid} error={err}",
                cid=conversation_id,
                err=type(exc).__name__,
            )

    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="conversation.delete",
        target=conversation_id,
        metadata=_graph_audit(graph_counts),
    )
    # R9-012: post-commit sidebar liveness ping (see create_conversation).
    notifications_service.publish_sidebar_changed(
        getattr(request.app.state, "event_channel", None),
        owner_id=user.id,
        reason="conversation.deleted",
    )


def _graph_audit(counts: dict[str, int] | None) -> dict[str, str] | None:
    """The graph step's counts for the audit row: numbers only, never ids or content."""
    if not counts:
        return None
    return {
        "graph_facts_removed": str(counts.get("nodes_deleted", 0)),
        "graph_facts_stripped": str(counts.get("nodes_stripped", 0)),
    }


@router.get(
    "/conversations/{conversation_id}/forget-preview",
    response_model=ConversationForgetPreview,
)
async def preview_conversation_forget(
    conversation_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ConversationForgetPreview:
    """How many Memory facts forgetting this conversation's memory would remove (R9-304).

    For the delete dialog's "also forget" choice. A pure read: nothing is deleted. 404 if the
    conversation is not the caller's. Zeros where there is no graph.
    """
    chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    counts = await asyncio.to_thread(
        forget_conversation_graph.preview,
        request.app.state.rls_engine,
        owner_id=user.id,
        conversation_id=conversation_id,
    )
    return ConversationForgetPreview(
        facts_removed=counts.facts_removed, facts_kept=counts.facts_kept
    )


async def _maybe_resolve_pending_approval(
    request: Request,
    *,
    owner_id: str,
    conversation_id: str,
    reply: str,
    last_shown_id: str | None = None,
) -> StreamingResponse | None:
    """A6 chat-twin: resolve a decision reply against a pending approval on this conversation.

    Returns a minimal resolution SSE when the reply answers an open question of this conversation
    (:func:`~persona_api.services.approval_reply.answer_approval` decides, no model) and the
    resolution service is wired. Otherwise returns ``None`` → the caller runs a normal chat turn
    and the proposal stays PENDING. The durable status is read back for the honest reflection (the
    persona's re-confirm + any resumed-leg output arrive via the C0 message + the A11
    ``task.updated`` refetch, per A6-D-3/D-9).
    """
    build = getattr(request.app.state, "build_approval_resolver", None)
    if build is None:  # keyless / community-without-C0 boot — fall through to a normal turn
        return None
    answered = await answer_approval(
        engine=request.app.state.rls_engine,
        sink=request.app.state.chat_turn_sink,
        build_service=build,
        owner_id=owner_id,
        conversation_id=conversation_id,
        reply=reply,
        last_shown_id=last_shown_id,
        approvals_url=approvals_page_url(request.app.state.config),
    )
    return _approval_resolution_response(answered) if answered is not None else None


def _approval_resolution_response(answered: AnsweredApproval) -> StreamingResponse:
    """A minimal, immediately-ending SSE reflecting the durable resolution (A6-D-3 calm reflect).

    The question asked once more is saved in the chat like the first one, and sent along here: the
    page would show an empty reply until it loads the chat again. Its id goes along too: the page
    sends it back with the next message, which tells that the person has seen the question.
    """
    outcome = answered.outcome
    payload = {
        "kind": "approval_resolved",
        "outcome": outcome.outcome.value if outcome.outcome is not None else None,
        "executed": outcome.executed,
        "note": outcome.note,
        "status": answered.status.value,  # the DURABLE post-state, the reflection anchor
        "message_id": answered.question_id,
    }

    async def _gen() -> AsyncIterator[bytes]:
        if answered.question is not None:
            chunk = {"delta": answered.question, "is_final": False}
            yield f"event: chunk\ndata: {json.dumps(chunk)}\n\n".encode()
        yield f"event: done\ndata: {json.dumps(payload)}\n\n".encode()

    return StreamingResponse(_gen(), media_type="text/event-stream")


def _help_response(help_text: str) -> StreamingResponse:
    """The answer to a person in clear crisis (R9-403).

    Send, Retry and Edit ask ``app.state.crisis_help`` before anything that can refuse the
    message, the message limit included. That is why the limit is a call in those routes
    and not a dependency: a dependency runs before the route has seen the message.
    """
    return StreamingResponse(chat_service.stream_text(help_text), media_type="text/event-stream")


@router.post("/conversations/{conversation_id}/messages")
async def post_message(
    conversation_id: str,
    body: PostMessageRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    """Send a message; stream the response as SSE (§5.2, KEYSTONE 1).

    Multimodal (spec 13 T20): when ``body.images`` is non-empty the route
    constructs a multimodal :class:`ConversationMessage` content list
    (``[TextContent, ImageContent, ...]``) and passes ``turn_has_image=True``
    through to the runtime so :meth:`Router.choose` restricts to vision-capable
    tiers. The text-only path (``body.images is None``) is unchanged
    byte-for-byte — T03/T13 regression invariants hold.
    """
    help_text = await request.app.state.crisis_help.answer(
        user_id=user.id,
        conversation_id=conversation_id,
        message=body.content,
        channel=body.channel,
        images=body.images,
    )
    if help_text is not None:
        return _help_response(help_text)
    async with request.app.state.crisis_help.beside_refusal(
        conversation_id=conversation_id, message=body.content
    ):
        return await _send(conversation_id, body, request, user)


async def _send(
    conversation_id: str, body: PostMessageRequest, request: Request, user: AuthenticatedUser
) -> StreamingResponse:
    """The send, once the message is no clear crisis. Raises before the stream starts."""
    enforce_rate_limit(request, user.id, "messages")
    # Pre-flight the conversation existence/ownership BEFORE streaming begins, so
    # a missing/cross-tenant conversation returns a clean 404 (RLS-scoped) rather
    # than raising mid-stream after SSE headers are sent ("response already
    # started"). This is the per-endpoint RLS guard for the chat path (#4).
    chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    # Spec A6 chat-twin: a DECISION reply to a pending approval is NOT a model turn — route it to
    # the shared resolver (the SAME service the inbox uses), BEFORE the credits/runtime/long-op
    # guards (it is not a model turn), and reflect the durable outcome as a minimal SSE. Only a
    # decision-like message (the deterministic cue) that matches a pending approval on THIS
    # conversation is diverted; anything else falls through to the normal turn, leaving the proposal
    # PENDING (never auto-denied — the cue-gate's strictly-safer failure mode).
    approval_response = (
        await _maybe_resolve_pending_approval(
            request,
            owner_id=user.id,
            conversation_id=conversation_id,
            reply=body.content,
            last_shown_id=body.last_message_id,
        )
        if not body.images  # with a picture the message is more than a yes or no
        else None
    )
    if approval_response is not None:
        return approval_response
    # Pre-flight credit guard: 402 BEFORE streaming starts (D-11-12 / spec 11 §5).
    request.app.state.credits_policy.require_credits(
        rls_engine=request.app.state.rls_engine, user_id=user.id
    )
    # Pre-flight runtime guard: a keyless/unwired boot (no model configured) →
    # clean 503 BEFORE streaming, not an AttributeError 500 (R1-D-2).
    require_runtime_wired(request, "build_conversation_loop")

    # The text-only path's ``user_message`` is BYTE-FOR-BYTE unchanged (T03/T13
    # regression invariant); image-bearing turns thread ``images`` + the
    # ``turn_has_image`` flag separately so the runtime loop's signature stays
    # ``user_message: str`` (the loop's prompt + retrieval pipeline operate on
    # text; images travel as references on the side and are persisted on the
    # ``messages.images`` JSONB column per D-13-X-now option (c)).
    turn_has_image = bool(body.images)

    # F3 follow-up — build the DocumentContext from the conversation's
    # attached documents BEFORE streaming starts (so a sidecar-read failure
    # surfaces as a clean 500 before SSE headers are sent). Looks up the
    # persona_id from the conversation (the workspace path is
    # persona-scoped); falls back to an empty context when nothing's
    # attached — text-only behaviour is byte-for-byte unchanged.
    document_store_builder = getattr(request.app.state, "build_document_store", None)
    document_context = None
    try:
        conversation_row = chat_service.get_conversation(
            rls_engine=request.app.state.rls_engine,
            conversation_id=conversation_id,
        )
        persona_id_for_docs = str(conversation_row["persona_id"])
        document_context = await document_service.build_document_context(
            parser=request.app.state.document_parser,
            file_storage=request.app.state.file_storage,
            owner_id=user.id,
            persona_id=persona_id_for_docs,
            conversation_id=conversation_id,
            user_message=body.content,
            document_store=(document_store_builder() if document_store_builder else None),
            # D-FV0-31: a document whose index never started is picked up here.
            index_scheduler=getattr(request.app.state, "document_index_scheduler", None),
        )
    except Exception:  # noqa: BLE001 — document path is best-effort
        # If document-context construction fails, log + continue with
        # text-only behaviour. The persona just doesn't see the docs
        # this turn; the chat flow stays usable rather than hard-erroring.
        document_context = None

    # Spec P1 (D-P1-detached-execution): start the turn as a DETACHED background
    # task + stream its live tail. ``start_chat_turn`` persists the user message +
    # an in-progress assistant row, launches the worker (which checkpoints,
    # finalizes, and bills on clean completion — D-P1-billing-contract), and
    # returns the live handle. A client disconnect mid-stream no longer cancels
    # the turn; it keeps running and is re-tailable on return (T4). One-active-turn
    # is enforced here: a 409 (TurnAlreadyActiveError) raises cleanly BEFORE the
    # SSE response starts, never mid-stream.
    handle = await chat_service.start_chat_turn(
        rls_engine=request.app.state.rls_engine,
        sink=request.app.state.chat_turn_sink,
        registry=request.app.state.chat_turn_registry,
        loop_builder=request.app.state.build_conversation_loop,
        owner_id=user.id,
        conversation_id=conversation_id,
        user_message=body.content,
        channel=body.channel,
        images=list(body.images) if body.images else None,
        turn_has_image=turn_has_image,
        document_context=document_context,
        # Image-workspace cascade: thread the workspace root so the turn can
        # resolve the uploaded image bytes for the model + sandbox.
        workspace_root=getattr(request.app.state, "workspace_root", None),
        # Spec R7 (R7-D-4): the per-user long-op concurrency cap (chat SSE). 0 =
        # uncapped (community / unset), so existing behaviour is unchanged.
        max_concurrent_long_ops=getattr(request.app.state, "max_concurrent_long_ops", 0),
        # R9-318: always set by the app; no fallback, so a missing name fails loudly.
        long_op_instance=request.app.state.long_op_instance,
        # R5-D-4: the file-storage backend the turn resolves inbound image bytes
        # through (local/S3). workspace_root stays for the deferred file-tool paths.
        file_storage=getattr(request.app.state, "file_storage", None),
    )
    # Spec K2 (T8d): off-critical-path synthesis is enqueued at the turn boundary
    # by the detached worker on clean completion (relocated from the old inline
    # path into ChatTurnRegistry, which holds app.state.job_queue — D-K2-2 +
    # D-P1-detached-execution). No call-site wiring needed here.
    return StreamingResponse(
        chat_service.stream_turn(handle),
        media_type="text/event-stream",
        headers=_turn_response_headers(request, handle),
    )


def _turn_response_headers(request: Request, handle: ChatTurnHandle) -> dict[str, str]:
    """The id of the message this turn writes (TC0: a stop names it), and
    the rate-limit headers a chat-turn-shaped route copies onto its SSE response
    (FastAPI doesn't auto-merge a dependency's headers into a route-built
    ``StreamingResponse`` — shared by ``post_message`` / ``regenerate_message`` /
    ``edit_message``)."""
    decision = getattr(request.state, "rate_limit_decision", None)
    headers = decision.headers() if decision is not None else {}
    return {**headers, TURN_MESSAGE_ID_HEADER: handle.assistant_message_id}


@router.post("/conversations/{conversation_id}/messages/{assistant_message_id}/regenerate")
async def regenerate_message(
    conversation_id: str,
    assistant_message_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    """Regenerate the LAST assistant reply — a REAL retry (R9-025 leg C).

    Supersedes ``assistant_message_id`` (excluded from every future model prompt
    AND the message listing from this instant on — never deleted) and streams a
    brand-new reply to the SAME preceding user turn, exactly like
    ``POST …/messages`` streams a normal turn — reuses the identical detached
    turn machinery (billing, telemetry, one-active-turn, the R9-022 self-heal).

    422 (``chat_service.TurnTargetInvalidError``) unless ``assistant_message_id``
    IS the conversation's CURRENT last assistant message — v1 is conversation-
    TAIL-only (see ``chat_service.regenerate_turn``'s module docstring). Covers
    three cases uniformly via ``context.reason``: ``not_found`` (no such message
    in this conversation at all), ``not_last_assistant_message`` (exists but is
    an older turn), or ``already_superseded`` (a duplicate click / a race). 409
    (``TurnAlreadyActiveError``) if a turn is already streaming for this
    conversation — checked BEFORE any write, so a blocked regenerate never
    supersedes a reply with nothing queued to replace it.
    """
    help_text = await request.app.state.crisis_help.answer_retry(
        user_id=user.id, conversation_id=conversation_id, reply_id=assistant_message_id
    )
    if help_text is not None:
        return _help_response(help_text)
    async with request.app.state.crisis_help.beside_refusal(conversation_id=conversation_id):
        return await _retry(conversation_id, assistant_message_id, request, user)


async def _retry(
    conversation_id: str, assistant_message_id: str, request: Request, user: AuthenticatedUser
) -> StreamingResponse:
    """The Retry, once the last message is no clear crisis."""
    enforce_rate_limit(request, user.id, "messages")
    chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    request.app.state.credits_policy.require_credits(
        rls_engine=request.app.state.rls_engine, user_id=user.id
    )
    require_runtime_wired(request, "build_conversation_loop")

    handle = await chat_service.regenerate_turn(
        rls_engine=request.app.state.rls_engine,
        sink=request.app.state.chat_turn_sink,
        registry=request.app.state.chat_turn_registry,
        loop_builder=request.app.state.build_conversation_loop,
        owner_id=user.id,
        conversation_id=conversation_id,
        assistant_message_id=assistant_message_id,
        workspace_root=getattr(request.app.state, "workspace_root", None),
        max_concurrent_long_ops=getattr(request.app.state, "max_concurrent_long_ops", 0),
        # R9-318: always set by the app; no fallback, so a missing name fails loudly.
        long_op_instance=request.app.state.long_op_instance,
        file_storage=getattr(request.app.state, "file_storage", None),
    )
    return StreamingResponse(
        chat_service.stream_turn(handle),
        media_type="text/event-stream",
        headers=_turn_response_headers(request, handle),
    )


@router.patch("/conversations/{conversation_id}/messages/{message_id}/edit")
async def edit_message(
    conversation_id: str,
    message_id: str,
    body: EditMessageRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    """Edit the LAST user message's content and immediately re-run — R9-025 leg C.

    Supersedes ``message_id`` (and its assistant reply, when one already exists)
    and starts a brand-new turn on the edited ``body.content`` — streams exactly
    like ``POST …/messages`` (same detached turn machinery). See
    ``chat_service.edit_and_rerun_turn``'s docstring for the supersede+new-row
    representation decision and the ``{"edited_from": ...}`` marker.

    422 / 409 mirror ``regenerate_message`` exactly, except the v1 tail rule is
    "the LAST user message" (allowing for its own trailing assistant reply — the
    normal completed-turn shape; see ``chat_service._tail_target``).
    """
    help_text = await request.app.state.crisis_help.answer_edit(
        user_id=user.id,
        conversation_id=conversation_id,
        message_id=message_id,
        message=body.content,
    )
    if help_text is not None:
        return _help_response(help_text)
    async with request.app.state.crisis_help.beside_refusal(
        conversation_id=conversation_id, message=body.content
    ):
        return await _edit(conversation_id, message_id, body, request, user)


async def _edit(
    conversation_id: str,
    message_id: str,
    body: EditMessageRequest,
    request: Request,
    user: AuthenticatedUser,
) -> StreamingResponse:
    """The edit, once the new text is no clear crisis."""
    enforce_rate_limit(request, user.id, "messages")
    chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    request.app.state.credits_policy.require_credits(
        rls_engine=request.app.state.rls_engine, user_id=user.id
    )
    require_runtime_wired(request, "build_conversation_loop")

    handle = await chat_service.edit_and_rerun_turn(
        rls_engine=request.app.state.rls_engine,
        sink=request.app.state.chat_turn_sink,
        registry=request.app.state.chat_turn_registry,
        loop_builder=request.app.state.build_conversation_loop,
        owner_id=user.id,
        conversation_id=conversation_id,
        user_message_id=message_id,
        new_content=body.content,
        workspace_root=getattr(request.app.state, "workspace_root", None),
        max_concurrent_long_ops=getattr(request.app.state, "max_concurrent_long_ops", 0),
        # R9-318: always set by the app; no fallback, so a missing name fails loudly.
        long_op_instance=request.app.state.long_op_instance,
        file_storage=getattr(request.app.state, "file_storage", None),
        # R9-317: an edit of the first message is re-titled by the billed title job.
        job_queue=getattr(request.app.state, "job_queue", None),
    )
    return StreamingResponse(
        chat_service.stream_turn(handle),
        media_type="text/event-stream",
        headers=_turn_response_headers(request, handle),
    )


def _summary(row: dict[str, object]) -> ConversationSummary:
    # The LIST query (chat_service.list_conversations) attaches the derived
    # last-message fields (already truncated server-side); the CREATE path
    # returns a plain conversations row without them, so both are read with
    # ``.get`` and default to None — a just-created conversation has no
    # messages anyway, so None is the correct value there too.
    return ConversationSummary(
        id=str(row["id"]),
        persona_id=str(row["persona_id"]),
        title=str(row["title"]),
        # V9-D-3 birth-origin; default 'chat' guards a row read before migration 019.
        origin=cast("Any", row.get("origin", "chat")),
        created_at=row["created_at"],  # type: ignore[arg-type]
        updated_at=row["updated_at"],  # type: ignore[arg-type]
        last_message_preview=cast("str | None", row.get("last_message_preview")),
        last_message_role=cast("Any", row.get("last_message_role")),
    )


# -- Spec P1 reattach surface (mirrors the /runs/{id}/events + /cancel shape) ---


def _coerce_stream_events(value: object) -> list[dict[str, object]]:
    """Coerce the ``stream_events`` JSON column to a list of dicts (sqlite ↦ str)."""
    if value is None:
        return []
    if isinstance(value, str):
        loaded = json.loads(value)
        return list(loaded) if isinstance(loaded, list) else []
    return list(value) if isinstance(value, list) else []


@router.get("/conversations/{conversation_id}/active-turn", response_model=ActiveTurnResponse)
async def read_active_turn(
    conversation_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),  # noqa: ARG001 — RLS via contextvar
) -> ActiveTurnResponse:
    """The in-progress assistant turn for a conversation, for reattach-on-return (P1, T4).

    The web client calls this on return to detect a live turn and seed the partial
    (content + the tool/text interleave in ``stream_events``) before resubscribing
    to the live tail. 404 (``TurnNotActiveError``) when no turn is in flight — the
    client then reconciles via the conversation history. RLS-scoped → 404 if the
    conversation isn't the caller's.
    """
    chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    row = chat_service.get_active_turn(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    if row is None:
        raise TurnNotActiveError("no active turn", context={"conversation_id": conversation_id})
    return ActiveTurnResponse(
        message_id=str(row["id"]),
        streaming_status=str(row["streaming_status"]),
        content=str(row["content"]),
        stream_events=_coerce_stream_events(row.get("stream_events")),
    )


@router.get("/conversations/{conversation_id}/active-turn/events")
async def stream_active_turn_events(
    conversation_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),  # noqa: ARG001 — RLS via contextvar
) -> StreamingResponse:
    """Resubscribe to a live turn's SSE tail (reattach) — the SAME ``stream_turn``
    generator the originating POST streams (P1, T4; don't fork the transport).

    RLS-scoped ownership pre-check → 404 if the conversation isn't the caller's.
    404 (``TurnNotActiveError``) if no live turn is registered in-process (it
    finished / was interrupted / never started) — checked BEFORE the SSE response
    starts, so the client gets a clean 404 (then reconciles) rather than a
    half-open stream.
    """
    chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    registry = getattr(request.app.state, "chat_turn_registry", None)
    handle = registry.get(conversation_id) if registry is not None else None
    if handle is None:
        raise TurnNotActiveError("no active turn", context={"conversation_id": conversation_id})
    return StreamingResponse(chat_service.stream_turn(handle), media_type="text/event-stream")


@router.post(
    "/conversations/{conversation_id}/active-turn/cancel",
    status_code=status.HTTP_202_ACCEPTED,
)
async def cancel_active_turn(
    conversation_id: str,
    request: Request,
    message_id: str | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, str]:
    """Explicitly cancel a live chat turn (mirrors ``/runs/{id}/cancel``; P1, T4).

    Flips the turn's task cancel (``ChatTurnRegistry.request_stop``): the worker
    finalizes the partial as ``cancelled`` and charges the part already used, once.
    A turn stopped before it used anything is not charged.
    With ``message_id`` (the ``X-Turn-Message-Id`` of the turn's stream) only the turn
    writing that message is stopped, so a late stop cannot end the next answer.
    RLS-scoped → 404 if the conversation isn't the caller's; 404 if no live turn.
    """
    chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    registry = getattr(request.app.state, "chat_turn_registry", None)
    cancelled = (
        registry.request_stop(conversation_id, message_id=message_id)
        if registry is not None
        else False
    )
    if not cancelled:
        raise TurnNotActiveError("no active turn", context={"conversation_id": conversation_id})
    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="conversation.turn.cancel",
        target=conversation_id,
    )
    return {"status": "cancelling"}


@router.post(
    "/conversations/{conversation_id}/messages/{message_id}/turn-into-file",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=TurnIntoFileResponse,
    dependencies=[Depends(rate_limit("default"))],
)
async def turn_message_into_file(
    conversation_id: str,
    message_id: str,
    body: TurnIntoFileRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> TurnIntoFileResponse:
    """ "Turn into file" (R9-025b): enqueue a durable extraction job for one message.

    Message action → api endpoint → durable ``file_extract`` job (see that
    module's docstring for the episodic-context + doc-gen-sandbox-boundary
    decisions) — a shortcut replacing the ritual "now draft that as a PDF"
    follow-up turn.

    RLS-scoped via ``chat_service.get_conversation`` → 404 if the conversation
    isn't the caller's (cross-tenant) or doesn't exist. 404 if ``message_id``
    isn't a message of THIS conversation. 422 if the target isn't an
    ``assistant`` message — v1 scope: the ritual this replaces is "draft THAT
    REPLY as a file," not the user's own words. 503 if the feature isn't
    configured (no model backend / no sandbox pool composed) — the
    ``file_extract_queue_ready`` gate mirrors ``avatar_queue_ready``'s R9-013
    lesson: never enqueue into a handler-less worker. 503 ``background_work_unavailable`` on
    SQLite, where no worker can run (R9-469).
    """
    conv = chat_service.get_conversation(
        rls_engine=request.app.state.rls_engine, conversation_id=conversation_id
    )
    conv_messages = cast("list[dict[str, Any]]", conv["messages"])
    target = next((m for m in conv_messages if m["id"] == message_id), None)
    if target is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "message_not_found",
                "reason": "no such message in this conversation",
                "conversation_id": conversation_id,
                "message_id": message_id,
            },
        )
    if target["role"] != "assistant":
        raise HTTPException(
            status_code=422,
            detail={
                "error": "wrong_message_role",
                "reason": "only an assistant message can be turned into a file",
                "role": target["role"],
            },
        )

    job_queue = getattr(request.app.state, "job_queue", None)
    tier_registry = getattr(request.app.state, "tier_registry", None)
    sandbox_pool = getattr(request.app.state, "sandbox_pool", None)
    if job_queue is None or not file_extract_queue_ready(
        tier_registry=tier_registry, sandbox_pool=sandbox_pool
    ):
        raise HTTPException(
            status_code=503,
            detail={
                "error": "file_extract_unavailable",
                "reason": "turn-into-file is not configured on this deployment",
            },
        )

    worker_gate.require_worker_database(request.app.state.rls_engine, (FILE_EXTRACT_JOB_TYPE,))

    record = enqueue_file_extract(
        job_queue,
        owner_id=user.id,
        conversation_id=conversation_id,
        message_id=message_id,
        format=body.format,
    )
    audit_service.record(
        engine=request.app.state.rls_engine,
        user_id=user.id,
        action="conversation.message.turn_into_file",
        target=message_id,
        metadata={"format": body.format},
    )
    return TurnIntoFileResponse(job_id=record.id if record is not None else None, status="queued")
