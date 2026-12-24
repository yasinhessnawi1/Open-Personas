"""``identity.hologram``: the persona's 3D figure, from a closed list (Spec HG0)."""

from __future__ import annotations

from typing import Any

import pytest
from persona.schema.persona import PersonaIdentity
from pydantic import ValidationError

_BASE: dict[str, Any] = {"name": "Astrid", "role": "sailing teacher", "background": "b"}


@pytest.mark.parametrize("figure", ["person", "robot", "oak", "star"])
def test_a_library_figure_survives_a_round_trip(figure: str) -> None:
    identity = PersonaIdentity.model_validate({**_BASE, "hologram": {"figure": figure}})
    assert identity.hologram is not None
    assert identity.hologram.figure == figure
    assert PersonaIdentity.model_validate(identity.model_dump(mode="json")) == identity


def test_no_choice_stays_no_choice() -> None:
    assert PersonaIdentity.model_validate(_BASE).hologram is None


@pytest.mark.parametrize(
    "hologram",
    [
        {"figure": "a famous actor"},
        {"figure": "person", "prompt": "make it look like someone"},
        {"figure": "person", "url": "https://example.com/head.glb"},
        {},
    ],
)
def test_nothing_outside_the_library_is_accepted(hologram: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        PersonaIdentity.model_validate({**_BASE, "hologram": hologram})
