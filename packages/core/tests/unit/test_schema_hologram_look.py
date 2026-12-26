"""``identity.hologram`` with ``figure: human``: a person somebody picked (Spec HG0)."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from persona.schema.persona import PersonaHologram, PersonaIdentity
from pydantic import ValidationError

_LOOK: dict[str, Any] = {"face": [0.5, -1.25, *([0] * 30)], "hair": "bob", "top": "roll"}


def _human(**changes: object) -> dict[str, Any]:
    return {"figure": "human", "look": {**_LOOK, **changes}}


def test_a_look_survives_the_yaml_it_is_stored_in() -> None:
    identity = PersonaIdentity.model_validate(
        {
            "name": "Astrid",
            "role": "sailing teacher",
            "background": "b",
            "hologram": _human(shoulders=1.1),
        }
    )
    stored = yaml.safe_load(yaml.safe_dump(identity.model_dump(mode="json")))
    assert PersonaIdentity.model_validate(stored) == identity
    assert stored["hologram"] == _human(shoulders=1.1)


@pytest.mark.parametrize(
    "changes",
    [
        {"face": [0.0] * 31},
        {"face": [0.0] * 33},
        {"face": [3.1, *([0.0] * 31)]},
        {"face": [-3.1, *([0.0] * 31)]},
        {"face": [float("nan"), *([0.0] * 31)]},
        {"face": ["1", *([0.0] * 31)]},
        {"hair": "like a famous actor"},
        {"top": "a brand"},
        {"shoulders": 2},
        {"shoulders": 0.5},
        {"shoulders": "1"},
        {"photo": "https://example.com/me.jpg"},
    ],
)
def test_a_look_outside_the_limits_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PersonaHologram.model_validate(_human(**changes))


@pytest.mark.parametrize(
    "hologram",
    [{"figure": "human"}, {"figure": "person", "look": _LOOK}, {"figure": "star", "look": _LOOK}],
)
def test_a_look_belongs_to_a_human_and_a_human_needs_one(hologram: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="look"):
        PersonaHologram.model_validate(hologram)
