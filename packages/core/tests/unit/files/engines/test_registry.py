"""The engine registry: each kind with an engine so far has it, and each is the port."""

from __future__ import annotations

import pytest
from persona.files.engines import ENGINE_MODULES, engine_for
from persona.files.ports import FileEngine


@pytest.mark.parametrize("kind", ["txt", "md", "csv", "json", "xlsx", "docx", "pptx", "pdf"])
def test_each_kind_so_far_has_its_engine(kind: str) -> None:
    assert kind in ENGINE_MODULES
    engine = engine_for(kind)
    assert isinstance(engine, FileEngine)
    assert engine.kind == kind
