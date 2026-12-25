"""T1 + T2b (spec P1) — the detached chat-turn worker: `ChatTurnRegistry`/`ChatTurnHandle`.

A chat turn runs as a detached ``asyncio.Task`` decoupled from the request, so a
client disconnect (navigate / reload / tab close) no longer cancels it
(D-P1-detached-execution). Mirrors ``RunRegistry`` 1:1.

T2b adds the streaming-shape parity with the old inline ``stream_chat``:
- the ``tier`` event is **captured into the terminal ``done`` payload**, not
  emitted as its own frame (D-08 gap-fix parity);
- a ``done`` event (usage / tier / budget) is emitted on CLEAN completion before
  the sentinel; an ``error`` event on loop failure (no ``done``);
- checkpoints are **throttled** (tool events flush immediately; text deltas
  debounce by char count — never per-token, D-P1-cadence);
- the credits deduct fires on the detached completion path — on CLEAN completion
  regardless of client presence, and NOT on cancel/error (the D-08-6 revision,
  D-P1-billing-contract).
"""

# ruff: noqa: ARG002 — scripted-loop signatures mirror ConversationLoop.turn intentionally.

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.types import StreamChunk, TokenUsage
from persona.schema.conversation import Conversation, ConversationMessage
from persona_api.background.chat_turn_worker import ChatTurnHandle, ChatTurnRegistry
from persona_api.errors import TurnAlreadyActiveError
from persona_api.middleware.rls_context import current_user_id
from persona_api.sandbox import get_sandbox_request_context
from persona_runtime.agentic.events import RunEvent
from persona_runtime.interaction_scope import InteractionRef, current_interaction

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

_OWNER = "user_alice"
_CONV = "conv_cafe"
_PERSONA = "astrid"
_MSG = "msg_assistant_1"


def _conversation() -> Conversation:
    return Conversation(conversation_id=_CONV, persona_id=_PERSONA, messages=[])


class _ScriptedLoop:
    """A fake ConversationLoop: emits a tier event, then scripted text chunks."""

    def __init__(self, deltas: list[str], *, usage: TokenUsage | None = None) -> None:
        self._deltas = deltas
        self._usage = usage
        self.seen_owner: str | None = None
        self.seen_conversation_id: str | None = None
        self.seen_interaction: InteractionRef | None = None

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **_kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        self.seen_owner = current_user_id.get()
        self.seen_interaction = current_interaction()
        ctx = get_sandbox_request_context()
        self.seen_conversation_id = ctx.conversation_id if ctx is not None else None
        if on_event is not None:
            await on_event(RunEvent.tier("frontier"))
        for i, delta in enumerate(self._deltas):
            is_final = i == len(self._deltas) - 1
            yield StreamChunk(
                delta=delta, is_final=is_final, usage=self._usage if is_final else None
            )


class _RecordingSink:
    """Records checkpoint + finalize calls for the orchestration assertions."""

    def __init__(self) -> None:
        self.checkpoints: list[str] = []
        self.finalize_calls: list[dict[str, Any]] = []

    def checkpoint(
        self,
        *,
        conversation_id: str,
        assistant_message_id: str,
        content: str,
        events: list[dict[str, object]],
    ) -> None:
        self.checkpoints.append(content)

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
    ) -> None:
        self.finalize_calls.append({"status": status, "content": content, "tier": tier})


class _RecordingCredits:
    """A CreditsPolicy double recording deduct calls (D-P1-billing-contract gate)."""

    def __init__(self) -> None:
        self.deducts: list[tuple[str, int, str]] = []

    def deduct(
        self, *, rls_engine: object, user_id: str, amount: int, reason: str, **_kwargs: object
    ) -> int:
        self.deducts.append((user_id, amount, reason))
        return 0


def _registry(
    sink: _RecordingSink,
    *,
    recording_credits: _RecordingCredits | None = None,
    credits_per_turn: int = 1,
) -> ChatTurnRegistry:
    return ChatTurnRegistry(
        sink=sink,
        rls_engine=object(),  # the recording credits double ignores it
        credits_policy=recording_credits,
        credits_per_turn=credits_per_turn,
    )


def _start(
    reg: ChatTurnRegistry, loop: object, *, on_complete: object | None = None
) -> ChatTurnHandle:
    return reg.start(
        conversation_id=_CONV,
        owner_id=_OWNER,
        assistant_message_id=_MSG,
        loop=loop,
        conversation=_conversation(),
        user_message="hello",
        on_complete=on_complete,
    )


def _drain(handle: ChatTurnHandle) -> list[object]:
    items: list[object] = []
    while not handle.events.empty():
        items.append(handle.events.get_nowait())
    return items


def _kinds(items: list[object]) -> list[str | None]:
    return [None if it is None else it[0] for it in items]  # type: ignore[index]


@pytest.mark.asyncio
async def test_start_streams_chunks_then_done_then_sentinel() -> None:
    reg = _registry(_RecordingSink())
    handle = _start(reg, _ScriptedLoop(["Hel", "lo"]))
    assert handle.task is not None
    await handle.task
    # tier is folded into `done` (not a frame); two chunks, then done, then sentinel.
    assert _kinds(_drain(handle)) == ["chunk", "chunk", "done", None]


@pytest.mark.asyncio
async def test_tier_is_captured_into_done_not_emitted_as_a_frame() -> None:
    reg = _registry(_RecordingSink())
    handle = _start(reg, _ScriptedLoop(["x"]))
    await handle.task
    items = _drain(handle)
    assert "tier" not in _kinds(items)
    done = next(it for it in items if it is not None and it[0] == "done")  # type: ignore[index]
    assert done[1]["tier"] == "frontier"  # type: ignore[index]


@pytest.mark.asyncio
async def test_done_carries_usage_from_the_final_chunk() -> None:
    usage = TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    reg = _registry(_RecordingSink())
    handle = _start(reg, _ScriptedLoop(["hi"], usage=usage))
    await handle.task
    done = next(it for it in _drain(handle) if it is not None and it[0] == "done")  # type: ignore[index]
    assert done[1]["usage"] == {"prompt_tokens": 10, "completion_tokens": 5}  # type: ignore[index]


@pytest.mark.asyncio
async def test_binds_owner_and_conversation_contextvars_while_running() -> None:
    loop = _ScriptedLoop(["x"])
    handle = _start(_registry(_RecordingSink()), loop)
    await handle.task
    assert loop.seen_owner == _OWNER
    assert loop.seen_conversation_id == _CONV
    # R9-253: a direct write in the turn names its conversation.
    assert loop.seen_interaction == InteractionRef(kind="conversation", id=_CONV)


@pytest.mark.asyncio
async def test_resets_contextvars_after_completion() -> None:
    handle = _start(_registry(_RecordingSink()), _ScriptedLoop(["x"]))
    await handle.task
    assert current_user_id.get() is None
    assert get_sandbox_request_context() is None
    assert current_interaction() is None


@pytest.mark.asyncio
async def test_finalize_called_once_complete_with_accumulated_content_and_tier() -> None:
    sink = _RecordingSink()
    handle = _start(_registry(sink), _ScriptedLoop(["Hel", "lo"]))
    await handle.task
    assert len(sink.finalize_calls) == 1
    assert sink.finalize_calls[0]["status"] == "complete"
    assert sink.finalize_calls[0]["content"] == "Hello"
    assert sink.finalize_calls[0]["tier"] == "frontier"


@pytest.mark.asyncio
async def test_loop_error_emits_error_frame_no_done_and_finalizes_error() -> None:
    class _BoomLoop:
        async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
            raise RuntimeError("boom")
            yield  # pragma: no cover — makes this an async generator

    sink = _RecordingSink()
    handle = _start(_registry(sink), _BoomLoop())
    await handle.task
    kinds = _kinds(_drain(handle))
    assert "error" in kinds
    assert "done" not in kinds
    assert sink.finalize_calls[0]["status"] == "error"
    assert get_sandbox_request_context() is None
    assert current_user_id.get() is None


@pytest.mark.asyncio
async def test_deduct_fires_once_on_clean_completion() -> None:
    recording_credits = _RecordingCredits()
    handle = _start(
        _registry(_RecordingSink(), recording_credits=recording_credits, credits_per_turn=7),
        _ScriptedLoop(["ok"]),
    )
    await handle.task
    # D-P1-billing-contract: bill on clean completion (regardless of presence).
    assert recording_credits.deducts == [(_OWNER, 7, "chat_turn")]


@pytest.mark.asyncio
async def test_deduct_exhaustion_does_not_lose_the_completed_turn() -> None:
    """Spec R2 F-04: the post-success biller may now raise ``CreditsExhaustedError``
    (the conditional decrement floors at 0). A turn that already RAN must still emit
    ``done`` + the sentinel — billing failure of completed work never discards it."""
    from persona.errors import CreditsExhaustedError

    class _ExhaustedCredits(_RecordingCredits):
        def deduct(
            self, *, rls_engine: object, user_id: str, amount: int, reason: str, **_kwargs: object
        ) -> int:
            self.deducts.append((user_id, amount, reason))
            raise CreditsExhaustedError("exhausted", context={"amount": str(amount)})

    exhausted_credits = _ExhaustedCredits()
    handle = _start(
        _registry(_RecordingSink(), recording_credits=exhausted_credits, credits_per_turn=5),
        _ScriptedLoop(["ok"]),
    )
    await handle.task
    kinds = _kinds(_drain(handle))
    # The deduct was attempted, raised, and yet the completed turn still finished
    # cleanly: a ``done`` frame is present and the stream is sentinel-terminated.
    assert exhausted_credits.deducts == [(_OWNER, 5, "chat_turn")]
    assert "done" in kinds, "an exhausted post-success bill must not drop the completed turn"
    assert "error" not in kinds, "a completed turn that can't be billed is not an error turn"
    assert kinds[-1] is None  # end-of-stream sentinel


@pytest.mark.asyncio
async def test_deduct_not_fired_on_error() -> None:
    class _BoomLoop:
        async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
            raise RuntimeError("boom")
            yield  # pragma: no cover

    recording_credits = _RecordingCredits()
    handle = _start(_registry(_RecordingSink(), recording_credits=recording_credits), _BoomLoop())
    await handle.task
    assert recording_credits.deducts == []  # error = no bill (D-08-6 unchanged for errors)


@pytest.mark.asyncio
async def test_deduct_not_fired_on_user_cancel() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingLoop:
        async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
            yield StreamChunk(delta="partial", is_final=False)
            started.set()
            await release.wait()
            yield StreamChunk(delta="never", is_final=True)  # pragma: no cover

    recording_credits = _RecordingCredits()
    reg = _registry(_RecordingSink(), recording_credits=recording_credits)
    handle = _start(reg, _BlockingLoop())
    await started.wait()
    reg.request_cancel(_CONV)
    await handle.task
    assert recording_credits.deducts == []  # explicit cancel = no bill, no partial billing


@pytest.mark.asyncio
async def test_on_complete_hook_awaited_only_on_clean_completion() -> None:
    called: list[str] = []

    async def _hook() -> None:
        called.append("done")

    handle = _start(_registry(_RecordingSink()), _ScriptedLoop(["x"]), on_complete=_hook)
    await handle.task
    assert called == ["done"]


@pytest.mark.asyncio
async def test_text_checkpoints_are_throttled_not_per_delta() -> None:
    # Three tiny deltas (well under the char threshold) → no intermediate
    # checkpoint write (the final state is persisted by finalize, not checkpoint).
    sink = _RecordingSink()
    handle = _start(_registry(sink), _ScriptedLoop(["a", "b", "c"]))
    await handle.task
    assert sink.checkpoints == []  # never per-token


@pytest.mark.asyncio
async def test_tool_event_forces_an_immediate_checkpoint() -> None:
    from persona.schema.tools import ToolCall

    class _ToolLoop:
        async def turn(
            self,
            conversation: Conversation,
            user_message: str,
            on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
            **_kwargs: object,
        ) -> AsyncIterator[StreamChunk]:
            assert on_event is not None
            await on_event(RunEvent.tool_calling(-1, [ToolCall(name="x", args={}, call_id="c1")]))
            yield StreamChunk(delta="done", is_final=True)

    sink = _RecordingSink()
    handle = _start(_registry(sink), _ToolLoop())
    await handle.task
    assert len(sink.checkpoints) >= 1  # the tool event flushed a checkpoint immediately


@pytest.mark.asyncio
async def test_activity_trail_persists_verbatim_in_order_through_completion() -> None:
    # P2 T4 (the trail-survives-reattach hold, CHAT surface): the chat event log persists
    # VERBATIM into messages.stream_events (no migration) and is what a reattach replays.
    # Assert activity_start/activity_end land in the finalize event log, IN ORDER, coexisting
    # with tool_result (keep-both, P2-D-3) — so a reattach reconstructs the trail unbroken.
    from persona.schema.tools import ToolCall, ToolResult

    captured: list[list[dict[str, object]]] = []

    class _CapturingSink(_RecordingSink):
        def finalize(self, *, events: list[dict[str, object]], **kw: Any) -> None:  # noqa: ANN401
            captured.append(events)
            super().finalize(events=events, **kw)

    class _ActivityChatLoop:
        async def turn(
            self,
            conversation: Conversation,
            user_message: str,
            on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
            **_kwargs: object,
        ) -> AsyncIterator[StreamChunk]:
            assert on_event is not None
            await on_event(
                RunEvent.tool_calling(-1, [ToolCall(name="web_search", args={}, call_id="c1")])
            )
            await on_event(
                RunEvent.activity_start(
                    -1,
                    activity_id="a1",
                    kind="web",
                    name="web_search",
                    label="Searching the web",
                    args_summary={"q": "rent"},
                )
            )
            await on_event(
                RunEvent.activity_end(
                    -1, activity_id="a1", status="ok", duration_ms=5.0, is_error=False
                )
            )
            await on_event(
                RunEvent.tool_result(
                    -1,
                    "web_search",
                    ToolResult(tool_name="web_search", content="results", call_id="c1"),
                )
            )
            yield StreamChunk(delta="done", is_final=True)

    handle = _start(_registry(_CapturingSink()), _ActivityChatLoop())
    await handle.task

    assert captured, "finalize must persist the event log"
    types = [e.get("type") for e in captured[-1]]
    assert "activity_start" in types
    assert "activity_end" in types
    assert "tool_result" in types  # keep-both (P2-D-3)
    # Ordered, not dropped/reordered — the honest reattach trail.
    assert types.index("activity_start") < types.index("activity_end")


@pytest.mark.asyncio
async def test_second_start_same_conversation_raises_turn_already_active() -> None:
    reg = _registry(_RecordingSink())
    handle = _start(reg, _ScriptedLoop(["slow"]))
    with pytest.raises(TurnAlreadyActiveError):
        _start(reg, _ScriptedLoop(["second"]))
    await handle.task


@pytest.mark.asyncio
async def test_handle_removed_from_registry_after_completion_no_leak() -> None:
    reg = _registry(_RecordingSink())
    handle = _start(reg, _ScriptedLoop(["x"]))
    assert reg.get(_CONV) is handle
    await handle.task
    assert reg.get(_CONV) is None


@pytest.mark.asyncio
async def test_new_turn_allowed_after_previous_completes() -> None:
    reg = _registry(_RecordingSink())
    first = _start(reg, _ScriptedLoop(["x"]))
    await first.task
    second = _start(reg, _ScriptedLoop(["y"]))
    await second.task
    assert reg.get(_CONV) is None


@pytest.mark.asyncio
async def test_request_cancel_marks_cancelled_and_finalizes_partial() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingLoop:
        async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
            yield StreamChunk(delta="partial", is_final=False)
            started.set()
            await release.wait()
            yield StreamChunk(delta="never", is_final=True)  # pragma: no cover

    sink = _RecordingSink()
    reg = _registry(sink)
    handle = _start(reg, _BlockingLoop())
    await started.wait()
    reg.request_cancel(_CONV)
    await handle.task
    assert sink.finalize_calls[0]["status"] == "cancelled"
    assert sink.finalize_calls[0]["content"] == "partial"
    assert reg.get(_CONV) is None


@pytest.mark.asyncio
async def test_a_stop_during_a_tool_keeps_the_text_and_frees_the_conversation() -> None:
    """TC0: the tool never reports back, the text so far is saved once, the next turn starts."""
    started = asyncio.Event()

    class _ToolLoop:
        last_turn_cost_cents = None

        def price_turn_so_far(self) -> None: ...

        async def turn(
            self,
            conversation: Conversation,
            user_message: str,
            on_event: Callable[[RunEvent], Awaitable[None]],
            **_k: object,
        ) -> AsyncIterator[StreamChunk]:
            yield StreamChunk(delta="Let me check.", is_final=False)
            await on_event(RunEvent.tool_calling(0, []))
            started.set()
            await asyncio.Event().wait()  # the tool is still running
            yield StreamChunk(delta="never", is_final=True)  # pragma: no cover

    sink = _RecordingSink()
    reg = _registry(sink)
    handle = _start(reg, _ToolLoop())
    await started.wait()
    assert reg.request_stop(_CONV) is True
    await handle.task

    assert [(c["status"], c["content"]) for c in sink.finalize_calls] == [
        ("cancelled", "Let me check.")
    ]
    # The stream just ends: no done, no error, no new frame.
    assert _kinds(_drain(handle)) == ["chunk", "event", None]

    second = _start(reg, _ScriptedLoop(["next answer"]))
    await second.task
    assert sink.finalize_calls[-1]["status"] == "complete"


@pytest.mark.asyncio
async def test_a_stop_as_the_turn_completes_changes_nothing_and_charges_once() -> None:
    """TC0: the answer is saved and charged, so its follow-up steps must still run.

    They are what creates the task the answer says was created.
    """
    following_up = asyncio.Event()
    release = asyncio.Event()
    followed_up: list[str] = []

    async def _follow_up() -> None:
        following_up.set()
        await release.wait()
        followed_up.append("ran")

    recording_credits = _RecordingCredits()
    sink = _RecordingSink()
    reg = _registry(sink, recording_credits=recording_credits)
    handle = _start(reg, _ScriptedLoop(["whole answer"]), on_complete=_follow_up)
    await following_up.wait()
    stopped = reg.request_stop(_CONV)
    release.set()
    await asyncio.wait([handle.task])

    assert stopped is False  # the route answers 404: there is nothing left to stop
    assert followed_up == ["ran"]
    assert [(c["status"], c["content"]) for c in sink.finalize_calls] == [
        ("complete", "whole answer")
    ]
    assert recording_credits.deducts == [(_OWNER, 1, "chat_turn")]
    assert "done" in _kinds(_drain(handle))


@pytest.mark.asyncio
async def test_the_cancel_route_does_not_cut_off_a_completed_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from persona_api.errors import TurnNotActiveError
    from persona_api.routes import conversations as routes

    monkeypatch.setattr(routes.chat_service, "get_conversation", lambda **_k: {})
    following_up = asyncio.Event()
    release = asyncio.Event()

    async def _follow_up() -> None:
        following_up.set()
        await release.wait()

    reg = _registry(_RecordingSink())
    handle = _start(reg, _ScriptedLoop(["whole answer"]), on_complete=_follow_up)
    await following_up.wait()
    state = SimpleNamespace(rls_engine=object(), chat_turn_registry=reg)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    with pytest.raises(TurnNotActiveError):
        await routes.cancel_active_turn(_CONV, request, SimpleNamespace(id=_OWNER))  # type: ignore[arg-type]
    release.set()
    await handle.task


@pytest.mark.asyncio
async def test_aclose_cancels_inflight_without_finalizing() -> None:
    release = asyncio.Event()
    started = asyncio.Event()

    class _BlockingLoop:
        async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
            started.set()
            await release.wait()
            yield StreamChunk(delta="x", is_final=True)  # pragma: no cover

    sink = _RecordingSink()
    reg = _registry(sink)
    handle = _start(reg, _BlockingLoop())
    await started.wait()
    await reg.aclose()
    assert sink.finalize_calls == []
    assert handle.task is not None
    assert handle.task.cancelled()
    assert get_sandbox_request_context() is None


# --------------------------------------------------------------------------- #
# R9-313: a turn that will not end cannot hold up the api's shutdown
# --------------------------------------------------------------------------- #


class _StuckLoop:
    """A turn whose cancel cannot land: it swallows every cancel and waits on ``stuck``.

    The shape of a turn whose undo is waiting on a database write that hangs (the
    R9-308 image hold waits for its thread without forwarding a cancel).
    """

    def __init__(self, started: asyncio.Event, stuck: asyncio.Event) -> None:
        self._started = started
        self._stuck = stuck

    async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
        self._started.set()
        while not self._stuck.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await self._stuck.wait()
        yield StreamChunk(delta="x", is_final=True)  # pragma: no cover


@pytest.mark.asyncio
async def test_aclose_gives_up_on_a_turn_that_will_not_end_and_logs_it() -> None:
    from loguru import logger as _loguru_logger

    started, stuck = asyncio.Event(), asyncio.Event()
    reg = ChatTurnRegistry(sink=_RecordingSink(), shutdown_timeout_s=0.05)
    handle = _start(reg, _StuckLoop(started, stuck))
    await started.wait()
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        # Bounded by the test itself, so a regression fails here instead of hanging the run.
        await asyncio.wait_for(reg.aclose(), timeout=5)
    finally:
        _loguru_logger.remove(sink_id)
        stuck.set()
        assert handle.task is not None
        with contextlib.suppress(asyncio.CancelledError):
            await handle.task
    abandoned = [line for line in captured if "abandoned" in line]
    assert len(abandoned) == 1
    assert _CONV in abandoned[0]
    assert _OWNER in abandoned[0]


@pytest.mark.asyncio
async def test_aclose_waits_for_every_turn_at_once_not_one_after_another() -> None:
    from loguru import logger as _loguru_logger

    started_a, started_b, stuck = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reg = ChatTurnRegistry(sink=_RecordingSink(), shutdown_timeout_s=0.5)
    first = _start(reg, _StuckLoop(started_a, stuck))
    second = reg.start(
        conversation_id="conv_other",
        owner_id=_OWNER,
        assistant_message_id="msg_assistant_2",
        loop=_StuckLoop(started_b, stuck),
        conversation=_conversation(),
        user_message="hello",
    )
    await started_a.wait()
    await started_b.wait()
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    loop = asyncio.get_running_loop()
    began = loop.time()
    try:
        await asyncio.wait_for(reg.aclose(), timeout=5)
        elapsed = loop.time() - began
    finally:
        _loguru_logger.remove(sink_id)
        stuck.set()
        for handle in (first, second):
            assert handle.task is not None
            with contextlib.suppress(asyncio.CancelledError):
                await handle.task
    # One shared budget: two stuck turns one after the other would take twice the bound.
    assert elapsed < 0.95
    abandoned = " ".join(line for line in captured if "abandoned" in line)
    assert _CONV in abandoned
    assert "conv_other" in abandoned


@pytest.mark.asyncio
async def test_aclose_does_not_wait_out_the_bound_when_every_turn_ends() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    class _BlockingLoop:
        async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
            started.set()
            await release.wait()
            yield StreamChunk(delta="x", is_final=True)  # pragma: no cover

    reg = ChatTurnRegistry(sink=_RecordingSink(), shutdown_timeout_s=30)
    handle = _start(reg, _BlockingLoop())
    await started.wait()
    await asyncio.wait_for(reg.aclose(), timeout=5)
    assert handle.task is not None
    assert handle.task.cancelled()


@pytest.mark.parametrize("bound", [0, -1])
def test_a_shutdown_bound_must_be_positive(bound: float) -> None:
    """Zero would mean "give up at once", not "off" (round 2 L3)."""
    with pytest.raises(ValueError, match="shutdown_timeout_s"):
        ChatTurnRegistry(sink=_RecordingSink(), shutdown_timeout_s=bound)


# --------------------------------------------------------------------------- #
# R9-033 — an empty assistant reply must never persist as a silent empty bubble
# --------------------------------------------------------------------------- #


class _EmptyLoop:
    """A fake loop whose model produced NOTHING — zero deltas, no tool events.

    The runtime's own guard (EmptyCompletionError) normally prevents this
    shape from completing cleanly; this double simulates the defense-in-depth
    scenario where an empty reply still reaches the persistence path.
    """

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **_kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        if on_event is not None:
            await on_event(RunEvent.tier("frontier"))
        yield StreamChunk(delta="", is_final=True)


class _ToolOnlyMarkerLoop:
    """A fake loop for the legitimate textless shape: tool work happened and the
    runtime persisted its honest no-visible-text marker to the conversation."""

    marker = "(No response was generated for this turn.)"

    async def turn(
        self,
        conversation: Conversation,
        user_message: str,
        on_event: Callable[[RunEvent], Awaitable[None]] | None = None,
        **_kwargs: object,
    ) -> AsyncIterator[StreamChunk]:
        from datetime import UTC, datetime

        from persona.schema.tools import ToolResult

        if on_event is not None:
            await on_event(RunEvent.tier("frontier"))
            await on_event(
                RunEvent.tool_result(
                    -1, "echo", ToolResult(tool_name="echo", content="ok", is_error=False)
                )
            )
        conversation.messages.append(
            ConversationMessage(role="user", content=user_message, created_at=datetime.now(UTC))
        )
        conversation.messages.append(
            ConversationMessage(role="assistant", content=self.marker, created_at=datetime.now(UTC))
        )
        yield StreamChunk(delta="", is_final=True)


@pytest.mark.asyncio
async def test_empty_reply_finalizes_error_not_silent_empty_complete() -> None:
    """R9-033: an empty reply reaching persistence must NOT finalize 'complete'
    with empty content — it finalizes 'error' (the retryable failed state the
    UI already renders) and emits the error frame, never a done frame."""
    from loguru import logger as _loguru_logger

    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    recording_credits = _RecordingCredits()
    try:
        sink = _RecordingSink()
        reg = _registry(sink, recording_credits=recording_credits)
        handle = _start(reg, _EmptyLoop())
        await handle.task
    finally:
        _loguru_logger.remove(sink_id)
    assert sink.finalize_calls[0]["status"] == "error"
    kinds = _kinds(_drain(handle))
    assert "error" in kinds
    assert "done" not in kinds
    # An empty turn is never billed.
    assert recording_credits.deducts == []
    # The WARNING names the conversation + persona so operators can trace it.
    joined = "".join(captured)
    assert "empty" in joined.lower()
    assert _CONV in joined
    assert _PERSONA in joined


@pytest.mark.asyncio
async def test_tool_only_turn_persists_runtime_marker_not_empty_content() -> None:
    """The legitimate textless shape (tool work + runtime marker) stays a clean
    completion — the marker the runtime persisted becomes the row content, so
    the transcript never shows an empty assistant bubble."""
    sink = _RecordingSink()
    reg = _registry(sink)
    handle = _start(reg, _ToolOnlyMarkerLoop())
    await handle.task
    assert sink.finalize_calls[0]["status"] == "complete"
    assert sink.finalize_calls[0]["content"] == _ToolOnlyMarkerLoop.marker
    kinds = _kinds(_drain(handle))
    assert "done" in kinds


@pytest.mark.asyncio
async def test_a_bind_that_raises_still_frees_the_long_op_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R9-253 review: the interaction bind sits inside the try whose finally does cleanup."""
    from persona_api.background import chat_turn_worker  # noqa: PLC0415

    def broken(*_a: object) -> object:
        raise ValueError("an interaction needs a kind and an id")

    monkeypatch.setattr(chat_turn_worker, "bind_interaction", broken)
    reg = _registry(_RecordingSink())
    released: list[str] = []
    monkeypatch.setattr(reg, "_release_op_slot", lambda h: released.append(h.conversation_id))
    handle = _start(reg, _ScriptedLoop(["x"]))
    with contextlib.suppress(ValueError):
        await handle.task
    assert released == [_CONV]


@pytest.mark.asyncio
async def test_a_slow_server_holds_up_neither_the_end_of_the_stream_nor_the_next_message() -> None:
    """R9-408: the turn's connections are closed after everything a person waits for."""
    closing = asyncio.Event()
    server_answered = asyncio.Event()

    class _SlowToClose(_ScriptedLoop):
        async def aclose(self) -> None:
            closing.set()
            await server_answered.wait()

    reg = _registry(_RecordingSink())
    handle = _start(reg, _SlowToClose(["x"]))
    assert handle.task is not None
    await asyncio.wait(
        {handle.task, asyncio.create_task(closing.wait())},
        timeout=10,
        return_when=asyncio.FIRST_COMPLETED,
    )
    assert closing.is_set()
    assert _kinds(_drain(handle)) == ["chunk", "done", None], "the stream is complete"
    assert reg.get(_CONV) is None, "the next message may start"
    server_answered.set()
    await handle.task


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [True, False])
async def test_only_an_unfinished_turn_hands_over_the_decision_it_held(fails: bool) -> None:
    held = {"cancel_proposal": "t1", "held_question": "Cancel it?"}

    class _Holding:
        held_if_unfinished = held

        async def turn(self, *_a: object, **_k: object) -> AsyncIterator[StreamChunk]:
            yield StreamChunk(delta="I'm here.", is_final=not fails)
            if fails:
                raise RuntimeError("the model went away")

    saved: list[dict[str, object]] = []

    class _Sink:
        def checkpoint(self, **_k: object) -> None: ...

        def finalize(self, **kwargs: object) -> None:
            saved.append(kwargs)

    handle = _start(_registry(_Sink()), _Holding())  # type: ignore[arg-type]
    assert handle.task is not None
    await handle.task
    assert [s.get("held") for s in saved] == [held if fails else None]
