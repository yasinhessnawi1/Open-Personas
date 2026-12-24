"""The fast reader of stored personas behaves like ``yaml.safe_load``."""

from __future__ import annotations

import pytest
import yaml
from persona_api.yaml_reader import read_yaml


@pytest.mark.parametrize(
    "text", ["", "a: 1", "a: [1.5, true, null, '1']", "x: \u00c5se\ny: \U0001f989", "2026-12-24"]
)
def test_it_reads_the_same_values(text: str) -> None:
    assert read_yaml(text) == yaml.safe_load(text)


@pytest.mark.parametrize(
    "text",
    [
        "a: [open",
        "a: \ud800",
        "a: \x00",
        "!!python/object/apply:os.getcwd []",
        "!!python/name:os.system",
        "!!python/tuple [1, 2]",
    ],
)
def test_it_refuses_what_safe_load_refuses_with_the_same_error(text: str) -> None:
    """No Python object is ever built, and a lone surrogate is a YAML error, not a Unicode one."""
    with pytest.raises(yaml.YAMLError) as safe:
        yaml.safe_load(text)
    with pytest.raises(yaml.YAMLError) as fast:
        read_yaml(text)
    assert type(fast.value) is type(safe.value)
