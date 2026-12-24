"""``identity.hologram.design``: a figure made for one persona (Spec HG0)."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from persona.schema.persona import HologramDesign, HologramPart, PersonaHologram, PersonaIdentity
from pydantic import ValidationError

_BALL: dict[str, Any] = {"shape": "ball", "size": [1, 1, 1]}
_LATHE: dict[str, Any] = {"shape": "lathe", "profile": [[0.2, 0], [0, 0.9]]}
_TUBE: dict[str, Any] = {"shape": "tube", "path": [[0, 0, 0], [0, 1, 0]]}


def _design(parts: int = 3, **over: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"name": "an old lighthouse", "parts": [dict(_BALL) for _ in range(parts)], **over}


def test_a_made_figure_survives_yaml_and_leaves_unset_fields_out() -> None:
    stored = {
        "figure": "made",
        "design": {
            "name": "an old lighthouse",
            "parts": [
                {**_BALL, "at": [0, -0.5, 0], "glow": 1.5, "move": "talk"},
                {**_LATHE, "mirror": True, "turn": [0, 0, -78]},
                {**_TUBE, "thick": 0.02, "around": 8},
            ],
        },
    }
    identity = PersonaIdentity.model_validate(
        {"name": "A", "role": "r", "background": "b", "hologram": stored}
    )
    dumped = identity.model_dump(mode="json")["hologram"]
    assert dumped == stored
    again = PersonaHologram.model_validate(yaml.safe_load(yaml.safe_dump(dumped)))
    assert again == identity.hologram


def test_the_defaults_are_the_ones_the_web_draws_with() -> None:
    part = HologramPart.model_validate(_BALL)
    assert (part.at, part.glow, part.mirror, part.around, part.move) == (
        (0, 0, 0),
        1,
        False,
        1,
        None,
    )


def test_a_library_figure_dumps_as_it_did_before_designs_existed() -> None:
    assert PersonaHologram(figure="star").model_dump(mode="json") == {"figure": "star"}
    assert PersonaHologram.model_validate({"figure": "oak", "design": None}).figure == "oak"


@pytest.mark.parametrize(
    "hologram",
    [{"figure": "made"}, {"figure": "star", "design": _design()}],
)
def test_a_design_belongs_to_a_made_figure_and_only_there(hologram: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PersonaHologram.model_validate(hologram)


@pytest.mark.parametrize("parts", [3, 40])
def test_the_part_count_limits_are_inclusive(parts: int) -> None:
    assert len(HologramDesign.model_validate(_design(parts)).parts) == parts


@pytest.mark.parametrize(
    "design",
    [
        _design(2),
        _design(41),
        _design(name=""),
        _design(name="   "),
        _design(name="x" * 61),
        _design(prompt="draw someone"),
    ],
)
def test_a_design_outside_the_limits_is_refused(design: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        HologramDesign.model_validate(design)


@pytest.mark.parametrize(
    "part",
    [
        {**_BALL, "at": [-1.5, 1.5, 0]},
        {**_BALL, "size": [0.005, 3, 1], "turn": [-360, 360, 0]},
        {**_BALL, "glow": 0.3},
        {**_BALL, "glow": 2.6, "around": 16},
        {**_LATHE, "profile": [[0, -1.5]] * 16},
        {**_TUBE, "path": [[0, 0, 0]] * 12, "thick": 0.004},
        {**_TUBE, "thick": 0.4},
        {**_LATHE, "size": [1, 1, 1]},
    ],
)
def test_the_edges_of_every_range_are_accepted(part: dict[str, Any]) -> None:
    HologramPart.model_validate(part)


@pytest.mark.parametrize(
    "part",
    [
        {"shape": "ball"},
        {"shape": "sphere", "size": [1, 1, 1]},
        {"shape": "lathe"},
        {"shape": "tube"},
        {**_BALL, "at": [1.51, 0, 0]},
        {**_BALL, "at": [0, 0]},
        {**_BALL, "size": [0.004, 1, 1]},
        {**_BALL, "size": [3.1, 1, 1]},
        {**_BALL, "size": [float("nan"), 1, 1]},
        {**_BALL, "at": [float("inf"), 0, 0]},
        {**_BALL, "size": ["1", 1, 1]},
        {**_BALL, "turn": [361, 0, 0]},
        {**_BALL, "glow": 0.29},
        {**_BALL, "glow": 2.7},
        {**_BALL, "glow": float("nan")},
        {**_BALL, "around": 0},
        {**_BALL, "around": 17},
        {**_BALL, "around": 2.5},
        {**_BALL, "mirror": "yes"},
        {**_BALL, "move": "explode"},
        {**_BALL, "url": "https://example.com/head.glb"},
        {**_BALL, "profile": [[0, 0], [1, 1]]},
        {**_BALL, "path": [[0, 0, 0], [1, 1, 1]]},
        {**_BALL, "thick": 0.1},
        {**_LATHE, "profile": [[0, 0]]},
        {**_LATHE, "profile": [[-0.1, 0], [0, 1]]},
        {**_LATHE, "profile": [[0, 0]] * 17},
        {**_TUBE, "path": [[0, 0, 0]]},
        {**_TUBE, "path": [[0, 0, 0]] * 13},
        {**_TUBE, "thick": 0.003},
        {**_TUBE, "thick": 0.41},
    ],
)
def test_a_part_outside_the_rules_is_refused(part: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        HologramPart.model_validate(part)
