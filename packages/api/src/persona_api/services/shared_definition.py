"""What a member's copy of a shared persona is made of, and nothing else.

Two pure steps. :func:`shared_definition_of` takes the owner's stored document and keeps the parts
that say who the persona is. It lists what it keeps, so a field added to the persona schema later
stays with its owner until somebody decides otherwise. Left out: memories written into the
document, tools, skills, voices, model routing, autonomy and the picture style.

:func:`closed_document` is what is left of a copy once the sharing ends: the name, so the member
still knows which persona their own memories belong to.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import yaml
from persona.errors import PersonaError
from persona.schema.persona import Persona
from persona.schema.safety import ensure_safety_constraint
from pydantic import BaseModel, ConfigDict

from persona_api.yaml_reader import read_yaml

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "NOT_INDEXED",
    "SharedDefinition",
    "closed_document",
    "name_and_role",
    "shared_definition_of",
]

#: The revision of a copy whose definition has not been taken over yet. Matches no fingerprint.
NOT_INDEXED = ""

_SHARED: Mapping[str, bool | Mapping[str, bool]] = {
    "schema_version": True,
    "identity": {
        "name": True,
        "role": True,
        "background": True,
        "language_default": True,
        "constraints": True,
        # Whether the persona presents as a person or an AI, which its prompt has to say.
        "presentation": True,
    },
    "self_facts": True,
    "worldview": True,
}


class SharedDefinition(BaseModel):
    """The part of a persona its members get, and the fingerprint they compare it by."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    role: str
    document: str
    revision: str

    def persona_for(self, *, copy_id: str, member_id: str) -> Persona:
        """The definition as the member's own persona."""
        raw = {**read_yaml(self.document), "persona_id": copy_id, "owner_id": member_id}
        return Persona.model_validate(raw)


def shared_definition_of(stored_document: str) -> SharedDefinition:
    """The shareable part of an owner's stored persona.

    The fingerprint is of the result, so an edit members cannot see costs them nothing, and no
    way of editing a persona can forget to announce itself.
    """
    raw = read_yaml(stored_document)
    if not isinstance(raw, dict):
        msg = "a stored persona is not a mapping"
        raise PersonaError(msg)
    persona = ensure_safety_constraint(Persona.model_validate(raw))
    kept = persona.model_dump(mode="json", include=_SHARED, exclude_none=True)
    fingerprint = hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest()
    return SharedDefinition(
        name=persona.identity.name,
        role=persona.identity.role,
        document=yaml.safe_dump(kept, sort_keys=False, allow_unicode=True),
        revision=fingerprint,
    )


def name_and_role(document: str) -> tuple[str, str]:
    """What a list shows of a stored persona. Never fails: an unreadable one still lists."""
    try:
        identity = read_yaml(document)["identity"]
        return str(identity["name"]), str(identity["role"])
    except (yaml.YAMLError, KeyError, TypeError):
        return "Shared persona", ""


def closed_document(document: str) -> str:
    """A copy's document with everything but the persona's name taken out."""
    name, _role = name_and_role(document)
    return yaml.safe_dump(
        {
            "schema_version": "1.0",
            "identity": {
                "name": name,
                "role": "No longer shared",
                "background": "This persona is no longer shared.",
            },
        },
        sort_keys=False,
        allow_unicode=True,
    )
