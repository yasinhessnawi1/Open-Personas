"""The persona Memories modal's origin, read the way the Memory panel reads it (R9-331).

``GET /v1/personas/{id}/memories`` used to call an origin a conversation when its id
started with ``"conv"`` and ignored ``interaction_kind``, so a run or a task leg never
linked and a kind-less id that merely looked like a conversation did. Each row's stored
provenance now goes through the memory service's own origin logic: the first grounded
entry, a conversation linked by ``conversation_id`` only when its kind is a conversation
(or unrecorded), and a run or task leg named by ``interaction_id`` and ``interaction_kind``
so the modal can route it like the panel does.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from persona_api.services import memory_service

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
_WRITTEN = NOW.isoformat()


def _entry(**fields: object) -> dict[str, Any]:
    """One stored provenance entry, as the graph_nodes JSONB column holds it."""
    return {"source": "persona_self", "persona_id": "p1", "written_at": _WRITTEN, **fields}


def _row(provenance: object) -> dict[str, Any]:
    return {
        "id": "n1",
        "concept_name": "Balto",
        "content": "The user walks Balto every morning.",
        "created_at": NOW,
        "provenance": provenance,
    }


def test_a_conversation_origin_links_to_its_conversation() -> None:
    item = memory_service.persona_memory_item(
        _row([_entry(interaction_id="conv_1", interaction_kind="conversation", grounding="g")])
    )

    assert item.conversation_id == "conv_1"
    assert item.interaction_id == "conv_1"
    assert item.interaction_kind == "conversation"


def test_a_run_origin_is_named_as_a_run_and_never_as_a_conversation() -> None:
    """The prefix check never linked a run; the modal now routes it to the run viewer."""
    item = memory_service.persona_memory_item(
        _row([_entry(interaction_id="run_7", interaction_kind="agentic_run", grounding="g")])
    )

    assert item.conversation_id is None
    assert item.interaction_id == "run_7"
    assert item.interaction_kind == "agentic_run"


def test_a_task_origin_is_named_as_a_task() -> None:
    item = memory_service.persona_memory_item(
        _row([_entry(interaction_id="task_9", interaction_kind="task", grounding="g")])
    )

    assert item.conversation_id is None
    assert item.interaction_id == "task_9"
    assert item.interaction_kind == "task"


def test_an_id_that_only_looks_like_a_conversation_is_not_linked_as_one() -> None:
    """The kind decides, not the id's spelling."""
    item = memory_service.persona_memory_item(
        _row([_entry(interaction_id="conv_lookalike", interaction_kind="agentic_run")])
    )

    assert item.conversation_id is None
    assert item.interaction_kind == "agentic_run"


def test_a_conversation_id_without_the_conv_prefix_still_links() -> None:
    item = memory_service.persona_memory_item(
        _row([_entry(interaction_id="c-123", interaction_kind="conversation")])
    )

    assert item.conversation_id == "c-123"


def test_the_origin_is_the_first_grounded_entry_like_the_memory_panel() -> None:
    """The prefix scan took the first ``conv`` id anywhere in the trail; the panel shows the
    first grounded entry. Both now agree on which entry is the origin."""
    item = memory_service.persona_memory_item(
        _row(
            [
                _entry(interaction_id="conv_restated", interaction_kind="conversation"),
                _entry(interaction_id="run_src", interaction_kind="agentic_run", grounding="g"),
            ]
        )
    )

    assert item.conversation_id is None
    assert item.interaction_id == "run_src"
    assert item.interaction_kind == "agentic_run"


def test_a_gist_from_one_conversation_links_to_it() -> None:
    """R9-330 reaches the modal too: one conversation in the window is the source."""
    item = memory_service.persona_memory_item(
        _row([_entry(conversation_ids=["conv_only"], grounding="gist")])
    )

    assert item.conversation_id == "conv_only"
    assert item.interaction_id is None


def test_a_gist_from_two_conversations_links_to_none() -> None:
    item = memory_service.persona_memory_item(
        _row([_entry(conversation_ids=["conv_a", "conv_b"], grounding="gist")])
    )

    assert item.conversation_id is None


def test_a_malformed_trail_shows_the_memory_without_a_link() -> None:
    """One unreadable row must not fail the whole modal; it just has no source link."""
    for provenance in (None, "not a list", [], [{"source": "persona_self"}], ["junk"]):
        item = memory_service.persona_memory_item(_row(provenance))

        assert item.id == "n1"
        assert item.name == "Balto"
        assert item.conversation_id is None
        assert item.interaction_id is None
        assert item.interaction_kind is None


def test_the_row_fields_are_carried_through() -> None:
    item = memory_service.persona_memory_item(_row([_entry()]))

    assert item.id == "n1"
    assert item.name == "Balto"
    assert item.content == "The user walks Balto every morning."
    assert item.created_at == NOW
