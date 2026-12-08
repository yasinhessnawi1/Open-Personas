"""R9-020 — unit tests for the title-refresh trigger (thresholds + producer).

Fast, no-DB: the crossing function's EXACT firing set (one fire per threshold,
no re-fire between thresholds, parity-robust), the enqueue payload/idempotency
key shape, and the queue-absent no-op.
"""

from __future__ import annotations

from persona_api.jobs.handlers.title_refresh import (
    TITLE_REFRESH_JOB_TYPE,
    TitleRefreshJobPayload,
    enqueue_title_refresh,
    title_refresh_idempotency_key,
)
from persona_api.services.title_trigger import (
    TITLE_REFRESH_THRESHOLDS,
    crossed_title_threshold,
    enqueue_conversation_title_refresh,
)


class _RecordingQueue:
    def __init__(self, *, accept: bool = True) -> None:
        self.calls: list[dict[str, object]] = []
        self._accept = accept

    def enqueue(self, **kwargs: object) -> object | None:
        self.calls.append(kwargs)
        return object() if self._accept else None


# ----- the crossing function: exact set, no re-fire ---------------------------


def test_threshold_set_starts_at_the_first_completed_exchange() -> None:
    # Issue #8: 2 is the channel-independent floor. Every channel that persists a
    # completed turn crosses it, so no conversation has to reach four messages
    # before it has a name.
    assert TITLE_REFRESH_THRESHOLDS == (2, 4, 10, 24, 50, 100)


def test_turns_fire_exactly_the_threshold_set() -> None:
    # A conversation grows 0→2→4→…; walking every turn must fire each
    # threshold exactly once, in order, and nothing in between.
    fired: list[int] = []
    for prior in range(0, 120, 2):
        crossed = crossed_title_threshold(previous_count=prior, new_count=prior + 2)
        if crossed is not None:
            fired.append(crossed)
    assert fired == [2, 4, 10, 24, 50, 100]


def test_the_first_completed_turn_fires_on_every_channel() -> None:
    # The one crossing a connector-born or call-born conversation is guaranteed to
    # reach: its first completed exchange. Before issue #8 this returned None and
    # those conversations stayed untitled until a fourth message that often never came.
    assert crossed_title_threshold(previous_count=0, new_count=2) == 2
    # An assistant-only opener (a proactive/originated first message) lands on 1 and
    # the pair after it crosses 2 all the same, parity-robust as before.
    assert crossed_title_threshold(previous_count=1, new_count=3) == 2


def test_no_refire_between_thresholds() -> None:
    # Sitting past a threshold: every step until the NEXT threshold is None.
    assert crossed_title_threshold(previous_count=4, new_count=6) is None
    assert crossed_title_threshold(previous_count=6, new_count=8) is None
    # The next one fires exactly at its own crossing.
    assert crossed_title_threshold(previous_count=8, new_count=10) == 10


def test_crossing_is_parity_robust() -> None:
    # A voice-born / nudge-carrying conversation can sit on an odd count; the
    # window (previous, new] still catches the threshold it passes over.
    assert crossed_title_threshold(previous_count=3, new_count=5) == 4
    assert crossed_title_threshold(previous_count=9, new_count=11) == 10


def test_landing_exactly_on_a_threshold_counts_and_never_refires() -> None:
    assert crossed_title_threshold(previous_count=2, new_count=4) == 4
    assert crossed_title_threshold(previous_count=0, new_count=2) == 2
    # The NEXT growth step from exactly-4 must not re-fire 4 (half-open left edge).
    assert crossed_title_threshold(previous_count=4, new_count=5) is None


def test_an_empty_conversation_never_fires() -> None:
    # Nothing was written, so there is nothing to title, and the producer must not
    # enqueue a job that the handler would only no-op on.
    assert crossed_title_threshold(previous_count=0, new_count=0) is None
    assert crossed_title_threshold(previous_count=0, new_count=1) is None


def test_a_jump_over_several_thresholds_fires_the_highest() -> None:
    # One durable job per crossing EVENT: a bulk jump titles once, at the
    # latest (most-informed) threshold, not once per skipped threshold.
    assert crossed_title_threshold(previous_count=0, new_count=30) == 24


def test_non_growth_never_fires() -> None:
    assert crossed_title_threshold(previous_count=4, new_count=4) is None
    assert crossed_title_threshold(previous_count=10, new_count=4) is None


# ----- the producer: payload + key + no-op paths ------------------------------


def test_enqueue_fires_with_the_threshold_keyed_idempotency() -> None:
    q = _RecordingQueue()
    enqueue_conversation_title_refresh(
        q,  # type: ignore[arg-type]
        owner_id="u1",
        conversation_id="conv_1",
        previous_count=2,
        new_count=4,
    )
    assert len(q.calls) == 1
    call = q.calls[0]
    assert call["type"] == TITLE_REFRESH_JOB_TYPE
    assert call["owner_id"] == "u1"
    assert call["idempotency_key"] == "title:conv_1:4"
    assert call["payload"] == {"conversation_id": "conv_1", "threshold": 4}


def test_enqueue_is_a_noop_between_thresholds() -> None:
    q = _RecordingQueue()
    enqueue_conversation_title_refresh(
        q,  # type: ignore[arg-type]
        owner_id="u1",
        conversation_id="conv_1",
        previous_count=4,
        new_count=6,
    )
    assert q.calls == []


def test_enqueue_is_a_noop_without_a_queue() -> None:
    # Must not raise — the CLI / unit-test path has no durable queue.
    enqueue_conversation_title_refresh(
        None, owner_id="u1", conversation_id="conv_1", previous_count=2, new_count=4
    )


def test_idempotency_key_shape_is_title_conv_threshold() -> None:
    key = title_refresh_idempotency_key(
        TitleRefreshJobPayload(conversation_id="conv_9", threshold=24)
    )
    assert key == "title:conv_9:24"
    other = title_refresh_idempotency_key(
        TitleRefreshJobPayload(conversation_id="conv_9", threshold=50)
    )
    assert key != other  # a later threshold is a NEW refresh, never deduped away


# ----- R9-317: an edited first message is re-titled through the same job ------


def test_an_edit_retitle_has_its_own_key_per_edited_message() -> None:
    # The first exchange already spent ``title:{conv}:2``; an edit of the first
    # message needs a key of its own or A0 would dedup it away. One per edit: each
    # edit supersedes a different message.
    payload = TitleRefreshJobPayload(
        conversation_id="conv_9", threshold=2, edited_message_id="msg_old"
    )
    assert title_refresh_idempotency_key(payload) == "title:conv_9:edit:msg_old"
    assert title_refresh_idempotency_key(payload) != title_refresh_idempotency_key(
        TitleRefreshJobPayload(conversation_id="conv_9", threshold=2)
    )


def test_enqueue_for_an_edit_carries_the_edited_message() -> None:
    q = _RecordingQueue()
    enqueue_title_refresh(
        q,  # type: ignore[arg-type]
        owner_id="u1",
        conversation_id="conv_1",
        threshold=2,
        edited_message_id="msg_old",
    )
    (call,) = q.calls
    assert call["idempotency_key"] == "title:conv_1:edit:msg_old"
    assert call["payload"] == {
        "conversation_id": "conv_1",
        "threshold": 2,
        "edited_message_id": "msg_old",
    }


def test_a_threshold_payload_stored_before_the_edit_field_still_loads() -> None:
    # Rows already in the jobs table carry only conversation_id + threshold.
    payload = TitleRefreshJobPayload.model_validate({"conversation_id": "c", "threshold": 4})
    assert payload.edited_message_id is None
    assert title_refresh_idempotency_key(payload) == "title:c:4"


def test_the_trigger_says_whether_it_inserted_a_job() -> None:
    # PR #73 review L1: the edit re-title hook needs to know whether this very
    # completion queued the threshold job.
    assert (
        enqueue_conversation_title_refresh(
            _RecordingQueue(),  # type: ignore[arg-type]
            owner_id="u1",
            conversation_id="c",
            previous_count=0,
            new_count=2,
        )
        is True
    )
    assert (
        enqueue_conversation_title_refresh(
            _RecordingQueue(accept=False),  # type: ignore[arg-type]
            owner_id="u1",
            conversation_id="c",
            previous_count=0,
            new_count=2,
        )
        is False
    )
    assert (
        enqueue_conversation_title_refresh(
            _RecordingQueue(),  # type: ignore[arg-type]
            owner_id="u1",
            conversation_id="c",
            previous_count=2,
            new_count=3,
        )
        is False
    )
    assert (
        enqueue_conversation_title_refresh(
            None, owner_id="u1", conversation_id="c", previous_count=0, new_count=2
        )
        is False
    )


def test_a_backfill_job_has_its_own_key_namespace() -> None:
    # PR #73 review M1: a dead threshold job must not block the sweep's retry, so
    # the sweep never reuses ``title:{conv}:{n}``.
    payload = TitleRefreshJobPayload(conversation_id="conv_9", threshold=2, backfill=True)
    assert title_refresh_idempotency_key(payload) == "title:conv_9:backfill:2"
    q = _RecordingQueue()
    enqueue_title_refresh(
        q,  # type: ignore[arg-type]
        owner_id="u1",
        conversation_id="conv_9",
        threshold=2,
        backfill=True,
    )
    (call,) = q.calls
    assert call["idempotency_key"] == "title:conv_9:backfill:2"
    assert call["payload"] == {"conversation_id": "conv_9", "threshold": 2, "backfill": True}
