"""What a member's copy of a shared persona gets, and what is left of it afterwards."""

from __future__ import annotations

import pytest
import yaml
from persona.schema.persona import Persona, PersonaIdentity
from persona.schema.safety import SAFETY_CONSTRAINT
from persona_api.services.shared_definition import (
    NOT_INDEXED,
    closed_document,
    name_and_role,
    shared_definition_of,
)

_PRIVATE = "private-to-the-owner"
_DOCUMENT = {
    "schema_version": "1.0",
    "persona_id": _PRIVATE,
    "owner_id": _PRIVATE,
    "identity": {
        "name": "Astrid",
        "role": "guide",
        "background": "Knows the harbour.",
        "language_default": "en",
        "constraints": ["Be brief."],
        "visual_style": _PRIVATE,
        "voice": f"cartesia:{_PRIVATE}",
        "voice_by_provider": {"cartesia": _PRIVATE},
    },
    "self_facts": [{"fact": "I like maps."}],
    "worldview": [{"claim": "Tides matter."}],
    "episodic": [{"content": _PRIVATE, "created_at": "2026-01-01T00:00:00Z"}],
    "tools": [_PRIVATE],
    "skills": [_PRIVATE],
    "autonomy": "decisive",
}


def _with(**changes: object) -> str:
    return yaml.safe_dump({**_DOCUMENT, **changes})


def test_a_copy_gets_who_the_persona_is_and_nothing_private() -> None:
    shared = shared_definition_of(_with())
    assert _PRIVATE not in shared.document
    assert "decisive" not in shared.document
    assert (shared.name, shared.role) == ("Astrid", "guide")
    persona = shared.persona_for(copy_id="persona_x", member_id="member")
    assert persona.identity.background == "Knows the harbour."
    assert [f.fact for f in persona.self_facts] == ["I like maps."]
    assert [w.claim for w in persona.worldview] == ["Tides matter."]
    assert (persona.persona_id, persona.owner_id) == ("persona_x", "member")
    assert persona.episodic == []


def test_every_field_of_a_persona_is_decided() -> None:
    """A new field stays with the owner; adding it here is saying that this is meant."""
    assert set(Persona.model_fields) == {
        *("persona_id", "schema_version", "owner_id", "visibility", "identity", "self_facts"),
        *("worldview", "episodic", "tools", "skills", "routing", "embedding", "autonomy"),
    }
    assert set(PersonaIdentity.model_fields) == {
        *("name", "role", "background", "language_default", "constraints", "visual_style"),
        *("voice", "voice_by_provider", "presentation", "hologram"),
    }


def test_a_copy_always_carries_the_safety_constraint() -> None:
    persona = shared_definition_of(_with()).persona_for(copy_id="p", member_id="m")
    assert persona.identity.constraints == [SAFETY_CONSTRAINT, "Be brief."]


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"self_facts": []}, id="a fact taken out"),
        pytest.param({"worldview": [{"claim": "Winds matter."}]}, id="a view changed"),
        pytest.param({"identity": {**_DOCUMENT["identity"], "background": "New."}}, id="identity"),  # type: ignore[dict-item]
    ],
)
def test_the_revision_moves_with_what_members_see(changes: dict[str, object]) -> None:
    assert shared_definition_of(_with(**changes)).revision != shared_definition_of(_with()).revision


def test_the_revision_stays_when_only_private_parts_change() -> None:
    before = shared_definition_of(_with()).revision
    assert shared_definition_of(_with(tools=[], skills=[], autonomy="cautious")).revision == before
    assert before != NOT_INDEXED


def test_a_closed_copy_keeps_the_name_only_and_still_loads() -> None:
    closed = closed_document(shared_definition_of(_with()).document)
    for gone in ("guide", "harbour", "maps", "Tides", "brief"):
        assert gone not in closed
    assert name_and_role(closed)[0] == "Astrid"
    Persona.model_validate(yaml.safe_load(closed))


@pytest.mark.parametrize("document", ["{", "[]", "identity: 3", "identity: {name: A}"])
def test_an_unreadable_copy_is_closed_all_the_same(document: str) -> None:
    Persona.model_validate(yaml.safe_load(closed_document(document)))
