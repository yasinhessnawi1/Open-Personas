"""Shared helpers for the engine tests."""

from __future__ import annotations

from typing import Any

from persona.files.operations import FileEdit
from pydantic import TypeAdapter

_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)


def edit(kind: str, *ops: dict[str, Any]) -> Any:  # noqa: ANN401
    """A validated edit of ``kind`` with ``ops``."""
    return _EDIT.validate_python({"kind": kind, "base_version": 1, "operations": list(ops)})


def no_ops(kind: str) -> Any:  # noqa: ANN401
    """An edit with no operations (the contract refuses one; an engine must leave bytes as is)."""
    model = type(edit(kind, *_ONE[kind]))
    return model.model_construct(kind=kind, base_version=1, operations=())


_ONE: dict[str, tuple[dict[str, Any], ...]] = {
    "txt": ({"op": "append_text", "text": "x"},),
    "md": ({"op": "append_text", "text": "x"},),
    "csv": ({"op": "append_row", "cells": ["x"]},),
    "json": ({"op": "delete", "pointer": "/x"},),
    "xlsx": ({"op": "set_cells", "sheet": "S", "cells": [{"ref": "A1", "value": 1}]},),
    "docx": ({"op": "replace_run_text", "paragraph": 1, "run": 1, "text": "x"},),
    "pdf": ({"op": "fill_fields", "fields": [{"name": "x", "value": "y"}]},),
    "pptx": (
        {
            "op": "replace_run_text",
            "slide": 1,
            "shape_id": 2,
            "paragraph": 1,
            "run": 1,
            "text": "x",
        },
    ),
}
