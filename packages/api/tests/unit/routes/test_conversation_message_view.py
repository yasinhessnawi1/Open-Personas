"""The conversation GET's message projection carries the saved turn status (PR #70 review).

A web client that lost a turn's stream reloads the saved conversation to learn how
the turn ended. The saved row's ``streaming_status`` (``complete``, ``error``,
``cancelled``, ``interrupted``) is the record of that, so the GET serves it on each
message. ``None`` on rows written outside a streamed turn (user rows, legacy rows).
"""

from __future__ import annotations

from datetime import UTC, datetime

from persona_api.routes.conversations import _message_view

_NOW = datetime(2026, 12, 7, tzinfo=UTC)


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "m1",
        "role": "assistant",
        "content": "the whole answer",
        "created_at": _NOW,
        "channel": None,
        "tier_used": "mid",
        "stream_events": [{"kind": "text", "delta": "the whole answer"}],
        "originated": False,
        "streaming_status": "complete",
    }
    row.update(overrides)
    return row


def test_a_streamed_reply_carries_its_saved_status() -> None:
    view = _message_view(_row())
    assert view.streaming_status == "complete"
    assert view.events == [{"kind": "text", "delta": "the whole answer"}]
    assert view.tier_used == "mid"


def test_a_failed_reply_carries_error() -> None:
    assert _message_view(_row(streaming_status="error")).streaming_status == "error"


def test_a_row_without_a_status_carries_none() -> None:
    view = _message_view(
        _row(role="user", content="hello", stream_events=None, streaming_status=None)
    )
    assert view.streaming_status is None
    assert view.events is None
