"""The engine registry: each text-family kind has its engine, and each is the port."""

from __future__ import annotations

import pytest
from persona.files.engines import ENGINE_MODULES, engine_for
from persona.files.ports import FileEngine


@pytest.mark.parametrize("kind", ["txt", "md", "csv", "json"])
def test_each_text_family_kind_has_its_engine(kind: str) -> None:
    assert kind in ENGINE_MODULES
    engine = engine_for(kind)
    assert isinstance(engine, FileEngine)
    assert engine.kind == kind
